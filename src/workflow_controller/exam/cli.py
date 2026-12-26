# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""考场命令：搭考场、发起运行、记表、出结论。用法见 docs/exam.md。"""

from __future__ import annotations

import datetime
import shutil
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import click
import yaml

from workflow_controller.exam import card_service
from workflow_controller.exam.card_service import CardServiceError
from workflow_controller.exam.checkpoints import (
    DEFAULT_SNAPSHOT_DIR,
    node_starts,
    read_checkpoints,
    run_work_dir,
)
from workflow_controller.exam.console import (
    FINISHED_RUN_STATUSES,
    ConsoleUnavailableError,
    LaneConsole,
)
from workflow_controller.exam.contrast import contrast_rows
from workflow_controller.exam.contrast import to_markdown as contrast_to_markdown
from workflow_controller.exam.criteria import Criterion, Delivery, Status, format_verdict, judge
from workflow_controller.exam.lanes import Card, Lane, NoteNotRegisteredError
from workflow_controller.exam.launcher import ExamLauncher, Launch
from workflow_controller.exam.ledger import Ledger, current_runs, to_markdown
from workflow_controller.exam.model import REQUIRED_CONDITIONS, Condition, ExamRun
from workflow_controller.exam.recall import check_recall
from workflow_controller.exam.replay import ReplayUnavailableError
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
from workflow_controller.exam.spec import ExamSpec, LaneSpec, SpecError, load_spec
from workflow_controller.exam.starting_state import build_starting_state

# 发起后、还没读到过程数据时，节点表里这一行的状态
LAUNCHED_STATUS = "launched"


@click.group()
@click.option(
    "--spec",
    "spec_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="考场定义文件（YAML）",
)
@click.pass_context
def exam(ctx: click.Context, spec_path: Path | None) -> None:
    """卡片考场：搭考场、发起运行、记表、出结论。"""
    ctx.ensure_object(dict)
    try:
        ctx.obj["spec"] = load_spec(spec_path) if spec_path is not None else None
    except SpecError as error:
        raise click.UsageError(f"读不了考场定义：{error}") from error


def _spec(ctx: click.Context) -> ExamSpec:
    if ctx.obj["spec"] is None:
        raise click.UsageError("这个命令要知道考场的定义：请加上 --spec <考场定义.yaml>")
    return ctx.obj["spec"]


def refresh(spec: ExamSpec) -> int:
    """把各条线上跑过的运行重新读进节点表，返回还没跑完的运行次数。

    除了考场定义里的线，节点表里已有的行所在的线也读：同一张节点表可以由几份定义共用（比如给同一节点多配一条线），用其中一份定义记录时，别的线上的行也要跟着更新。
    """
    ledger = Ledger(spec.ledger)
    known = {run.run_id: run for run in ledger.load()}
    state = build_starting_state(spec.starting_state)
    state_version = state.version if state.has_snapshot else ""
    lanes = dict(spec.lanes)
    named = {item.lane for item in lanes.values()}
    for name in sorted({run.lane for run in known.values() if run.lane} - named):
        ports_file = spec.lanes_root / name / "ports"
        if not ports_file.is_file():
            click.echo(f"节点表里有 {name} 上的运行，但找不到 {ports_file}，这些行没有更新")
            continue
        web_port, hook_port = (int(item) for item in ports_file.read_text().split()[:2])
        lanes[name] = LaneSpec(lane=name, web_port=web_port, hook_port=hook_port)
    found: list[ExamRun] = []
    for lane_spec in lanes.values():
        found += RunReader(spec, lane_spec, state_version).read(known)
    _, updated = ledger.upsert(found)
    if updated:
        click.echo(f"节点表更新了 {len(updated)} 次运行")
    return sum(1 for run in ledger.load() if run.status not in FINISHED_RUN_STATUSES)


