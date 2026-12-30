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

"""节点表：一个节点上所有考场运行的记录，每跑一次记一行。"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path
from dataclasses import replace

from workflow_controller.exam.cards import Pit
from workflow_controller.exam.model import Condition, ExamRun, decode_run, encode_run
from workflow_controller.exam.review import UNKNOWN

# 读记录时能从控制台和会话记录里量出来的字段；其余字段（哪条线、什么情况、哪张卡、起始状态、模型）发起时记下，不再改
MEASURED_FIELDS = (
    "started_at",
    "finished_at",
    "status",
    "rounds",
    "verdicts",
    "executor_tool_calls",
    "verifier_tool_calls",
    "pit_counts",
    "note_delivered",
    "work_dir",
)
# 这几项这次没查到（None）时，保留表里已有的值：控制台重启后插件不再记得早先的会话，不能把上一次查到的结果盖掉
KEPT_WHEN_UNKNOWN = ("note_delivered",)


class Ledger:
    """一个节点的节点表，存在一个 JSON Lines 文件里，一行一次运行。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[ExamRun]:
        """读出全部的行，空行跳过。"""
        if not self.path.is_file():
            return []
        return [
            decode_run(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def upsert(self, runs: Iterable[ExamRun]) -> tuple[list[ExamRun], list[ExamRun]]:
        """把读到的运行记进表：新的加一行，已有的只更新过程数据（是什么情况、用的哪张卡以表里已有的为准）。"""
        rows = {run.run_id: run for run in self.load()}
        added: list[ExamRun] = []
        updated: list[ExamRun] = []
        for run in runs:
            existing = rows.get(run.run_id)
            if existing is None:
                rows[run.run_id] = run
                added.append(run)
            else:
                measured = {
                    name: getattr(run, name)
                    for name in MEASURED_FIELDS
                    if name not in KEPT_WHEN_UNKNOWN or getattr(run, name) is not None
                }
                merged = replace(existing, **measured)
                rows[run.run_id] = merged
                updated.append(merged)
        self.save(rows.values())
        return added, updated

    def save(self, runs: Iterable[ExamRun]) -> None:
        """把全部的行写回文件。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("".join(f"{encode_run(run)}\n" for run in runs), encoding="utf-8")

    def taken_numbers(self, lane: str) -> set[int]:
        """这条线上已经记进表里的运行序号。"""
        return {
            run_number(run)
            for run in self.load()
            if run.lane == lane and run_number(run) is not None
        }


def pits_of(runs: Iterable[ExamRun]) -> tuple[Pit, ...]:
    """节点表里记下的全部坑：带考卡的运行发起时记下的那一些，按名字去重。"""
    found: dict[str, Pit] = {}
    for run in runs:
        if run.pit and run.pit_pattern and run.pit not in found:
            found[run.pit] = Pit(run.pit, run.pit_pattern)
    return tuple(found.values())


def delivered_label(run: ExamRun) -> str:
    """节点表里“提示送到”一栏的文字。"""
    if run.note_delivered is None:
        return "查不到"
    return "是" if run.note_delivered else "否"


def review_label(run: ExamRun) -> str:
    """节点表里“照卡做”一栏的文字：大模型评审的结论。"""
    if not run.followed:
        return "—" if run.condition is Condition.NO_CARD else "还没评审"
    if run.followed == UNKNOWN:
        return "评审不了"
    followed = {"yes": "照做", "no": "没照做", "na": "卡里没有可执行的动作"}[run.followed]
    if run.violated == "yes":
        followed += "，做了卡里禁止的事"
    return followed


def run_number(run: ExamRun) -> int | None:
    """从运行目录的名字末尾取运行序号。"""
    tail = run.work_dir.rsplit("_", 1)[-1]
    return int(tail) if run.work_dir and tail.isdigit() else None


def current_runs(runs: Iterable[ExamRun], state_version: str, model: str) -> list[ExamRun]:
    """只留下和现在的起始状态、模型一致、并且没有作废的那些行；起始状态或模型换过，之前的行不能用来判断新卡。"""
    return [
        run
        for run in runs
        if run.state_version == state_version and run.model == model and not run.void
    ]


def minutes(run: ExamRun) -> float | None:
    """一次运行从开始到结束用了多少分钟。"""
    try:
        start = datetime.datetime.fromisoformat(run.started_at)
        end = datetime.datetime.fromisoformat(run.finished_at or "")
    except ValueError:
        return None
    return round((end - start).total_seconds() / 60, 1)


def _clock(run: ExamRun, offset_hours: int) -> str:
    try:
        start = datetime.datetime.fromisoformat(run.started_at) + datetime.timedelta(
            hours=offset_hours
        )
    except ValueError:
        return run.started_at
    return start.strftime("%m-%d %H:%M")


def to_markdown(node: str, runs: list[ExamRun], offset_hours: int) -> str:
    """给人看的节点表：先列每一次运行，再按情况合计；作废的运行单独列在最后。"""
    counted = [run for run in runs if not run.void]
    void = [run for run in runs if run.void]
    pits = sorted({name for run in counted for name in run.pit_counts})
    lines = [
        f"# 节点表：{node}",
        "",
        "每跑一次一行。不带卡、带无关的卡的行，同节点的各张卡共用。",
        "",
        "| 开始 | 情况 | 用的卡 | 运行编号 | 节点过没过 | 轮数 | 用时 | 工具调用（执行 + 验证） | 验证结论 | 提示送到 | 照卡做 | "
        + " | ".join(pits)
        + " |",
        "|---|---|---|---|---|---|---|---|---|---|" + "---|" * len(pits),
    ]
    for run in sorted(counted, key=lambda item: (item.condition.value, item.card, item.started_at)):
        spent = minutes(run)
        lines.append(
            f"| {_clock(run, offset_hours)} | {run.condition.label} | {run.card} | {run.run_id} | {'过' if run.passed else run.status} | {run.rounds} | "
            f"{spent} 分钟 | {run.executor_tool_calls} + {run.verifier_tool_calls} | {'、'.join(run.verdicts) or '—'} | {delivered_label(run)} | {review_label(run)} | "
            + " | ".join(str(run.pit_counts.get(name, 0)) for name in pits)
            + " |"
        )
    lines += [
        "",
        "## 按情况合计",
        "",
        "| 情况 | 用的卡 | 次数 | 都通过吗 | 轮数 | 平均用时 | " + " | ".join(pits) + " |",
        "|---|---|---|---|---|---|" + "---|" * len(pits),
    ]
    groups: dict[tuple[str, str], list[ExamRun]] = {}
    for run in counted:
        groups.setdefault((run.condition.label, run.card), []).append(run)
    for (condition, card), items in groups.items():
        spent = [value for value in (minutes(run) for run in items) if value is not None]
        lines.append(
            f"| {condition} | {card} | {len(items)} | {'是' if all(run.passed for run in items) else '否'} | {sum(run.rounds for run in items)} | "
            f"{round(sum(spent) / len(spent), 1) if spent else '—'} 分钟 | "
            + " | ".join(str(sum(run.pit_counts.get(name, 0) for run in items)) for name in pits)
            + " |"
        )
    if void:
        lines += ["", "## 作废的运行（出结论时不算）", ""]
        lines += [f"- {run.run_id}：{run.void_reason}" for run in void]
    return "\n".join(lines) + "\n"
