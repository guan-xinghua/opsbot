# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License ("License");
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

一张按报错召回的卡，在代理踩到它写的那个坑时，要能被经验服务找出来、送到代理手里。考场核对这件事的
办法是把经验服务请来自己回答：

1. ``card_note.published_note``：这张卡发布到卡库以后是什么样子（一条笔记）；
2. ``run_reader.failed_calls``：不带卡的运行里，坑出现过的每一次失败的工具调用，按插件上报给经验服务时的样子；
3. ``replay.ReplayHost``：起一个只带这一张卡的经验服务，把每一次失败发给它、问它要卡，记下它的回答。

每一次失败经验服务都把这张卡送了出来，这一项才通过。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from workflow_controller.exam.card_note import CardNote, library_note, published_note
from workflow_controller.exam.criteria import Criterion, Status
from workflow_controller.exam.model import Condition
from workflow_controller.exam.replay import Answer, ReplayHost, ReplayUnavailableError
from workflow_controller.exam.review import lane_spec_for
from workflow_controller.exam.run_reader import FailedCall, RunReader

if TYPE_CHECKING:
    from collections.abc import Sequence

    from workflow_controller.exam.model import ExamRun
    from workflow_controller.exam.spec import ExamSpec, PitSpec

TITLE = "自己的坑能召回自己"
# 卡里没有写出报错的原文时，附在依据后面的提醒
NO_ERROR_TEXT = "卡里“会遇到什么”这一项没有在反引号里写出报错的原文，经验服务认不出它说的是什么报错"


@dataclass(frozen=True)
class Moment:
    """坑出现时的一次失败，和经验服务对它的回答。"""

    call: FailedCall
    answer: Answer

    @property
    def recalled(self) -> bool:
        return self.answer.pushed


@dataclass(frozen=True)
class RecallCheck:
    """一张卡在一次核对里的结果。"""

    # 这张卡发布后的样子
    note: CardNote
    moments: tuple[Moment, ...]
    # 会话记录已经找不到、没法问的运行
    unreadable: tuple[str, ...]
    # 坑出现了、但不是在一次失败的工具调用里（代理说的话、验证结论、没失败的命令输出）：经验服务收不到
    unreported: int

    def criterion(self) -> Criterion:
        """第 1 条里“自己的坑能召回自己”这一部分。"""
        if self.unreadable:
            return Criterion(
                TITLE,
                Status.UNDETERMINED,
                f"不带卡时踩到这个坑的运行里有 {len(self.unreadable)} 次的会话记录找不到了，没法问经验服务",
            )
        if not self.moments:
            if self.unreported:
                return Criterion(
                    TITLE,
                    Status.FAILED,
                    f"坑出现了 {self.unreported} 处，但没有一处是一次失败的工具调用，经验服务收不到这些失败，"
                    "按报错召回不了这张卡（这样的卡应当按“节点开始时推送”来用）",
                )
            return Criterion(
                TITLE,
                Status.UNDETERMINED,
                "不带卡的运行里这个坑还没有出现，没有可以问经验服务的失败",
            )
        unasked = [moment for moment in self.moments if moment.answer.failed]
        if unasked:
            return Criterion(TITLE, Status.UNDETERMINED, unasked[0].answer.said)
        missed = [moment for moment in self.moments if not moment.recalled]
        detail = (
            f"不带卡时这个坑出现过 {len(self.moments)} 次失败，"
            f"{len(self.moments) - len(missed)} 次经验服务把这张卡送了出来"
        )
        if self.unreported:
            detail += f"（另有 {self.unreported} 处不是失败的工具调用，经验服务收不到）"
        if missed:
            detail += "；没送出来的原因：" + "；".join(
                sorted({moment.answer.said for moment in missed})
            )
            if not self.note.errors:
                detail += "。" + NO_ERROR_TEXT
            return Criterion(TITLE, Status.FAILED, detail)
        return Criterion(TITLE, Status.PASSED, detail)

    def evidence(self) -> list[str]:
        """每一次失败的回答，一行一次；第一行是这张卡发布后的样子。"""
        lines = [
            f"这张卡发布后的标题：{self.note.title or '（没有二级标题）'}",
            "卡里“会遇到什么”在反引号里写的："
            + ("、".join(f"「{line}」" for line in self.note.errors) or "没有")
            if not self.note.from_library
            else "用的是库里的记录：经验服务按这条记录自己认报错",
        ]
        for moment in self.moments:
            call = moment.call
            said = "送出了这张卡" if moment.recalled else f"没有送出：{moment.answer.said}"
            lines.append(
                f"  {call.role}  {call.tool}  命令：{call.command[:80] or '—'}  "
                f"经验服务的回答：{said}（{moment.answer.outcome or '—'}）"
            )
        return lines


def check_recall(
    spec: ExamSpec,
    runs: Sequence[ExamRun],
    card: str,
    card_name: str,
    pit: PitSpec,
    state_version: str,
    pin: dict[str, Any] | None = None,
) -> RecallCheck:
    """用自己的坑核对一张卡：不带卡的运行里，坑出现过的每一次失败，经验服务会不会把这张卡送出来。

    ``pin`` 是库里的记录（卡库发布清单里的那条）：给了它，就把它本身交给经验服务，不从 ``card``（代理收到的
    文字）里按四项式去找报错。``spec.replay`` 没有配置时抛 ``ReplayUnavailableError``。
    """
    note = library_note(pin) if pin is not None else published_note(card)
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
    calls = [
        call
        for run in sorted(stepped, key=lambda item: (item.started_at, item.run_id))
        for call in found.get(run.run_id, ())
    ]
    if not calls:
        return RecallCheck(
            note,
            (),
            tuple(run.run_id for run in stepped if run.run_id not in found),
            sum(run.pit_counts.get(pit.name, 0) for run in stepped),
        )
    if spec.replay is None:
        raise ReplayUnavailableError(
            "考场定义里没有写 replay.python（装着经验服务 CrowdMemory 的 Python），起不了重放用的经验服务"
        )
    with ReplayHost(spec.replay.python, spec.scratch_dir) as host:
        host.start([pin] if pin is not None else [note.pin(card_name)])
        answers = host.ask([call.observation for call in calls])
    return RecallCheck(
        note=note,
        moments=tuple(Moment(call, answer) for call, answer in zip(calls, answers, strict=True)),
        unreadable=tuple(run.run_id for run in stepped if run.run_id not in found),
        unreported=sum(run.pit_counts.get(pit.name, 0) for run in stepped) - len(calls),
    )