@exam.command("prepare")
@click.pass_context
def prepare(ctx: click.Context) -> None:
    """写出单节点工作流，给三条线登记提示文件，并让控制台按这份登记启动或重启。"""
    spec = _spec(ctx)
    click.echo(
        f"工作流：{ExamLauncher(spec, build_starting_state(spec.starting_state)).prepare_workflow()}"
    )
    for lane_spec in spec.lanes.values():
        console = LaneConsole(spec, lane_spec)
        lane = Lane(spec, lane_spec)
        if console.healthy() and console.unfinished_runs():
            # 这条线上还有运行在跑：控制台不能重启，登记也不能改。改了的话，这条线上正在跑的运行和
            # 原来的考场就对不上（12 月 24 日出过一次：给别的节点登记时，把这条线原来登记的提示
            # 换掉了，原来的考场在这条线上就发不起运行）。
            if lane.note_is_registered():
                click.echo(f"{lane_spec.lane}：有运行还没结束，控制台没有重启")
            else:
                click.echo(
                    f"{lane_spec.lane}：有运行还没结束，控制台没有重启，这条线的提示登记也没有改；"
                    "等它结束后再运行一次 prepare"
                )
            continue
        changed = lane.register_note()
        if not console.healthy():
            click.echo(console.start())
            ready = console.wait_ready()
            click.echo(f"{lane_spec.lane}：控制台{'已就绪' if ready else '没有就绪'}")
        else:
            console.stop()
            click.echo(console.start())
            ready = console.wait_ready()
            click.echo(
                f"{lane_spec.lane}：控制台{'已按新的提示登记重启' if changed else '已重启'}"
                f"{'' if ready else '，但没有就绪'}"
            )


@exam.command("snapshot")
@click.pass_context
def snapshot(ctx: click.Context) -> None:
    """把来源目录拍成一张新的起始状态快照；之后的运行都从这张快照出发。"""
    spec = _spec(ctx)
    state = build_starting_state(spec.starting_state)
    previous = state.version if state.has_snapshot else None
    taken = state.take()
    size = taken.byte_size / 1024 / 1024
    click.echo(
        f"已拍快照：起始状态版本 {taken.version}，{taken.file_count} 个文件，约 {size:.1f} MB"
    )
    if previous == taken.version:
        click.echo("内容和上一张相同，节点表里已有的行还能用")
    elif previous is None:
        click.echo("这是第一张快照")
    else:
        click.echo(f"内容和上一张（{previous}）不同：节点表里用旧起始状态的行不再用来出结论")


@exam.command("launch")
@click.option(
    "--condition",
    "conditions",
    multiple=True,
    type=click.Choice([*sorted(item.value for item in Condition), "all"]),
    default=("all",),
    help="在哪几种情况下发起，可以写多次；默认三种都发（报错以后才送卡要单独写，见 service）",
)
@click.option(
    "--card-file", type=click.Path(path_type=Path, exists=True, dir_okay=False), help="考卡的内容"
)
@click.option("--card-name", help="考卡的名字，记进节点表")
@click.option(
    "--card-pin-file",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="“报错以后才送卡”用：交给经验服务的那条记录（JSON，一张卡或几张卡的列表）",
)
@click.option(
    "--card-text-file",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="“报错以后才送卡”用：经验服务会送出的文字（评审“代理有没有照卡做”时看它）；不写时用记录里的内容拼",
)
@click.option("--runs", default=1, type=click.IntRange(min=1), help="每种情况各发起几次")
@click.pass_context
def launch(
    ctx: click.Context,
    conditions: tuple[str, ...],
    card_file: Path | None,
    card_name: str | None,
    card_pin_file: Path | None,
    card_text_file: Path | None,
    runs: int,
) -> None:
    """每种情况各发起几次运行；每次都先备好一份新的起始状态。

    “报错以后才送卡”（``card_on_error``）的运行要先运行 ``service start``：卡由只带这张卡的经验服务在报错以后送出，
    提示里只有共用的说明。
    """
    spec = _spec(ctx)
    chosen = (
        list(REQUIRED_CONDITIONS)
        if "all" in conditions
        else [Condition(item) for item in conditions]
    )
    card = None
    if Condition.CARD in chosen:
        if card_file is None or not card_name:
            raise click.UsageError("带考卡的运行需要 --card-file 和 --card-name")
        card = Card(card_name, card_file.read_text(encoding="utf-8"))
    if Condition.CARD_ON_ERROR in chosen:
        if card_file is not None:
            raise click.UsageError(
                "“报错以后才送卡”的运行不要 --card-file：卡不放在提示里，用 --card-pin-file 交给经验服务"
            )
        card = _on_error_card(card_pin_file, card_name, card_text_file)
    ledger = Ledger(spec.ledger)
    state = build_starting_state(spec.starting_state)
    if not state.has_snapshot:
        raise click.UsageError("起始状态还没有快照：先运行 workflow-controller-exam snapshot")
    require_free_space(spec)
    launcher = ExamLauncher(spec, state)
    for condition in chosen:
        taken = ledger.taken_numbers(spec.lanes[condition].lane)
        for _ in range(runs):
            try:
                result = launcher.launch(condition, card, taken)
            except NoteNotRegisteredError as error:
                raise click.ClickException(str(error)) from error
            except CardServiceError as error:
                raise click.ClickException(str(error)) from error
            except ConsoleUnavailableError as error:
                raise click.ClickException(
                    f"{error}；这条考场线的控制台没在运行，先运行 workflow-controller-exam prepare"
                ) from error
            taken.add(result.number)
            ledger.upsert([_launched_row(spec, state.version, result)])
            click.echo(
                f"{result.condition.label} 第 {result.number} 次：运行 {result.run_id or '（控制台没有返回编号）'}，"
                f"目录 {result.work_dir}"
            )


