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

"""One tool call with its result, normalized across the places the plugin sees tool activity."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# memory-agent-ingress/v1 对 tool.result 各字段的长度上限
ERROR_TAIL_CHARS = 4096
COMMAND_CHARS = 4096
PATH_CHARS = 1024
TOOL_NAME_CHARS = 128
# 一处编辑的新旧文本各留这么多字符：够看出改了什么，不至于把整份文件塞进笔记
EDIT_CHARS = 4000
# 一条命令的输出末尾留这么多字符，成功的命令也留：关坑判断把它给模型看，并拿它核对模型引用的证据
OUTPUT_TAIL_CHARS = 3000

# 执行命令的工具：opencode 1.19 里叫 bash，2.0 里叫 shell；命令的失败、被掩盖的退出码都只对它们判
SHELL_TOOLS = frozenset({"bash", "shell"})
# 动手类工具：它们的一次成功说明一次失败已经被消化
DOER_TOOLS = SHELL_TOOLS | frozenset({"edit", "write"})


def is_shell(tool: str) -> bool:
    """Whether a tool call runs a shell command."""
    return tool.lower() in SHELL_TOOLS


# 写文件的工具：只有它们的结果才带 path——Runtime 把“成功且带 path”记作一次文件写入
WRITE_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit"})

_PATH_KEYS = ("file_path", "filePath", "path", "file")
_OLD_KEYS = ("old_string", "oldString", "old_str")
_NEW_KEYS = ("new_string", "newString", "new_str")
# shell 工具超时杀掉命令时记的退出码（timeout(1) 的约定）。opencode 的 bash 工具这时报的退出码不是整数，只在
# 输出末尾的 metadata 块里说明；不认这段说明，这次调用就被当成成功，agent 白等的那两分钟不成坑
TOOL_TIMEOUT_EXIT = 124
# 这段说明写在输出的最后：命令自己打印出同样一句话（比如 cat 一份旧的输出）不算
_TOOL_TIMEOUT = re.compile(
    r"<shell_metadata>\s*shell tool terminated command after exceeding timeout[^\n]*\s*</shell_metadata>\s*$",
    re.IGNORECASE,
)


def output_text(output: Any) -> str | None:
    """A tool result's text: a string as it is, a list of content parts joined on their ``text``."""
    if isinstance(output, list):
        output = "\n".join(str(part.get("text") or "") for part in output if isinstance(part, dict))
    return output if isinstance(output, str) else None


def tool_killed(output: Any) -> bool:
    """The shell tool killed the command for exceeding the timeout it was given: its output ends with the tool's notice."""
    if isinstance(output, list):
        output = "\n".join(str(part.get("text") or "") for part in output if isinstance(part, dict))
    return isinstance(output, str) and _TOOL_TIMEOUT.search(output) is not None


# 退出码是 0、输出里却有失败的定论时记的退出码（XLogY run 5 实测：TTK 打出运行时接口的报错之后照样退出 0）。
# 只认命令自己跑出来的，所以每类都要求命令里带着会打印它的程序。精度不符合（FAIL）不在内：负向用例本来就该红，
# 和真失败打印的是同一行。报错行取认出来的那一行，去掉用例名和耗时，同一个坑才是同一个签名。
OUTPUT_FAILURE_EXIT = 125
_GATE_LINE = "check failed: GATE: FAIL"
# python 的异常：输出以 Traceback 起头，最后一行是异常名（ValueError: …、KeyError: …）。退出码拿不到时（没装钩子的 opencode 2.0）靠它认
PYTHON = re.compile(r"\bpython[0-9.]*\b")
PYTHON_TRACEBACK = re.compile(r"^Traceback \(most recent call last\):")
PYTHON_EXCEPTION = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Interrupt|Exit)\b.*$")
_OUTPUT_FAILURES: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (re.compile(r"parse_result\.py"), re.compile(r"^\s*(GATE: FAIL)\s*$")),
    (
        re.compile(r"-m\s+ttk\b|\bpython[0-9.]*\b"),
        re.compile(r"^.*Runtime API Call \w+\(\) Failed: ACL_ERROR_\w+.*$"),
    ),
    (
        re.compile(r"-m\s+ttk\b"),
        re.compile(
            r"Testcase \S+ finished: precision_status=(GOLDEN_FAILURE|INPUT_GEN_FAILURE)\s*$"
        ),
    ),
)


