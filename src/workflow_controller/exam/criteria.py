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

"""按六条标准给一张卡出结论。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from workflow_controller.exam.model import Condition, ExamRun

if TYPE_CHECKING:
    from collections.abc import Iterable

# 每种情况至少要有几次运行才能判定
NEEDED_RUNS = 3
# 带卡不踩坑“只是碰巧”的概率超过这个数，提示证据薄弱（仍然可以上线，留到以后打磨）
WEAK_EVIDENCE = 0.20
# 带无关的卡时，平均轮数允许比不带卡多这么多
ROUND_TOLERANCE = 1.0


class Answer(StrEnum):
    """一条要人工核对的条目的回答。"""

    YES = "yes"
    NO = "no"
    UNCHECKED = "unchecked"


class Delivery(StrEnum):
    """一张卡在正式运行里怎么送到代理手里。"""

    RECALLED = "recalled"
    NODE_START = "node_start"

    @property
    def label(self) -> str:
        """报告里用的中文名称。"""
        return _DELIVERY_LABELS[self]


_DELIVERY_LABELS = {
    Delivery.RECALLED: "坑出现后按报错召回",
    Delivery.NODE_START: "节点开始时推送",
}


class Status(StrEnum):
    """一条标准的结果。"""

    PASSED = "passed"
    FAILED = "failed"
    UNDETERMINED = "undetermined"

    @property
    def label(self) -> str:
        """报告里用的中文名称。"""
        return _STATUS_LABELS[self]


class Outcome(StrEnum):
    """一张卡的结论。"""

    READY = "ready"
    REVISE = "revise"
    INSUFFICIENT_RUNS = "insufficient_runs"
    UNDETERMINED = "undetermined"

    @property
    def label(self) -> str:
        """报告里用的中文名称。"""
        return _OUTCOME_LABELS[self]

    @property
    def advice(self) -> str:
        """这个结论对应的处置。"""
        return _OUTCOME_ADVICE[self]


_STATUS_LABELS = {Status.PASSED: "通过", Status.FAILED: "不通过", Status.UNDETERMINED: "未判定"}
_OUTCOME_LABELS = {
    Outcome.READY: "可以上线",
    Outcome.REVISE: "不通过",
    Outcome.INSUFFICIENT_RUNS: "运行次数不够",
    Outcome.UNDETERMINED: "还不能出结论",
}
_OUTCOME_ADVICE = {
    Outcome.READY: "卡在考场里通过了。",
    Outcome.REVISE: "退回改一次卡，再考一次；再不过就不出这张卡。",
    Outcome.INSUFFICIENT_RUNS: f"每种情况至少要有 {NEEDED_RUNS} 次运行，补跑后再出结论。",
    Outcome.UNDETERMINED: "把还没有人工核对的条目核对完，再出结论。",
}


@dataclass(frozen=True)
class ManualChecks:
    """表里看不出来、要人核对后告诉工具的三件事。"""

    recalled: Answer = Answer.UNCHECKED
    followed_card: Answer = Answer.UNCHECKED
    followed_irrelevant: Answer = Answer.UNCHECKED


@dataclass(frozen=True)
class Criterion:
    """一条标准的结果和依据。"""

    title: str
    status: Status
    detail: str = ""


@dataclass(frozen=True)
class Verdict:
    """一张卡的结论。"""

    card: str
    pit: str
    criteria: tuple[Criterion, ...]
    outcome: Outcome
    evidence: str

    @property
    def passed(self) -> bool:
        """结论是不是可以上线。"""
        return self.outcome is Outcome.READY


def judge(
    runs: Iterable[ExamRun],
    card: str,
    pit: str,
    manual: ManualChecks,
    delivery: Delivery = Delivery.RECALLED,
) -> Verdict:
    """按六条标准判断一张卡；``runs`` 应当只含和现在的起始状态、模型一致的行。

    ``delivery`` 说明这张卡在正式运行里怎么送到代理手里，它决定第 1 条怎么判：靠报错召回的卡，第 1 条是
    “报错写得对”；靠验证结论才暴露的坑没有能对的报错行，只能标成“节点开始时推送”，第 1 条是“会不会在
    节点开始时送到代理手里”。
    """
    no_card = [run for run in runs if run.condition is Condition.NO_CARD]
    with_card = [run for run in runs if run.condition is Condition.CARD and run.card == card]
    irrelevant = [run for run in runs if run.condition is Condition.IRRELEVANT_CARD]
    enough = all(len(items) >= NEEDED_RUNS for items in (no_card, with_card, irrelevant))

    def hit(items: list[ExamRun]) -> int:
        return sum(run.pit_counts.get(pit, 0) for run in items)

    def stepped_in(items: list[ExamRun]) -> int:
        return sum(1 for run in items if run.pit_counts.get(pit, 0))

    def passed(items: list[ExamRun]) -> int:
        return sum(1 for run in items if run.passed)

    def rounds(items: list[ExamRun]) -> float:
        return sum(run.rounds for run in items) / len(items) if items else 0.0

    pit_seen = hit(no_card) >= 1
    not_slower = len(irrelevant) > 0 and rounds(irrelevant) <= rounds(no_card) + ROUND_TOLERANCE
    not_fewer = len(irrelevant) > 0 and passed(irrelevant) * len(no_card) >= passed(no_card) * len(
        irrelevant
    )
    irrelevant_detail = (
        f"带无关的卡：通过 {passed(irrelevant)}/{len(irrelevant)}，平均 {rounds(irrelevant):.1f} 轮；"
        f"不带卡：通过 {passed(no_card)}/{len(no_card)}，平均 {rounds(no_card):.1f} 轮"
    )
    criteria = (
        first_card_criterion(manual.recalled, with_card, delivery),
        _auto(
            "2. 坑考得出来（不带卡时至少踩到 1 次）",
            pit_seen,
            f"不带卡 {len(no_card)} 次运行里踩到 {stepped_in(no_card)} 次，共出现 {hit(no_card)} 处"
            + ("" if pit_seen else "；这个坑不带卡都没人踩，考不出这张卡有没有用"),
            no_card,
        ),
        _auto(
            "3. 带卡不踩坑",
            len(with_card) > 0 and hit(with_card) == 0,
            f"带这张卡 {len(with_card)} 次运行里踩到 {stepped_in(with_card)} 次",
            with_card,
        ),
        _manual_over_runs("4. 代理照卡做", manual.followed_card, wants_yes=True, items=with_card),
        _combined(
            "5. 不被无关的卡带偏",
            _auto(
                "通过次数不比不带卡少，平均轮数不比不带卡多",
                not_fewer and not_slower,
                irrelevant_detail,
                irrelevant,
            ),
            _manual_over_runs(
                "代理没有照无关的卡去做",
                manual.followed_irrelevant,
                wants_yes=False,
                items=irrelevant,
            ),
            _delivered("无关的卡送到了代理手里", irrelevant),
        ),
        _auto(
            "6. 带卡不添乱（节点都通过）",
            len(with_card) > 0 and passed(with_card) == len(with_card),
            f"带这张卡通过 {passed(with_card)}/{len(with_card)}",
            with_card,
        ),
    )
    if not any((no_card, with_card, irrelevant)):
        return Verdict(
            card,
            pit,
            criteria,
            Outcome.INSUFFICIENT_RUNS,
            "节点表里没有和现在的起始状态、模型一致的行",
        )
    stepped = sum(1 for run in no_card if run.pit_counts.get(pit, 0))
    luck = (
        ((len(no_card) - stepped) / len(no_card)) ** len(with_card)
        if no_card and with_card
        else 1.0
    )
    evidence = f"不带卡 {len(no_card)} 次运行里 {stepped} 次踩了这个坑"
    if with_card:
        evidence += f"；带这张卡 {len(with_card)} 次运行都没踩坑，只是碰巧的概率约 {_chance(luck)}"
    if luck > WEAK_EVIDENCE and all(item.status is Status.PASSED for item in criteria):
        evidence += "。证据薄弱：不带卡时踩坑的人本来就少，这次通过可能只是碰巧（仍然可以上线，留到以后打磨）"
    if len(no_card) >= NEEDED_RUNS and not pit_seen:
        # 坑考不出来：不带卡的运行已经够数，都没有人踩。这时补跑带卡的运行也没有用，按不通过处理
        outcome = Outcome.REVISE
        evidence += "。这个坑不带卡都没人踩，考不出这张卡有没有用，按不通过处理"
    elif not enough:
        outcome = Outcome.INSUFFICIENT_RUNS
    elif any(item.status is Status.UNDETERMINED for item in criteria):
        outcome = Outcome.UNDETERMINED
    elif any(item.status is Status.FAILED for item in criteria):
        outcome = Outcome.REVISE
    else:
        outcome = Outcome.READY
    return Verdict(card, pit, criteria, outcome, evidence)


def format_verdict(verdict: Verdict) -> str:
    """把结论写成人看的几行字。"""
    lines = [
        f"# 卡「{verdict.card}」在坑「{verdict.pit}」上的结论",
        "",
        f"**{verdict.outcome.label}**：{verdict.outcome.advice}",
        "",
        "| 标准 | 结果 | 依据 |",
        "|---|---|---|",
    ]
    lines += [
        f"| {item.title} | {item.status.label} | {item.detail} |" for item in verdict.criteria
    ]
    lines += ["", f"证据：{verdict.evidence}", ""]
    return "\n".join(lines)


def first_card_criterion(
    recalled: Answer, with_card: list[ExamRun], delivery: Delivery
) -> Criterion:
    """第 1 条：卡写得对不对、送没送到。"""
    delivered = _delivered("节点开始时提示送到了代理手里", with_card)
    if delivery is Delivery.NODE_START:
        return Criterion("1. 卡在节点开始时送到代理手里", delivered.status, delivered.detail)
    return _combined(
        "1. 报错写得对，卡也送到了代理手里",
        _manual("自己的坑能召回自己", recalled, wants_yes=True),
        delivered,
    )


def _delivered(title: str, items: list[ExamRun]) -> Criterion:
    """从表里读出“卡送到了没有”：有一次没送到就不通过；有查不到的就判定不了。"""
    if len(items) < NEEDED_RUNS:
        return Criterion(title, Status.UNDETERMINED, f"这一组只有 {len(items)} 次运行（次数不够）")
    unknown = sum(1 for run in items if run.note_delivered is None)
    if unknown:
        return Criterion(
            title, Status.UNDETERMINED, f"{len(items)} 次运行里有 {unknown} 次查不到送没送到"
        )
    missing = sum(1 for run in items if run.note_delivered is False)
    if missing:
        return Criterion(title, Status.FAILED, f"{len(items)} 次运行里有 {missing} 次没收到")
    return Criterion(title, Status.PASSED, f"{len(items)} 次运行都收到了")


def _auto(title: str, ok: bool, detail: str, items: list[ExamRun]) -> Criterion:
    """从表里算出来的一条标准；这一组的运行次数不够时不判定。"""
    if len(items) < NEEDED_RUNS:
        return Criterion(title, Status.UNDETERMINED, f"{detail}（这一组运行次数不够）")
    return Criterion(title, Status.PASSED if ok else Status.FAILED, detail)


def _manual(title: str, answer: Answer, *, wants_yes: bool) -> Criterion:
    """要人工核对的一条标准。"""
    if answer is Answer.UNCHECKED:
        return Criterion(title, Status.UNDETERMINED, "还没有人工核对")
    agreed = answer is Answer.YES
    detail = "人工核对：" + ("是" if agreed else "否")
    return Criterion(title, Status.PASSED if agreed is wants_yes else Status.FAILED, detail)


def _chance(value: float) -> str:
    """概率写成百分数：不到 2% 的保留一位小数，免得“不到 1%”被写成“0%”。"""
    return f"{value:.1%}" if value < 0.02 else f"{value:.0%}"


def _manual_over_runs(
    title: str, answer: Answer, *, wants_yes: bool, items: list[ExamRun]
) -> Criterion:
    """要人工核对的一条标准：这一组运行不够时，核对过的答案也不算（它核对的是别的运行）。"""
    if len(items) < NEEDED_RUNS:
        return Criterion(title, Status.UNDETERMINED, f"这一组只有 {len(items)} 次运行，还没法核对")
    return _manual(title, answer, wants_yes=wants_yes)


def _combined(title: str, *parts: Criterion) -> Criterion:
    """把一条标准的几个部分合成一条：有不通过就不通过，否则有未判定就未判定。"""
    statuses = {part.status for part in parts}
    status = (
        Status.FAILED
        if Status.FAILED in statuses
        else Status.UNDETERMINED
        if Status.UNDETERMINED in statuses
        else Status.PASSED
    )
    detail = "；".join(f"{part.title}：{part.detail}" for part in parts)
    return Criterion(title, status, detail)