def _on_error_card(pin_file: Path | None, name: str | None, text_file: Path | None) -> Card:
    """“报错以后才送卡”的运行记的是哪张卡：名字记进节点表，文字给评审看。卡本身在经验服务里。"""
    if pin_file is None or not name:
        raise click.UsageError("“报错以后才送卡”的运行需要 --card-pin-file 和 --card-name")
    pin = card_service.select_pin(pin_file, name)
    if text_file is not None:
        return Card(name, text_file.read_text(encoding="utf-8"))
    note = pin.get("note") or {}
    return Card(
        name,
        "\n".join(str(note.get(key) or "") for key in ("title", "what", "learned")).strip(),
    )


@exam.group("service")
def service() -> None:
    """“报错以后才送卡”用的经验服务：只带一张卡，考场线的插件接着它。"""


@service.command("start")
@click.option(
    "--card-pin-file",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    required=True,
    help="交给经验服务的记录（JSON，一张卡或几张卡的列表）",
)
@click.option("--card-name", required=True, help="这张卡的名字，记进节点表")
@click.pass_context
def service_start(ctx: click.Context, card_pin_file: Path, card_name: str) -> None:
    """起一个只带这张卡的经验服务，把考场线的插件接到它上面（会重启这条线的控制台）。"""
    spec = _spec(ctx)
    try:
        state = card_service.start(
            spec, card_service.select_pin(card_pin_file, card_name), card_name
        )
    except CardServiceError as error:
        raise click.ClickException(str(error)) from error
    click.echo(
        f"经验服务已起来，只带着 {card_name}（进程 {state.pid}）；{state.lane} 的插件已接上，控制台已重启"
    )


@service.command("status")
@click.pass_context
def service_status(ctx: click.Context) -> None:
    """看只带一张卡的经验服务在不在，这条线的插件接在哪里。"""
    spec = _spec(ctx)
    state = card_service.load(spec)
    if state is None:
        click.echo("没有记着正在运行的服务")
        return
    click.echo(
        f"带着 {state.card} 的服务（进程 {state.pid}）{'在运行' if card_service.alive(state) else '已经不在了'}；"
        f"目录 {state.root}"
    )
    if Condition.CARD_ON_ERROR in spec.lanes:
        lane = Lane(spec, spec.lanes[Condition.CARD_ON_ERROR])
        click.echo(f"{lane.name} 的插件接着：{lane.endpoint() or '（没有接）'}")


@service.command("stop")
@click.pass_context
def service_stop(ctx: click.Context) -> None:
    """停掉服务，把插件改回原来的接法（会重启这条线的控制台）。"""
    spec = _spec(ctx)
    try:
        click.echo(card_service.stop(spec))
    except CardServiceError as error:
        raise click.ClickException(str(error)) from error


def require_free_space(spec: ExamSpec) -> None:
    """考场线所在的磁盘剩下的空间不到考场定义里的 ``min_free_gb`` 时，不发起运行。"""
    free_gb = shutil.disk_usage(spec.lanes_root).free / 1024**3
    if free_gb < spec.min_free_gb:
        raise click.ClickException(
            f"考场线所在的磁盘（{spec.lanes_root}）只剩 {free_gb:.0f} G，不到 {spec.min_free_gb:.0f} G，不发起运行。"
            "先用 workflow-controller-exam prune 清理已经记进节点表的运行目录，或者等空间回来"
        )


