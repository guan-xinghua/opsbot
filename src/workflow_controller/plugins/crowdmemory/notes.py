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

"""Notes written for the worker: the pits it fixed itself, found in its tool results as they are forwarded.

CrowdMemory 的设计里，笔记由 agent 自己在阶段边界调 ``memory_note`` 写；经 Workflow Controller 驱动的 worker
没有这个工具，所以由插件代写——机械地，只凭工具做过的事：一条真实的命令失败了，随后改了文件、或者执行了别的
真实命令，同一条命令重新运行后通过。Runtime 收到笔记后按它自己的本机证据规则（``local@1``）判定能不能成草稿，
这里的判定与那条规则对齐：只读命令的失败、agent 自己打印退出码的失败都不算坑，只读命令和打印状态也不算修法。
"""

from __future__ import annotations

import hashlib
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from .tools import COMMAND_CHARS, WRITE_TOOLS, ToolObservation

TITLE_CHARS = 160
SEGMENT_CHARS = 2000
TOPIC_CHARS = 128
DIFF_CHARS = 60000
EXCERPT_CHARS = 200
ERROR_LINE_CHARS = 200
# 一个会话里最多同时挂着这么多没修的坑，再多就丢最早的
MAX_PITS = 64
# 一条笔记最多列出这么多次文件修改
MAX_EDITS = 6
# 一条笔记最多列出这么多条失败之后执行的命令（列最早的那几条）
MAX_FIX_COMMANDS = 6
# 命令型修法的正文最多这么长
FIX_COMMAND_CHARS = 2000

# 与 Runtime 的 local_evidence 同一份名单：只读的工具、只读的程序、git 的只读子命令、打印用的程序
READ_ONLY_TOOLS = frozenset(
    {
        "read",
        "read_file",
        "readfile",
        "view",
        "view_file",
        "cat",
        "grep",
        "glob",
        "search",
        "search_files",
        "find",
        "list",
        "ls",
        "list_dir",
        "list_files",
        "webfetch",
        "web_fetch",
        "fetch",
        "websearch",
        "web_search",
        "todoread",
    }
)
READ_ONLY_PROGRAMS = frozenset(
    {
        "cat",
        "less",
        "more",
        "head",
        "tail",
        "ls",
        "ll",
        "dir",
        "find",
        "fd",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "ack",
        "stat",
        "file",
        "wc",
        "tree",
        "pwd",
        "which",
        "whereis",
        "type",
        "du",
        "df",
        "realpath",
        "readlink",
        "nl",
        "od",
        "hexdump",
        "xxd",
        "strings",
        "sort",
        "uniq",
        "cut",
        "diff",
        "cmp",
        "test",
        "[",
        "true",
        "env",
        "printenv",
        "id",
        "whoami",
        "uname",
        "date",
    }
)
READ_ONLY_GIT = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "blame",
        "ls-files",
        "rev-parse",
        "describe",
        "grep",
        "branch",
        "remote",
    }
)
PRINT_PROGRAMS = frozenset({"echo", "printf"})
# 只看、不改，但 Runtime 的只读名单里没有的程序：读目标文件里的符号、算校验和。只给 is_answer 用，
# is_read_only 仍与 Runtime 的规则一致
INSPECTOR_PROGRAMS = frozenset(
    {
        "nm",
        "objdump",
        "readelf",
        "md5sum",
        "sha1sum",
        "sha224sum",
        "sha256sum",
        "sha384sum",
        "sha512sum",
        "cksum",
    }
)
# 退出码 1 是它们自己的回答的程序：没找到、不相同、条件不成立（出错时是 2）
ANSWER_PROGRAMS = frozenset({"grep", "egrep", "fgrep", "rg", "diff", "cmp", "test", "[", "[["})
# sed 改文件的选项：带它的 sed 不是只看
SED_IN_PLACE = re.compile(r"--in-place|-+[a-zA-Z]*i[a-zA-Z]*")
# 一段命令的结尾：换行和 ``;`` 一样隔开两条命令（``cd dir`` 换行再写 ``python3 x.py`` 时，只按 ``&&``、``;`` 切会把
# 整条当成一个 ``cd``，真实命令的失败就被当成了探针）
_SEGMENT = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


# ---- what counts as a pit ----


def _segments(command: str) -> list[list[str]]:
    """The command's segments (split on ``&&``, ``||``, ``;``, ``|``), each as words without leading assignments."""
    parts: list[list[str]] = []
    for raw in _SEGMENT.split(command.strip()):
        if not raw.strip():
            continue
        try:
            words = shlex.split(raw, posix=True)
        except ValueError:
            words = raw.split()
        while words and _ASSIGNMENT.fullmatch(words[0]):
            words = words[1:]
        if words:
            parts.append(words)
    return parts


