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

"""一个步骤的考场（``ExamSpec``）：由机器设置和这个步骤的事实拼出来。

考场里用到的信息分三层，各归各处：机器设置（``settings``）是每台机器一份；步骤的事实（``steps``：起点、
线、节点表）按步骤名从机器设置里推出来；坑从卡上的报错读出来（``cards``）。``ExamSpec`` 只是把前两层
拼在一起，给发起、读记录、出结论这些代码用的一个对象。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from workflow_controller.exam.model import Condition

if TYPE_CHECKING:
    from workflow_controller.exam.settings import ExamSettings
    from workflow_controller.exam.starting_state import CheckpointSource, DirectorySource
    from workflow_controller.exam.steps import Step


class SpecError(ValueError):
    """一个步骤的考场拼不出来。"""


@dataclass(frozen=True)
class LaneSpec:
    """一条考场线：目录名和两个端口。"""

    lane: str
    web_port: int
    hook_port: int


@dataclass(frozen=True)
class StartingStateSpec:
    """一个步骤的起始状态怎么来：把起点 ``source`` 拍成快照，放在 ``snapshot_dir``；每次运行从最新的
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
    """一个步骤的考场：由机器设置（``ExamSettings``）和这个步骤的事实（``Step``）拼出来，不由人手写。"""

    node: str
    lanes_root: Path
    ledger: Path
    generated_dir: Path
    workflow: Path
    common_note: Path
    irrelevant_card: Path
    lanes: dict[Condition, LaneSpec]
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
    run_size_gb: float = 2.8

    @property
    def workflow_path(self) -> Path:
        """只含这个节点的工作流文件。"""
        return self.generated_dir / "workflow.yaml"

    @property
    def scratch_dir(self) -> Path:
        """读记录时拷贝数据库用的临时目录。"""
        return self.tmp_dir or self.generated_dir / "tmp"

    @property
    def results_dir(self) -> Path:
        """每张卡的结论和筛卡结果放在这里，一张卡一个文件。"""
        return self.generated_dir / "results"

    def console_log_for(self, lane: LaneSpec) -> Path | None:
        """一条考场线的控制台访问日志；设置里没有写时为 None。"""
        if not self.console_log:
            return None
        return Path(self.console_log.replace("{lane}", lane.lane))

    def lane_named(self, lane: str) -> LaneSpec | None:
        """名字叫 ``lane`` 的线；这个考场的三条线里没有时为 None。"""
        return next((item for item in self.lanes.values() if item.lane == lane), None)


def _as_path(value: Any) -> Path:
    return Path(str(value)).expanduser()


def compose(settings: ExamSettings, step: Step) -> ExamSpec:
    """把机器设置和一个步骤的事实拼成这个步骤的考场。"""
    from workflow_controller.exam.settings import check_lane_ports

    lanes = dict(step.lanes)
    if Condition.CARD_ON_ERROR in lanes and settings.replay is None:
        raise SpecError(
            "lanes 里有 card_on_error（报错以后才送卡）这条线，但机器设置里没有写 replay.python"
        )
    check_lane_ports(lanes, settings.lanes_root)
    return ExamSpec(
        node=step.node,
        lanes_root=settings.lanes_root,
        ledger=step.ledger,
        generated_dir=step.generated_dir,
        workflow=settings.workflow,
        common_note=settings.common_note,
        irrelevant_card=settings.irrelevant_card,
        lanes=lanes,
        starting_state=step.starting_state,
        run=settings.run,
        console=settings.console,
        replay=settings.replay,
        console_log=settings.console_log,
        display_utc_offset_hours=settings.display_utc_offset_hours,
        tmp_dir=settings.tmp_dir,
        min_free_gb=settings.min_free_gb,
        run_size_gb=settings.run_size_gb,
    )
