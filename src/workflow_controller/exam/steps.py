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

"""步骤的事实：考一个步骤时，它的起点在哪、用哪几条线、节点表和生成的东西放在哪。

这些都不用写：给出步骤名，考场按机器设置推出来。

- 起点：机器设置指着一次完整运行（它的检查点），考场查出这个节点开始前拍成的那一张，作为起始状态的来源。
  也可以在机器设置里直接给某个步骤指定一个目录当起点；
- 线：一个步骤三条线（不带卡、带考卡、带无关的卡）。设置里给过的节点用给出的线；没给过的按
  ``exam-<节点>-<情况>`` 起名，还没有的线考场自己建（见 ``lanes.create_lane``）；
- 节点表：<ledger_root>/<节点>.jsonl；生成的东西：<generated_root>/<节点>/。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from workflow_controller.exam.checkpoints import (
    DEFAULT_SNAPSHOT_DIR,
    NodeStart,
    node_starts,
    read_checkpoints,
    run_work_dir,
)
from workflow_controller.exam.lanes import LaneNotBuiltError, create_lane, read_ports
from workflow_controller.exam.settings import CheckpointIndex, ExamSettings, lane_names
from workflow_controller.exam.spec import LaneSpec, StartingStateSpec
from workflow_controller.exam.starting_state import CheckpointSource, DirectorySource

if TYPE_CHECKING:
    from workflow_controller.exam.model import Condition
    from workflow_controller.exam.spec import ExamSpec

# 读过的检查点索引：同一个事件库、同一次运行只读一次
_INDEX: dict[tuple[str, str | None], tuple[NodeStart, ...]] = {}


class StepError(RuntimeError):
    """这个步骤在考场上还考不了，原因见文字。"""


class NoStartingPointError(StepError):
    """找不到这个节点开始前的检查点，也没有给它指定起点目录。"""


@dataclass(frozen=True)
class Step:
    """一个步骤在考场里的事实。"""

    node: str
    lanes: dict[Condition, LaneSpec]
    starting_state: StartingStateSpec
    ledger: Path
    generated_dir: Path


def open_step(settings: ExamSettings, node: str, *, create: bool = True) -> Step:
    """推出一个步骤的事实。``create`` 为真时，缺的线会建出来；为假时缺的线报错。"""
    return Step(
        node=node,
        lanes=lanes_of(settings, node, create=create),
        starting_state=starting_state_of(settings, node),
        ledger=settings.ledger_root / f"{node}.jsonl",
        generated_dir=settings.generated_root / node,
    )


def open_exam(settings: ExamSettings, node: str) -> ExamSpec:
    """一个步骤的考场：机器设置加上这个步骤的事实（缺的线会建出来）。"""
    from workflow_controller.exam.spec import compose

    return compose(settings, open_step(settings, node))


def starting_state_of(settings: ExamSettings, node: str) -> StartingStateSpec:
    """这个步骤的起始状态：来源是机器设置里指定的目录，或者是这个节点开始前拍成的检查点。"""
    state = settings.starting_state
    snapshot_dir = state.snapshot_root / node
    if node in state.directories:
        return StartingStateSpec(
            DirectorySource(state.directories[node]), snapshot_dir, state.exclude
        )
    index = state.checkpoints
    if index is None:
        raise NoStartingPointError(
            f"机器设置里没有给节点 {node} 指定起点目录（starting_state.directories），也没有写检查点索引"
        )
    if not _index_of(index):
        raise NoStartingPointError(f"读不到检查点索引 {index.events_db}，找不到节点 {node} 的起点")
    start = next((item for item in _index_of(index) if item.node == node), None)
    if start is None:
        raise NoStartingPointError(
            f"完整运行 {index.run_id or ''} 里没有节点 {node}，或者它没有留下检查点；"
            "考这个步骤需要一次跑到它这里的完整运行"
        )
    if not index.run_id:
        raise NoStartingPointError(
            f"机器设置 starting_state.checkpoints 里没有写 run_id：检查点里的文件要从这次完整运行的目录里取，"
            f"要靠 run_id 找到它（节点 {node} 的检查点是 {start.git_ref[:12]}）"
        )
    work_dir = run_work_dir(index.events_db, index.run_id)
    if not work_dir:
        raise NoStartingPointError(
            f"控制台没有记下完整运行 {index.run_id} 的运行目录，取不到节点 {node} 的起点"
        )
    return StartingStateSpec(
        CheckpointSource(Path(work_dir) / DEFAULT_SNAPSHOT_DIR, start.git_ref, Path(work_dir)),
        snapshot_dir,
        state.exclude,
    )


def _index_of(index: CheckpointIndex) -> tuple[NodeStart, ...]:
    """一次完整运行里各节点开始前的检查点。"""
    key = (str(index.events_db), index.run_id)
    if key not in _INDEX:
        _INDEX[key] = tuple(node_starts(read_checkpoints(index.events_db, index.run_id)))
    return _INDEX[key]


def lanes_of(
    settings: ExamSettings, node: str, *, create: bool = True
) -> dict[Condition, LaneSpec]:
    """这个步骤的三条线（设置里可以再加一条“报错以后才送卡”的线）。"""
    given = settings.lanes.get(node)
    if given is not None:
        return dict(given)
    lanes: dict[Condition, LaneSpec] = {}
    for condition, name in lane_names(node).items():
        lanes[condition] = _lane_of(settings, name, create=create)
    return lanes


def _lane_of(settings: ExamSettings, name: str, *, create: bool) -> LaneSpec:
    """一条线：目录里记了端口就用它；没有这条线时建一条（或者报错）。"""
    try:
        recorded = read_ports(settings.lanes_root / name)
    except ValueError as error:
        raise StepError(str(error)) from error
    if recorded is not None:
        return LaneSpec(name, *recorded)
    try:
        return create_lane(settings, name)
    except LaneNotBuiltError as error:
        if not create:
            raise StepError(str(error)) from error
        raise StepError(
            f"{error}。建一条线要有 lane_template：把一条建好的考场线（带控制台设置和模型供应商设置）"
            "写进机器设置，考场照着它建"
        ) from error


def known_nodes(settings: ExamSettings) -> list[str]:
    """这次完整运行留下了起点的全部节点，按运行先后排列。"""
    index = settings.starting_state.checkpoints
    listed = [item.node for item in _index_of(index)] if index is not None else []
    return list(dict.fromkeys([*settings.starting_state.directories, *listed]))


__all__ = [
    "NoStartingPointError",
    "Step",
    "StepError",
    "known_nodes",
    "lanes_of",
    "open_exam",
    "open_step",
    "starting_state_of",
]