@exam.command("wait")
@click.option("--timeout", default=240.0, show_default=True, help="最多等多少分钟")
@click.option("--interval", default=30.0, show_default=True, help="隔多少秒看一次")
@click.pass_context
def wait(ctx: click.Context, timeout: float, interval: float) -> None:
    """等这个考场的三条线上没有没结束的运行，最后把节点表更新一遍。"""
    spec = _spec(ctx)
    deadline = time.monotonic() + timeout * 60
    shown: int | None = None
    while True:
        unfinished = unfinished_runs(spec)
        if sum(unfinished.values()) == 0:
            click.echo(f"{time.strftime('%H:%M:%S')} 都跑完了；节点表更新了 {refresh(spec)} 次运行")
            return
        if shown != sum(unfinished.values()):
            shown = sum(unfinished.values())
            click.echo(
                f"{time.strftime('%H:%M:%S')} 还有 {shown} 次运行没结束："
                + "，".join(f"{lane} {count} 次" for lane, count in unfinished.items() if count)
            )
        if time.monotonic() >= deadline:
            raise click.ClickException(f"等了 {timeout:.0f} 分钟，还有 {shown} 次运行没结束")
        time.sleep(interval)


def unfinished_runs(spec: ExamSpec) -> dict[str, int]:
    """每条考场线上还没结束的运行数；控制台没在运行的线算 0 次。"""
    counts = {}
    for lane_spec in spec.lanes.values():
        console = LaneConsole(spec, lane_spec)
        if console.healthy():
            counts[lane_spec.lane] = len(console.unfinished_runs())
    return counts


@exam.command("status")
@click.pass_context
def status(ctx: click.Context) -> None:
    """看三条线上的运行各自跑到哪了，以及现在用的是哪一版起始状态。"""
    spec = _spec(ctx)
    state = build_starting_state(spec.starting_state)
    if state.has_snapshot:
        click.echo(f"起始状态：{state.version}")
    else:
        click.echo("起始状态：还没有快照")
    for lane_spec in spec.lanes.values():
        try:
            runs = LaneConsole(spec, lane_spec).list_runs()
        except ConsoleUnavailableError as error:
            click.echo(f"{lane_spec.lane}：{error}")
            continue
        click.echo(f"{lane_spec.lane}：{len(runs)} 次运行")
        for run in runs:
            work = str(run.get("work_dir") or "")
            click.echo(
                f"  {str(run.get('run_id') or '')[:8]}  {run.get('status')}  {_run_name(run)}  {Path(work).name if work else ''}"
            )


@exam.command("record")
@click.pass_context
def record(ctx: click.Context) -> None:
    """把各条线上的运行读进节点表，并打印节点表。"""
    spec = _spec(ctx)
    ledger = Ledger(spec.ledger)
    before = len(ledger.load())
    refresh(spec)
    after = ledger.load()
    click.echo(f"新记 {len(after) - before} 次，表里共 {len(after)} 次")
    click.echo(to_markdown(spec.node, ledger.load(), spec.display_utc_offset_hours), nl=False)


@exam.command("prune")
@click.option("--yes", is_flag=True, help="真的删除；不带这个参数只列出要删的")
@click.pass_context
def prune(ctx: click.Context, yes: bool) -> None:
    """删除已经记进节点表、并且已经跑完的运行的起始状态。"""
    spec = _spec(ctx)
    finished = [run for run in Ledger(spec.ledger).load() if run.finished_at and run.work_dir]
    targets = sorted(
        {Path(run.work_dir) for run in finished if _is_exam_work_dir(spec, Path(run.work_dir))}
    )
    for target in targets:
        click.echo(target)
    click.echo(f"共 {len(targets)} 个目录，都属于本考场")
    if not yes:
        click.echo("这只是清单；确认后加 --yes 才删除")
        return
    for target in targets:
        if target.is_dir():
            shutil.rmtree(target)


