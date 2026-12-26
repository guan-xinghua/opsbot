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

"""一张写好的卡，发布到卡库以后是一条什么样的记录。

卡（Markdown）本身不会被经验服务读到。发布的时候它先变成一条笔记，笔记再变成卡库里的记录；经验服务
找卡时读的是记录里的标题和“现象”（``what``），按报错找卡的签名就是从这两处算出来的。所以考场要问
“这张卡发布以后能不能召回自己”，交给重放服务的不能是卡的原文，得是这条笔记。

卡和笔记的对应：

- 标题：卡的第一个二级标题；
- 现象（``what``）：“会遇到什么”（写成“会出现什么”也算）这一项。这一项里写在反引号里的每一句，先单列在
  ``报错：`` 下面，一行一句，后面再跟着这一项原来的文字。经验服务只认两种写法里的报错：标题里 ``→``
  前面的部分，和正文里 ``报错`` 后面的内容；夹在一句话中间的报错它认不出来；
- 原因（``why``）：“什么时候用”和“不适用”；
- 做法（``learned``）：“怎么做”和“怎么确认”。

签名怎么算、这张卡算不算命中，都不在这里：那是经验服务（CrowdMemory）的事，由重放服务按发布时的规则
自己算（``replay.py``）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# 考场里这张卡所在的项目名；重放服务只找同一个项目里的记录
PROJECT = "exam"
# 这张卡在重放服务里的记录号：考场靠它认出送出来的是不是这张卡
RECORD_REF = "exam-card"

HEADING = re.compile(r"^##\s+(?P<title>.+?)\s*$", re.M)
SECTION = re.compile(
    r"^\s*[-*]\s*(?P<name>什么时候用|会(?:遇到|出现)什么|怎么做|怎么确认|不适用)[:：]\s*(?P<rest>.*)$",
    re.M,
)
CODE_SPAN = re.compile(r"`([^`\n]+)`")


@dataclass(frozen=True)
class CardNote:
    """一张卡发布后的样子：一条笔记，加上考场单独要用的几样。"""

    title: str
    what: str
    why: str
    where: str
    learned: str
    # 卡里“会遇到什么”这一项里写在反引号里的每一句（报错、路径、命令都可能有；哪些算报错由经验服务判断）
    errors: tuple[str, ...]
    # 卡里找不到“会遇到什么”这一项
    no_symptom: bool
    # 这一条来自库里的记录（卡库发布清单里的样子），不是从一张四项式的卡读出来的
    from_library: bool = False

    def pin(self, card: str) -> dict[str, Any]:
        """交给重放服务的那一条：一张发布后的卡，记录号固定，签名由重放服务按发布规则算。"""
        return {
            "record_ref": RECORD_REF,
            "topic_key": f"{PROJECT}/{card}",
            "project": PROJECT,
            "published": True,
            "note": {
                "title": self.title,
                "type": "bugfix",
                "scope": "project",
                "phase": "session",
                "what": self.what,
                "why": self.why,
                "where": self.where,
                "learned": self.learned,
            },
        }


def published_note(card: str) -> CardNote:
    """把一张卡写成它发布后的样子。"""
    heading = HEADING.search(card)
    sections = _sections(card)
    symptom = sections.get("会") or ""
    errors = tuple(span.strip() for span in CODE_SPAN.findall(symptom) if span.strip())
    # 报错先单列出来，经验服务才认得出；这一项原来的文字跟在后面，卡上写的话不丢
    what = "报错：\n" + "\n".join([*errors, symptom]) if errors else symptom
    return CardNote(
        title=heading.group("title").strip() if heading else "",
        what=what.strip(),
        why=_joined(sections, "什么时候用", "不适用"),
        where="",
        learned=_joined(sections, "怎么做", "怎么确认"),
        errors=errors,
        no_symptom=not sections.get("会"),
    )


def library_note(pin: dict[str, Any]) -> CardNote:
    """库里的记录（卡库发布清单里一条）发布后的样子：直接拿它的各项，不再从四项式的卡里找。

    库里的卡到代理手里时已经被经验服务整理过，不再是四项式的写法；按四项式去读，读不到“会遇到什么”，
    经验服务就认不出它的报错。所以核对“自己的坑能不能召回自己”时，交给经验服务的就是这条记录本身。
    """
    note = pin.get("note") if isinstance(pin.get("note"), dict) else {}
    what = str(note.get("what") or "").strip()
    return CardNote(
        title=str(note.get("title") or "").strip(),
        what=what,
        why=str(note.get("why") or "").strip(),
        where=str(note.get("where") or "").strip(),
        learned=str(note.get("learned") or "").strip(),
        errors=(),
        no_symptom=not what,
        from_library=True,
    )


def _joined(sections: dict[str, str], *names: str) -> str:
    return "\n".join(f"{name}：{sections[name]}" for name in names if sections.get(name))


def _sections(card: str) -> dict[str, str]:
    """卡里各个小节的文字：小节名 → 这一项本身加上它后面缩进的几行。

    “会遇到什么”和“会出现什么”都记在 ``会`` 下面。
    """
    sections: dict[str, str] = {}
    lines = card.splitlines()
    index = 0
    while index < len(lines):
        match = SECTION.match(lines[index])
        if match is None:
            index += 1
            continue
        text = [match.group("rest")]
        index += 1
        while (
            index < len(lines)
            and lines[index][:1] in (" ", "\t")
            and lines[index].strip()
            and SECTION.match(lines[index]) is None
        ):
            text.append(lines[index].strip())
            index += 1
        name = "会" if match.group("name").startswith("会") else match.group("name")
        sections[name] = " ".join(part for part in text if part).strip()
    return sections