def output_failure(command: str | None, output: Any) -> str | None:
    """The failure a bash command's output states although the tool call succeeded, as the line the Runtime signs;
    None when the output states none or the command is not one that produces it."""
    if not command or not isinstance(output, str):
        return None
    lines = output.splitlines()
    if PYTHON.search(command) and any(map(PYTHON_TRACEBACK.match, lines)):
        last = next((line for line in reversed(lines) if line.strip()), "")
        if PYTHON_EXCEPTION.match(last):
            return last.strip()
    for producer, stated in _OUTPUT_FAILURES:
        if not producer.search(command):
            continue
        found = next((match for match in map(stated.search, lines) if match), None)
        if found is None:
            continue
        if "GATE: FAIL" in found.group(0):
            return _GATE_LINE
        if "precision_status" in found.group(0):
            return f"TTK testcase finished: precision_status={found.group(1)}"
        return found.group(0).strip()
    return None


@dataclass(frozen=True)
class ToolObservation:
    """A tool call and its result as ``tool.result`` will report it (before the session handle)."""

    call_ref: str
    tool: str
    ok: bool
    source: str
    iteration: int
    command: str | None = None
    path: str | None = None
    exit_code: int | None = None
    error_tail: str | None = None
    # the agent runtime's own id of the call where it is known (the hook, a subagent's message stream): the
    # same id tells a later report of the same call; it is not part of what goes to the Runtime
    call_id: str | None = None
    # an edit tool's old and new text: the change a fix was made of; never sent as a tool.result
    edit_old: str | None = None
    edit_new: str | None = None
    # 这条结果发生的时刻（内核事件的 timestamp，或钩子自己的时钟）：Runtime 按它算坑开了多久，所以报上去的
    # occurred_at 用它，而不是插件发出信封的时刻——留到轮次结尾才冲刷的结果，两者可以差上几分钟
    at: datetime | None = None
    # the end of a command's output, successful ones too: what the closing judgement shows the model and checks
    # its evidence against; never sent to the Runtime
    output_tail: str | None = None
    # how a failure was told apart (only for a failed command): ``exit`` is the exit status, the tool's error or the
    # shell tool's kill; ``printed`` is a non-zero status the command printed itself; ``output`` is a failure the
    # exit status hid, seen in the output (``failures.py``). Never sent to the Runtime.
    cause: str = "exit"
    # for ``output``, what in the output showed the failure
    cause_reason: str | None = None

    def payload(self, root: str = "") -> dict[str, Any]:
        """The ``tool.result`` payload fields this observation carries (None-valued ones left out).

        ``root`` is the worker's directory: a file under it is reported by its path there.
        """
        value: dict[str, Any] = {"tool_name": self.tool, "ok": self.ok, "call_ref": self.call_ref}
        if self.command is not None:
            value["command"] = self.command
        if self.path is not None:
            value["path"] = relative_path(self.path, root)
        if self.exit_code is not None:
            value["exit_code"] = self.exit_code
        if self.error_tail is not None:
            value["error_tail"] = self.error_tail
        return value

    def worth_forwarding(self) -> bool:
        """Failures always; a success only when it names what it ran or wrote."""
        return not self.ok or self.command is not None or self.path is not None


def clip(value: Any, limit: int, *, tail: bool = False) -> str | None:
    """A trimmed string capped at ``limit`` characters (the tail end when ``tail``); blank → None."""
    if value is None:
        return None
    text = value if isinstance(value, str) else str(value)
    text = text.strip()
    if not text:
        return None
    return text[-limit:] if tail else text[:limit]