@exam.command("verdict")
@click.option("--card", required=True, help="考卡的名字，和发起时 --card-name 一致")
@click.option("--pit", required=True, help="坑的名字，和考场定义里一致")
@click.option(
    "--delivery",
    type=click.Choice([item.value for item in Delivery]),
    default=Delivery.RECALLED.value,
    help="这张卡在正式运行里怎么送到代理手里：按报错召回，还是节点开始时推送",
)
@click.option("--out", type=click.Path(path_type=Path), help="把结论写到这个文件")
@click.option("--evidence", is_flag=True, help="列出“自己的坑能不能召回自己”的每一次核对")
@click.option(
    "--card-pin-file",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="这张卡是库里的卡时，把它在卡库发布清单里的记录（JSON）交在这里：核对“自己的坑能不能召回自己”时直接用它",
)
@click.pass_context
def verdict(
    ctx: click.Context,
    card: str,
    pit: str,
    delivery: str,
    out: Path | None,
    evidence: bool,
    card_pin_file: Path | None,
) -> None:
    """按六条标准给一张卡出结论；先把节点表更新一遍，只用和现在的起始状态、模型一致、并且已经跑完的行。

    “自己的坑能不能召回自己”“代理照卡做”“没照无关的卡做”都不用人工核对：第一项当场用经验服务的规则
    对出来，后两项用大模型评审的结果（exam review）；带考卡、带无关的卡还有运行没评审时不出结论。
    """
    spec = _spec(ctx)
    state = build_starting_state(spec.starting_state)
    state_version = state.version
    refresh(spec)
    unfinished = unfinished_runs(spec)
    if sum(unfinished.values()):
        click.echo(f"有 {sum(unfinished.values())} 次运行还没跑完，没有算进去。")
    _collect_review(spec)
    runs = [
        run
        for run in current_runs(Ledger(spec.ledger).load(), state_version, spec.run.model)
        if run.status in FINISHED_RUN_STATUSES
    ]
    recall = None
    if Delivery(delivery) is Delivery.RECALLED:
        recall = _recall_criterion(spec, runs, card, pit, state_version, evidence, card_pin_file)
    text = format_verdict(judge(runs, card, pit, recall, Delivery(delivery)))
    click.echo(text, nl=False)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")


def _recall_criterion(
    spec: ExamSpec,
    runs: list[ExamRun],
    card: str,
    pit: str,
    state_version: str,
    evidence: bool,
    pin_file: Path | None,
) -> Criterion:
    """“自己的坑能召回自己”这一部分：用节点表里记下的卡原文和不带卡的运行当场问经验服务；问不了时说明原因。

    库里的卡要给 ``pin_file``（它在卡库发布清单里的记录）：代理收到的是经验服务整理过的文字，按四项式读不出
    报错，只有把记录本身交给经验服务才对得上正式运行里的召回。
    """
    wanted = next((item for item in spec.pits if item.name == pit), None)
    if wanted is None:
        raise click.UsageError(f"考场定义里没有叫 {pit} 的坑")
    text = next((run.card_text for run in runs if run.card == card and run.card_text), "")
    if not text:
        return Criterion(
            "自己的坑能召回自己",
            Status.UNDETERMINED,
            "节点表里没有记下这张卡的原文（这张卡的带卡运行还没有发起过），没法核对",
        )
    try:
        pin = card_service.select_pin(pin_file, card) if pin_file is not None else None
        checked = check_recall(spec, runs, text, card, wanted, state_version, pin)
    except (ReplayUnavailableError, CardServiceError) as error:
        return Criterion("自己的坑能召回自己", Status.UNDETERMINED, str(error))
    if evidence:
        click.echo("\n".join(checked.evidence()))
        click.echo()
    return checked.criterion()


@exam.command("contrast")
@click.option("--card", required=True, help="考卡的名字，和发起时 --card-name 一致")
@click.option(
    "--pit",
    "pit_names",
    multiple=True,
    help="要并排看的坑；不写时看考场定义里的每一个",
)
@click.option(
    "--ledger",
    "ledgers",
    multiple=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="还要并进来的节点表（例如这个节点原来考场的）；只读它的行，不更新它",
)
@click.option("--out", type=click.Path(path_type=Path), help="把对照表写到这个文件")
@click.pass_context
def contrast(
    ctx: click.Context,
    card: str,
    pit_names: tuple[str, ...],
    ledgers: tuple[Path, ...],
    out: Path | None,
) -> None:
    """“送卡的时机”对照：这张卡在节点开始时给、报错以后才给、不给，代理的表现差在哪里。

    先把节点表更新一遍，只用和现在的起始状态、模型一致、并且已经跑完的行。“报错以后才送卡”的运行可以记在
    另一份节点表里（它要多一条线），这时用 ``--ledger`` 把原来那份也读进来，不带卡和带考卡的行才齐。
    """
    spec = _spec(ctx)
    state = build_starting_state(spec.starting_state)
    refresh(spec)
    tables = [spec.ledger, *ledgers]
    seen: set[str] = set()
    runs = []
    for table in tables:
        for run in current_runs(Ledger(table).load(), state.version, spec.run.model):
            if run.status in FINISHED_RUN_STATUSES and run.run_id not in seen:
                seen.add(run.run_id)
                runs.append(run)
    pits = list(pit_names) or [pit.name for pit in spec.pits]
    text = contrast_to_markdown(contrast_rows(runs, card, pits), card, pits)
    click.echo(text)
    if out is not None:
        out.write_text(text + "\n", encoding="utf-8")