def _program(words: list[str]) -> str:
    return words[0].rsplit("/", 1)[-1].lower()


def is_read_only(command: str | None, tool_name: str | None = None) -> bool:
    """A step that only looks: a read-only tool, or a shell command whose every segment (``cd`` aside) is a viewing
    or searching program (``git`` with a read-only subcommand counts)."""
    if not command:
        return str(tool_name or "").strip().lower() in READ_ONLY_TOOLS
    return all(_reads_only(words) for words in _segments(command) if _program(words) != "cd")


def _reads_only(words: list[str]) -> bool:
    """One segment that only looks by the Runtime's rule: a read-only program (``git`` with a read-only subcommand too)."""
    program = _program(words)
    if program == "git":
        subcommand = next((word for word in words[1:] if not word.startswith("-")), "")
        return subcommand in READ_ONLY_GIT
    return program in READ_ONLY_PROGRAMS


def _only_looks(words: list[str]) -> bool:
    """One segment that cannot change anything: read-only, a print, an inspector, or ``sed`` without its in-place option."""
    program = _program(words)
    if program == "sed":
        return not any(SED_IN_PLACE.fullmatch(word) for word in words[1:])
    return _reads_only(words) or program in PRINT_PROGRAMS or program in INSPECTOR_PROGRAMS


def _split(command: str) -> list[list[str]]:
    """The command's segments outside quotes, split on ``;``, a newline, ``&&``, ``||``, ``|``, ``|&`` and ``&``;
    each segment as words without leading assignments. Raises ``ValueError`` on an unbalanced quote."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace = " \t\r"  # a newline separates commands here, so it is not whitespace
    segments: list[list[str]] = [[]]
    for word in lexer:
        if word in {";", "\n", "&&", "||", "|", "|&", "&"}:
            segments.append([])
        else:
            segments[-1].append(word)
    for words in segments:
        while words and _ASSIGNMENT.fullmatch(words[0]):
            words.pop(0)
    return segments


def is_printed(command: str | None) -> bool:
    """The command ends with the agent printing something (``echo`` / ``printf``): its failure line is the agent's own."""
    segments = _segments(command or "")
    return bool(segments) and _program(segments[-1]) in PRINT_PROGRAMS


def is_answer(command: str | None, exit_code: int | None) -> bool:
    """A check that only looked and found nothing: the shell's status 1 is the last program's own answer.

    The worker's closing sweeps are a string of inspections with printed labels (``echo "=== symbols ===";
    nm -D lib.so | grep -c ' T foo'; …``) that end in a search. Nothing in them can go wrong; status 1 only says
    the search matched nothing — often exactly what the worker wanted to see. ``is_read_only`` does not catch
    them (an ``echo`` or ``nm`` is a real step by the Runtime's rule), so without this they are opened as pits
    and written up as advice. Every segment must only look: with a build, a test or a script in the command the
    status may be that step's failure, and then it stays a failure. Anything the shell runs out of sight
    (a heredoc, a command substitution, ``pipefail``) is not read as an answer either.
    """
    if exit_code != 1 or not command:
        return False
    if "<<" in command or "$(" in command or "`" in command or "pipefail" in command:
        return False
    try:
        segments = [words for words in _split(command) if words]
    except ValueError:
        return False
    if not segments or _program(segments[-1]) not in ANSWER_PROGRAMS:
        return False
    return all(_only_looks(words) for words in segments if _program(words) != "cd")


def is_probe(command: str | None, exit_code: int | None = None) -> bool:
    """A failure that is not a pit: by the Runtime's rule, a read-only command or a status the agent printed itself;
    by the plugin's own rule, a check that only looked and answered "nothing" (``is_answer``)."""
    return is_printed(command) or is_read_only(command) or is_answer(command, exit_code)


def step_key(command: str) -> str:
    """The identity of a step for "the same command was run again": its text, whitespace-normalized."""
    return " ".join(command.split())


# ---- pairing: a real failure, then file changes or other real commands, then the same step passing ----


@dataclass
class Pit:
    """A real command that failed and has not passed again yet."""

    failure: ToolObservation
    # successful file changes since the failure
    writes: list[ToolObservation] = field(default_factory=list)
    # the first successful real commands since the failure
    commands: list[ToolObservation] = field(default_factory=list)
    # how many successful real commands ran since the failure
    command_count: int = 0


@dataclass(frozen=True)
class NoteDraft:
    """One note to send: its ``note`` payload and what it was made of."""

    payload: dict[str, Any]
    title: str
    fix_kind: str
    failure_ref: str
    rerun_ref: str


