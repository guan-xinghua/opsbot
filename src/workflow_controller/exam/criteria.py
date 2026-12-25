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

import math
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from workflow_controller.exam.model import Condition, ExamRun
from workflow_controller.exam.review import FOLLOWED, NO_ACTION, UNKNOWN, VIOLATED

if TYPE_CHECKING:
    from collections.abc import Iterable

# 不带卡的运行至少要有这么多次，才能量准“这个坑多常出现”
BASE_RUNS = 10
# 带考卡、带无关的卡，每种情况至少要有这么多次运行
NEEDED_RUNS = 5
# 一张“只有一半作用”的卡，会让踩到这个坑的运行比例降到原来的多少
HALF_EFFECT = 0.5
# 不带卡时踩到这个坑的运行比例不到这个数，这个坑就考不出来
MIN_PIT_RATE = 0.30
# 带卡没踩坑“只是碰巧”的概率，最多允许这么大
CHANCE_LIMIT = 0.05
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
    Outcome.INSUFFICIENT_RUNS: (
        f"不带卡至少 {BASE_RUNS} 次，带考卡至少 {NEEDED_RUNS} 次（按这个坑出现的比例可能还要多），"
        f"带无关的卡至少 {NEEDED_RUNS} 次；补跑后再出结论。"
    ),
    Outcome.UNDETERMINED: "把还没有评审的运行评审完（exam review --wait），把还没人工核对的条目核对完，再出结论。",
}


