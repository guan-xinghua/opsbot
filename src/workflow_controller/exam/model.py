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

"""考场的数据模型：三种情况，以及节点表里的一次运行。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

# 控制台把一次运行记成这个状态，表示这个节点在允许的轮数内通过了
PASSED_RUN_STATUS = "completed"
# 验证会话最后一段话里没有单独一行 PASS/FAIL 时记下的内容
NO_VERDICT_LINE = "没有结论行"
# “不带卡”的运行在“用的卡”一栏记的内容
NO_CARD = "无"


class Condition(StrEnum):
    """考场里一次运行属于哪种情况。"""

    NO_CARD = "no_card"
    CARD = "card"
    IRRELEVANT_CARD = "irrelevant_card"
    # 卡不在节点开始时给：这条线的插件接着一个只带这张卡的经验服务，报错以后才由它送出
    CARD_ON_ERROR = "card_on_error"

    @property
    def label(self) -> str:
        """报告和表格里用的中文名称。"""
        return _LABELS[self]


# 一个步骤都要有三种情况各一条线；第四种（报错以后才送卡）是可选的
REQUIRED_CONDITIONS = (Condition.NO_CARD, Condition.CARD, Condition.IRRELEVANT_CARD)


_LABELS = {
    Condition.NO_CARD: "不带卡",
    Condition.CARD: "带考卡",
    Condition.IRRELEVANT_CARD: "带无关的卡",
    Condition.CARD_ON_ERROR: "报错以后才送卡",
}


@dataclass(frozen=True)
class ExamRun:
    """节点表里的一行：考场里的一次运行。"""

    run_id: str
    lane: str
    condition: Condition
    card: str
    state_version: str
    model: str
    started_at: str
    finished_at: str | None
    status: str
    rounds: int
    verdicts: tuple[str, ...]
    executor_tool_calls: int
    verifier_tool_calls: int
    pit_counts: dict[str, int] = field(default_factory=dict)
    work_dir: str = ""
    # 节点开始的固定提示有没有送到执行代理手里：True 送到了，False 没有，None 查不到
    # （这条线的控制台不记得这次会话，例如重启过）。
    # “报错以后才送卡”的运行记的是：经验服务有没有在报错以后把卡送进这个会话
    note_delivered: bool | None = None
    # 这次运行作废：发起错了（例如带的卡不对），出结论时不算。控制台仍然记得这次运行，
    # 每次读记录都会把它读回来，所以不能靠删掉这一行来去掉它
    void: bool = False
    void_reason: str = ""
    # 发起时记下的卡的原文（不带卡时是空串）。大模型评审要看代理当时收到的是什么
    card_text: str = ""
    # 大模型评审的结果（``review`` 命令写）：代理有没有照卡做。yes 照做了；no 没有照做；
    # na 卡里没有可以执行的动作；unknown 发起时没有记下卡的原文，评审不了；空串是还没有评审
    followed: str = ""
    # 大模型评审的结果：代理有没有做卡里明确说不要做的事（yes、no）
    violated: str = ""
    # 大模型评审给出的依据
    review: str = ""
    # 带考卡的运行考的是哪个坑，按什么规则搜（见 cards.Pit）。不带卡、带无关的卡时都是空串。
    # 坑是从卡上的报错来的：表里记下它，不带卡的行才能按每张卡自己的坑各数一遍
    pit: str = ""
    pit_pattern: str = ""
    # 这张卡发布后的记录（交给经验服务的那一条）。表里记下它，重新出结论时就不用再去找这张卡
    card_pin: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """这个节点在这次运行里有没有通过。"""
        return self.status == PASSED_RUN_STATUS

    def to_dict(self) -> dict[str, Any]:
        """写成一行 JSON 用的字典。"""
        data = dict(self.__dict__)
        data["condition"] = self.condition.value
        data["verdicts"] = list(self.verdicts)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExamRun:
        """从一行 JSON 读回来；认不出的情况原样保留会报错。"""
        return cls(
            run_id=str(data["run_id"]),
            lane=str(data["lane"]),
            condition=Condition(data["condition"]),
            card=str(data.get("card", NO_CARD)),
            state_version=str(data.get("state_version", "")),
            model=str(data.get("model", "")),
            started_at=str(data.get("started_at", "")),
            finished_at=data.get("finished_at"),
            status=str(data.get("status", "")),
            rounds=int(data.get("rounds", 0)),
            verdicts=tuple(data.get("verdicts", ())),
            executor_tool_calls=int(data.get("executor_tool_calls", 0)),
            verifier_tool_calls=int(data.get("verifier_tool_calls", 0)),
            pit_counts={str(k): int(v) for k, v in (data.get("pit_counts") or {}).items()},
            work_dir=str(data.get("work_dir", "")),
            note_delivered=(
                None if data.get("note_delivered") is None else bool(data["note_delivered"])
            ),
            void=bool(data.get("void", False)),
            void_reason=str(data.get("void_reason", "")),
            card_text=str(data.get("card_text", "")),
            followed=str(data.get("followed", "")),
            violated=str(data.get("violated", "")),
            review=str(data.get("review", "")),
            pit=str(data.get("pit", "")),
            pit_pattern=str(data.get("pit_pattern", "")),
            card_pin=dict(data.get("card_pin") or {}),
        )


def encode_run(run: ExamRun) -> str:
    """节点表文件里的一行。"""
    return json.dumps(run.to_dict(), ensure_ascii=False, sort_keys=True)


def decode_run(line: str) -> ExamRun:
    """从节点表文件里的一行读出一次运行。"""
    return ExamRun.from_dict(json.loads(line))