def _edit_texts(raw_input: dict[str, Any], tool: str) -> tuple[str | None, str | None]:
    """What a single edit replaced, and with what (write tools other than a plain edit carry none)."""
    if tool != "edit":
        return None, None
    # runtimes name the two texts differently (opencode: oldString / newString)
    old = next(
        (raw_input.get(key) for key in _OLD_KEYS if isinstance(raw_input.get(key), str)), None
    )
    new = next(
        (raw_input.get(key) for key in _NEW_KEYS if isinstance(raw_input.get(key), str)), None
    )
    if not isinstance(old, str) or not isinstance(new, str) or not old.strip():
        return None, None
    return clip(old, EDIT_CHARS), clip(new, EDIT_CHARS)


def tool_key(raw_input: dict[str, Any], tool: str) -> str | None:
    """What names a call for the kernel's event and the hook's report of it: the command it ran, or the file it wrote."""
    command, path = _command_and_path(raw_input, tool)
    return command if command is not None else path


def relative_path(path: str | None, root: str) -> str | None:
    """A file under ``root`` by its path there, any other file as it is.

    The wire contract asks for the worker's logical path, and it is what the Runtime matches a note's diff
    against to see that a fix was applied; an absolute path would only ever match in the directory it came from.
    """
    root = root.replace("\\", "/").rstrip("/")
    if not path or not root:
        return path
    name = path.replace("\\", "/")
    return name[len(root) + 1 :] if name.startswith(root + "/") else name


def _command_and_path(raw_input: dict[str, Any], tool: str) -> tuple[str | None, str | None]:
    """The shell command it ran, and the file it wrote (write tools only)."""
    command = next((raw_input[key] for key in ("command", "query") if raw_input.get(key)), None)
    path = next((raw_input[key] for key in _PATH_KEYS if raw_input.get(key)), None)
    return clip(command, COMMAND_CHARS), clip(path, PATH_CHARS) if tool in WRITE_TOOLS else None


def from_tool_call(
    data: dict[str, Any],
    tool_input: Any,
    *,
    iteration: int,
    fallback_ref: str,
    output: Any = None,
    at: datetime | None = None,
) -> ToolObservation | None:
    """A main-session ``TOOL_CALL`` (``{tool_use_id, name, arg, is_error, error?}`` plus its ``TOOL_USE.input``).

    ``output`` is the matching ``TOOL_RESULT``'s text: it tells a failure the shell's own exit status hid.
    ``at`` is when the kernel's event says the call finished.
    """
    tool = clip(data.get("name"), TOOL_NAME_CHARS)
    if tool is None:
        return None
    raw_input = tool_input if isinstance(tool_input, dict) else {}
    command, path = _command_and_path(raw_input, tool.lower())
    if command is None and is_shell(tool):
        # TOOL_USE was not seen: the driver's summary carries the command, or else a path or pattern
        command = clip(data.get("arg"), COMMAND_CHARS)
    killed = is_shell(tool) and (tool_killed(output) or tool_killed(data.get("error")))
    failed = data.get("is_error") is True or killed
    masked = TOOL_TIMEOUT_EXIT if killed else None if failed else masked_exit(command, output)
    stated = (
        None
        if failed or masked is not None or not is_shell(tool)
        else output_failure(command, output)
    )
    edit_old, edit_new = _edit_texts(raw_input, tool.lower())
    return ToolObservation(
        call_ref=f"m{iteration}:{data.get('tool_use_id') or fallback_ref}"[:256],
        tool=tool.lower(),
        ok=not failed and masked is None and stated is None,
        source="main",
        iteration=iteration,
        command=command,
        path=path,
        edit_old=edit_old,
        edit_new=edit_new,
        exit_code=masked if masked is not None else OUTPUT_FAILURE_EXIT if stated else None,
        error_tail=stated
        or (
            clip(data.get("error") or output, ERROR_TAIL_CHARS, tail=True)
            if failed or masked is not None
            else None
        ),
        at=at,
        output_tail=clip(output_text(output), OUTPUT_TAIL_CHARS, tail=True)
        if is_shell(tool)
        else None,
        # a failure the output stated (``output_failure``) is seen in the output, like the ones ``failures.py`` finds
        cause="output" if stated is not None else "exit",
    )


