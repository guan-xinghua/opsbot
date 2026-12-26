# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.opensource.org/licenses/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""“送卡的时机”对照：同一张卡，节点开始时给、报错以后才给、不给，代理的表现差在哪里。

考场里另外几条标准看的是“坑出现没出现”。这里看的是损失：节点有没有通过、用了几轮、多长时间、多少步，
以及坑出现了多少处。坑出现得一样多但走出来得更快，也是卡起了作用；这一点只有把三种情况并排放才看得出。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from workflow_controller.exam.ledger import minutes
from workflow_controller.exam.model import Condition, ExamRun

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

# 对照里并排放的三种情况，按这个顺序
ORDER = (Condition.NO_CARD, Condition.CARD, Condition.CARD_ON_ERROR)


@dataclass
class ContrastRow:
    """一种情况下（不带卡，或者带着这一张卡）的运行合在一起的样子。"""

    condition: Condition
    # 算进去的运行
    runs: int = 0
    passed: int = 0
    # 平均轮数、平均用时（分钟）、平均步数（执行者的工具调用）；没有运行时是 None
    rounds: float | None = None
    minutes: float | None = None
    tool_calls: float | None = None
    # 卡送到了几次运行里，以及这件事查得到的运行有几次
    delivered: int = 0
    known: int = 0
    # 每个坑：平均每次运行出现几处
    pits: dict[str, float] = field(default_factory=dict)
    # 每个坑：出现过的运行有几次
    stepped: dict[str, int] = field(default_factory=dict)


def _related(run: ExamRun, card: str) -> bool:
    """这次运行算不算这张卡的对照：不带卡的都算，带卡的要是这一张。"""
    if run.condition is Condition.NO_CARD:
        return True
    if run.condition in (Condition.CARD, Condition.CARD_ON_ERROR):
        return run.card == card
    return False


def contrast_rows(runs: Iterable[ExamRun], card: str, pits: Sequence[str]) -> list[ContrastRow]:
    """把和这张卡有关的运行按情况归并。没跑完的和作废的不算。"""
    rows = {condition: ContrastRow(condition) for condition in ORDER}
    items = {condition: [] for condition in ORDER}
    for run in runs:
        if run.void or not run.finished_at or not _related(run, card):
            continue
        items[run.condition].append(run)
    for condition, mine in items.items():
        row = rows[condition]
        row.runs = len(mine)
        if not mine:
            continue
        row.passed = sum(1 for run in mine if run.passed)
        row.rounds = round(sum(run.rounds for run in mine) / len(mine), 1)
        row.tool_calls = round(sum(run.executor_tool_calls for run in mine) / len(mine), 1)
        spent = [value for value in map(minutes, mine) if value is not None]
        row.minutes = round(sum(spent) / len(spent), 1) if spent else None
        known = [run.note_delivered for run in mine if run.note_delivered is not None]
        row.known = len(known)
        row.delivered = sum(1 for answer in known if answer)
        for name in pits:
            counts = [run.pit_counts.get(name, 0) for run in mine]
            row.pits[name] = round(sum(counts) / len(mine), 1)
            row.stepped[name] = sum(1 for count in counts if count)
    return [rows[condition] for condition in ORDER]


def to_markdown(rows: Sequence[ContrastRow], card: str, pits: Sequence[str]) -> str:
    """一张并排的表。"""
    lines = [
        f"“送卡的时机”对照：{card}",
        "",
        "| 情况 | 运行 | 通过 | 平均轮数 | 平均用时 | 平均步数 | 卡送到了 | "
        + " | ".join(f"{name}：每次几处 / 踩到的运行" for name in pits)
        + " |",
        "|---|---|---|---|---|---|---|" + "---|" * len(pits),
    ]
    for row in rows:
        spent = f"{row.minutes} 分钟" if row.minutes is not None else "—"
        delivered = f"{row.delivered} / {row.known}" if row.known else "—"
        if not row.runs:
            spent = "—"
        pits_text = (
            " | ".join(f"{row.pits.get(name, 0.0)} / {row.stepped.get(name, 0)}" for name in pits)
            if row.runs
            else " | ".join("—" for _ in pits)
        )
        lines.append(
            f"| {row.condition.label} | {row.runs} | {row.passed} | "
            f"{row.rounds if row.rounds is not None else '—'} | {spent} | "
            f"{row.tool_calls if row.tool_calls is not None else '—'} | {delivered} | {pits_text} |"
        )
    return "\n".join(lines)
