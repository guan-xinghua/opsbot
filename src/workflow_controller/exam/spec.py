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

"""考场定义：一个节点怎么考，写在一份 YAML 里。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from workflow_controller.exam.model import REQUIRED_CONDITIONS, Condition
from workflow_controller.exam.starting_state import CheckpointSource, DirectorySource

if TYPE_CHECKING:
    from collections.abc import Callable

# 考场定义里一定要有的栏；缺了或者栏里没有内容，这份定义就用不了
_REQUIRED = (
    "lanes_root",
    "ledger",
    "generated_dir",
    "workflow",
    "common_note",
    "irrelevant_card",
    "lanes",
    "starting_state",
    "run",
    "console",
)


class SpecError(ValueError):
    """考场定义读不出来，或者写得不完整。"""


@dataclass(frozen=True)
class LaneSpec:
    """一条考场线：目录名和两个端口。线本身（控制台设置、模型供应商设置）由运行环境建好。"""

    lane: str
    web_port: int
    hook_port: int


@dataclass(frozen=True)
class PitSpec:
    """一个坑：名字，以及在工具输出和验证结论里搜它的正则。"""

    name: str
    pattern: str


@dataclass(frozen=True)
class StartingStateSpec:
    """起始状态怎么来：把起点 ``source`` 拍成快照，放在 ``snapshot_dir``；每次运行从最新的
    一张快照里取出来。``source`` 是一个目录，或者是内核快照仓里的一个检查点。
    ``exclude`` 列出不拍的部分，写法和 rsync 的 ``--exclude`` 一样（开头的 ``/`` 表示
    只在最外层排除）。"""

    source: DirectorySource | CheckpointSource
    snapshot_dir: Path
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunSpec:
    """发起一次运行时要的控制台参数。"""

    model: str
    params: dict[str, Any] = field(default_factory=dict)
    prompt_variable: str = "OP"
    prompt: str = ""
    hook_plugin: Path | None = None
    # 写进运行目录的 opencode 配置里 provider 一栏的内容（例如关掉思考模式）
    opencode_provider: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConsoleCommands:
    """启停考场线控制台的命令；``{lanes_root}``、``{lane}`` 会被替换成实际值。"""

    start: tuple[str, ...]
    stop: tuple[str, ...]
    status: tuple[str, ...]


@dataclass(frozen=True)
class ReplaySpec:
    """核对“自己的坑能不能召回自己”时，用什么起一个重放用的经验服务。"""

    # 装着经验服务（CrowdMemory 的 memory-runtime）的 Python；和考场命令自己的环境分开
    python: Path


@dataclass(frozen=True)
class ExamSpec:
    """一个节点的考场定义。"""

    node: str
    lanes_root: Path
    ledger: Path
    generated_dir: Path
    workflow: Path
    common_note: Path
    irrelevant_card: Path
    lanes: dict[Condition, LaneSpec]
    pits: tuple[PitSpec, ...]
    starting_state: StartingStateSpec
    run: RunSpec
    console: ConsoleCommands
    # 没有配置时，“自己的坑能不能召回自己”核对不了（按报错召回的卡因此出不了结论）
    replay: ReplaySpec | None = None
    # 这条考场线的控制台访问日志，写成只剩 ``{lane}`` 要替换的样子；没有写时为 None。用来核对固定提示送到了没有
    console_log: str | None = None
    display_utc_offset_hours: int = 8
    tmp_dir: Path | None = None
    # 发起运行以前，考场线所在磁盘至少要剩下这么多空间（单位 G）。考场数据盘是多人共用的，
    # 空间不够时发起的运行会写到一半失败
    min_free_gb: float = 40.0

    @property
    def workflow_path(self) -> Path:
        """只含这个节点的工作流文件。"""
        return self.generated_dir / "workflow.yaml"

    @property
    def scratch_dir(self) -> Path:
        """读记录时拷贝数据库用的临时目录。"""
        return self.tmp_dir or self.generated_dir / "tmp"

    def console_log_for(self, lane: LaneSpec) -> Path | None:
        """一条考场线的控制台访问日志；考场定义里没有写时为 None。"""
        if not self.console_log:
            return None
        return Path(self.console_log.replace("{lane}", lane.lane))


def _as_path(value: Any) -> Path:
    return Path(str(value)).expanduser()


def _source(value: Any, local: Callable[[Any], Path]) -> DirectorySource | CheckpointSource:
    """起点：写成一个路径就是目录；写成 ``{snapshot_dir, git_ref[, gitlinks_from]}`` 就是内核快照仓里的
    一个检查点。"""
    if isinstance(value, dict):
        return CheckpointSource(
            local(value["snapshot_dir"]),
            str(value["git_ref"]),
            local(value["gitlinks_from"]) if value.get("gitlinks_from") else None,
        )
    return DirectorySource(local(value))


def _log_template(value: Any, base: Path, lanes_root: Path) -> str | None:
    """访问日志的写法：把 ``{lanes_root}`` 换成实际目录，相对路径按考场文件所在目录展开；``{lane}`` 留到用的时候再换。"""
    if not value:
        return None
    template = Path(str(value).replace("{lanes_root}", str(lanes_root)))
    return str(template if template.is_absolute() else base / template)


def load_spec(path: Path) -> ExamSpec:
    """从 YAML 文件读出考场定义；路径按考场文件所在目录展开相对路径。

    读不出来时抛 ``SpecError``，说明是哪一份文件、哪里有问题，不往外冒程序错误。
    """
    try:
        raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise SpecError(f"{path.name} 不是能读的 YAML：{error}") from error
    if not isinstance(raw, dict):
        raise SpecError(f"{path.name} 的内容要写成“栏目: 内容”，一行一栏")
    missing = [key for key in _REQUIRED if not raw.get(key)]
    if missing:
        raise SpecError(f"{path.name} 缺少这几栏（或者栏里还没有内容）：{'、'.join(missing)}")

    base = path.resolve().parent

    def local(value: Any) -> Path:
        target = _as_path(value)
        return target if target.is_absolute() else base / target

    try:
        spec = _build_spec(raw, local, base)
    except (KeyError, TypeError, ValueError) as error:
        raise SpecError(f"{path.name}：{_describe(error)}") from error
    check_lane_ports(spec.lanes, spec.lanes_root)
    return spec


def _build_spec(raw: dict[str, Any], local: Callable[[Any], Path], base: Path) -> ExamSpec:
    lanes_root = local(raw["lanes_root"])
    lanes_raw: dict[str, Any] = raw["lanes"]
    if (
        not isinstance(lanes_raw, dict)
        or not {condition.value for condition in REQUIRED_CONDITIONS} <= set(lanes_raw)
        or not set(lanes_raw) <= {condition.value for condition in Condition}
    ):
        raise ValueError(
            "lanes 必须包含三种情况："
            f"{sorted(condition.value for condition in REQUIRED_CONDITIONS)}"
            "（可以再加一条 card_on_error：报错以后才送卡）"
        )
    if Condition.CARD_ON_ERROR.value in lanes_raw and not (raw.get("replay") or {}).get("python"):
        raise ValueError(
            "lanes 里有 card_on_error（报错以后才送卡）时，replay 一节里要写 python："
            "起只带这张卡的经验服务要用它"
        )
    console_raw: dict[str, Any] = raw["console"]
    replay_raw: dict[str, Any] = raw.get("replay") or {}
    if replay_raw and not isinstance(replay_raw.get("python"), str):
        raise ValueError("replay 一节里要写 python：装着经验服务（CrowdMemory）的 Python 在哪里")
    state_raw: dict[str, Any] = raw["starting_state"]
    run_raw: dict[str, Any] = raw["run"]
    spec = ExamSpec(
        node=str(raw["node"]),
        lanes_root=lanes_root,
        ledger=local(raw["ledger"]),
        generated_dir=local(raw["generated_dir"]),
        workflow=local(raw["workflow"]),
        common_note=local(raw["common_note"]),
        irrelevant_card=local(raw["irrelevant_card"]),
        lanes={
            Condition(key): LaneSpec(
                str(item["lane"]), int(item["web_port"]), int(item["hook_port"])
            )
            for key, item in lanes_raw.items()
        },
        pits=tuple(
            PitSpec(str(item["name"]), str(item["pattern"])) for item in raw.get("pits", ())
        ),
        starting_state=StartingStateSpec(
            _source(state_raw["source"], local),
            local(state_raw["snapshot_dir"]),
            tuple(state_raw.get("exclude", ())),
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
        replay=(ReplaySpec(local(replay_raw["python"])) if replay_raw.get("python") else None),
        console_log=_log_template(raw.get("console_log"), base, lanes_root),
        display_utc_offset_hours=int(raw.get("display_utc_offset_hours", 8)),
        tmp_dir=local(raw["tmp_dir"]) if raw.get("tmp_dir") else None,
        min_free_gb=float(raw.get("min_free_gb", 40.0)),
    )
    return spec


def _describe(error: BaseException) -> str:
    """把读定义时冒出来的错误写成一句话。"""
    if isinstance(error, KeyError):
        return f"缺少 {error.args[0]}"
    return str(error) or type(error).__name__


def check_lane_ports(lanes: dict[Condition, LaneSpec], lanes_root: Path) -> None:
    """考场定义里每条线写的端口，要和这条线的目录里 ``ports`` 文件记的一致。

    线的目录还没建的时候（``ports`` 文件不存在）不检查。复用一份定义给另一组线时，容易只改了线的名字、
    没改端口，结果提示登记到了别的线的控制台上；所以两处对不上时直接报错。
    """
    for lane in lanes.values():
        ports_file = lanes_root / lane.lane / "ports"
        if not ports_file.is_file():
            continue
        try:
            recorded = tuple(
                int(item) for item in ports_file.read_text(encoding="utf-8").split()[:2]
            )
        except ValueError as error:
            raise ValueError(f"{ports_file} 里不是两个数字（控制台端口、钩子端口）") from error
        if recorded != (lane.web_port, lane.hook_port):
            raise ValueError(
                f"考场线 {lane.lane} 的端口对不上：定义里写的是 {lane.web_port}、{lane.hook_port}，"
                f"{ports_file} 里记的是 {'、'.join(str(item) for item in recorded)}。"
                "复用别的考场线的定义时，线的名字和端口要一起改"
            )
