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

"""发起考场里的一次运行：准备起始状态、写好提示和助手配置，再交给控制台。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from workflow_controller.exam import card_service
from workflow_controller.exam.card_service import CardServiceError
from workflow_controller.exam.console import LaneConsole
from workflow_controller.exam.lanes import (
    Card,
    Lane,
    card_for,
    irrelevant_card,
    write_single_node_workflow,
)
from workflow_controller.exam.model import NO_CARD, Condition

if TYPE_CHECKING:
    from pathlib import Path

    from workflow_controller.exam.spec import ExamSpec
    from workflow_controller.exam.starting_state import StartingState


@dataclass(frozen=True)
class Launch:
    """一次发起的结果。"""

    lane: str
    condition: Condition
    number: int
    card: str
    work_dir: Path
    run_id: str
    # 这次运行实际收到的卡的原文（不带卡时是空串）：大模型评审照它判断代理有没有照卡做
    card_text: str


class ExamLauncher:
    """给一个节点发起考场运行。"""

    def __init__(self, spec: ExamSpec, state: StartingState) -> None:
        self.spec = spec
        self.state = state

    def prepare_workflow(self) -> Path:
        """写出只含这个节点的工作流文件。"""
        return write_single_node_workflow(
            self.spec.workflow, self.spec.node, self.spec.workflow_path
        )

    def launch(self, condition: Condition, card: Card | None, taken_numbers: set[int]) -> Launch:
        """在一种情况下发起一次运行；``taken_numbers`` 是这条线上已经用过的运行序号。"""
        lane_spec = self.spec.lanes[condition]
        lane = Lane(self.spec, lane_spec)
        console = LaneConsole(self.spec, lane_spec)
        if not self.spec.workflow_path.is_file():
            self.prepare_workflow()
        number = lane.free_run_number(taken_numbers)
        work = lane.work_dir(number)
        note_card = card_for(condition, card, irrelevant_card(self.spec))
        if condition is Condition.CARD_ON_ERROR:
            _require_card_service(self.spec, lane, card.name if card else NO_CARD)
        lane.write_note(note_card)
        self.state.prepare(work)
        lane.write_hook_config(work)
        # 标签里写上用的是哪张卡：“报错以后才送卡”时卡不在提示里，也要能从标签认出来
        named = card if condition is Condition.CARD_ON_ERROR else note_card
        result = console.create_run(self._body(work, condition, named))
        return Launch(
            lane=lane.name,
            condition=condition,
            number=number,
            # “报错以后才送卡”的运行：提示里没有卡，但节点表里要记下是哪张卡（经验服务里带着的那张）
            # 和它的原文；其余情况记的是提示里那张卡（考卡的，或者无关卡的）的原文
            card=card.name
            if condition is Condition.CARD_ON_ERROR and card is not None
            else (note_card.name if note_card else NO_CARD),
            work_dir=work,
            run_id=str(result.get("run_id", "")),
            card_text=named.text if named else "",
        )

    def _body(self, work: Path, condition: Condition, card: Card | None) -> dict[str, Any]:
        label = f"考场 · {self.spec.node} · {condition.label}"
        params: dict[str, Any] = {
            **self.spec.run.params,
            "model": self.spec.run.model,
            "variables": {self.spec.run.prompt_variable: self.spec.run.prompt},
        }
        if card is not None:
            label += f" · {card.name}"
        program = str(self.spec.workflow_path)
        return {
            "format": "graph-yaml@1",
            "program_path": program,
            "program_ref": program,
            "work_dir": str(work),
            "label": label,
            "params": params,
        }


def _require_card_service(spec: ExamSpec, lane: Lane, card: str) -> None:
    """“报错以后才送卡”的运行发起以前，确认只带这张卡的经验服务在运行，这条线的插件接着它。"""
    state = card_service.load(spec)
    if state is None:
        raise CardServiceError(
            "还没有起只带这张卡的经验服务：先运行 workflow-controller-exam service start"
        )
    if not card_service.alive(state):
        raise CardServiceError(
            f"只带 {state.card} 的经验服务（进程 {state.pid}）已经不在了：先运行 service stop，再运行 service start"
        )
    if state.card != card:
        raise CardServiceError(
            f"运行要带的卡是 {card}，但经验服务里带着的是 {state.card}：先运行 service stop，再按这张卡运行 service start"
        )
    if lane.endpoint() != state.endpoint:
        raise CardServiceError(
            f"{lane.name} 的插件没有接在只带 {state.card} 的经验服务上：先运行 service stop，再运行 service start"
        )
