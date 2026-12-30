# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""考一张卡的全过程：给一张卡，考场自己把每一步做完，最后给出结论。

全过程是五步，每一步都能单独重做（运行会跑几个小时，命令要能中断后接着来）：

1. 搭考场：写出这个步骤的工作流，给三条线登记提示文件并启动控制台；起始状态还没有快照时拍一张；
2. 共用的运行：不带卡至少 10 次、带无关的卡至少 5 次。同一步骤的各张卡共用这些运行，已有的不重跑；
3. 问经验服务：不带卡的运行里，这张卡的坑出现时的每一次失败，经验服务会不会把这张卡送出来（第 1 条）。
   送出来的文字就是带卡运行里代理收到的文字；
4. 带卡的运行：按坑出现的比例算出要跑几次，发起、等它跑完；
5. 出结论：读记录、大模型评审、按六条标准出结论，写进 ``<generated_root>/<节点>/results/<卡>.md``。
"""

from __future__ import annotations

import datetime
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from workflow_controller.exam.cards import ExamCard, Pit, file_stem
from workflow_controller.exam.console import (
    FINISHED_RUN_STATUSES,
    LaneConsole,
)
from workflow_controller.exam.criteria import (
    BASE_RUNS,
    NEEDED_RUNS,
    Criterion,
    Status,
    base_runs_needed,
    card_runs_needed,
    format_verdict,
    judge,
)
from workflow_controller.exam.lanes import Card, Lane
from workflow_controller.exam.launcher import ExamLauncher, Launch
from workflow_controller.exam.ledger import Ledger, current_runs, pits_of
from workflow_controller.exam.model import Condition, ExamRun
from workflow_controller.exam.recall import ReplayUnavailableError, check_recall
from workflow_controller.exam.review import (
    Batch,
    add_batch,
    body,
    collect,
    load_batches,
    needs_review,
    plan,
    review_lanes,
    review_root,
    traces_for,
    write_cases,
    write_workflow,
)
from workflow_controller.exam.run_reader import RunReader
from workflow_controller.exam.spec import ExamSpec, LaneSpec
from workflow_controller.exam.starting_state import build_starting_state

# 发起后、还没读到过程数据时，节点表里这一行的状态
LAUNCHED_STATUS = "launched"

if TYPE_CHECKING:
    from workflow_controller.exam.settings import ExamSettings

Echo = Callable[[str], None]


@dataclass(frozen=True)
class CardResult:
    """给一张卡跑一次全自动考场得到的结果。"""

    # 这一次做到了哪一步
    stage: str
    # 给人看的说明：做到了什么、为什么停下
    notes: list[str]
    # 结论（做到了出结论这一步时才有）
    verdict: str = ""

    @property
    def done(self) -> bool:
        """这一次有没有出结论。"""
        return bool(self.verdict)


def load_card(settings: ExamSettings, ref: str, node: str | None = None) -> ExamCard:
    """按 ``ref`` 找一张卡：是一个文件就是候选卡（四项式的 Markdown，来源步骤要由 ``node`` 给出），
    否则是卡库里的卡编号。"""
    path = Path(ref)
    if path.is_file():
        if not node:
            raise ValueError(f"{ref} 是一张候选卡，请用 --node 说明它来自哪个步骤")
        return ExamCard.candidate(path.read_text(encoding="utf-8"), node, name=path.stem)
    if settings.card_library is None:
        raise ValueError(
            f"找不到 {ref}；要考库里的卡，机器设置里要写 card_library（卡库的发布目录）"
        )
    from workflow_controller.exam.cards import CardLibrary

    return CardLibrary(settings.card_library).get(ref)


# ---- 第 1 步：搭考场


def prepare_lanes(spec: ExamSpec) -> list[str]:
    """写出单节点工作流，给三条线登记提示文件，并让控制台按这份登记启动或重启。返回每条线做了什么。"""
    ExamLauncher(spec, build_starting_state(spec.starting_state)).prepare_workflow()
    said = []
    for lane_spec in spec.lanes.values():
        console = LaneConsole(spec, lane_spec)
        lane = Lane(spec, lane_spec)
        if console.healthy() and console.unfinished_runs():
            # 这条线上还有运行在跑：控制台不能重启，登记也不能改。改了的话，这条线上正在跑的运行和
            # 原来的考场就对不上（12 月 24 日出过一次：给别的节点登记时，把这条线原来登记的提示
            # 换掉了，原来的考场在这条线上就发不起运行）。
            if lane.note_is_registered():
                said.append(f"{lane_spec.lane}：有运行还没结束，控制台没有重启")
            else:
                said.append(
                    f"{lane_spec.lane}：有运行还没结束，控制台没有重启，这条线的提示登记也没有改；"
                    "等它结束后再运行一次 prepare"
                )
            continue
        changed = lane.register_note()
        if not console.healthy():
            console.start()
            ready = console.wait_ready()
            said.append(f"{lane_spec.lane}：控制台{'已就绪' if ready else '没有就绪'}")
        else:
            console.stop()
            console.start()
            ready = console.wait_ready()
            said.append(
                f"{lane_spec.lane}：控制台{'已按新的提示登记重启' if changed else '已重启'}"
                f"{'' if ready else '，但没有就绪'}"
            )
    return said


def ensure_snapshot(spec: ExamSpec) -> str:
    """起始状态还没有快照时拍一张；已经有就沿用（沿用的话节点表里已有的行还能用）。"""
    state = build_starting_state(spec.starting_state)
    if state.has_snapshot:
        return f"起始状态：沿用已有的快照（{state.version}）"
    taken = state.take()
    size = taken.byte_size / 1024 / 1024
    return f"已拍快照：起始状态版本 {taken.version}，{taken.file_count} 个文件，约 {size:.1f} MB"


def room_for_runs(spec: ExamSpec) -> int:
    """磁盘上这次还能发起几次运行：剩下的空间留够 ``min_free_gb``，再按每次运行约 ``run_size_gb`` 算；至少 1 次。"""
    free_gb = shutil.disk_usage(spec.lanes_root).free / 1024**3
    return max(1, int((free_gb - spec.min_free_gb) // spec.run_size_gb))


def finished_run_dirs(spec: ExamSpec) -> list[Path]:
    """可以清理的运行目录：节点表里已经跑完的运行，而且是本考场某条线上的。"""
    finished = [run for run in Ledger(spec.ledger).load() if run.finished_at and run.work_dir]
    targets = sorted(
        {Path(run.work_dir) for run in finished if is_exam_work_dir(spec, Path(run.work_dir))}
    )
    return targets


def prune_finished(spec: ExamSpec, echo: Echo = lambda _line: None) -> int:
    """删除已经记进节点表、并且已经跑完的运行的起始状态，返回删了几个目录。"""
    targets = [target for target in finished_run_dirs(spec) if target.is_dir()]
    for target in targets:
        shutil.rmtree(target)
    if targets:
        echo(f"清理了 {len(targets)} 个已经跑完的运行目录，给新的运行腾地方")
    return len(targets)


def is_exam_work_dir(spec: ExamSpec, path: Path) -> bool:
    """这个目录是不是本考场某条线上的一次运行。"""
    runs_dir, lane_home = path.parent, path.parent.parent
    if runs_dir.name != "runs" or lane_home.parent != spec.lanes_root:
        return False
    return path.name.startswith(f"exam-{spec.node}-{lane_home.name}_")


def require_free_space(spec: ExamSpec) -> None:
    """考场线所在的磁盘剩下的空间不到机器设置里的 ``min_free_gb`` 时，不发起运行。"""
    free_gb = shutil.disk_usage(spec.lanes_root).free / 1024**3
    if free_gb < spec.min_free_gb:
        raise RuntimeError(
            f"考场线所在的磁盘（{spec.lanes_root}）只剩 {free_gb:.0f} G，不到 {spec.min_free_gb:.0f} G，不发起运行。"
            "先用 workflow-controller-exam prune 清理已经记进节点表的运行目录，或者等空间回来"
        )


# ---- 读记录


def refresh(spec: ExamSpec, extra_pits: tuple[Pit, ...] = ()) -> int:
    """把各条线上跑过的运行重新读进节点表，返回还没跑完的运行次数。

    除了这个考场的线，节点表里已有的行所在的线也读：节点表是按步骤存的，换过线的步骤，原来线上的行
    也要跟着更新。坑按节点表里记下的全部坑各数一遍，再加上 ``extra_pits``：正在考的卡还没有带卡的
    运行时，它的坑只在参数里。
    """
    ledger = Ledger(spec.ledger)
    known = {run.run_id: run for run in ledger.load()}
    state = build_starting_state(spec.starting_state)
    state_version = state.version if state.has_snapshot else ""
    named = {pit.name for pit in pits_of(known.values())}
    pits = (*pits_of(known.values()), *(pit for pit in extra_pits if pit and pit.name not in named))
    lanes = dict(spec.lanes)
    named = {item.lane for item in lanes.values()}
    for name in sorted({run.lane for run in known.values() if run.lane} - named):
        ports_file = spec.lanes_root / name / "ports"
        if not ports_file.is_file():
            continue
        web_port, hook_port = (int(item) for item in ports_file.read_text().split()[:2])
        lanes[name] = LaneSpec(lane=name, web_port=web_port, hook_port=hook_port)
    found: list[ExamRun] = []
    for lane_spec in lanes.values():
        found += RunReader(spec, lane_spec, state_version, pits).read(known)
    counted = {pit.name for pit in pits}
    # 这次没有数的坑（别的卡考过、记在行上的），原来数出的次数留着
    found = [
        replace(
            run,
            pit_counts={
                **{
                    name: times
                    for name, times in known[run.run_id].pit_counts.items()
                    if name not in counted
                },
                **run.pit_counts,
            },
        )
        if run.run_id in known
        else run
        for run in found
    ]
    ledger.upsert(found)
    return sum(1 for run in ledger.load() if run.status not in FINISHED_RUN_STATUSES)


def unfinished_runs(spec: ExamSpec) -> dict[str, int]:
    """每条考场线上还没结束的运行数；控制台没在运行的线算 0 次。"""
    counts = {}
    for lane_spec in spec.lanes.values():
        console = LaneConsole(spec, lane_spec)
        if console.healthy():
            counts[lane_spec.lane] = len(console.unfinished_runs())
    return counts


def usable_runs(spec: ExamSpec, state_version: str) -> list[ExamRun]:
    """能用来出结论的行：和现在的起始状态、模型一致，没有作废，已经跑完。"""
    return [
        run
        for run in current_runs(Ledger(spec.ledger).load(), state_version, spec.run.model)
        if run.status in FINISHED_RUN_STATUSES
    ]


# ---- 发起运行


def launch_runs(
    spec: ExamSpec,
    condition: Condition,
    count: int,
    *,
    card: Card | None = None,
    pit: Pit | None = None,
    pin: dict | None = None,
) -> list[Launch]:
    """在一种情况下发起 ``count`` 次运行；每次都先备好一份新的起始状态。返回发起的结果。"""
    ledger = Ledger(spec.ledger)
    state = build_starting_state(spec.starting_state)
    if not state.has_snapshot:
        raise RuntimeError("起始状态还没有快照：先运行 workflow-controller-exam snapshot")
    require_free_space(spec)
    # 数据盘是共用的：一次不发太多，剩下的空间要留够 min_free_gb；发不完的下一次再发
    count = min(count, room_for_runs(spec))
    launcher = ExamLauncher(spec, state)
    taken = ledger.taken_numbers(spec.lanes[condition].lane)
    launched = []
    for _ in range(count):
        result = launcher.launch(condition, card, taken)
        taken.add(result.number)
        ledger.upsert([launched_row(spec, state.version, result, pit, pin)])
        launched.append(result)
    return launched


def launched_row(
    spec: ExamSpec,
    state_version: str,
    launch: Launch,
    pit: Pit | None = None,
    pin: dict | None = None,
) -> ExamRun:
    """发起时先在节点表里记下的那一行：这次运行是什么情况、用的哪张卡、考的哪个坑、从哪一版起始状态出发。"""
    return ExamRun(
        run_id=launch.run_id,
        lane=launch.lane,
        condition=launch.condition,
        card=launch.card,
        state_version=state_version,
        model=spec.run.model,
        started_at=datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        finished_at=None,
        status=LAUNCHED_STATUS,
        rounds=0,
        verdicts=(),
        executor_tool_calls=0,
        verifier_tool_calls=0,
        work_dir=str(launch.work_dir),
        card_text=launch.card_text,
        pit=pit.name if pit else "",
        pit_pattern=pit.pattern if pit else "",
        card_pin=pin or {},
    )


def missing_runs(spec: ExamSpec, condition: Condition, wanted: int) -> int:
    """一种情况下，和现在的起始状态一致的运行还差几次才到 ``wanted`` 次（没跑完的也算数）。"""
    state = build_starting_state(spec.starting_state)
    version = state.version if state.has_snapshot else ""
    rows = [run for run in current_runs(Ledger(spec.ledger).load(), version, spec.run.model)]
    return max(0, wanted - sum(1 for run in rows if run.condition is condition))


# ---- 大模型评审


def run_review(
    spec: ExamSpec,
    *,
    keep_waiting: bool = False,
    timeout: float = 120.0,
    interval: float = 30.0,
    echo: Echo = lambda _line: None,
    card: str | None = None,
) -> tuple[int, list[ExamRun]]:
    """评审带考卡、带无关的卡的运行里代理有没有照卡做，把结论记进节点表。

    ``card`` 是正在考的卡的名字：给了时只评审带这张卡的运行和带无关卡的运行，节点表里别的卡的运行不动。

    每批最多 4 次运行，在一考场线上发起一次评审运行（几分钟）。``keep_waiting`` 为假时只在空着的线上
    各发起一批就返回；为真时一直发起、收回，直到都评审完。返回（这次新记下的次数，还没有评审结果的运行）。
    """
    state = build_starting_state(spec.starting_state)
    state_version = state.version if state.has_snapshot else ""
    write_workflow(spec)
    ledger = Ledger(spec.ledger)
    known = {run.run_id for run in ledger.load() if run.followed}
    deadline = time.monotonic() + timeout * 60
    launched = 0
    while True:
        collect_review(spec)
        rows = [
            run
            for run in ledger.load()
            if card is None or run.condition is not Condition.CARD or run.card == card
        ]
        # 每条线上还没结束的运行（考场的运行或评审运行）：有线在忙，这条线上不能再发起评审
        busy = {
            lane_spec.lane: [str(run.get("run_id")) for run in console.unfinished_runs()]
            for lane_spec in spec.lanes.values()
            if (console := LaneConsole(spec, lane_spec)).healthy()
        }
        running = {run_id for run_ids in busy.values() for run_id in run_ids}
        # 正在评审的运行不再排一次
        reviewing = {
            run_id
            for batch in load_batches(spec)
            if batch.run_id in running
            for run_id in batch.run_ids
        }
        chunks = plan(rows, {run.run_id for run in rows if run.followed} | reviewing)
        if not chunks and not reviewing:
            break
        free = review_lanes(spec, spec.lanes.values())
        for chunk, lane_spec in zip(chunks[: len(free)], free, strict=False):
            launch_review(spec, lane_spec, chunk, state_version, echo)
            launched += 1
        if not keep_waiting:
            if launched:
                echo("评审运行要几分钟；跑完后运行 exam review 收回结论（加 --wait 可以在这里等）")
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"等了 {timeout:.0f} 分钟，评审还没有做完")
        time.sleep(interval)
    collect_review(spec)
    rows = ledger.load()
    fresh = sum(1 for run in rows if run.followed and run.run_id not in known)
    return fresh, [run for run in rows if needs_review(run) and not run.followed]


def collect_review(spec: ExamSpec) -> int:
    """把已经写出来的评审结论记进节点表，返回这次新记下的运行数。"""
    ledger = Ledger(spec.ledger)
    rows = ledger.load()
    updated, _ = collect(spec, rows)
    ledger.save(updated)
    return sum(
        1
        for before, after in zip(rows, updated, strict=True)
        if not before.followed and after.followed
    )


def launch_review(
    spec: ExamSpec, lane_spec: LaneSpec, chunk: list[ExamRun], state_version: str, echo: Echo
) -> None:
    """在一考场线上发起一批评审运行。"""
    name = f"r{len(load_batches(spec)) + 1:03d}"
    write_cases(spec, name, chunk, traces_for(spec, chunk, state_version))
    folder = review_root(spec) / name
    answer = LaneConsole(spec, lane_spec).create_run(body(spec, lane_spec, folder, name))
    add_batch(
        spec,
        Batch(
            name, lane_spec.lane, str(answer.get("run_id", "")), tuple(run.run_id for run in chunk)
        ),
    )
    echo(
        f"发起评审：{lane_spec.lane} {name} {str(answer.get('run_id', ''))[:12]}（{len(chunk)} 次运行）"
    )


def card_from_table(spec: ExamSpec, name: str) -> ExamCard | None:
    """节点表里考过的一张卡：坑、发布后的记录和代理收到的文字都记在带考卡的行上。"""
    row = next(
        (
            run
            for run in Ledger(spec.ledger).load()
            if run.condition is Condition.CARD and run.card == name and run.pit and run.card_pin
        ),
        None,
    )
    if row is None:
        return None
    return ExamCard(
        name=name,
        node=spec.node,
        title=str((row.card_pin.get("note") or {}).get("title") or ""),
        errors=(),
        text=row.card_text,
        pin=row.card_pin,
        pit=Pit(row.pit, row.pit_pattern),
    )


# ---- 全过程


def run_card(
    settings: ExamSettings,
    card: ExamCard,
    *,
    wait: bool = False,
    timeout: float = 240.0,
    interval: float = 30.0,
    echo: Echo = lambda _line: None,
) -> CardResult:
    """给一张卡把考场做完。每次调用都往前做到做不动为止，返回做到了哪一步。"""
    from workflow_controller.exam.steps import StepError

    notes: list[str] = []
    if card.pit is None:
        return CardResult("进不了考场", ["卡上没有写出能认的报错，考场不知道要考哪个坑"], "")
    try:
        spec = compose_step(settings, card.node)
    except StepError as error:
        return CardResult("进不了考场", [str(error)], "")
    echo(f"考 {card.node} 上的 {card.name}：坑是卡上的报错「{card.errors[0][:80]}」")
    notes += prepare_lanes(spec)
    for line in notes:
        echo(line)
    echo(ensure_snapshot(spec))
    launched = ensure_shared_runs(spec, echo)
    return _continue(spec, card, wait, timeout, interval, echo, notes, launched)


def compose_step(settings: ExamSettings, node: str) -> ExamSpec:
    """这个步骤的考场：机器设置加上步骤的事实（缺的线会建出来）。"""
    from workflow_controller.exam.spec import compose
    from workflow_controller.exam.steps import open_step

    return compose(settings, open_step(settings, node))


def ensure_shared_runs(
    spec: ExamSpec, echo: Echo, wanted: dict[Condition, int] | None = None
) -> int:
    """不带卡、带无关的卡的运行不够数时补发，返回这次发起了几次；``wanted`` 能把某种情况要的次数改多。"""
    launched = 0
    for condition, count in (
        (Condition.NO_CARD, BASE_RUNS),
        (Condition.IRRELEVANT_CARD, NEEDED_RUNS),
    ):
        missing = missing_runs(spec, condition, (wanted or {}).get(condition, count))
        if not missing:
            continue
        free = shutil.disk_usage(spec.lanes_root).free / 1024**3
        if free < spec.min_free_gb:
            echo(
                f"{condition.label}还差 {missing} 次，但磁盘只剩 {free:.0f} G，不到 {spec.min_free_gb:.0f} G，"
                "这次没有发起"
            )
            continue
        for result in launch_runs(spec, condition, missing):
            launched += 1
            echo(
                f"{result.condition.label} 第 {result.number} 次：运行 {result.run_id or '（控制台没有返回编号）'}，"
                f"目录 {result.work_dir}"
            )
    return launched


def _continue(
    spec: ExamSpec,
    card: ExamCard,
    wait: bool,
    timeout: float,
    interval: float,
    echo: Echo,
    notes: list[str],
    launched: int,
) -> CardResult:
    """共用的运行齐了以后：问经验服务、发带卡运行、出结论。"""
    state = build_starting_state(spec.starting_state)
    version = state.version
    unfinished = refresh(spec, (card.pit,) if card.pit else ())
    if unfinished:
        if not wait:
            return CardResult(
                "等运行跑完",
                [f"有 {unfinished} 次运行还没结束；跑完后再运行一次，考场接着往下做"],
                "",
            )
        try:
            wait_for_runs(spec, timeout, interval, echo)
        except RuntimeError as error:
            return CardResult("等运行跑完", [str(error)], "")
    runs = usable_runs(spec, version)
    pit = card.pit
    assert pit is not None
    base = [run for run in runs if run.condition is Condition.NO_CARD]
    if not base:
        return CardResult("等运行跑完", ["不带卡的运行一次都还没有跑完"], "")
    with_card = [run for run in runs if run.condition is Condition.CARD and run.card == card.name]
    stepped = sum(1 for run in base if run.pit_counts.get(pit.name, 0))
    # 坑不带卡时出现的比例落在分不清的区间（20%～45%）：不带卡的运行要补到 20 次才判得出
    base_wanted = base_runs_needed(stepped, len(base))
    if missing_runs(spec, Condition.NO_CARD, base_wanted):
        ensure_shared_runs(spec, echo, {Condition.NO_CARD: base_wanted})
        return CardResult(
            "等运行跑完",
            [f"这个坑不带卡时出现的比例还分不清，不带卡的运行要补到 {base_wanted} 次；已经发起"],
            "",
        )
    recall = None
    try:
        # 经验服务在坑出现时送出的文字，就是带卡运行里代理收到的文字
        card, recall = ask_service(spec, runs, card, version)
    except ReplayUnavailableError as error:
        notes.append(str(error))
    before = judge(runs, card.name, pit.name, recall)
    if before.criteria[1].status is Status.FAILED and not with_card:
        # 坑不带卡时出现不到 30%：考不出这张卡有没有用，带卡跑了也白跑，直接出结论
        text = format_verdict(before)
        _save(spec, card, text)
        return CardResult(
            "已出结论", ["不带卡时这个坑出现得太少，考不出来，没有发起带卡的运行", *notes], text
        )
    if recall is not None and recall.status is Status.FAILED and not with_card:
        # 经验服务不送这张卡：正式运行里代理也拿不到它，第 1 条不通过，不用再带卡跑
        text = format_verdict(before)
        _save(spec, card, text)
        return CardResult(
            "已出结论", ["经验服务没有在坑出现时送出这张卡，没有发起带卡的运行", *notes], text
        )
    if not card.text:
        return CardResult(
            "出不了结论", ["经验服务没有给出这张卡送出时的文字，带卡的运行发起不了", *notes], ""
        )
    needed = card_runs_needed(stepped, len(base))
    while (missing := needed - len(with_card)) > 0:
        # 数据盘是共用的，一次放不下的分几批：等上一批跑完、清理以后再发下一批
        if room_for_runs(spec) < missing:
            prune_finished(spec, echo)
        launched = launch_runs(
            spec, Condition.CARD, missing, card=Card(card.name, card.text), pit=pit, pin=card.pin
        )
        for result in launched:
            echo(
                f"{result.condition.label} 第 {result.number} 次：运行 {result.run_id or '（控制台没有返回编号）'}，"
                f"目录 {result.work_dir}"
            )
        if len(launched) < missing:
            echo(
                f"磁盘只剩 {shutil.disk_usage(spec.lanes_root).free / 1024**3:.0f} G，这次先发起 {len(launched)} 次"
            )
        if not wait:
            return CardResult(
                "等运行跑完",
                [f"带考卡要 {needed} 次，这次发起 {len(launched)} 次；跑完后再运行一次"],
                "",
            )
        finished_before = len(with_card)
        try:
            wait_for_runs(spec, timeout, interval, echo)
        except RuntimeError as error:
            return CardResult("等运行跑完", [str(error)], "")
        runs = usable_runs(spec, version)
        with_card = [
            run for run in runs if run.condition is Condition.CARD and run.card == card.name
        ]
        if len(with_card) == finished_before:
            # 等完了却没有一次新跑完的：多半是控制台没在运行，节点表里的行还记着没结束，不在这里空转
            return CardResult(
                "等运行跑完",
                ["这批发起的运行还没有记成跑完（控制台可能在重启）；稍后再运行一次"],
                "",
            )
    try:
        _fresh, left = run_review(
            spec, keep_waiting=wait, timeout=120.0, interval=interval, echo=echo, card=card.name
        )
    except RuntimeError as error:
        return CardResult("等评审做完", [str(error)], "")
    if left:
        return CardResult(
            "等评审做完",
            [f"还有 {len(left)} 次运行没有评审结果；跑完后运行 exam review --wait"],
            "",
        )
    # 评审的结论刚记进节点表：出结论要用最新的行
    runs = usable_runs(spec, version)
    text = format_verdict(judge(runs, card.name, pit.name, recall))
    _save(spec, card, text)
    return CardResult("已出结论", notes, text)


def ask_service(
    spec: ExamSpec, runs: list[ExamRun], card: ExamCard, version: str
) -> tuple[ExamCard, Criterion]:
    """问经验服务：这张卡的坑出现时它送不送这张卡。送了的话，记下它送出的文字。"""
    checked = check_recall(spec, runs, card, version)
    text = next((moment.answer.text for moment in checked.moments if moment.recalled), "")
    return (card.with_text(text) if text else card), checked.criterion()


def wait_for_runs(spec: ExamSpec, timeout: float, interval: float, echo: Echo) -> None:
    """等这个考场的线上没有没结束的运行，最后把节点表更新一遍。"""
    deadline = time.monotonic() + timeout * 60
    shown: int | None = None
    while True:
        busy = unfinished_runs(spec)
        unfinished = sum(busy.values())
        if unfinished == 0:
            echo(f"{time.strftime('%H:%M:%S')} 都跑完了；节点表更新了 {refresh(spec)} 次运行")
            return
        if shown != unfinished:
            shown = unfinished
            echo(
                f"{time.strftime('%H:%M:%S')} 还有 {shown} 次运行没结束："
                + "，".join(f"{lane} {count} 次" for lane, count in busy.items() if count)
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"等了 {timeout:.0f} 分钟，还有 {shown} 次运行没结束："
                + "，".join(f"{lane} {count} 次" for lane, count in busy.items() if count)
            )
        time.sleep(interval)


def _save(spec: ExamSpec, card: ExamCard, text: str) -> Path:
    """把结论写到这个步骤的结果目录，一张卡一个文件。"""
    target = spec.results_dir / f"{file_stem(card.name)}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target