def from_hook_call(body: dict[str, Any], *, iteration: int) -> ToolObservation | None:
    """A finished tool call as the opencode-side hook reports it: the tool, its input, its output and exit status."""
    tool = clip(body.get("tool"), TOOL_NAME_CHARS)
    call_id = clip(body.get("call_id"), 128)
    if tool is None or call_id is None:
        return None
    args = body.get("args") if isinstance(body.get("args"), dict) else {}
    command, path = _command_and_path(args, tool.lower())
    exit_code = body.get("exit")
    exit_code = (
        exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
    )
    output = body.get("output")
    killed = is_shell(tool) and tool_killed(output)
    masked = (
        TOOL_TIMEOUT_EXIT
        if killed
        else masked_exit(command, output)
        if exit_code in (None, 0) and is_shell(tool)
        else None
    )
    failed = (exit_code is not None and exit_code != 0) or bool(body.get("error"))
    stated = (
        None
        if failed or masked is not None or not is_shell(tool)
        else output_failure(command, output)
    )
    edit_old, edit_new = _edit_texts(args, tool.lower())
    return ToolObservation(
        call_ref=f"h{iteration}:{call_id}"[:256],
        call_id=call_id,
        tool=tool.lower(),
        ok=not failed and masked is None and stated is None,
        source="subagent:opencode" if body.get("subagent") else "main",
        iteration=iteration,
        command=command,
        path=path,
        edit_old=edit_old,
        edit_new=edit_new,
        exit_code=exit_code
        if masked is None and stated is None
        else OUTPUT_FAILURE_EXIT
        if stated
        else masked,
        error_tail=stated
        or (
            clip(body.get("error") or output, ERROR_TAIL_CHARS, tail=True)
            if failed or masked is not None
            else None
        ),
        at=hook_time(body),
        output_tail=clip(output_text(output), OUTPUT_TAIL_CHARS, tail=True)
        if is_shell(tool)
        else None,
        # ``printed`` is failures.PRINTED: the status came from the command's own last line, not the shell
        cause="output"
        if stated is not None
        else "printed"
        if masked not in (None, TOOL_TIMEOUT_EXIT)
        else "exit",
    )