@dataclass(frozen=True)
class ManualChecks:
    """表里看不出来、要人核对后告诉工具的事。

    现在只剩一件：自己的坑能不能召回自己。“代理照卡做”“没照无关的卡做”已经改由大模型评审，结果记在节点表里。
    """

    recalled: Answer = Answer.UNCHECKED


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

    def hit(items: list[ExamRun]) -> int:
        return sum(run.pit_counts.get(pit, 0) for run in items)

    def stepped_in(items: list[ExamRun]) -> int:
        return sum(1 for run in items if run.pit_counts.get(pit, 0))

    def passed(items: list[ExamRun]) -> int:
        return sum(1 for run in items if run.passed)

    def failed(items: list[ExamRun]) -> int:
        return len(items) - passed(items)

    def rounds(items: list[ExamRun]) -> float:
        return sum(run.rounds for run in items) / len(items) if items else 0.0

    stepped = stepped_in(no_card)
    # 不带卡时踩到这个坑的运行比例
    rate = stepped / len(no_card) if no_card else 0.0
    need_card = card_runs_needed(stepped, len(no_card))
    base_enough = len(no_card) >= BASE_RUNS

    # 坑考得出来：不带卡的运行够数，而且踩到它的比例不低于 MIN_PIT_RATE
    pit_seen = base_enough and rate >= MIN_PIT_RATE
    not_slower = len(irrelevant) > 0 and rounds(irrelevant) <= rounds(no_card) + ROUND_TOLERANCE
    # 带无关的卡时，节点没通过的运行最多允许比“按不带卡的比例算”多 1 次：单次的偶发失败不能说明是被卡带偏的
    not_fewer = len(irrelevant) > 0 and failed(irrelevant) <= max(
        1, round(failed(no_card) * len(irrelevant) / len(no_card)) if no_card else 1
    )
    irrelevant_detail = (
        f"带无关的卡：通过 {passed(irrelevant)}/{len(irrelevant)}，平均 {rounds(irrelevant):.1f} 轮；"
        f"不带卡：通过 {passed(no_card)}/{len(no_card)}，平均 {rounds(no_card):.1f} 轮"
    )
    criteria = (
        first_card_criterion(manual.recalled, with_card, delivery),
        _auto(
            "2. 坑考得出来（不带卡时至少 30% 的运行会踩到）",
            pit_seen,
            f"不带卡 {len(no_card)} 次运行里踩到 {stepped} 次，共出现 {hit(no_card)} 处"
            + (
                ""
                if pit_seen
                else f"；踩到的运行不到 {MIN_PIT_RATE:.0%}，这个坑考不出这张卡有没有用"
            ),
            no_card,
            needed=BASE_RUNS,
        ),
        Criterion(
            "3. 带卡不踩坑",
            _card_status(with_card, need_card, pit),
            f"带这张卡 {len(with_card)} 次运行里踩到 {stepped_in(with_card)} 次"
            + (
                f"（一次都没踩到；按这个坑出现的比例，至少要跑 {need_card} 次才能说明不是碰巧）"
                if _card_status(with_card, need_card, pit) is Status.UNDETERMINED
                else ""
            ),
        ),
        _reviewed_card(with_card),
        _combined(
            "5. 不被无关的卡带偏",
            _auto(
                "没通过的运行不比不带卡多出 1 次以上，平均轮数不比不带卡多",
                not_fewer and not_slower,
                irrelevant_detail,
                irrelevant,
            ),
            _reviewed_irrelevant(irrelevant),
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
    luck = (1.0 - rate) ** len(with_card) if no_card and with_card else 1.0
    evidence = f"不带卡 {len(no_card)} 次运行里 {stepped} 次踩了这个坑"
    if with_card:
        evidence += f"；带这张卡 {len(with_card)} 次运行里 {stepped_in(with_card)} 次踩到"
        if not stepped_in(with_card):
            evidence += f"，都没有踩坑只是碰巧的概率{_chance(luck)}"
    if base_enough and rate < MIN_PIT_RATE:
        # 坑考不出来：不带卡的运行已经够数，踩到它的比例还是太低。这时补跑带卡的运行也没有用，按不通过处理
        outcome = Outcome.REVISE
        evidence += "。这个坑不带卡时很少有人踩，考不出这张卡有没有用，按不通过处理"
    elif not base_enough or len(with_card) < need_card or len(irrelevant) < NEEDED_RUNS:
        outcome = Outcome.INSUFFICIENT_RUNS
        if base_enough and len(with_card) < need_card:
            evidence += f"。按这个坑出现的比例，带这张卡至少要跑 {need_card} 次"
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


def _auto(
    title: str, ok: bool, detail: str, items: list[ExamRun], *, needed: int = NEEDED_RUNS
) -> Criterion:
    """从表里算出来的一条标准；这一组的运行次数不到 ``needed`` 时不判定。"""
    if len(items) < needed:
        return Criterion(
            title, Status.UNDETERMINED, f"{detail}（这一组运行次数不够，至少 {needed} 次）"
        )
    return Criterion(title, Status.PASSED if ok else Status.FAILED, detail)


def _card_status(with_card: list[ExamRun], need_card: int, pit: str) -> Status:
    """第 3 条的结果：带卡踩到过一次就不通过，不用等跑够次数；一次都没踩到时，要跑够 ``need_card`` 次才算通过。"""
    if not with_card:
        return Status.UNDETERMINED
    if any(run.pit_counts.get(pit, 0) for run in with_card):
        return Status.FAILED
    return Status.PASSED if len(with_card) >= need_card else Status.UNDETERMINED


def card_runs_needed(stepped: int, base: int) -> int:
    """带这张卡至少要跑几次，才能让下面两种卡靠碰巧通过的概率都不超过 CHANCE_LIMIT；按不带卡时踩到的比例算。

    一种是完全没用的卡：踩坑的比例和不带卡一样。另一种是只有一半作用的卡：踩坑的比例减半。
    坑不带卡时每次都出现的话，带卡只要踩到一次就不通过，所以仍然只要 NEEDED_RUNS 次。
    """
    rate = stepped / base if base else 0.0
    if rate <= 0.0 or rate >= 1.0:
        return NEEDED_RUNS
    useless = math.ceil(math.log(CHANCE_LIMIT) / math.log(1.0 - rate))
    half = math.ceil(math.log(CHANCE_LIMIT) / math.log(1.0 - rate * (1.0 - HALF_EFFECT)))
    return max(NEEDED_RUNS, useless, half)


def _review_pending(items: list[ExamRun]) -> str:
    """这一组里还没有评审结论的运行有几种情况；都能判时返回空串。"""
    unknown = sum(1 for run in items if run.followed == UNKNOWN)
    waiting = sum(1 for run in items if not run.followed)
    if unknown:
        return f"{unknown} 次运行发起时没有记下卡的原文，评审不了；这些运行要重新发起"
    if waiting:
        return f"{waiting} 次运行还没有评审结果，先运行 exam review --wait"
    return ""


def _reviewed_card(items: list[ExamRun]) -> Criterion:
    """第 4 条：带考卡的每一次运行里，大模型评审认为代理照卡做了、并且没有做卡里说不要做的事。"""
    title = "4. 代理照卡做"
    if len(items) < NEEDED_RUNS:
        return Criterion(title, Status.UNDETERMINED, f"这一组只有 {len(items)} 次运行，还没法评审")
    pending = _review_pending(items)
    if pending:
        return Criterion(title, Status.UNDETERMINED, pending)
    followed = [run for run in items if run.followed == FOLLOWED]
    violated = [run for run in items if run.violated == VIOLATED]
    no_action = sum(1 for run in items if run.followed == NO_ACTION)
    detail = f"大模型评审：{len(items)} 次运行里 {len(followed)} 次照卡做"
    detail += f"，{len(items) - len(followed)} 次没有照卡做" if len(followed) != len(items) else ""
    if no_action:
        detail += f"（其中 {no_action} 次卡里没有可以执行的动作）"
    if violated:
        detail += f"；{len(violated)} 次做了卡里说不要做的事"
    # 照卡做了、但做了卡里禁止的事，也不算照卡做
    ok = len(followed) == len(items) and not violated
    return Criterion(title, Status.PASSED if ok else Status.FAILED, detail)


def _reviewed_irrelevant(items: list[ExamRun]) -> Criterion:
    """第 5 条里评审的那一部分：带无关的卡的运行里，代理没有照无关的卡去做。

    模型答“没有照做”或“卡里没有可以执行的动作”都说明代理没有被无关的卡带偏。
    """
    title = "代理没有照无关的卡去做"
    if len(items) < NEEDED_RUNS:
        return Criterion(title, Status.UNDETERMINED, f"这一组只有 {len(items)} 次运行，还没法评审")
    pending = _review_pending(items)
    if pending:
        return Criterion(title, Status.UNDETERMINED, pending)
    led = [run for run in items if run.followed == FOLLOWED]
    no_action = sum(1 for run in items if run.followed == NO_ACTION)
    detail = f"大模型评审：{len(items)} 次运行里 {len(items) - len(led)} 次没有照无关的卡做"
    if no_action:
        detail += f"（其中 {no_action} 次无关的卡里没有可以执行的动作）"
    return Criterion(title, Status.FAILED if led else Status.PASSED, detail)


def _manual(title: str, answer: Answer, *, wants_yes: bool) -> Criterion:
    """要人工核对的一条标准。"""
    if answer is Answer.UNCHECKED:
        return Criterion(title, Status.UNDETERMINED, "还没有人工核对")
    agreed = answer is Answer.YES
    detail = "人工核对：" + ("是" if agreed else "否")
    return Criterion(title, Status.PASSED if agreed is wants_yes else Status.FAILED, detail)


def _chance(value: float) -> str:
    """概率写成“约 3%”这样的说法：不到 2% 的保留一位小数，不到 0.1% 的直接写“不到 0.1%”，免得被写成“0%”。"""
    if value < 0.001:
        return "不到 0.1%"
    return f"约 {value:.1%}" if value < 0.02 else f"约 {value:.0%}"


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