@exam.command("review")
@click.option(
    "--wait", "keep_waiting", is_flag=True, help="一直等到带考卡、带无关的卡的运行都评审完"
)
@click.option("--timeout", default=120.0, show_default=True, help="--wait 时最多等多少分钟")
@click.option("--interval", default=30.0, show_default=True, help="隔多少秒看一次")
@click.option("--evidence", is_flag=True, help="列出每一次运行的评审结论和依据")
@click.pass_context
def review(
    ctx: click.Context, keep_waiting: bool, timeout: float, interval: float, evidence: bool
) -> None:
    """评审带考卡、带无关的卡的运行里代理有没有照卡做，把结论记进节点表。

    每批最多 4 次运行，在一考场线上发起一次评审运行（几分钟）。不带 --wait 时只在空着的线上各发起一批就返回，
    之后要再运行这个命令；带 --wait 时一直发起、收回，直到都评审完。
    """
    spec = _spec(ctx)
    state = build_starting_state(spec.starting_state)
    state_version = state.version if state.has_snapshot else ""
    write_workflow(spec)
    ledger = Ledger(spec.ledger)
    known = {run.run_id for run in ledger.load() if run.followed}
    deadline = time.monotonic() + timeout * 60
    launched = 0
    while True:
        _collect_review(spec)
        rows = ledger.load()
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
            _launch_review(spec, lane_spec, chunk, state_version)
            launched += 1
        if not keep_waiting:
            if launched:
                click.echo(
                    "评审运行要几分钟；跑完后运行 exam review 收回结论（加 --wait 可以在这里等）"
                )
            break
        if time.monotonic() >= deadline:
            raise click.ClickException(f"等了 {timeout:.0f} 分钟，评审还没有做完")
        time.sleep(interval)
    _collect_review(spec)
    rows = ledger.load()
    fresh = sum(1 for run in rows if run.followed and run.run_id not in known)
    left = [run for run in rows if needs_review(run) and not run.followed]
    click.echo(
        f"新记下 {fresh} 次评审结果；带考卡、带无关的卡、已经跑完的运行里还有 {len(left)} 次没有评审结果"
    )
    if left and not keep_waiting:
        click.echo("再运行 exam review 继续发起、收回；加 --wait 可以一直等到都评审完")
    if evidence:
        for run in rows:
            if run.followed:
                click.echo(
                    f"  {run.run_id[:12]}  {run.card}  照卡做：{run.followed}  "
                    f"做了卡里禁止的事：{run.violated or '-'}  依据：{run.review[:200]}"
                )


def _collect_review(spec: ExamSpec) -> int:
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


def _launch_review(
    spec: ExamSpec, lane_spec: LaneSpec, chunk: list[ExamRun], state_version: str
) -> None:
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
    click.echo(
        f"发起评审：{lane_spec.lane} {name} {str(answer.get('run_id', ''))[:12]}（{len(chunk)} 次运行）"
    )


