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

"""机器设置：一台机器上的考场怎么运行。每台机器只有一份，考哪个步骤、考哪张卡都用它。

设置里只有和这张卡、这个步骤都无关的东西：线放在哪里、控制台怎么启停、用哪个模型、起点从哪次完整
运行里取。和步骤有关的（起点是哪张检查点、线叫什么）由 ``steps`` 按步骤名从这份设置里推出来，和卡
有关的（坑是什么）从卡上读出来，都不用再手写。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from workflow_controller.exam.model import REQUIRED_CONDITIONS, Condition
from workflow_controller.exam.spec import (
    ConsoleCommands,
    LaneSpec,
    ReplaySpec,
    RunSpec,
    _as_path,
)

# 机器设置里一定要有的栏；缺了或者栏里没有内容，这份设置就用不了
_REQUIRED = (
    "lanes_root",
    "ledger_root",
    "generated_root",
    "workflow",
    "common_note",
    "irrelevant_card",
    "starting_state",
    "run",
    "console",
)

# 设置文件里可以写 ``{lanes_root}`` 的几栏，用的时候换成实际目录
LANES_ROOT = "{lanes_root}"


class SettingsError(ValueError):
    """机器设置读不出来，或者写得不完整。"""


@dataclass(frozen=True)
class CheckpointIndex:
    """哪一次完整运行留下了起点：它的控制台事件库和运行编号。考场按节点名从这里查出节点开始前的检查点。"""

    events_db: Path
    run_id: str | None = None


@dataclass(frozen=True)
class StartingStateSettings:
    """起始状态从哪来：各步骤的快照仓都放在 ``snapshot_root`` 下，一个步骤一个子目录。

    起点有两种来法：按 ``checkpoints``（一次完整运行的检查点）自动查；或者在 ``directories`` 里直接给某个
    步骤指定一个目录（这一次不靠检查点时用）。
    """

    snapshot_root: Path
    checkpoints: CheckpointIndex | None = None
    directories: dict[str, Path] = field(default_factory=dict)
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExamSettings:
    """一台机器的考场设置。"""

    # 这份设置所在的文件
    path: Path
    lanes_root: Path
    ledger_root: Path
    generated_root: Path
    workflow: Path
    common_note: Path
    irrelevant_card: Path
    starting_state: StartingStateSettings
    run: RunSpec
    console: ConsoleCommands
    # 已经建好的线：节点名 → 各种情况用的是哪条线。没写的节点按“exam-<节点>-<情况>”起名，缺的线考场自己建
    lanes: dict[str, dict[Condition, LaneSpec]] = field(default_factory=dict)
    # 建新线时从哪条线抄控制台设置和模型供应商设置；没写时缺的线不建，直接报错
    lane_template: Path | None = None
    # 新建线的端口从这两个数起往后找没用过的
    first_web_port: int = 18660
    first_hook_port: int = 18860
    # 卡库的发布目录（``records`` 那一级）；考库里的卡时要写
    card_library: Path | None = None
    # 没有配置时，“自己的坑能不能召回自己”核对不了（卡因此出不了结论）
    replay: ReplaySpec | None = None
    # 考场线的控制台访问日志，写成只剩 ``{lane}`` 要替换的样子；没有写时为 None。用来核对固定提示送到了没有
    console_log: str | None = None
    display_utc_offset_hours: int = 8
    tmp_dir: Path | None = None
    # 发起运行以前，考场线所在磁盘至少要剩下这么多空间（单位 G）。考场数据盘是多人共用的，
    # 空间不够时发起的运行会写到一半失败
    min_free_gb: float = 40.0
    # 一次运行大约占多少空间（G）：发起前按剩下的空间算这次最多发起几次
    run_size_gb: float = 2.8


def load_settings(path: Path) -> ExamSettings:
    """从 YAML 文件读出机器设置；路径按设置文件所在目录展开相对路径。

    读不出来时抛 ``SettingsError``，说明是哪一份文件、哪里有问题，不往外冒程序错误。
    """
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise SettingsError(f"{path.name} 不是能读的 YAML：{error}") from error
    if not isinstance(raw, dict):
        raise SettingsError(f"{path.name} 的内容要写成“栏目: 内容”，一行一栏")
    missing = [key for key in _REQUIRED if not raw.get(key)]
    if missing:
        raise SettingsError(f"{path.name} 缺少这几栏（或者栏里还没有内容）：{'、'.join(missing)}")
    try:
        return _build(raw, path.resolve())
    except (KeyError, TypeError, ValueError) as error:
        raise SettingsError(f"{path.name}：{_describe(error)}") from error


def _build(raw: dict[str, Any], path: Path) -> ExamSettings:
    base = path.parent

    def local(value: Any) -> Path:
        target = _as_path(value)
        return target if target.is_absolute() else base / target

    lanes_root = local(raw["lanes_root"])

    def anchored(value: Any) -> Path:
        return local(str(value).replace(LANES_ROOT, str(lanes_root)))

    for key in ("starting_state", "run", "console", "lanes"):
        if raw.get(key) is not None and not isinstance(raw[key], dict):
            raise ValueError(f"{key} 要写成“栏目: 内容”的一节，不是单独的一个值")
    state_raw: dict[str, Any] = raw["starting_state"]
    if not state_raw.get("snapshot_root"):
        raise ValueError("starting_state 里要写 snapshot_root：各步骤的快照仓放在哪个目录下")
    index_raw = state_raw.get("checkpoints") or {}
    directories = {
        str(node): local(folder) for node, folder in (state_raw.get("directories") or {}).items()
    }
    if not index_raw and not directories:
        raise ValueError(
            "starting_state 里要写 checkpoints（按节点名查起点）或 directories（直接给某个步骤的起点）"
        )
    console_raw: dict[str, Any] = raw["console"]
    run_raw: dict[str, Any] = raw["run"]
    replay_raw: dict[str, Any] = raw.get("replay") or {}
    if replay_raw and not isinstance(replay_raw.get("python"), str):
        raise ValueError("replay 一节里要写 python：装着经验服务（CrowdMemory）的 Python 在哪里")
    lanes: dict[str, dict[Condition, LaneSpec]] = {}
    # 每个节点的线按情况的固定顺序排好，和设置文件里写的先后无关
    for node, items in (raw.get("lanes") or {}).items():
        lanes[str(node)] = {
            Condition(key): LaneSpec(
                str(item["lane"]), int(item["web_port"]), int(item["hook_port"])
            )
            for key, item in sorted(
                items.items(), key=lambda pair: list(Condition).index(Condition(pair[0]))
            )
        }
    ports_raw: dict[str, Any] = raw.get("ports") or {}
    return ExamSettings(
        path=path,
        lanes_root=lanes_root,
        ledger_root=local(raw["ledger_root"]),
        generated_root=local(raw["generated_root"]),
        workflow=local(raw["workflow"]),
        common_note=local(raw["common_note"]),
        irrelevant_card=local(raw["irrelevant_card"]),
        starting_state=StartingStateSettings(
            snapshot_root=local(state_raw["snapshot_root"]),
            checkpoints=(
                CheckpointIndex(
                    anchored(index_raw["events_db"]), str(index_raw.get("run_id") or "") or None
                )
                if index_raw.get("events_db")
                else None
            ),
            directories=directories,
            exclude=tuple(state_raw.get("exclude", ())),
        ),
        run=RunSpec(
            model=str(run_raw["model"]),
            params=dict(run_raw.get("params", {})),
            prompt_variable=str(run_raw.get("prompt_variable", "OP")),
            prompt=str(run_raw.get("prompt", "")),
            hook_plugin=local(run_raw["hook_plugin"]) if run_raw.get("hook_plugin") else None,
            opencode_provider=dict(run_raw.get("opencode_provider", {})),
        ),
        console=ConsoleCommands(*(tuple(console_raw[key]) for key in ("start", "stop", "status"))),
        lanes=lanes,
        lane_template=local(raw["lane_template"]) if raw.get("lane_template") else None,
        first_web_port=int(ports_raw.get("web", 18660)),
        first_hook_port=int(ports_raw.get("hook", 18860)),
        card_library=local(raw["card_library"]) if raw.get("card_library") else None,
        replay=ReplaySpec(local(replay_raw["python"])) if replay_raw.get("python") else None,
        console_log=_log_template(raw.get("console_log"), base, lanes_root),
        display_utc_offset_hours=int(raw.get("display_utc_offset_hours", 8)),
        tmp_dir=local(raw["tmp_dir"]) if raw.get("tmp_dir") else None,
        min_free_gb=float(raw.get("min_free_gb", 40.0)),
        run_size_gb=float(raw.get("run_size_gb", 2.8)),
    )


def _log_template(value: Any, base: Path, lanes_root: Path) -> str | None:
    """访问日志的写法：把 ``{lanes_root}`` 换成实际目录，相对路径按设置文件所在目录展开；``{lane}`` 留到用的时候再换。"""
    if not value:
        return None
    template = Path(str(value).replace(LANES_ROOT, str(lanes_root)))
    return str(template if template.is_absolute() else base / template)


def _describe(error: BaseException) -> str:
    """把读设置时冒出来的错误写成一句话。"""
    if isinstance(error, KeyError):
        return f"缺少 {error.args[0]}"
    return str(error) or type(error).__name__


def lane_names(node: str) -> dict[Condition, str]:
    """一个步骤默认的三条线叫什么：``exam-<节点>-<情况>``。"""
    return {condition: f"exam-{node}-{condition.value}" for condition in REQUIRED_CONDITIONS}


def check_lane_ports(lanes: dict[Condition, LaneSpec], lanes_root: Path) -> None:
    """给出来的每条线，端口要和这条线的目录里 ``ports`` 文件记的一致。

    线的目录还没建的时候（``ports`` 文件不存在）不检查。两处对不上时直接报错：对不上的端口会让提示登记
    到别的线的控制台上。
    """
    for lane in lanes.values():
        ports_file = lanes_root / lane.lane / "ports"
        if not ports_file.is_file():
            continue
        recorded = tuple(int(item) for item in ports_file.read_text(encoding="utf-8").split()[:2])
        if recorded != (lane.web_port, lane.hook_port):
            raise ValueError(
                f"考场线 {lane.lane} 的端口对不上：设置里写的是 {lane.web_port}、{lane.hook_port}，"
                f"{ports_file} 里记的是 {'、'.join(str(item) for item in recorded)}"
            )
