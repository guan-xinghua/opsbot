# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""考场里的一张卡：它来自哪个步骤、讲的是哪个报错、代理收到的是什么、交给经验服务的是哪条记录。

考场只认一种卡（``ExamCard``），不管它是刚产出的候选卡，还是卡库里已经发布的卡：

- 候选卡是四项式的 Markdown（二级标题是“报错 → 结果”，下面是“什么时候用、会遇到什么、怎么做、怎么确认”），
  由产出它的那一方说明它来自哪个步骤；
- 库里的卡是卡库发布目录里的一条记录（``metadata.json`` 加 ``content.md``），来源步骤记在记录里。

卡上的报错就是考场里的坑（``Pit``）：考场拿它去数带卡、不带卡时各出现多少次，也拿它挑出“坑出现时的失败”去问
经验服务。报错写得认不出来（太短、不像报错）的卡没有坑，考场考不了它。

卡本身经验服务读不到。发布时卡先变成一条笔记，笔记再变成卡库里的记录；经验服务找卡时读的是记录里的标题和
“现象”（``what``）。所以考场问经验服务时，交给它的是这条记录（``ExamCard.pin``），不是卡的原文。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

# 考场里候选卡所在的项目名；重放服务按项目找记录
CANDIDATE_PROJECT = "exam"
# 候选卡在重放服务里的记录号：考场靠它认出送出来的是不是这张卡
CANDIDATE_RECORD_REF = "exam-card"
# 卡库里的记录所在的项目名（卡库发布时写死的）
LIBRARY_PROJECT = "work"

# 卡的二级标题
HEADING = re.compile(r"^##\s+(?P<title>.+?)\s*$", re.M)
# 卡的四个小节
SECTION = re.compile(
    r"^\s*[-*]\s*(?P<name>什么时候用|会(?:遇到|出现)什么|怎么做|怎么确认|不适用)[:：]\s*(?P<rest>.*)$",
    re.M,
)
CODE_SPAN = re.compile(r"`([^`\n]+)`")
# 一句话像不像报错
LOOKS_LIKE_ERROR = re.compile(
    r"Error|Exception|No such file|not found|failed|Failed|Traceback|cannot|Can't|denied|timed? ?out|expected",
    re.I,
)
# 卡库记录“现象”里单列出来的报错：一行一句
REPORTED_ERROR = re.compile(r"^报错[：:]\s*(.+)$", re.M)
# 卡库记录里写着来源步骤的地方：“（节点 `xxx`）”
NODE = re.compile(r"（节点 `([^`]+)`")
# 一句报错至少要有这么多字，才算写得出来
MIN_ERROR_LENGTH = 12

_NUMBER = re.compile(r"0x[0-9a-fA-F]+|\d+")
_ESCAPED_SPACE = re.compile(r"(\\ |\\\t)+")


@dataclass(frozen=True)
class Pit:
    """一个坑：名字，以及在工具输出和验证结论里搜它的正则。"""

    name: str
    pattern: str

    @classmethod
    def from_errors(cls, name: str, errors: tuple[str, ...]) -> Pit | None:
        """一张卡写的报错就是这个卡的坑：报错里任何一句在输出里出现，都算踩到。写不出能认的报错时没有坑。"""
        lines = tuple(dict.fromkeys(error.strip() for error in errors if is_error_line(error)))
        if not lines:
            return None
        return cls(name, "|".join(error_pattern(line) for line in lines))


def file_stem(name: str) -> str:
    """拿卡名当文件名时的写法：去掉路径里不能有的字符，最长 80 个字。"""
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" ._")
    stem = stem[:80].rstrip(" ._")
    return stem if stem.strip("_") else "card"


def first_error(text: str) -> str:
    """一段话里第一句报错：从报错的开头起，到句末的标点为止。"""
    found = LOOKS_LIKE_ERROR.search(text)
    start = text.rfind(" ", 0, found.start()) + 1 if found else 0
    rest = text[start:]
    end = re.search(r"[。；;，]", rest)
    return (rest[: end.start()] if end else rest).strip()


def is_error_line(text: str) -> bool:
    """一句话是不是一句写得出来的报错：够长，而且像报错。"""
    stripped = text.strip()
    return len(stripped) >= MIN_ERROR_LENGTH and bool(LOOKS_LIKE_ERROR.search(stripped))


def error_pattern(line: str) -> str:
    """把一句报错变成能在工具输出里搜到它的正则。

    报错里的数字、十六进制数（行号、列号、地址、大小）每次都可能不一样，搜的时候不认具体是多少；
    空白的长短也不认。其余的字原样搜。
    """
    escaped = re.escape(line.strip())
    escaped = _NUMBER.sub(
        lambda match: "0x[0-9a-fA-F]+" if match.group(0)[:2].lower() == "0x" else r"\d+", escaped
    )
    return _ESCAPED_SPACE.sub(r"\\s+", escaped)