@exam.command("void")
@click.option("--run-id", required=True, help="要作废的运行的编号")
@click.option("--reason", help="为什么作废，写进节点表")
@click.option("--undo", is_flag=True, help="撤销作废：作废错了的时候用")
@click.pass_context
def void(ctx: click.Context, run_id: str, reason: str | None, undo: bool) -> None:
    """把一次运行标成作废：出结论时不算它。控制台仍然记得这次运行，所以不能靠删掉节点表里的行来去掉它。"""
    spec = _spec(ctx)
    ledger = Ledger(spec.ledger)
    rows = ledger.load()
    marked = False
    if undo:
        if reason:
            raise click.UsageError("--undo 和 --reason 只能选一个")
    elif not reason:
        raise click.UsageError("作废要写原因：--reason")
    for index, run in enumerate(rows):
        if run.run_id == run_id:
            rows[index] = replace(run, void=not undo, void_reason="" if undo else reason)
            marked = True
    if not marked:
        raise click.ClickException(f"节点表里没有运行 {run_id}")
    ledger.save(rows)
    click.echo(f"运行 {run_id} 已撤销作废" if undo else f"运行 {run_id} 已标成作废：{reason}")


@exam.command("checkpoints")
@click.option(
    "--events-db",
    required=True,
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="控制台的事件库（<线目录>/console/.workflow-controller/events.db）",
)
@click.option("--run-id", help="只看这一次运行；不写就看这个控制台上的全部运行")
@click.option(
    "--node", help="只给出这个节点开始前的检查点，写成考场定义里 starting_state.source 的写法"
)
@click.pass_context
def checkpoints(ctx: click.Context, events_db: Path, run_id: str | None, node: str | None) -> None:
    """列出一次真实运行留下的检查点，以及每个节点开始前的那一张。"""
    del ctx
    found = read_checkpoints(events_db, run_id)
    starts = node_starts(found)
    if node is not None:
        if run_id is None:
            raise click.UsageError("要给出某个节点开始前的检查点，请同时写 --run-id")
        chosen = [item for item in starts if item.node == node]
        if not chosen:
            raise click.ClickException(f"没有找到节点 {node} 开始之前的检查点")
        work_dir = run_work_dir(events_db, run_id)
        for item in chosen:
            click.echo(
                yaml.safe_dump(
                    {
                        "source": {
                            "snapshot_dir": f"{work_dir}/{DEFAULT_SNAPSHOT_DIR}",
                            "git_ref": item.git_ref,
                        }
                    },
                    allow_unicode=True,
                ).rstrip()
            )
        return
    ok = sum(1 for item in found if item.ok)
    click.echo(f"检查点 {len(found)} 个：拍成 {ok} 个，没拍成 {len(found) - ok} 个")
    click.echo("| 时刻 | 会话 | 节点 | 检查点 | 状态 | 文件数 | 大小 MB | 编号 |")
    click.echo("|---|---|---|---|---|---|---|---|")
    for item in found:
        click.echo(
            f"| {_clock(item.created_at)} | {item.role or '—'} | {item.node or '—'} | {item.checkpoint_id} | "
            f"{item.status} | {item.file_count} | {item.byte_size / 1024 / 1024:.0f} | {item.git_ref[:12] or '—'} |"
        )
    click.echo("\n各节点开始前的检查点（``starting_state.source`` 可以直接用）：")
    click.echo("| 节点 | 检查点 | 拍完到节点开始 | 编号 |")
    click.echo("|---|---|---|---|")
    for item in starts:
        click.echo(
            f"| {item.node} | {item.checkpoint_id} | {item.seconds_before} 秒 | {item.git_ref[:12]} |"
        )


def _clock(moment: object) -> str:
    """检查点的时刻，写成 ``12-23 06:29:00``。"""
    shown = getattr(moment, "strftime", None)
    return shown("%m-%d %H:%M:%S") if shown else "—"


def _launched_row(spec: ExamSpec, state_version: str, launch: Launch) -> ExamRun:
    """发起时先在节点表里记下的那一行：这次运行是什么情况、用的哪张卡、从哪一版起始状态出发。"""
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
    )


def _is_exam_work_dir(spec: ExamSpec, path: Path) -> bool:
    """这个目录是不是本考场某条线上的一次运行。"""
    runs_dir, lane_home = path.parent, path.parent.parent
    if runs_dir.name != "runs" or lane_home.parent != spec.lanes_root:
        return False
    return path.name.startswith(f"exam-{spec.node}-{lane_home.name}_")


def _run_name(run: dict[str, Any]) -> str:
    """控制台列表里一次运行的名字。"""
    labels = run.get("labels")
    if isinstance(labels, dict):
        return str(labels.get("name") or "")
    return str(run.get("label") or labels or "")


def main() -> None:
    """命令行入口。"""
    exam()


if __name__ == "__main__":
    main()