def hook_time(body: dict[str, Any]) -> datetime | None:
    """When the hook itself saw the call finish (seconds since the epoch, as its clock counts them); None when the
    hook of an older version does not say. The request may wait for the plugin's lock before it is read, so its
    arrival is later than the call."""
    value = body.get("at")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return datetime.fromtimestamp(value, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


# ---- a failure the shell's own exit status hid ----

_MASK_WINDOW = 1024
_MARKER_LINE_CHARS = 256
# ``[exit code: 1]``、``status=2``，或 agent 自己起的标签：``kernel exit=1``；标签也常与状态词连写：``KERNEL_EXIT=1``、``build.status=2``
# the status the output's last line states; failures.py reads its label too
_LAST_STATUS = re.compile(
    r"^[\s([]*"
    r"(?P<label>[^\r\n]{0,80}?[ \t:=>\-_.])?"
    r"(?:exit(?:[ _-]?(?:code|status))?|rc|return[ _-]?code|status)"
    r"[ \t]*[:=][ \t]*(?P<code>-?[0-9]{1,9})"
    r"[ \t]*[\])]?\s*$",
    re.IGNORECASE,
)

_STATUS_WORD = re.compile(r"^(?:echo|printf)(?![A-Za-z0-9_-])")
_CAPTURED = re.compile(r"(?:^|[;&|\n\s])([A-Za-z_][A-Za-z0-9_]*)=\$\?(?:$|[;&|\n\s])")


def _last_line(text: Any) -> str | None:
    """The last non-empty line of ``text``, right-stripped; None when there is none."""
    if not isinstance(text, str):
        return None
    end = len(text.rstrip())
    if end == 0:
        return None
    return text[max(text.rfind("\n", 0, end), text.rfind("\r", 0, end)) + 1 : end]


def _prints_status(command: str) -> bool:
    """The command's last statement prints an exit status: ``$?`` itself, or a variable it was saved into."""
    quote = ""
    escaped = False
    start = 0
    index = 0
    while index < len(command):
        char = command[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char in ";\n" or command[index : index + 2] in ("&&", "||"):
            start = index + (2 if char in "&|" else 1)
        index += 1
    statement = command[start:].strip()
    if _STATUS_WORD.match(statement) is None:
        return False
    if "$?" in statement:
        return True
    saved = {match.group(1) for match in _CAPTURED.finditer(command[-_MASK_WINDOW:])}
    return any(
        re.search(rf"\$\{{?{re.escape(name)}\}}?(?![A-Za-z0-9_])", statement) for name in saved
    )


def masked_exit(command: str | None, output: Any) -> int | None:
    """The non-zero exit status a shell command printed although the tool call itself succeeded.

    An agent that runs ``cmd > log 2>&1; ec=$?; echo "KERNEL_EXIT=$ec"`` hides the failure behind the echo. It
    counts only when the command ends by printing the status it captured and that status is the output's last
    line: a loop that prints ``status: $?`` for each attempt and then succeeds is not a failure.
    """
    if not command or "$?" not in command[-_MASK_WINDOW:] or not _prints_status(command):
        return None
    line = _last_line(output)
    if line is None or len(line) > _MARKER_LINE_CHARS:
        return None
    match = _LAST_STATUS.match(line)
    if match is None:
        return None
    code = int(match.group("code"))
    return code if code != 0 else None


def from_normalized_messages(
    messages: list[dict[str, Any]], *, source: str, iteration: int, agent_key: str
) -> list[ToolObservation]:
    """Tool pairs of a subagent's normalized message stream, where ``is_error`` and a printed exit status tell a failure."""
    uses: dict[str, dict[str, Any]] = {}
    observations: list[ToolObservation] = []
    for index, message in enumerate(messages):
        kind = message.get("type")
        if kind == "tool_use":
            uses[str(message.get("id"))] = message
        elif kind == "tool_result":
            call_id = str(message.get("tool_use_id") or "")
            use = uses.get(call_id, {})
            tool = clip(use.get("name"), TOOL_NAME_CHARS)
            if tool is None:
                continue
            killed = is_shell(tool) and tool_killed(message.get("content"))
            failed = message.get("is_error") is True or killed
            raw_input = use.get("input") or {}
            command, path = _command_and_path(raw_input, tool.lower())
            edit_old, edit_new = _edit_texts(raw_input, tool.lower())
            masked = (
                TOOL_TIMEOUT_EXIT
                if killed
                else masked_exit(command, message.get("content"))
                if not failed and is_shell(tool)
                else None
            )
            stated = (
                None
                if failed or masked is not None or not is_shell(tool)
                else output_failure(command, message.get("content"))
            )
            observations.append(
                ToolObservation(
                    call_ref=f"s{iteration}:{agent_key}:{call_id or index}"[:256],
                    call_id=call_id or None,
                    tool=tool.lower(),
                    ok=not failed and masked is None and stated is None,
                    source=source,
                    iteration=iteration,
                    command=command,
                    path=path,
                    edit_old=edit_old,
                    edit_new=edit_new,
                    exit_code=masked
                    if masked is not None
                    else OUTPUT_FAILURE_EXIT
                    if stated
                    else None,
                    error_tail=stated
                    or (
                        clip(message.get("content"), ERROR_TAIL_CHARS, tail=True)
                        if failed or masked is not None
                        else None
                    ),
                    output_tail=clip(
                        output_text(message.get("content")), OUTPUT_TAIL_CHARS, tail=True
                    )
                    if is_shell(tool)
                    else None,
                )
            )
    return observations