class NoteTaker:
    """Fed with the worker's tool results in the order they are forwarded; answers with a note when a pit closes."""

    def __init__(self, *, where: str = "", root: str = "") -> None:
        self.pits: dict[str, Pit] = {}
        # the worker's directory: a file under it is named relative to it, so the note shows the file's name
        # (the Runtime hides absolute paths)
        self.root = root.rstrip("/") if root else ""
        # the ``where`` every note of this worker carries: which worker, in which directory (never empty:
        # the Runtime refuses a note without it)
        self.where = where or "worker"

    def feed(self, observation: ToolObservation) -> NoteDraft | None:
        """See one tool result; a ``NoteDraft`` when this result is the passing rerun of a fixed pit."""
        if observation.tool in WRITE_TOOLS:
            if observation.ok and observation.path:
                for pit in self.pits.values():
                    pit.writes.append(observation)
                    del pit.writes[:-MAX_EDITS]
            return None
        if observation.tool != "bash" or not observation.command:
            return None
        key = step_key(observation.command)
        if not observation.ok:
            if observation.error_tail and not is_probe(observation.command, observation.exit_code):
                if key not in self.pits and len(self.pits) >= MAX_PITS:
                    del self.pits[next(iter(self.pits))]
                # the same step failing again: whatever was changed before it did not fix it
                self.pits[key] = Pit(failure=observation)
            return None
        pit = self.pits.pop(key, None)
        if not is_probe(observation.command):
            # what the worker ran besides looking around may be what fixed another pit that is still open
            for other in self.pits.values():
                other.command_count += 1
                if len(other.commands) < MAX_FIX_COMMANDS:
                    other.commands.append(observation)
        if pit is None or not (pit.writes or pit.commands):
            # nothing happened before the rerun passed, or the worker only looked around: not a fix
            return None
        return note_draft(pit, observation, where=self.where, root=self.root)


# 异常类开头的一行（Python、Java、JavaScript 的异常）
_EXCEPTION_LINE = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Interrupt|Exit)\b")
# 编译器、链接器、解释器、系统报出错误的那一行
_DIAGNOSTIC = re.compile(
    r"\b(?:error|fatal|undefined reference|No such file|not found|cannot access|cannot find)\b"
    r"|FAILED\b|\bERR!|\bFAIL\b",
    re.IGNORECASE,
)
# 构建工具的汇总行只是转述上面已经报过的错，不拿来当标题
_BUILD_SUMMARY = re.compile(r"^(?:make|gmake|ninja)(?:\[\d+\])?: |^Ran \d+ tests?\b")


def error_line(error_tail: str | None) -> str:
    """The line of a failure's output that says what went wrong.

    The last exception line if there is one, else the last diagnostic line the build tools did not merely
    restate; a build summary is used only when it is all the output says.
    """
    lines = [line.strip() for line in (error_tail or "").splitlines() if line.strip()]
    for pattern in (_EXCEPTION_LINE, None):
        found = [
            line
            for line in lines
            if (
                pattern.search(line)
                if pattern
                else _DIAGNOSTIC.search(line) and not _BUILD_SUMMARY.match(line)
            )
        ]
        if found:
            return found[-1][:ERROR_LINE_CHARS]
    restated = [line for line in lines if _DIAGNOSTIC.search(line)]
    return (restated[-1] if restated else lines[-1] if lines else "命令失败")[:ERROR_LINE_CHARS]


def _excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    shown = text.strip()
    if len(shown) > limit:
        shown = shown[:limit].rstrip() + "…"
    return shown.replace("\n", "\n      ")


def _relative(path: str, root: str) -> str:
    """A file under the worker's directory, named by its path there."""
    return path[len(root) + 1 :] if root and path.startswith(root + "/") else path


