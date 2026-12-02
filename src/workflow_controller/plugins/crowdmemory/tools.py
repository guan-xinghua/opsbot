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

import json
from dataclasses import dataclass
from typing import Any

# memory-agent-ingress/v1 对 tool.result 各字段的长度上限
ERROR_TAIL_CHARS = 4096
COMMAND_CHARS = 4096
PATH_CHARS = 1024
TOOL_NAME_CHARS = 128

# 动手类工具：它们的一次成功说明一次失败已经被消化
DOER_TOOLS = frozenset({"bash", "edit", "write"})
# 写文件的工具：只有它们的结果才带 path——Runtime 把“成功且带 path”记作一次文件写入
WRITE_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit"})

_PATH_KEYS = ("file_path", "filePath", "path", "file")
_PENDING_STATES = frozenset({"pending", "running"})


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

    def payload(self) -> dict[str, Any]:
        """The ``tool.result`` payload fields this observation carries (None-valued ones left out)."""
        value: dict[str, Any] = {"tool_name": self.tool, "ok": self.ok, "call_ref": self.call_ref}
        if self.command is not None:
            value["command"] = self.command
        if self.path is not None:
            value["path"] = self.path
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


def _mapping(value: Any) -> dict[str, Any]:
    """opencode stores ``state.input`` / ``metadata`` as JSON text or as an object."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _integer(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _command_and_path(raw_input: dict[str, Any], tool: str) -> tuple[str | None, str | None]:
    """The shell command it ran, and the file it wrote (write tools only)."""
    command = next((raw_input[key] for key in ("command", "query") if raw_input.get(key)), None)
    path = next((raw_input[key] for key in _PATH_KEYS if raw_input.get(key)), None)
    return clip(command, COMMAND_CHARS), clip(path, PATH_CHARS) if tool in WRITE_TOOLS else None


def from_tool_call(
    data: dict[str, Any], tool_input: Any, *, iteration: int, fallback_ref: str
) -> ToolObservation | None:
    """A main-session ``TOOL_CALL`` (``{tool_use_id, name, arg, is_error, error?}`` plus its ``TOOL_USE.input``)."""
    tool = clip(data.get("name"), TOOL_NAME_CHARS)
    if tool is None:
        return None
    raw_input = tool_input if isinstance(tool_input, dict) else {}
    command, path = _command_and_path(raw_input, tool.lower())
    if command is None and tool.lower() == "bash":
        # TOOL_USE was not seen: the driver's summary carries the command, or else a path or pattern
        command = clip(data.get("arg"), COMMAND_CHARS)
    ok = data.get("is_error") is not True
    return ToolObservation(
        call_ref=f"m{iteration}:{data.get('tool_use_id') or fallback_ref}"[:256],
        tool=tool.lower(),
        ok=ok,
        source="main",
        iteration=iteration,
        command=command,
        path=path,
        error_tail=None if ok else clip(data.get("error"), ERROR_TAIL_CHARS, tail=True),
    )


def from_opencode_part(
    part_id: str, part: dict[str, Any], *, source: str, iteration: int
) -> ToolObservation | None:
    """A raw opencode tool part; the failure rule is the offline replay reader's, word for word."""
    state = part.get("state")
    if not isinstance(state, dict) or state.get("status") in _PENDING_STATES:
        return None
    tool = clip(part.get("tool") or state.get("tool"), TOOL_NAME_CHARS)
    if tool is None:
        return None
    tool = tool.lower()
    raw_input = _mapping(state.get("input"))
    exit_code = _integer(_mapping(state.get("metadata")).get("exit"))
    failed = state.get("status") == "error" or (tool == "bash" and exit_code not in (None, 0))
    command, path = _command_and_path(raw_input, tool)
    if command is None:
        command = clip(state.get("title"), COMMAND_CHARS)
    error_tail = None
    if failed:
        error_tail = clip(state.get("error") or state.get("output"), ERROR_TAIL_CHARS, tail=True)
    return ToolObservation(
        call_ref=f"s{iteration}:{part_id}"[:256],
        tool=tool,
        ok=not failed,
        source=source,
        iteration=iteration,
        command=command,
        path=path,
        exit_code=exit_code,
        error_tail=error_tail,
    )


def from_normalized_messages(
    messages: list[dict[str, Any]], *, source: str, iteration: int, agent_key: str
) -> list[ToolObservation]:
    """Tool pairs of a subagent's normalized message stream, where only ``is_error`` tells a failure."""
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
            failed = message.get("is_error") is True
            command, path = _command_and_path(use.get("input") or {}, tool.lower())
            observations.append(
                ToolObservation(
                    call_ref=f"s{iteration}:{agent_key}:{call_id or index}"[:256],
                    tool=tool.lower(),
                    ok=not failed,
                    source=source,
                    iteration=iteration,
                    command=command,
                    path=path,
                    error_tail=clip(message.get("content"), ERROR_TAIL_CHARS, tail=True)
                    if failed
                    else None,
                )
            )
    return observations
