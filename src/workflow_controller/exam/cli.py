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

"""考场命令：考一张卡（全自动），以及搭考场、发起运行、看进度、记节点表、出结论这些单步命令。用法见 docs/exam.md。"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import click
import yaml

from workflow_controller.exam import card_service, pipeline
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
from workflow_controller.exam.criteria import format_verdict, judge
from workflow_controller.exam.lanes import Card, Lane, NoteNotRegisteredError
from workflow_controller.exam.ledger import Ledger, current_runs, pits_of, to_markdown
from workflow_controller.exam.model import REQUIRED_CONDITIONS, Condition
from workflow_controller.exam.recall import ReplayUnavailableError
from workflow_controller.exam.settings import ExamSettings, SettingsError, load_settings
from workflow_controller.exam.spec import ExamSpec, compose
from workflow_controller.exam.steps import Step, StepError, open_step, starting_state_of

if TYPE_CHECKING:
    from workflow_controller.exam.cards import ExamCard

# 机器设置文件默认放在这个环境变量里；没设时用当前目录的 exam-settings.yaml
SETTINGS_ENV = "WORKFLOW_CONTROLLER_EXAM_SETTINGS"
DEFAULT_SETTINGS = "exam-settings.yaml"

# 单步命令都是对一个步骤做的，要知道考哪个步骤
node_option = click.option("--node", required=True, help="考哪个步骤")


@click.group()
@click.option(
    "--settings",
    "settings_path",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    help="机器设置文件（YAML）；不写时用环境变量 WORKFLOW_CONTROLLER_EXAM_SETTINGS，"
    "再不然用当前目录的 exam-settings.yaml",
)
@click.pass_context
def exam(ctx: click.Context, settings_path: Path | None) -> None:
    """卡片考场：给一张卡，自动考出它能不能上线。"""
    ctx.ensure_object(dict)
    path = settings_path or Path(os.environ.get(SETTINGS_ENV) or DEFAULT_SETTINGS)
    try:
        ctx.obj["settings"] = load_settings(path)
    except (SettingsError, OSError) as error:
        raise click.UsageError(f"读不了机器设置：{error}") from error


def _settings(ctx: click.Context) -> ExamSettings:
    return ctx.obj["settings"]


def _exam(ctx: click.Context, node: str, *, create: bool = True) -> ExamSpec:
    """这个步骤的考场：机器设置加上步骤的事实。``create`` 为真时缺的线会建出来。"""
    try:
        return compose(_settings(ctx), open_step(_settings(ctx), node, create=create))
    except (StepError, ValueError) as error:
        raise click.UsageError(str(error)) from error


def _card(ctx: click.Context, ref: str, node: str | None, spec: ExamSpec | None = None) -> ExamCard:
    """找出要考的卡：是一个文件就是候选卡；节点表里考过这个名字就用表里记下的；否则是卡库里的卡编号。"""
    if spec is not None and not Path(ref).is_file():
        examined = pipeline.card_from_table(spec, ref)
        if examined is not None:
            return examined
    try:
        return pipeline.load_card(_settings(ctx), ref, node)
    except (ValueError, LookupError) as error:
        raise click.ClickException(str(error)) from error


# ---- 全自动


@exam.command("run")
@click.option(
    "--card",
    "cards",
    multiple=True,
    help="要考的卡：卡库里的卡编号，或者一张候选卡的 Markdown 文件；可以写多次",
)
@click.option("--node", help="考卡是候选卡（Markdown 文件）时，说明它来自哪个步骤")
@click.option(
    "--wait", is_flag=True, help="一直等到运行、评审都做完，当场出结论；不带时只把能发起的都发起"
)
@click.option("--timeout", default=240.0, show_default=True, help="--wait 时最多等多少分钟")
@click.option("--interval", default=30.0, show_default=True, help="--wait 时隔多少秒看一次")
@click.pass_context
def run(
    ctx: click.Context,
    cards: tuple[str, ...],
    node: str | None,
    wait: bool,
    timeout: float,
    interval: float,
) -> None:
    """考一张卡：搭考场、补共用的运行、问经验服务、带卡运行、评审、出结论，每一步都自动做。

    运行要跑几个小时，所以这个命令可以反复运行：每一次都往前做到做不动为止。结论写在
    ``<generated_root>/<节点>/results/<卡>.md``。
    """
    if not cards:
        raise click.UsageError("请用 --card 给出要考的卡（卡编号，或者候选卡的 Markdown 文件）")
    for ref in cards:
        card = _card(ctx, ref, node)
        result = pipeline.run_card(
            _settings(ctx), card, wait=wait, timeout=timeout, interval=interval, echo=click.echo
        )
        click.echo(f"[{card.name}] {result.stage}")
        for line in result.notes:
            click.echo(f"  {line}")
        if result.verdict:
            click.echo()
            click.echo(result.verdict)


# ---- 搭考场


@exam.command("step")
@node_option
@click.pass_context
def step(ctx: click.Context, node: str) -> None:
    """看一个步骤在考场里的事实：起点、三条线、节点表、起始状态的快照。"""
    settings = _settings(ctx)
    try:
        facts = open_step(settings, node, create=False)
    except StepError as error:
        if "还没有建好" not in str(error):
            raise click.ClickException(str(error)) from error
        # 只是看一眼：线还没建也把起点、节点表显示出来
        facts = Step(
            node=node,
            lanes={},
            starting_state=starting_state_of(settings, node),
            ledger=settings.ledger_root / f"{node}.jsonl",
            generated_dir=settings.generated_root / node,
        )
        click.echo(
            f"三条线还没有建（运行 workflow-controller-exam prepare --node {node} 会建）：{error}"
        )
    source = facts.starting_state.source
    if hasattr(source, "git_ref"):
        origin = f"检查点 {source.git_ref[:12]}（{source.repo}）"
    else:
        origin = f"目录 {source.path}"
    state = pipeline.build_starting_state(facts.starting_state)
    click.echo(f"步骤 {node}")
    click.echo(f"起点：{origin}")
    click.echo(
        f"起始状态：{'已有快照 ' + state.version if state.has_snapshot else '还没有快照'}"
        f"（{facts.starting_state.snapshot_dir}）"
    )
    click.echo(f"节点表：{facts.ledger}")
    click.echo(f"生成的文件：{facts.generated_dir}")
    for condition, lane_spec in facts.lanes.items():
        click.echo(
            f"{condition.label}：线 {lane_spec.lane}（控制台端口 {lane_spec.web_port}，钩子端口 {lane_spec.hook_port}）"
        )


@exam.command("prepare")
@node_option
@click.pass_context
def prepare(ctx: click.Context, node: str) -> None:
    """写出单节点工作流，给三条线登记提示文件，并让控制台按这份登记启动或重启。"""
    for line in pipeline.prepare_lanes(_exam(ctx, node)):
        click.echo(line)


@exam.command("snapshot")
@node_option
@click.pass_context
def snapshot(ctx: click.Context, node: str) -> None:
    """把这个步骤的起点拍成一张新的起始状态快照；之后的运行都从这张快照出发。

    用 ``exam run`` 时快照缺了会自动拍，不用先运行这个命令；只有想换一版起始状态时才用。
    """
    spec = _exam(ctx, node)
    state = pipeline.build_starting_state(spec.starting_state)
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


@exam.command("checkpoints")
@click.option("--node", help="只给出这个节点开始前的检查点")
@click.pass_context
def checkpoints(ctx: click.Context, node: str | None) -> None:
    """列出机器设置里那次完整运行留下的检查点，以及每个节点开始前的那一张。"""
    index = _settings(ctx).starting_state.checkpoints
    if index is None:
        raise click.UsageError("机器设置里没有写 starting_state.checkpoints，没有检查点可看")
    if node is not None:
        chosen = [
            item
            for item in node_starts(read_checkpoints(index.events_db, index.run_id))
            if item.node == node
        ]
        if not chosen:
            raise click.ClickException(f"没有找到节点 {node} 开始之前的检查点")
        work_dir = run_work_dir(index.events_db, index.run_id)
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
    found = read_checkpoints(index.events_db, index.run_id)
    ok = sum(1 for item in found if item.ok)
    click.echo(f"检查点 {len(found)} 个：拍成 {ok} 个，没拍成 {len(found) - ok} 个")
    click.echo("| 时刻 | 会话 | 节点 | 检查点 | 状态 | 文件数 | 大小 MB | 编号 |")
    click.echo("|---|---|---|---|---|---|---|---|")
    for item in found:
        click.echo(
            f"| {_clock(item.created_at)} | {item.role or '—'} | {item.node or '—'} | {item.checkpoint_id} | "
            f"{item.status} | {item.file_count} | {item.byte_size / 1024 / 1024:.0f} | {item.git_ref[:12] or '—'} |"
        )
    click.echo()
    click.echo("各节点开始前的检查点（考场按节点名自动选用）：")
    click.echo("| 节点 | 检查点 | 比节点开始早 | 编号 |")
    click.echo("|---|---|---|---|")
    for item in node_starts(found):
        click.echo(
            f"| {item.node} | {item.checkpoint_id} | {item.seconds_before} 秒 | {item.git_ref[:12]} |"
        )


def _clock(moment: object) -> str:
    """检查点的时刻，写成 ``12-23 06:29:00``。"""
    shown = getattr(moment, "strftime", None)
    return shown("%m-%d %H:%M:%S") if shown else "—"


# ---- 发起、等待、记录


@exam.command("launch")
@node_option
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
    node: str,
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
    spec = _exam(ctx, node)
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
    state = pipeline.build_starting_state(spec.starting_state)
    if not state.has_snapshot:
        raise click.UsageError("起始状态还没有快照：先运行 workflow-controller-exam snapshot")
    try:
        for condition in chosen:
            for result in pipeline.launch_runs(spec, condition, runs, card=card):
                click.echo(
                    f"{result.condition.label} 第 {result.number} 次：运行 {result.run_id or '（控制台没有返回编号）'}，"
                    f"目录 {result.work_dir}"
                )
    except ConsoleUnavailableError as error:
        raise click.ClickException(
            f"{error}；这条考场线的控制台没在运行，先运行 workflow-controller-exam prepare"
        ) from error
    except (NoteNotRegisteredError, CardServiceError, RuntimeError) as error:
        raise click.ClickException(str(error)) from error


def _on_error_card(pin_file: Path | None, name: str | None, text_file: Path | None) -> Card:
    """“报错以后才送卡”的运行记的是哪张卡：名字记进节点表，文字给评审看。卡本身在经验服务里。"""
    if pin_file is None or not name:
        raise click.UsageError("“报错以后才送卡”的运行需要 --card-pin-file 和 --card-name")
    pin = card_service.select_pin(pin_file, name)
    if text_file is not None:
        return Card(name, text_file.read_text(encoding="utf-8"))
    note = pin.get("note") or {}
    return Card(
        name, "\n".join(str(note.get(key) or "") for key in ("title", "what", "learned")).strip()
    )


@exam.group("service")
def service() -> None:
    """“报错以后才送卡”用的经验服务：只带一张卡，考场线的插件接着它。"""


@service.command("start")
@node_option
@click.option(
    "--card-pin-file",
    type=click.Path(path_type=Path, exists=True, dir_okay=False),
    required=True,
    help="交给经验服务的记录（JSON，一张卡或几张卡的列表）",
)
@click.option("--card-name", required=True, help="这张卡的名字，记进节点表")
@click.pass_context
def service_start(ctx: click.Context, node: str, card_pin_file: Path, card_name: str) -> None:
    """起一个只带这张卡的经验服务，把考场线的插件接到它上面（会重启这条线的控制台）。"""
    spec = _exam(ctx, node)
    try:
        state = card_service.start(
            spec, card_service.select_pin(card_pin_file, card_name), card_name
        )
    except (CardServiceError, ValueError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(
        f"经验服务已起来，只带着 {card_name}（进程 {state.pid}）；{state.lane} 的插件已接上，控制台已重启"
    )


@service.command("status")
@node_option
@click.pass_context
def service_status(ctx: click.Context, node: str) -> None:
    """看只带一张卡的经验服务在不在，这条线的插件接在哪里。"""
    spec = _exam(ctx, node)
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
@node_option
@click.pass_context
def service_stop(ctx: click.Context, node: str) -> None:
    """停掉服务，把插件改回原来的接法（会重启这条线的控制台）。"""
    try:
        click.echo(card_service.stop(_exam(ctx, node)))
    except (CardServiceError, ValueError) as error:
        raise click.ClickException(str(error)) from error


@exam.command("wait")
@node_option
@click.option("--timeout", default=240.0, show_default=True, help="最多等多少分钟")
@click.option("--interval", default=30.0, show_default=True, help="隔多少秒看一次")
@click.pass_context
def wait(ctx: click.Context, node: str, timeout: float, interval: float) -> None:
    """等这个考场的三条线上没有没结束的运行，最后把节点表更新一遍。"""
    try:
        pipeline.wait_for_runs(_exam(ctx, node), timeout, interval, click.echo)
    except RuntimeError as error:
        raise click.ClickException(str(error)) from error


@exam.command("status")
@node_option
@click.pass_context
def status(ctx: click.Context, node: str) -> None:
    """看三条线上的运行各自跑到哪了，以及现在用的是哪一版起始状态。"""
    spec = _exam(ctx, node)
    state = pipeline.build_starting_state(spec.starting_state)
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
                f"  {str(run.get('run_id') or '')[:8]}  {run.get('status')}  {_run_name(run)}  "
                f"{Path(work).name if work else ''}"
            )


@exam.command("record")
@node_option
@click.pass_context
def record(ctx: click.Context, node: str) -> None:
    """把各条线上的运行读进节点表，并打印节点表。"""
    spec = _exam(ctx, node)
    ledger = Ledger(spec.ledger)
    before = len(ledger.load())
    pipeline.refresh(spec)
    after = ledger.load()
    click.echo(f"新记 {len(after) - before} 次，表里共 {len(after)} 次")
    click.echo(to_markdown(spec.node, after, spec.display_utc_offset_hours), nl=False)


@exam.command("prune")
@node_option
@click.option("--yes", is_flag=True, help="真的删除；不带这个参数只列出要删的")
@click.pass_context
def prune(ctx: click.Context, node: str, yes: bool) -> None:
    """删除已经记进节点表、并且已经跑完的运行的起始状态。"""
    import shutil

    spec = _exam(ctx, node)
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


# ---- 出结论


@exam.command("verdict")
@node_option
@click.option(
    "--card",
    required=True,
    help="要出结论的卡：这个步骤的节点表里记下的卡名、卡库里的卡编号，或者候选卡的 Markdown 文件",
)
@click.option("--out", type=click.Path(path_type=Path), help="把结论写到这个文件")
@click.option("--evidence", is_flag=True, help="列出“自己的坑能不能召回自己”的每一次核对")
@click.pass_context
def verdict(ctx: click.Context, node: str, card: str, out: Path | None, evidence: bool) -> None:
    """按六条标准给一张卡出结论；先把节点表更新一遍，只用和现在的起始状态、模型一致、并且已经跑完的行。

    “自己的坑能不能召回自己”“代理照卡做”“没照无关的卡做”都不用人工核对：第一项当场用经验服务的规则
    对出来，后两项用大模型评审的结果（exam review）；带考卡、带无关的卡还有运行没评审时不出结论。
    """
    spec = _exam(ctx, node)
    card_obj = _card(ctx, card, node, spec)
    if card_obj.pit is None:
        raise click.ClickException("这张卡上没有写出能认的报错，考场不知道要考哪个坑")
    state = pipeline.build_starting_state(spec.starting_state)
    pipeline.refresh(spec)
    unfinished = sum(pipeline.unfinished_runs(spec).values())
    if unfinished:
        click.echo(f"有 {unfinished} 次运行还没跑完，没有算进去。")
    pipeline.collect_review(spec)
    runs = pipeline.usable_runs(spec, state.version)
    recall = None
    try:
        card_obj, recall = pipeline.ask_service(spec, runs, card_obj, state.version)
    except ReplayUnavailableError as error:
        recall = None
        click.echo(f"“自己的坑能不能召回自己”没有核对：{error}")
    if evidence and recall is not None:
        click.echo(recall.detail)
    text = format_verdict(judge(runs, card_obj.name, card_obj.pit.name, recall))
    click.echo(text, nl=False)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")


@exam.command("contrast")
@node_option
@click.option("--card", required=True, help="考卡的名字，和发起时 --card-name 一致")
@click.option(
    "--pit", "pit_names", multiple=True, help="要并排看的坑；不写时看节点表里记下的每一个"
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
    node: str,
    card: str,
    pit_names: tuple[str, ...],
    ledgers: tuple[Path, ...],
    out: Path | None,
) -> None:
    """“送卡的时机”对照：这张卡在节点开始时给、报错以后才给、不给，代理的表现差在哪里。

    先把节点表更新一遍，只用和现在的起始状态、模型一致、并且已经跑完的行。“报错以后才送卡”的运行可以记在
    另一份节点表里（它要多一条线），这时用 ``--ledger`` 把原来那份也读进来，不带卡和带考卡的行才齐。
    """
    spec = _exam(ctx, node)
    state = pipeline.build_starting_state(spec.starting_state)
    pipeline.refresh(spec)
    tables = [spec.ledger, *ledgers]
    seen: set[str] = set()
    runs = []
    for table in tables:
        for run in current_runs(Ledger(table).load(), state.version, spec.run.model):
            if run.status in FINISHED_RUN_STATUSES and run.run_id not in seen:
                seen.add(run.run_id)
                runs.append(run)
    pits = list(pit_names) or [pit.name for pit in pits_of(runs)]
    text = contrast_to_markdown(contrast_rows(runs, card, pits), card, pits)
    click.echo(text)
    if out is not None:
        out.write_text(text + "\n", encoding="utf-8")


@exam.command("review")
@node_option
@click.option(
    "--wait", "keep_waiting", is_flag=True, help="一直等到带考卡、带无关的卡的运行都评审完"
)
@click.option("--timeout", default=120.0, show_default=True, help="--wait 时最多等多少分钟")
@click.option("--interval", default=30.0, show_default=True, help="隔多少秒看一次")
@click.option("--evidence", is_flag=True, help="列出每一次运行的评审结论和依据")
@click.pass_context
def review(
    ctx: click.Context,
    node: str,
    keep_waiting: bool,
    timeout: float,
    interval: float,
    evidence: bool,
) -> None:
    """评审带考卡、带无关的卡的运行里代理有没有照卡做，把结论记进节点表。

    每批最多 4 次运行，在一考场线上发起一次评审运行（几分钟）。不带 --wait 时只在空着的线上各发起一批就返回，
    之后要再运行这个命令；带 --wait 时一直发起、收回，直到都评审完。
    """
    spec = _exam(ctx, node)
    try:
        fresh, left = pipeline.run_review(
            spec, keep_waiting=keep_waiting, timeout=timeout, interval=interval, echo=click.echo
        )
    except RuntimeError as error:
        raise click.ClickException(str(error)) from error
    rows = Ledger(spec.ledger).load()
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


@exam.command("void")
@node_option
@click.option("--run-id", required=True, help="要作废的运行的编号")
@click.option("--reason", help="为什么作废，写进节点表")
@click.option("--undo", is_flag=True, help="撤销作废：作废错了的时候用")
@click.pass_context
def void(ctx: click.Context, node: str, run_id: str, reason: str | None, undo: bool) -> None:
    """把一次运行标成作废：出结论时不算它。控制台仍然记得这次运行，所以不能靠删掉节点表里的行来去掉它。"""
    spec = _exam(ctx, node)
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


def _is_exam_work_dir(spec: ExamSpec, path: Path) -> bool:
    """这个目录是不是本考场某条线上的一次运行。"""
    runs_dir, lane_home = path.parent, path.parent.parent
    if runs_dir.name != "runs" or lane_home.parent != spec.lanes_root:
        return False
    return path.name.startswith(f"exam-{spec.node}-{lane_home.name}_")


def _run_name(run: dict) -> str:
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