def _diff_fix(writes: list[ToolObservation], root: str) -> dict[str, Any] | None:
    """The edits between the failure and the passing rerun as one diff; None when no edit says what it replaced."""
    hunks: list[str] = []
    used = 0
    for write in writes:
        if write.edit_old is None or write.edit_new is None or not write.path:
            continue
        path = _relative(write.path, root)
        # each side is cut on its own too: two long sides must not crowd out the files edited after them
        old = "".join(
            f"-{line}\n" for line in write.edit_old[: DIFF_CHARS // 4].splitlines() or [""]
        )
        new = "".join(
            f"+{line}\n" for line in write.edit_new[: DIFF_CHARS // 4].splitlines() or [""]
        )
        name = path.lstrip("/")
        hunk = f"--- a/{name}\n+++ b/{name}\n@@ @@\n{old}{new}"
        if used + len(hunk) > DIFF_CHARS:
            break
        hunks.append(hunk)
        used += len(hunk)
    return {"kind": "diff", "diff": "".join(hunks)} if hunks else None


def _command_fix(commands: list[ToolObservation]) -> dict[str, Any] | None:
    """The real commands that ran between the failure and the passing rerun as the fix; None when there was none.

    One command per line in the order they ran: the worker ran all of them before the step passed, and nothing in
    the results says which of them did it.
    """
    texts = [(item.command or "").strip() for item in commands]
    return {"kind": "command", "command": "\n".join(texts)[:FIX_COMMAND_CHARS]} if texts else None


def _learned(
    writes: list[ToolObservation],
    commands: list[ToolObservation],
    command_count: int,
    rerun: ToolObservation,
    root: str,
) -> str:
    lines: list[str] = []
    if writes:
        lines.append("改动：")
        for write in writes:
            path = _relative(write.path or "", root)
            if write.edit_old is not None and write.edit_new is not None:
                lines.append(
                    f"- {path}：把「{_excerpt(write.edit_old)}」改成「{_excerpt(write.edit_new)}」"
                )
            else:
                lines.append(f"- {path}：写入文件")
    if commands:
        lines.append("失败之后执行的命令：")
        lines.extend(f"- {(item.command or '').strip()}" for item in commands)
        if command_count > len(commands):
            lines.append(f"- 另有 {command_count - len(commands)} 条，没有列出")
    command = (rerun.command or "").strip()
    lines.append(f"验证：重新运行同一条命令通过：\n      {command[:COMMAND_CHARS]}")
    return "\n".join(lines)


def topic_key(error_line: str) -> str:
    """A stable key for the same error line: its words, and a digest to tell apart lines with the same words."""
    words = "-".join(re.findall(r"[a-z0-9]+", error_line.lower()))[:60].strip("-") or "pit"
    digest = hashlib.sha256(error_line.encode()).hexdigest()[:10]
    return f"bash/{words}-{digest}"[:TOPIC_CHARS]


def note_draft(pit: Pit, rerun: ToolObservation, *, where: str = "", root: str = "") -> NoteDraft:
    """The note for a pit that closed: what failed, what the worker did, what passed — nothing but what the tools did."""
    failure = pit.failure
    diagnosis = error_line(failure.error_tail)
    writes = pit.writes[:MAX_EDITS]
    commands = pit.commands[:MAX_FIX_COMMANDS]
    # the edits say most exactly what was changed; with none, the commands that ran are the fix; a whole file
    # written with no text to show leaves only the command that passed
    fix = (
        _diff_fix(writes, root)
        or _command_fix(commands)
        or {
            "kind": "command",
            "command": (rerun.command or "")[:COMMAND_CHARS],
        }
    )
    command = (failure.command or "").strip()[:SEGMENT_CHARS]
    if not commands:
        why = "同一会话里随后修改了文件，重新运行同一条命令后通过：这是一个已经修好的坑。"
    elif writes:
        why = "同一会话里随后修改了文件，也执行了别的命令，重新运行同一条命令后通过：这是一个已经修好的坑。"
    else:
        why = "同一会话里没有改文件，只执行了别的命令，重新运行同一条命令就通过了：多半是这些命令修好的。"
    content = {
        "what": f"运行下面的命令失败：\n{command}\n报错：{diagnosis}"[:SEGMENT_CHARS],
        "why": why,
        "where": where[:SEGMENT_CHARS],
        "learned": _learned(writes, commands, pit.command_count, rerun, root)[:SEGMENT_CHARS],
    }
    title = f"{diagnosis[: TITLE_CHARS - 6]} → 已修复"
    payload = {
        "title": title,
        "type": "bugfix",
        "scope": "project",
        "topic_key": topic_key(diagnosis),
        "content": content,
        "evidence_refs": [
            *(f"call:{item.call_ref}" for item in (failure, rerun, *writes[:3], *commands[:3])),
        ],
        "fix": fix,
    }
    return NoteDraft(
        payload=payload,
        title=title,
        fix_kind=str(fix["kind"]),
        failure_ref=failure.call_ref,
        rerun_ref=rerun.call_ref,
    )


__all__ = [
    "MAX_EDITS",
    "MAX_FIX_COMMANDS",
    "MAX_PITS",
    "NoteDraft",
    "NoteTaker",
    "Pit",
    "is_answer",
    "is_printed",
    "is_probe",
    "is_read_only",
    "note_draft",
    "step_key",
    "topic_key",
]
