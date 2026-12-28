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
        lane.write_note(note_card)
        self.state.prepare(work)
        lane.write_hook_config(work)
        result = console.create_run(self._body(work, condition, note_card))
        return Launch(
            lane=lane.name,
            condition=condition,
            number=number,
            card=note_card.name if note_card else NO_CARD,
            work_dir=work,
            run_id=str(result.get("run_id", "")),
            card_text=note_card.text if note_card else "",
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