@dataclass(frozen=True)
class CardRecord:
    """卡库发布目录里的一条记录：一张已经发布的卡。"""

    card_id: str
    title: str
    # 现象：运行了什么、出了什么错
    what: str
    # 不适用条件
    why: str
    # 来自哪次运行的哪个步骤
    where: str
    # 已通过的做法和验证标准
    learned: str
    # 来源步骤
    node: str
    signatures: tuple[str, ...] = ()
    symbols: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExamCard:
    """考场里的一张卡。"""

    name: str
    node: str
    title: str
    # 卡上写的报错，一行一句
    errors: tuple[str, ...]
    # 代理在节点开始时收到的文字
    text: str
    # 交给经验服务的记录（这张卡发布后的样子）
    pin: dict[str, Any]
    # 坑：卡上的报错；没有能认的报错时为 None
    pit: Pit | None
    # 库里的卡带卡考前，经验服务送出的文字是不是已经拿到了
    delivered: bool = True

    @property
    def examinable(self) -> bool:
        """这张卡能不能进考场：写得出报错才有坑可考。"""
        return self.pit is not None

    def with_text(self, text: str) -> ExamCard:
        """同一张卡，换成代理实际收到的文字。"""
        return replace(self, text=text, delivered=True)

    @classmethod
    def candidate(cls, text: str, node: str, name: str | None = None) -> ExamCard:
        """一张刚产出的候选卡（四项式的 Markdown）；``node`` 是产出它的步骤。

        代理收到的就是卡的原文。交给经验服务的是它发布后的样子（``published_pin``）。
        """
        title, errors, what, why, learned = _sections_of(text)
        return cls(
            name=name or title or "候选卡",
            node=node,
            title=title,
            errors=errors,
            text=text,
            pin=published_pin(name or title or "候选卡", title, what, why, learned),
            pit=Pit.from_errors(name or title or "候选卡", errors),
        )

    @classmethod
    def from_record(cls, record: CardRecord) -> ExamCard:
        """一张卡库里已经发布的卡。

        代理收到的文字由经验服务送出，问过经验服务才拿得到（``text`` 先空着，见 ``pipeline.ask_service``）。
        """
        errors = (*REPORTED_ERROR.findall(record.what), *_title_error(record.title))
        if not errors:
            # 记录里没有单列报错时，现象里像报错的第一句就是它写的报错
            errors = tuple(line for line in record.what.splitlines() if is_error_line(line))[:1]
        name = record.card_id
        return cls(
            name=name,
            node=record.node,
            title=record.title,
            errors=tuple(errors),
            text="",
            pin=library_pin(record),
            pit=Pit.from_errors(name, tuple(errors)),
            delivered=False,
        )


def _title_error(title: str) -> list[str]:
    """卡库记录的标题：“报错 → 结果”，箭头前面是报错。"""
    head = title.split(" → ", 1)[0].strip() if " → " in title else ""
    return [head] if head else []


def _sections_of(text: str) -> tuple[str, tuple[str, ...], str, str, str]:
    """四项式的卡：标题、写在反引号里的报错、现象、原因、做法。"""
    heading = HEADING.search(text)
    sections = _split_sections(text)
    symptom = sections.get("会") or ""
    # 这一项里写在反引号里的不一定是报错（还有路径、文件名），像报错的才算
    errors = tuple(span.strip() for span in CODE_SPAN.findall(symptom) if is_error_line(span))
    if not errors and is_error_line(symptom):
        # 报错没有写在反引号里时，取这一项里第一句像报错的话
        errors = (first_error(symptom),)
    # 报错先单列出来，经验服务才认得出；这一项原来的文字跟在后面，卡上写的话不丢
    what = "报错：\n" + "\n".join([*errors, symptom]) if errors else symptom
    return (
        heading.group("title").strip() if heading else "",
        errors,
        what.strip(),
        _joined(sections, "什么时候用", "不适用"),
        _joined(sections, "怎么做", "怎么确认"),
    )


def published_pin(card: str, title: str, what: str, why: str, learned: str) -> dict[str, Any]:
    """一张候选卡发布后交给经验服务的那一条：记录号固定，签名由经验服务按发布时的规则自己算。"""
    return {
        "record_ref": CANDIDATE_RECORD_REF,
        "topic_key": f"{CANDIDATE_PROJECT}/{card}",
        "project": CANDIDATE_PROJECT,
        "published": True,
        "note": {
            "title": title,
            "type": "bugfix",
            "scope": "project",
            "phase": "session",
            "what": what,
            "why": why,
            "where": "",
            "learned": learned,
        },
    }


