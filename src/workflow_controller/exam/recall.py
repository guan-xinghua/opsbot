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

"""按报错召回的核对：自己的坑能不能召回自己。

经验服务拿到一次失败的工具输出后，从输出里挑出报错行、算出签名，再找签名相同的卡。所以一张按报错
召回的卡要过这一关，只需要两件事对得上：卡上写的报错能算出签名；坑出现时那些失败的输出，挑出来的
报错行里有签名和它相同的。

考场不启动经验服务，直接用它公开的规则代码（``crowdmemory_contracts.signature``）离线对一遍。经验服务
按报错找卡有两条路，考场都算：失败输出的报错行和卡上写的某一句签名相同；或者两边的开头相近
（``error_affinity``）。

1. ``stated_lines``：卡上“会遇到什么”里写的每一句报错，摆成规则认的写法（标题“报错 → 做法”）后算出的报错行；
2. ``failed_calls``（``run_reader``）：不带卡的运行里，坑出现过的每一次失败的工具调用，按插件上报的样子；
3. ``SignatureRules.recalls``：一次失败能不能按报错找到这张卡，口径同经验服务挑卡时的做法。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from workflow_controller.exam.criteria import Criterion, Status
from workflow_controller.exam.model import Condition
from workflow_controller.exam.review import lane_spec_for
from workflow_controller.exam.run_reader import FailedCall, RunReader

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from types import ModuleType

    from workflow_controller.exam.model import ExamRun
    from workflow_controller.exam.spec import ExamSpec, PitSpec

# 卡里写“会遇到什么”的那一项（有的卡写成“会出现什么”）
MEETS = re.compile(r"^\s*[-*]\s*会(?:遇到|出现)什么[:：]\s*(?P<rest>.*)$", re.M)
ITEM = re.compile(r"^\s*(?:[-*]|\d+[.、)])\s+")
CODE_SPAN = re.compile(r"`([^`\n]+)`")
HEADING = re.compile(r"^##\s+(?P<title>.+?)\s*$", re.M)
# 一次失败按报错找到这张卡的两条路
BY_SIGNATURE = "签名相同"
BY_AFFINITY = "开头相近"
# 一次失败找不到这张卡时的几种原因
NO_LINE = "输出里挑不出报错行"
DIFFERENT_LINE = "输出里的报错行和卡上写的不一样，开头也不相近（输出里是「{line}」）"
DIFFERENT_DETAIL = "报错行对上了，但卡上写的和这次失败提到的文件或数字不一样（输出里是「{line}」）"
TIMEOUT_UNSPECIFIED = (
    "报错行说的是命令超时，卡里没有写明是哪一种命令超时（写法：“运行下面的命令失败：…”）"
)
# 卡上没有能算签名的报错时，每一次失败都对不上
UNSTATED = "卡上没有能算出签名的报错"


class RulesUnavailableError(RuntimeError):
    """考场命令的运行环境里没有经验服务的规则代码。"""


class SignatureRules:
    """经验服务认报错用的规则；考场只通过这一个口使用它。"""

    def __init__(self, signature: ModuleType) -> None:
        self._signature = signature

    @property
    def algorithm(self) -> str:
        """规则的名字和版本。"""
        return "、".join(
            (
                self._signature.ALGORITHM_ID,
                self._signature.ERROR_LINE_ALGORITHM_ID,
                self._signature.AFFINITY_ALGORITHM_ID,
            )
        )

    def stated_lines(self, title: str | None, texts: Iterable[str] = ()) -> list[str]:
        """一张卡用文字写出来的报错行（规则认不出的句子不算）。"""
        return list(self._signature.stated_error_lines(title, texts))

    def failure_lines(self, tail: str) -> list[str]:
        """一次失败的输出里，规则挑出来的报错行，最要紧的在前面。"""
        return list(self._signature.select_error_lines(tail))

    def signature(self, line: str) -> str | None:
        """一行报错的签名。"""
        return self._signature.error_signature(line)

    def affinity(self, failure_line: str, stated_line: str) -> bool:
        """失败的报错行和卡上写的一句报错开头是不是相近。"""
        return bool(self._signature.error_affinity(failure_line, stated_line))

    def recalls(
        self, lines: Sequence[str], stated: Sequence[str], command: str, card_texts: list[str]
    ) -> Match:
        """一次失败能不能按报错找到这张卡；不能时 ``reason`` 说明原因。

        口径同经验服务挑卡的两条路。签名：输出的报错行里要有一行，签名和卡上写的某一句相同；这一行提到
        具体文件或数字时，卡上那一句也要提到同样的；这一行说的是命令超时时，卡里要写明是哪一种命令
        超时。开头相近：输出的报错行和卡上写的某一句开头相同（比较哪几句时同样只看提到同样文件、数字的）。
        """
        detail_of = self._signature.error_detail
        if not lines:
            return Match("", NO_LINE)
        for line in lines:
            signature = self.signature(line)
            same = [item for item in stated if signature and self.signature(item) == signature]
            if same:
                detail = detail_of(line)
                if detail is not None and not any(detail_of(item) == detail for item in same):
                    return Match("", DIFFERENT_DETAIL.format(line=line))
                if self._signature.TIMEOUT_LINE.search(line) and not self._signature.timeout_agrees(
                    command, card_texts
                ):
                    return Match("", TIMEOUT_UNSPECIFIED)
                return Match(BY_SIGNATURE, "")
        for line in lines:
            detail = detail_of(line)
            about = [item for item in stated if detail is None or detail_of(item) == detail]
            if any(self.affinity(line, item) for item in about):
                return Match(BY_AFFINITY, "")
        return Match("", DIFFERENT_LINE.format(line=lines[0]))


def load_rules() -> SignatureRules:
    """取出经验服务的规则代码；运行环境里没有时报 ``RulesUnavailableError``。"""
    try:
        from crowdmemory_contracts import signature
    except ImportError as error:
        raise RulesUnavailableError(
            "考场命令的运行环境里没有经验服务的规则代码（Python 包 crowdmemory-contracts），"
            "核对不了“自己的坑能不能召回自己”"
        ) from error
    return SignatureRules(signature)


@dataclass(frozen=True)
class Match:
    """一次失败按报错找一张卡的结果：走的是哪条路（找不到时是空串），找不到的原因。"""

    route: str
    reason: str


@dataclass(frozen=True)
class Moment:
    """坑出现时的一次失败，和对出来的结果。"""

    call: FailedCall
    # 规则从这次失败的输出里挑出的报错行
    lines: tuple[str, ...]
    match: Match

    @property
    def recalled(self) -> bool:
        return bool(self.match.route)


@dataclass(frozen=True)
class RecallCheck:
    """一张卡在一次核对里的结果。"""

    # 卡上写的、规则认出来的报错行
    stated: tuple[str, ...]
    # 卡上写不出能算签名的报错时的原因
    unstated: str
    moments: tuple[Moment, ...]
    # 会话记录已经找不到、没法对的运行
    unreadable: tuple[str, ...]
    # 坑出现了、但不是在一次失败的工具调用里（代理说的话、验证结论、没失败的命令输出）：经验服务收不到
    unreported: int
    algorithm: str

    def criterion(self) -> Criterion:
        """第 1 条里“自己的坑能召回自己”这一部分。"""
        title = "自己的坑能召回自己"
        if self.unstated:
            return Criterion(title, Status.FAILED, self.unstated)
        if self.unreadable:
            return Criterion(
                title,
                Status.UNDETERMINED,
                f"不带卡时踩到这个坑的运行里有 {len(self.unreadable)} 次的会话记录找不到了，没法对",
            )
        if not self.moments:
            if self.unreported:
                return Criterion(
                    title,
                    Status.FAILED,
                    f"坑出现了 {self.unreported} 处，但没有一处是一次失败的工具调用，经验服务收不到这些失败，"
                    "按报错召回不了这张卡（这样的卡应当按“节点开始时推送”来用）",
                )
            return Criterion(
                title, Status.UNDETERMINED, "不带卡的运行里这个坑还没有出现，没有可以对的失败"
            )
        missed = [moment for moment in self.moments if not moment.recalled]
        affine = sum(1 for moment in self.moments if moment.match.route == BY_AFFINITY)
        detail = (
            f"不带卡时这个坑出现过 {len(self.moments)} 次失败，"
            f"{len(self.moments) - len(missed)} 次能按报错找到这张卡"
        )
        if affine:
            detail += f"（其中 {affine} 次是报错开头相近，签名并不相同）"
        if self.unreported:
            detail += f"（另有 {self.unreported} 处不是失败的工具调用，经验服务收不到）"
        if missed:
            detail += "；找不到的原因：" + "；".join(sorted({item.match.reason for item in missed}))
            return Criterion(title, Status.FAILED, detail)
        return Criterion(title, Status.PASSED, detail + f"（规则：{self.algorithm}）")

    def evidence(self) -> list[str]:
        """每一次失败的核对结果，一行一次。"""
        lines = ["卡上写的报错（规则认出来的）：" + ("、".join(self.stated) or "没有")]
        for moment in self.moments:
            call = moment.call
            picked = "、".join(f"「{line}」" for line in moment.lines) or "挑不出报错行"
            outcome = (
                f"能找到（{moment.match.route}）"
                if moment.recalled
                else f"找不到：{moment.match.reason}"
            )
            lines.append(
                f"  {call.role}  {call.tool}  命令：{call.command[:80] or '—'}  输出里的报错行：{picked}  {outcome}"
            )
        return lines


def stated_errors(card: str, rules: SignatureRules) -> tuple[tuple[str, ...], str]:
    """卡上“会遇到什么”里写的报错，摆成规则认的写法后算出的报错行；算不出时第二项说明原因。

    考场按“上传时标题写成‘报错 → 做法’”来算：标题里“→”前面是报错，后面是卡的做法（第一个二级标题）。
    """
    heading = HEADING.search(card)
    how = heading.group("title").strip() if heading else ""
    candidates = [span.strip() for item in _meets_items(card) for span in CODE_SPAN.findall(item)]
    if not candidates:
        return (), "卡里没有写“会遇到什么”，或者里面没有写出报错的原文，按报错召回不了这张卡"
    stated: list[str] = []
    for candidate in candidates:
        for line in rules.stated_lines(f"{candidate} → {how}" if how else candidate):
            if line not in stated:
                stated.append(line)
    if not stated:
        return (), "卡上写的报错，经验服务的规则认不出是报错（算不出签名），按报错召回不了这张卡"
    return tuple(stated), ""


def check_recall(
    spec: ExamSpec,
    rules: SignatureRules,
    runs: Sequence[ExamRun],
    card: str,
    pit: PitSpec,
    state_version: str,
) -> RecallCheck:
    """用自己的坑核对一张卡：不带卡的运行里，坑出现过的每一次失败，能不能按报错召回它。"""
    stated, unstated = stated_errors(card, rules)
    stepped = [
        run
        for run in runs
        if run.condition is Condition.NO_CARD and run.pit_counts.get(pit.name, 0)
    ]
    # 每条线上的运行一起读：读一次要拷一整份会话记录
    by_lane: dict[str, list[str]] = {}
    for run in stepped:
        by_lane.setdefault(run.lane, []).append(run.run_id)
    found: dict[str, list[FailedCall]] = {}
    for lane, run_ids in by_lane.items():
        lane_spec = lane_spec_for(spec, lane)
        if lane_spec is not None:
            found.update(
                RunReader(spec, lane_spec, state_version).failed_calls(run_ids, pit.pattern)
            )
    moments = []
    for run in sorted(stepped, key=lambda item: (item.started_at, item.run_id)):
        for call in found.get(run.run_id, ()):
            lines = tuple(rules.failure_lines(call.tail))
            match = (
                rules.recalls(lines, stated, call.command, [card])
                if stated
                else Match("", UNSTATED)
            )
            moments.append(Moment(call, lines, match))
    return RecallCheck(
        stated=stated,
        unstated=unstated,
        moments=tuple(moments),
        unreadable=tuple(run.run_id for run in stepped if run.run_id not in found),
        unreported=sum(run.pit_counts.get(pit.name, 0) for run in stepped) - len(moments),
        algorithm=rules.algorithm,
    )


def _meets_items(card: str) -> list[str]:
    """卡里“会遇到什么”各项的文字：这一项本身，和它后面缩进的几行。"""
    items: list[str] = []
    lines = card.splitlines()
    index = 0
    while index < len(lines):
        match = MEETS.match(lines[index])
        if match is None:
            index += 1
            continue
        text = [match.group("rest")]
        index += 1
        while index < len(lines) and lines[index][:1] in (" ", "\t") and lines[index].strip():
            text.append(lines[index].strip())
            index += 1
        items.append(" ".join(text))
    return items