def library_pin(record: CardRecord) -> dict[str, Any]:
    """卡库里的一条记录交给经验服务时的样子：和卡库发布清单里的那一条相同。"""
    return {
        "record_ref": f"rr_{record.card_id}",
        "topic_key": _topic_key(record),
        "project": LIBRARY_PROJECT,
        "published": True,
        "signatures": list(record.signatures),
        "symbols": list(record.symbols),
        "tools": list(record.tools),
        "note": {
            "title": record.title,
            "type": "bugfix",
            "scope": "project",
            "phase": "session",
            "what": record.what,
            "why": record.why,
            "where": record.where,
            "learned": record.learned,
        },
    }


def _topic_key(record: CardRecord) -> str:
    """记录的主题：第一句报错归并以后的样子，加上卡编号的末几位，保证各不相同。"""
    first = next(
        (
            line
            for line in (*REPORTED_ERROR.findall(record.what), *_title_error(record.title))
            if line
        ),
        record.title,
    )
    folded = re.sub(r"0x[0-9a-fA-F]+|\d+", "#", first)
    folded = re.sub(r"[^0-9A-Za-z#_\-]+", "-", folded).strip("-")[:40]
    return f"bash/{folded}-{hashlib.sha256(record.card_id.encode()).hexdigest()[:10]}"


def _split_sections(card: str) -> dict[str, str]:
    """卡里各个小节的文字：小节名 → 这一项本身加上它后面缩进的几行。“会遇到什么”和“会出现什么”都记在“会”下面。"""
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


def _joined(sections: dict[str, str], *names: str) -> str:
    return "\n".join(f"{name}：{sections[name]}" for name in names if sections.get(name))


class CardLibrary:
    """卡库的发布目录：``records/<卡编号>/<版本>/{metadata.json, content.md}``。"""

    def __init__(self, root: Path) -> None:
        self._root = root

    def get(self, card_id: str) -> ExamCard:
        """按卡编号取一张卡；编号只给前几位也可以，只要只有一张卡对得上。"""
        return ExamCard.from_record(self.record(card_id))

    def record(self, card_id: str) -> CardRecord:
        """按卡编号取一条记录。"""
        folder = _find(self._root, card_id)
        versions = sorted(
            (
                item
                for item in folder.iterdir()
                if item.is_dir() and (item / "metadata.json").is_file()
            ),
            key=lambda item: int(item.name) if item.name.isdigit() else 0,
        )
        if not versions:
            raise CardNotFoundError(f"{folder} 里没有带 metadata.json 的版本目录")
        latest = versions[-1]
        meta = _json(latest / "metadata.json")
        content = (
            (latest / "content.md").read_text(encoding="utf-8")
            if (latest / "content.md").is_file()
            else ""
        )
        observed = (meta.get("applicability") or {}).get("observed") or {}
        found = NODE.search(str(observed.get("where") or ""))
        symptoms = _markdown_section(content, "症状") or ""
        # 标题写成“报错 → 结果”，卡的名字是箭头前面的那一段
        title = (
            content.splitlines()[0].lstrip("# ").strip()
            if content
            else str(meta.get("title") or "")
        ).split(" → ")[0]
        return CardRecord(
            card_id=folder.name,
            title=title,
            what=symptoms,
            why=_markdown_section(content, "不适用条件") or "",
            where=str(observed.get("where") or ""),
            learned="\n\n".join(
                part
                for part in (
                    _markdown_section(content, "已通过修法"),
                    _markdown_section(content, "验证标准"),
                )
                if part
            ),
            node=found.group(1) if found else "",
            signatures=tuple(str(item) for item in observed.get("signatures") or ()),
            symbols=tuple(str(item) for item in observed.get("symbols") or ()),
            tools=tuple(str(item) for item in observed.get("tools") or ()),
        )


class CardNotFoundError(LookupError):
    """卡库里找不到这张卡，或者它的记录读不出来。"""


def _find(root: Path, card_id: str) -> Path:
    if not root.is_dir():
        raise CardNotFoundError(f"卡库目录不存在：{root}")
    exact = root / card_id
    if exact.is_dir():
        return exact
    matches = sorted(
        item for item in root.iterdir() if item.is_dir() and item.name.startswith(card_id)
    )
    if len(matches) == 1:
        return matches[0]
    raise CardNotFoundError(
        f"卡库里{'没有' if not matches else '有好几张'}编号以 {card_id} 开头的卡"
        + ("：" + "、".join(item.name for item in matches[:5]) if matches else "")
    )


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise CardNotFoundError(f"{path} 不是能读的 JSON：{error}") from error
    if not isinstance(data, dict):
        raise CardNotFoundError(f"{path} 的内容应当是一个对象")
    return data


def _markdown_section(text: str, name: str) -> str | None:
    """Markdown 里一个二级小节的正文。"""
    match = re.search(r"^## " + re.escape(name) + r"\s*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return match.group(1).strip() if match else None
