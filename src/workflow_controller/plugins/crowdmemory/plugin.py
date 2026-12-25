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

"""The CrowdMemory recall plugin: bus wiring, and the order of the calls it makes to the Runtime."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Any

import yaml
from aiohttp import web
from markupsafe import Markup

from workflow_controller.event.event_bus import InterceptResult
from workflow_controller.plugin.base import Plugin
from workflow_controller.session.events import EventType
from workflow_controller.support.tasks import spawn

from .backflow import CARDS_TTL, backflow, backflow_cards, open_read_only
from .bridge import (
    METADATA_KEY,
    RecallSession,
    SubagentStop,
    fixed_note,
    flatten,
    goal_operation,
    node_start_recall,
    recall_feedback,
    reviewer_node_start_recall,
    step_recall,
    undigested_failure,
)
from .client import EndpointError, IngressClient, Reply, load_endpoint
from .closing import SOLVED, resolution_note, resolve_pits
from .failures import EXPECTED, observe
from .notes import NoteDraft, NoteTaker, is_probe
from .review import FailureReviewer
from .router import build_router
from .summary import SummaryClient, open_pits
from .tools import (
    ToolObservation,
    from_normalized_messages,
    from_tool_call,
    tool_key,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from workflow_controller.plugin.base import PluginConfig
    from workflow_controller.plugin.context import PluginContext
    from workflow_controller.session.events import Event

logger = logging.getLogger(__name__)

ADAPTER_ID = "opsbot"
CAPTURE_CAPABILITIES = ("session_binding", "tool_capture", "subagent_capture", "goal_events")
# 结构门禁与交接停机在 10，LLM reviewer 在 0：本插件晚于前者、早于后者
BOUNDARY_PRIORITY = 9
# 一次冲刷最多占用 worker 这么久；超出的工具结果丢弃（Runtime 正常时每条只需几毫秒）
FLUSH_SECONDS = 8.0
# 已封存的会话状态为前端保留的数量
ENDED_SESSIONS_KEPT = 300
# 会话角色：普通会话是 worker（或空），graph 工作流的执行节点是 executor。
# 复核节点（verifier）、reviewer、handoff 不做开发工作，它们的失败是“检查没过”，不进记忆。
DOING_ROLES = ("worker", "", "executor")
# 复核一个节点的会话（verifier，会话名是 graph:verify: 加节点名）只拿这个节点开始的卡：它独立重跑时和
# 执行者用同一个环境，不先 source 就同样会测到内置算子（XLogY 运行 be13989bbe4f 实测）。
VERIFIER_ROLE = "verifier"
# 复核会话的状态随会话的结局封存；没等到结局的，只为状态页保留最近的一些
VERIFIER_STATES_KEPT = 300
# 节点开始的固定提示：一个节点只插一次、全文进入模型的上下文，所以限制它的大小
MAX_FIXED_NOTE_CHARS = 12000
MAX_FIXED_NOTE_BYTES = 65536
# 步级召回：opencode 内的钩子文件（随包分发，由运行目录的 .opencode/opencode.json 加载）回调内核 hook 服务时走的路径
HOOK_FILE = Path(__file__).with_name("opencode_recall.ts")
HOOK_PATH = "/plugins/crowdmemory/after-tool"
# 代写笔记要向 Runtime 声明的能力：能发 note，并且本机证据按它的规则来算
NOTE_CAPABILITIES = ("note_tool", "local_evidence_facts")
# 一个 Runtime 会话最多代写这么多条笔记
MAX_NOTES_PER_SESSION = 20
# 节点收尾的关坑判断：仍然开着的坑后来解决了没有（closing.py），按结论写成建议卡。一个会话最多写这么多条；
# 问模型一次最多等这么久
MAX_SUMMARY_NOTES = 3
SUMMARY_TIMEOUT_SECONDS = 120.0
# 模型的令牌从文件现读（不进设置、不进日志），文件最多读这么多字节
MAX_TOKEN_FILE_BYTES = 4096
# graph 引擎把节点的每次状态变化记进运行的事件日志（events.db 的 run_events 表，事件类型 node_history）。
# 这些事件不经过总线，插件只能自己只读地查日志。
NODE_HISTORY = "node_history"
NODE_VERDICT_QUERY = "SELECT data FROM run_events WHERE run_id = ? AND event_type = ? ORDER BY id"
# 节点的结论 → goal.changed 的 operation：passed 目标达成，failed 目标受阻；其余（skipped、stopped）不表达目标
NODE_OPERATIONS = {"passed": "complete", "failed": "block"}
RECALL_MODES = ("normal", "all", "none")
ALWAYS_PUSH_MARKER = ".cm-recall-all"
NODE_TERMINAL = ("passed", "failed", "skipped", "stopped")
# 等节点结论：先等一小会儿再查，之后间隔渐长。复核可能很慢——op-develop 里“分析需求”的复核超过了半小时
# （2026-12-04 实测）——所以上限放到 6 小时。节点终归会随运行结束拿到终态，上限只防运行卡死时会话永远不封存。
VERDICT_FIRST_POLL_SECONDS = 2.0
VERDICT_POLL_SECONDS = 15.0
VERDICT_WAIT_SECONDS = 6 * 60 * 60


@dataclass(frozen=True)
class BridgeSettings:
    """The plugin's ``config.yaml`` keys, rebuilt whenever the console saves them."""

    endpoint: Path | None
    project: str
    inject: bool
    timeout: float
    write_notes: bool
    node_start_push: bool
    node_start_notes_file: Path | None
    node_start_notes_by_tag: dict[str, Path]
    dimension_sources: str
    write_summary: bool
    summary_endpoint: str
    summary_model: str
    summary_token_file: Path | None
    history_event_logs: tuple[Path, ...]
    summary_provider: str
    review_failures: bool
    recall_mode: str = "normal"
    always_push_marker: str = ALWAYS_PUSH_MARKER

    @classmethod
    def from_extra(cls, extra: dict[str, Any] | None) -> BridgeSettings:
        extra = extra or {}
        recall_mode = _recall_mode(extra.get("recall_mode"))
        return cls(
            endpoint=_absolute(str(extra.get("endpoint") or "")),
            project=str(extra.get("project") or "work").strip()[:256] or "work",
            inject=_flag(extra.get("inject"), default=True) and recall_mode != "none",
            timeout=_positive_number(extra.get("timeout_seconds"), default=2.0),
            write_notes=_flag(extra.get("write_notes"), default=True),
            node_start_push=_flag(extra.get("node_start_push"), default=False),
            node_start_notes_file=_absolute(str(extra.get("node_start_notes_file") or "")),
            node_start_notes_by_tag=parse_notes_by_tag(extra.get("node_start_notes_by_tag")),
            dimension_sources=str(extra.get("dimension_sources") or ""),
            write_summary=_flag(extra.get("write_summary"), default=False),
            summary_endpoint=str(extra.get("summary_endpoint") or "").strip()[:1024],
            summary_model=str(extra.get("summary_model") or "").strip()[:256],
            summary_token_file=_absolute(str(extra.get("summary_token_file") or "")),
            history_event_logs=_paths(extra.get("history_event_logs")),
            summary_provider=str(extra.get("summary_provider") or "").strip()[:64],
            review_failures=_flag(extra.get("review_failures"), default=False),
            recall_mode=recall_mode,
            always_push_marker=_marker_name(extra.get("always_push_marker")),
        )


def parse_notes_by_tag(value: Any) -> dict[str, Path]:
    """The ``node_start_notes_by_tag`` setting as ``{tag: file}`` (a mapping, or that mapping as YAML or JSON text):
    a node whose tags list one of these tags reads that file in place of ``node_start_notes_file``; other entries are left out."""
    if isinstance(value, str):
        try:
            value = yaml.safe_load(value) if value.strip() else {}
        except yaml.YAMLError:
            return {}
    if not isinstance(value, dict):
        return {}
    return {
        str(tag).strip(): _absolute(str(path))
        for tag, path in value.items()
        if str(tag).strip() and str(path or "").strip()
    }


# 一个维度值文件（spec、平台信息这类小文件）最多读这么多
MAX_DIMENSION_FILE_BYTES = 1 << 20
# 与 Runtime 对维度值的上限一致：标量 256 字符，集合 32 项
MAX_DIMENSION_VALUE_CHARS = 256
MAX_DIMENSION_SET = 32


def parse_dimension_sources(text: str) -> dict[str, dict[str, Any]]:
    """The ``dimension_sources`` setting as ``{dimension: {file, paths}}`` (YAML or JSON): ``path`` is one field path or
    a list of them, tried in order; an entry without a file and a path is left out."""
    try:
        value = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError:
        return {}
    sources: dict[str, dict[str, Any]] = {}
    if isinstance(value, dict):
        for name, source in value.items():
            if not isinstance(source, dict):
                continue
            file = source.get("file")
            paths = source.get("path")
            paths = [paths] if isinstance(paths, str) else paths
            if isinstance(file, str) and file.strip() and isinstance(paths, list):
                paths = [path.strip() for path in paths if isinstance(path, str) and path.strip()]
                if paths:
                    sources[str(name)] = {"file": file.strip(), "paths": paths}
    return sources


def _dimension_value(field: Any) -> str | list[str] | None:
    """A field of the file as a dimension value: text, a number as text, a list as its distinct items; None if none of these."""
    if isinstance(field, str) and field.strip():
        return field.strip()[:MAX_DIMENSION_VALUE_CHARS]
    if isinstance(field, (int, float)) and not isinstance(field, bool):
        return str(field)
    if isinstance(field, (list, tuple)):
        items = sorted(
            {str(item).strip()[:MAX_DIMENSION_VALUE_CHARS] for item in field if str(item).strip()}
        )
        return items[:MAX_DIMENSION_SET] if items else None
    return None


def read_dimensions(sources: Mapping[str, Mapping[str, Any]], root: Path | None) -> dict[str, Any]:
    """The task's dimension values read from files under ``root`` (the run's work dir): ``{dimension: text}``, a set
    dimension as a list. A value that cannot be read is left out: the Runtime admits a card when a side lacks the value."""
    values: dict[str, Any] = {}
    for name, source in sorted(sources.items()):
        path = root / source["file"] if root is not None else None
        try:
            if path is None or not path.is_file() or path.stat().st_size > MAX_DIMENSION_FILE_BYTES:
                continue
            with path.open("r", encoding="utf-8") as handle:
                text = handle.read(MAX_DIMENSION_FILE_BYTES)
            document: Any = (
                json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
            )
        except (OSError, UnicodeError, ValueError, yaml.YAMLError):
            continue
        for field_path in source["paths"]:
            field: Any = document
            for key in field_path.split("."):
                field = field.get(key) if isinstance(field, dict) else None
            value = _dimension_value(field)
            if value is not None:
                values[name] = value
                break
    return values


def read_fixed_note(path: Path) -> str | None:
    """The configured fixed note: a small UTF-8 text file's content, or None when it cannot be read, is empty or too long."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            text = handle.read(MAX_FIXED_NOTE_BYTES + 1)
    except (OSError, UnicodeError):
        return None
    text = text.strip()
    if not text or len(text) > MAX_FIXED_NOTE_CHARS:
        return None
    return text


def read_token(path: Path) -> str | None:
    """The model's token as read from its file (one line); None when the file cannot be read or is empty."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            text = handle.read(MAX_TOKEN_FILE_BYTES)
    except (OSError, UnicodeError):
        return None
    return text.strip() or None


# 关坑判断也可以直接沿用 worker 用的 opencode 模型服务：地址、令牌和请求头都从 opencode 配置里那个 provider 的 options 读。
# 依次找环境变量 OPENCODE_CONFIG 列的文件（运行目录里的钩子配置可能排在前面）和 opencode 的默认配置文件，取第一个有这个 provider 的。
SUMMARY_PROVIDER_CONFIG_ENV = "OPENCODE_CONFIG"
SUMMARY_PROVIDER_CONFIG = Path("~/.config/opencode/opencode.json")
# opencode 配置里引用环境变量的写法：{env:名字}
ENV_REFERENCE = re.compile(r"\{env:([A-Za-z0-9_]+)\}")


def _resolve_env(value: Any) -> str:
    """An opencode config value as a string, each ``{env:NAME}`` replaced by the environment variable (empty when unset)."""
    return ENV_REFERENCE.sub(
        lambda match: os.environ.get(match.group(1), ""), "" if value is None else str(value)
    )


def _provider_options(config: Any, name: str) -> dict[str, Any] | None:
    """The ``options`` of provider ``name`` in one opencode config (``baseURL``, ``apiKey``, ``headers``), each value with
    its ``{env:NAME}`` replaced; None when the config has no such provider or its options are not a mapping."""
    try:
        providers = config.get("provider") or {}
        options = (providers[name] or {}).get("options") or {}
    except (AttributeError, KeyError, TypeError):
        return None
    if not isinstance(options, dict):
        return None
    headers = options.get("headers") or {}
    return {
        "baseURL": _resolve_env(options.get("baseURL")).strip(),
        "apiKey": _resolve_env(options.get("apiKey")).strip(),
        "headers": {str(key): _resolve_env(value) for key, value in headers.items()}
        if isinstance(headers, dict)
        else {},
    }


def _read_opencode_config(path: Path) -> Any:
    """One opencode config file as parsed data: as JSON first (opencode writes it with tabs, which YAML cannot read),
    else as YAML; None when it cannot be read or parsed."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    for parse in (json.loads, yaml.safe_load):
        try:
            return parse(text)
        except (ValueError, yaml.YAMLError):
            continue
    return None


def summary_provider(settings: BridgeSettings) -> dict[str, Any] | None:
    """The opencode provider the closing judgement uses: the first config that has it, among the files
    ``OPENCODE_CONFIG`` lists (the run directory's hook config comes first) and then opencode's default file. None
    when no provider is set or no config has it."""
    if not settings.summary_provider:
        return None
    listed = os.environ.get(SUMMARY_PROVIDER_CONFIG_ENV, "")
    paths = [Path(part.strip()).expanduser() for part in listed.split(",") if part.strip()]
    for path in [*paths, SUMMARY_PROVIDER_CONFIG.expanduser()]:
        options = _provider_options(_read_opencode_config(path), settings.summary_provider)
        if options is not None:
            return options
    return None


def summary_endpoint(settings: BridgeSettings) -> str:
    """The closing judgement's model endpoint: its setting, else the opencode provider's ``baseURL``."""
    provider = summary_provider(settings) or {}
    return settings.summary_endpoint or provider.get("baseURL", "")


def summary_token(settings: BridgeSettings) -> str | None:
    """The closing judgement's token: from its file when one is set, else the opencode provider's ``apiKey``. None when
    the file cannot be read; empty when there is no token."""
    if settings.summary_token_file is not None:
        return read_token(settings.summary_token_file)
    provider = summary_provider(settings) or {}
    return provider.get("apiKey", "")


def summary_headers(settings: BridgeSettings) -> dict[str, str]:
    """The extra request headers the opencode provider needs; empty when the endpoint comes from the setting."""
    return (
        (summary_provider(settings) or {}).get("headers", {})
        if not settings.summary_endpoint
        else {}
    )


def _summary_ready(settings: BridgeSettings) -> tuple[bool, str]:
    """Whether the closing judgement can run with these settings, and what the settings check should say about it."""
    provider = summary_provider(settings)
    if settings.summary_provider and provider is None:
        return (
            False,
            f"要用模型判断，但在 opencode 配置里找不到模型服务 {settings.summary_provider}",
        )
    missing = [
        name
        for name, value in (
            ("summary_endpoint", summary_endpoint(settings)),
            ("summary_model", settings.summary_model),
        )
        if not value
    ]
    if missing:
        return False, "要用模型判断，但没填 " + " 和 ".join(missing)
    if settings.summary_token_file is not None and read_token(settings.summary_token_file) is None:
        return False, f"令牌文件读不到或是空的：{settings.summary_token_file}"
    return True, f"模型 {settings.summary_model}"


def _absolute(value: str) -> Path | None:
    return Path(value.strip()).expanduser().resolve() if value.strip() else None


def _paths(value: Any) -> tuple[Path, ...]:
    """A setting that lists files: a list, or text with the paths one per line or separated by commas or semicolons.
    Absolute paths, in the order written, without blanks or repeats."""
    items = (
        value if isinstance(value, (list, tuple)) else re.split(r"[,，;；\n]+", str(value or ""))
    )
    found: list[Path] = []
    for item in items:
        path = _absolute(str(item))
        if path is not None and path not in found:
            found.append(path)
    return tuple(found)


def _positive_number(value: Any, *, default: float) -> float:
    """A positive number, accepted as text too (the settings form sends strings); anything else is ``default``."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _flag(value: Any, *, default: bool) -> bool:
    """A yes/no setting: a boolean as is, text by its yes/no words, anything else ``default``.

    YAML 1.1 already reads a bare ``on`` / ``off`` / ``yes`` / ``no`` as a boolean, so both spellings agree.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return default


def _recall_mode(value: Any) -> str:
    """``recall_mode``: ``normal``、``all``、``none`` 之一（不分大小写）；其他写法按 ``normal``。"""
    text = str(value or "").strip().lower()
    return text if text in RECALL_MODES else "normal"


def _marker_name(value: Any) -> str:
    """``always_push_marker``：一个不带目录的文件名；不是文字、空或带目录的写法按默认值。"""
    text = value.strip() if isinstance(value, str) else ""
    if text and text not in {".", ".."} and "/" not in text and os.sep not in text:
        return text
    return ALWAYS_PUSH_MARKER


def _declare_always_push(where: Path, marker: str) -> bool:
    """Put the marker file of the ``all`` arm into a graph run's directory (once); False when it could not be written."""
    path = where / marker
    try:
        if not path.exists():
            path.touch()
    except OSError:
        logger.warning("召回方式为 all：标记文件写不进去：%s", path)
        return False
    return True


def _metadata(session: Any) -> dict[str, Any] | None:
    """The session's plugin metadata store (plugins own their sub-keys); absent on stand-in objects."""
    value = getattr(session, "plugin_metadata", None)
    return value if isinstance(value, dict) else None


def _saved_binding(session: Any) -> dict[str, Any] | None:
    """The Runtime session a previous plugin instance bound this session to, if the session remembers one."""
    metadata = _metadata(session)
    binding = metadata.get(METADATA_KEY) if metadata is not None else None
    if (
        isinstance(binding, dict)
        and isinstance(binding.get("handle"), str)
        and isinstance(binding.get("session_ref"), str)
    ):
        return binding
    return None


_CHECK_REASONS = {
    "endpoint_untrusted": "地址文件不可信（{message}）",
    "endpoint_unavailable": "找不到或读不了地址文件（{message}）：记忆服务可能没有启动，或路径不对",
    "protocol_incompatible": "协议版本不匹配（{message}）",
    "token_untrusted": "令牌文件不可信（{message}）",
    "token_unavailable": "读不了令牌文件（{message}）",
    "transport_error": "连不上记忆服务（{message}）：它可能刚退出，或 socket 路径不对",
    "unauthorized": "令牌不被接受：地址文件指向的令牌与记忆服务自己的不一致",
    "forbidden": "记忆服务拒绝了连接：它只接受同一用户的连接",
    "runtime_down": "刚刚连不上，暂停尝试中：稍等十几秒再试",
}
_CheckLine = tuple[str, bool, str]


def _check_reason(reply: Reply, timeout: float) -> str:
    """Why a call to the Runtime failed, in words the person at the settings page can act on."""
    if reply.code == "timeout":
        return f"记忆服务在 {timeout:g} 秒内没有应答"
    template = _CHECK_REASONS.get(reply.code, "{code}（{message}）")
    return template.format(code=reply.code, message=reply.message)


def _check_result(lines: list[_CheckLine]) -> dict[str, Any]:
    """The shape the settings page shows: one verdict, and the lines that led to it."""
    return {
        "ok": all(ok for _label, ok, _text in lines),
        "lines": [{"label": label, "ok": ok, "text": text} for label, ok, text in lines],
    }


def hook_config_line(url: str) -> str:
    """The ``.opencode/opencode.json`` body that loads the step-recall hook, with the given hook server address."""
    return json.dumps({"plugin": [[str(HOOK_FILE), {"url": url}]]}, ensure_ascii=False)


def node_tags(name: str) -> list[str]:
    """The tags that name a graph node's work, from a session named after the node ``graph:<node>``: the sub-graph and
    the node without its branch number (``graph:kernel-impl:branch-1-run-20pct`` → ``kernel-impl``, ``run-20pct``).
    The session that verifies a node is named after it too (``graph:verify:<node>``) and gets the same tags. The
    one-shot session that only reads a verdict (``graph:verdict-fallback``) names no node.
    A card lists the tags it suits in backticks; empty for a session that is not a graph node."""
    if not name.startswith("graph:") or name == "graph:verdict-fallback":
        return []
    node = re.sub(r"^verify:", "", name[len("graph:") :])
    if ":" not in node:
        return [node]
    graph, leaf = node.split(":", 1)
    leaf = re.sub(r"^branch-\d+-", "", leaf)
    # a node that is itself one branch (``design-branches:branch-0``) has no name a card could list
    return [graph, leaf] if not re.fullmatch(r"branch-\d+", leaf) else [graph]


def _session_name(session: Any) -> str:
    """The name of the session's config, when it has one."""
    return str(getattr(getattr(session, "config", None), "name", "") or "")


def _with_start(start: dict[str, Any] | None, answer: dict[str, Any]) -> dict[str, Any]:
    """The hook takes one injection per call: the node's opening cards come first, then the card for a first call
    that failed."""
    if start is None:
        return answer
    if "inject" not in answer:
        return start
    return {
        "inject": {
            "text": f"{start['inject']['text']}\n\n{answer['inject']['text']}",
            "record_refs": [*start["inject"]["record_refs"], *answer["inject"]["record_refs"]],
        }
    }


class CrowdMemoryPlugin(Plugin):
    """Reports worker sessions to a CrowdMemory Runtime and injects the cards that match a failure, and the ones
    that suit the node a graph executor has just begun."""

    def __init__(self, config: PluginConfig, config_path: Path | None) -> None:
        super().__init__(config, config_path)
        self.settings = BridgeSettings.from_extra(config.extra)
        self.client = self._new_client(self.settings)
        self.sessions: dict[str, RecallSession] = {}
        self.totals: Counter[str] = Counter()
        self._web_router = None
        self._cards: tuple[float, dict[str, Any]] | None = (
            None  # when the cards were last read over every run
        )

    @staticmethod
    def _new_client(settings: BridgeSettings) -> IngressClient | None:
        return (
            IngressClient(settings.endpoint, ADAPTER_ID, timeout=settings.timeout)
            if settings.endpoint is not None
            else None
        )

    @classmethod
    def config_hints(cls) -> dict[str, str]:
        """What each setting means, shown under it on the console's settings page."""
        return {
            "endpoint": "记忆服务（Runtime）的 endpoint.json 路径，也可以填它所在的目录；留空则不接入，插件空转。",
            "project": "会话归属的项目，要与卡片适用范围里的 project 一致；卡片按项目隔离。",
            "inject": "命中经验卡时是否注入给 worker。false 是对照组：只上报失败与结局，不推送卡片。",
            "recall_mode": (
                "召回方式，三选一。normal：按正常的扣留机制处理（试推的卡掷硬币）。all：跳过扣留、全部下发——"
                "graph 运行的会话开始时，在它的目录里放一个标记文件（always_push_marker），记忆服务据此对这次运行"
                "的会话不扣留；记忆服务本机配置的 withhold.none_if_file 要写同一个文件名。每次推送几张、多少字符"
                "仍由记忆服务的配置定。none：跳过扣留、全部不下发，就是对照组（只上报失败与结局，不推送卡片），"
                "与 inject 为 false 相同。改了只对此后新开的会话生效。"
            ),
            "always_push_marker": (
                "召回方式为 all 时放在运行目录里的标记文件名（不带目录）；要和记忆服务本机配置 "
                "withhold.none_if_file 写的一致。"
            ),
            "timeout_seconds": "单次调用记忆服务的超时（秒）；超时按这次没有召回处理，不影响会话。",
            "write_notes": (
                "会话里出现“真实的命令失败 → 改了文件或执行了别的命令 → 同一条命令重跑通过”时，是否代写一条经验笔记"
                "（卡片草稿）交给记忆服务。只读命令的失败、agent 自己打印的退出码不算坑；只看不动手的命令也不算修法。"
                "改动只对此后新开的会话生效。"
            ),
            "node_start_push": (
                "graph 工作流的执行节点一开始，就按节点名向记忆服务要适用于这个节点的经验卡（环境配方、工具约束、"
                "规范），在第一条工具调用之后送到模型面前，每个节点只问一次。复核这个节点的会话也收同一批卡"
                "（它独立重跑时用同一个环境），其余仍不进记忆。卡片要在适用范围里用反引号列出适用节点。"
                "记忆服务那边要把 session_start 推送策略配成“必须命中符号”（否则每个节点都会被推前三张）；"
                "inject 为 false 时不推。"
            ),
            "node_start_notes_file": (
                "节点开始的固定提示：一个文本文件的路径。graph 工作流每个节点（执行者和复核）的第一条工具调用之后，"
                "把文件里的文字固定插入一次，不经过记忆服务、不会被试验扣留、不占卡片名额。"
                "用来放这台机器上的固定信息，例如工作流点名的技能在哪些目录。留空则不插入；inject 为 false 时也不插入。"
            ),
            "node_start_notes_by_tag": (
                "按节点给的固定提示：写成“节点标签: 文件路径”，YAML 或 JSON。节点的标签是子图名和去掉分支号的节点名"
                "（kernel-impl:branch-1-run-20pct 的标签是 kernel-impl 和 run-20pct）。节点的标签在这里出现时，"
                "读对应的文件，代替上面的 node_start_notes_file；没出现的节点仍读 node_start_notes_file。"
                "适合把一类节点的做法只发给这类节点。"
            ),
            "dimension_sources": (
                "任务维度：从运行目录（graph 运行的工作目录）的文件里读出这次任务的维度值（哪个算子、哪些范式、"
                "哪代 NPU），在会话开始时报给记忆服务；写了适用范围的卡只在维度值对得上时才推。填 YAML，每项"
                "“维度名: {file: 相对运行目录的路径, path: 文件里的字段路径}”：标量给字符串，列表给字符串数组；"
                "文件是模型写的、字段名不固定时，path 可以列几个候选，按顺序取第一个读得到的。"
                "记忆服务的 profile 必须声明这些维度，否则会话开始会被拒。留空则不报。"
            ),
            "write_summary": (
                "节点收尾时判断仍然开着的坑（换了做法绕过去、没有原样重跑通过）后来解决了没有：规则先找候选，"
                "模型判断，程序核对模型引用的证据。按结论写成建议卡（类型 pitfall，不带修法），每个节点最多 3 条。"
                "只对干活的会话生效，write_notes 为 false 时不做。"
            ),
            "review_failures": (
                "默认关闭。打开后，找失败时把模型判断打开：规则认出的每一条失败都问模型是不是需要助手处理的问题（例如命令运行就是为了看它"
                "会不会报错，报错正是它要的答案）。模型两次都说不需要处理、并且引用的输出原文核对无误，才不算失败；"
                "模型没有回答或说法不一的仍算失败。每条失败问两次，worker 要等模型回答（最多 45 秒）。"
                "只查看的命令（例如 ls、grep）报的错不问模型，照旧算坑。模型的地址、名字、令牌与关坑判断共用。"
                "在四个算子的 348 条记录上试过：去掉了 38 条误判中的 12 条，同时也去掉了 231 条真失败中的 5 条，每条失败多等 4 秒左右。"
            ),
            "summary_endpoint": "模型判断用的模型地址（OpenAI 兼容的 chat/completions）。留空则用 summary_provider 指定的模型服务的地址；都没有则不做模型判断。",
            "summary_model": "模型判断用的模型名。",
            "history_event_logs": (
                "运行页“经验回流”里“此前 N 次运行”的对照，默认只读这个控制台自己以前的运行。几个控制台并行跑、"
                "共用同一个记忆服务时，把它们的事件库路径写在这里（console/.workflow-controller/events.db，"
                "每行一个，或用逗号隔开），对照会把它们都算上；几个控制台共用一份设置时把它们全列上即可，"
                "自己的那份会自动跳过。只读，不写那些文件；读不了的会在页面上说明。"
            ),
            "summary_token_file": (
                "关坑判断用的模型令牌文件（绝对路径，只属于本用户、权限 0600，一行令牌）。"
                "留空则用 summary_provider 指定的模型服务的令牌；都没有则不带令牌。令牌不进设置、不进日志。"
            ),
            "summary_provider": (
                "关坑判断直接沿用 worker 用的 opencode 模型服务：填 opencode 配置里 provider 的名字（如 cannbot）。"
                "地址、令牌和请求头都从那里读，不用再填 summary_endpoint 和 summary_token_file。"
            ),
        }

    @classmethod
    async def check_config(cls, fields: dict[str, Any]) -> dict[str, Any]:
        """Try settings as typed on the settings page (they need not be saved) against the Runtime."""
        lines: list[_CheckLine] = []
        project = str(fields.get("project") or "").strip()
        lines.append(
            ("project", bool(project), f"会话归属项目 {project}" if project else "不能为空")
        )
        settings = BridgeSettings.from_extra(fields)
        lines.append(
            (
                "工作方式",
                True,
                "命中卡片时注入给 worker" if settings.inject else "对照组：只上报，不推送卡片",
            )
        )
        if settings.recall_mode == "all":
            lines.append(
                (
                    "全部下发",
                    settings.inject,
                    f"graph 运行的会话开始时在它的目录里放 {settings.always_push_marker}；"
                    "记忆服务的 withhold.none_if_file 要写同一个文件名"
                    if settings.inject
                    else "inject 为 false：不问卡，全部下发不生效",
                )
            )
        if settings.node_start_push:
            lines.append(
                (
                    "节点开始推送",
                    settings.inject,
                    "执行节点一开始按节点名要卡；记忆服务的 session_start 策略需为 require: [code_symbol]"
                    if settings.inject
                    else "inject 为 false：节点开始时不问也不推",
                )
            )
        if settings.dimension_sources.strip():
            sources = parse_dimension_sources(settings.dimension_sources)
            lines.append(
                (
                    "任务维度",
                    bool(sources),
                    "、".join(
                        f"{name} ← {source['file']} 的 {' 或 '.join(source['paths'])}"
                        for name, source in sorted(sources.items())
                    )
                    if sources
                    else "不是“维度名: {file, path}”这种写法",
                )
            )
        if settings.node_start_notes_file is not None:
            note = read_fixed_note(settings.node_start_notes_file)
            lines.append(
                (
                    "节点开始固定提示",
                    note is not None and settings.inject,
                    "inject 为 false：读得到也不插入"
                    if note is not None and not settings.inject
                    else f"文件可读（{len(note)} 字符），每个节点的第一条工具调用之后插入一次"
                    if note is not None
                    else f"文件读不到、是空的或超过 {MAX_FIXED_NOTE_CHARS} 字符：{settings.node_start_notes_file}",
                )
            )
        if settings.node_start_notes_by_tag:
            unreadable = [
                f"{tag} ← {path}"
                for tag, path in sorted(settings.node_start_notes_by_tag.items())
                if read_fixed_note(path) is None
            ]
            lines.append(
                (
                    "按节点的固定提示",
                    settings.inject and not unreadable,
                    "inject 为 false：读得到也不插入"
                    if not unreadable and not settings.inject
                    else "、".join(unreadable)
                    if unreadable
                    else f"{len(settings.node_start_notes_by_tag)} 个节点的文件都可读，各在第一条工具调用之后插入一次",
                )
            )
        if settings.review_failures and any(
            (summary_endpoint(settings), settings.summary_model, settings.summary_provider)
        ):
            ready, text = _summary_ready(settings)
            lines.append(
                ("找失败的模型判断", ready, text if ready else "找失败的模型判断用不了：" + text)
            )
        if settings.write_summary:
            ready, text = _summary_ready(settings)
            lines.append(
                (
                    "关坑判断",
                    ready and settings.write_notes,
                    "write_notes 为 false：开着也不判断"
                    if ready and not settings.write_notes
                    else text,
                )
            )
        # the class has no hook server to read the port from: the status view's step_hook.config has the exact line
        lines.append(
            (
                "步级召回",
                True,
                "把这一行的端口换成控制台的 hook 端口，写进运行目录的 .opencode/opencode.json，"
                "卡片就会在失败后的下一步送到模型面前："
                + hook_config_line("http://localhost:<hook 端口>"),
            )
        )
        if settings.endpoint is None:
            lines.append(("endpoint", False, "未填写：插件不会接入记忆服务"))
            return _check_result(lines)
        try:
            endpoint = load_endpoint(settings.endpoint)
        except EndpointError as exc:
            lines.append(
                (
                    "endpoint",
                    False,
                    _check_reason(
                        Reply(False, code=exc.code, message=exc.message), settings.timeout
                    ),
                )
            )
            return _check_result(lines)
        where = f"socket {endpoint.socket_path}"
        lines.append(
            (
                "endpoint",
                True,
                f"地址文件可用（{where}）"
                if endpoint.tcp is None
                else f"地址文件可用（回环端口 {endpoint.tcp[1]}）",
            )
        )
        client = IngressClient(settings.endpoint, ADAPTER_ID, timeout=settings.timeout)
        try:
            ingress = await client.ingress_status()
            if not ingress.ok:
                lines.append(("连接", False, _check_reason(ingress, settings.timeout)))
                return _check_result(lines)
            lines.append(("连接", True, "记忆服务可达，令牌被接受"))
            status = await client.runtime_status()
        finally:
            await client.close()
        if not status.ok:
            lines.append(("卡库同步", False, _check_reason(status, settings.timeout)))
            return _check_result(lines)
        lines.append(("身份", True, f"记忆服务的身份是 {status.result.get('host_id') or '未知'}"))
        sync = status.result.get("release_sync")
        for group, item in sync.items() if isinstance(sync, dict) else []:
            state = item.get("status") if isinstance(item, dict) else None
            lines.append(
                (
                    "卡库同步",
                    state == "activated",
                    f"{group}：{state}" + ("，可以召回" if state == "activated" else ""),
                )
            )
        if not sync:
            lines.append(("卡库同步", False, "记忆服务没有配置卡库来源"))
        outbox = status.result.get("outbox") or {}
        lines.append(("待上传", True, f"{outbox.get('pending', 0)} 份记录等待上传"))

        return _check_result(lines)

    def apply_config(self) -> None:
        """Take effect when the console saves this plugin's settings: the kernel calls it after every save."""
        settings = BridgeSettings.from_extra(self.config.extra)
        moved = (settings.endpoint, settings.timeout) != (
            self.settings.endpoint,
            self.settings.timeout,
        )
        self.settings = settings
        if moved:
            if self.client is not None:
                with contextlib.suppress(RuntimeError):
                    spawn(self.client.close())
            self.client = self._new_client(settings)
            logger.info("crowdmemory: endpoint changed to %s", settings.endpoint)

    # ---- lifecycle ----

    def install(self, ctx: PluginContext) -> None:
        """Subscribe to the worker's tool results, the boundary and the outcome; declare the boundary gate."""
        super().install(ctx)
        bus = ctx.bus
        bus.observe_awaited(EventType.TOOL_USE, self._on_tool_use)
        bus.observe_awaited(EventType.TOOL_RESULT, self._on_tool_result)
        bus.observe_awaited(EventType.TOOL_CALL, self._on_tool_call)
        bus.observe_awaited(EventType.SUBAGENT_STOP, self._on_subagent_stop)
        bus.observe_awaited(EventType.SESSION_OUTCOME, self._on_outcome)
        bus.observe_awaited("session_delete", self._on_session_delete)
        bus.intercept("iteration_boundary", self._on_boundary, priority=BOUNDARY_PRIORITY)
        # 步级召回的入口：opencode 内的钩子带着刚结束的工具调用回调这里
        if ctx.hook_server is not None:
            self.register_hook_routes(ctx.hook_server, [("POST", HOOK_PATH, self._on_hook_request)])
        if self.client is None:
            logger.warning("crowdmemory plugin loaded without an endpoint; recall stays inactive")
        else:
            logger.info(
                "crowdmemory plugin installed (endpoint=%s, project=%s, inject=%s)",
                self.settings.endpoint,
                self.settings.project,
                "inject" if self.settings.inject else "control (report only)",
            )

    def uninstall(self) -> None:
        """Detach from the bus and release the HTTP session."""
        bus = self._ctx.bus
        bus.detach_awaited_observer(EventType.TOOL_USE, self._on_tool_use)
        bus.detach_awaited_observer(EventType.TOOL_RESULT, self._on_tool_result)
        bus.detach_awaited_observer(EventType.TOOL_CALL, self._on_tool_call)
        bus.detach_awaited_observer(EventType.SUBAGENT_STOP, self._on_subagent_stop)
        bus.detach_awaited_observer(EventType.SESSION_OUTCOME, self._on_outcome)
        bus.detach_awaited_observer("session_delete", self._on_session_delete)
        bus.detach_interceptor("iteration_boundary", self._on_boundary)
        for state in self.sessions.values():
            self._cancel_verdict_timer(state)
        self.sessions.clear()
        if self.client is not None:
            with contextlib.suppress(RuntimeError):
                spawn(self.client.close())

    def get_web_router(self) -> Any | None:
        """The recall status and per-session views, resolved to the live plugin instance per request."""
        if self._web_router is None:
            self._web_router = build_router(
                lambda: self._ctx.services.plugin_by_name(self.config.name) or self
            )
        return self._web_router

    # ---- observations (awaited: in-memory only, so they never delay the worker's stream) ----

    async def _on_tool_use(self, event: Event) -> None:
        state = self._tracked_state(event.session_id)
        if state is not None:
            data = event.data
            state.remember_input(str(data.get("id") or ""), data.get("input"))

    async def _on_tool_result(self, event: Event) -> None:
        """Keep a tool result's text for the TOOL_CALL that follows: a failure can hide behind a zero exit status."""
        state = self._tracked_state(event.session_id)
        if state is not None:
            data = event.data
            state.remember_output(str(data.get("tool_use_id") or ""), data.get("content"))

    async def _on_tool_call(self, event: Event) -> None:
        session = self._worker(event.session_id)
        if session is None:
            return
        state = self._state_for(event.session_id, session)
        data = event.data
        call_id = str(data.get("tool_use_id") or "")
        tool_input = state.take_input(call_id)
        # 钩子已经把这次失败报给 Runtime 了：内核为同一次调用发来的事件不再上报
        hooked = state.was_hooked(
            str(data.get("name") or "").lower(),
            tool_key(tool_input, str(data.get("name") or "").lower())
            if isinstance(tool_input, dict)
            else None,
            time.monotonic(),
        )
        if hooked:
            return
        observation = from_tool_call(
            data,
            tool_input,
            iteration=event.iteration,
            fallback_ref=event.id,
            output=state.take_output(call_id),
            # 内核事件的 timestamp 才是这次调用结束的时刻：它可能要到轮次结尾才冲刷出去
            at=event.timestamp,
        )
        if observation is not None:
            state.iteration = event.iteration or state.iteration
            self._count_failure(observation)
            state.observe(observation)

    async def _on_subagent_stop(self, event: Event) -> None:
        session = self._worker(event.session_id)
        if session is None:
            return
        data = event.data
        agent_id = str(data.get("agent_id") or "")
        if not agent_id:
            return
        state = self._state_for(event.session_id, session)
        agent_type = str(data.get("agent_type") or "")
        messages = data.get("messages")
        observations = (
            from_normalized_messages(
                messages,
                source=f"subagent:{agent_type or 'unknown'}",
                iteration=state.iteration,
                agent_key=agent_id[-12:],
            )
            if isinstance(messages, list)
            else []
        )
        state.note_subagent(
            SubagentStop(
                agent_id=agent_id,
                agent_type=agent_type,
                # 钩子在失败发生时已经报过这些调用（子代理的消息流要等它结束才到）：按调用 id 认出来
                observations=[
                    item for item in observations if not state.hook_reported(item.call_id)
                ],
            )
        )

    # ---- the boundary: flush, and inject when a failure went unrecovered ----

    async def _on_boundary(self, event: Event) -> InterceptResult | None:
        session = self._worker(event.session_id)
        if session is None:
            return None
        state = self._state_for(event.session_id, session)
        iteration = int(event.data.get("iteration") or 0)
        async with state.lock:
            reachable = await self._settle(state, session)
            failure = undigested_failure(state.live_window())
            # 钩子已经在失败的那一刻为它要过卡片了：这里不再要第二遍
            asked = failure is not None and state.asked_about(failure.call_ref)
            state.roll()
            if failure is None or asked or not reachable or not self.settings.inject:
                return None
            limit = self._iteration_limit(session)
            if iteration >= limit:
                # The loop turns down a boundary block on its last iteration, so a recall here would never
                # reach the worker — while the Runtime would still record it as pushed. Graph nodes run a
                # single iteration unless the run allows one more.
                state.note_error(
                    "recall",
                    "no_next_iteration",
                    f"会话最多跑 {limit} 轮，已是最后一轮：召回没有可注入的下一轮",
                )
                self.totals["no_next_iteration"] += 1
                return None
            step = state.next_step()
            inject = await self._ask_for_card(state, session, step, failure.call_ref)
            if inject is None:
                return None
            refs = state.record_push(iteration, inject, where="boundary", step=step)
            logger.info(
                "crowdmemory: recall for %s after iteration %d (%s)",
                event.session_id[:12],
                iteration,
                self._card_labels(inject),
            )
            # The loop renders feedback through a Jinja template that HTML-escapes it (autoescape is on for a
            # string template), which would rewrite every ``&&``, ``2>&1`` and quote in a card's commands.
            # ``Markup`` is the one string that template passes through verbatim.
            return InterceptResult(
                action="block",
                feedback=Markup(recall_feedback(str(inject["text"]))),
                reason=f"crowdmemory:after_failure:{','.join(refs)}"[:120],
                source=self.config.name,
            )

    # ---- the outcome: flush, translate, seal ----

    async def _on_outcome(self, event: Event) -> None:
        reviewer = self.sessions.get(event.session_id)
        if reviewer is not None and reviewer.reviewer:
            await self._seal_reviewer(event, reviewer)
            return
        session = self._worker(event.session_id)
        if session is None:
            return
        kind = str(event.data.get("kind") or "")
        if kind == "paused":
            return
        reason = str(event.data.get("stop_reason") or "")
        state = self._state_for(event.session_id, session)
        async with state.lock:
            if state.ended:
                return
            await self._settle(state, session)
            state.roll()
            # the node's closing notes come first: the failures held back until now would otherwise hang their
            # signatures on them
            await self._resolve_node(state, session)
            await self._send_held(state, session)
            state.outcome = (kind, reason)
            # A graph node is judged after its executor stopped — by its verifier, or by the engine when it
            # stops the executor for a timeout — so the executor's own exit says nothing about the goal, whichever
            # way it stopped. The run's event log tells whether this session executes a node at all, and what
            # the node came to so far; a session the log does not know is sealed as it stopped.
            node = None
            if state.handle is not None:
                node = await asyncio.to_thread(self._node_verdict, session)
            if node is not None and node not in NODE_TERMINAL:
                self._await_verdict(state, session)
                return
            state.verdict = node
            await self._finish(state, session, *self._sealing(state))

    async def _seal_reviewer(self, event: Event, state: RecallSession) -> None:
        """Seal a node verifier's Runtime session with its own outcome: a check that ran into no pit met its goal,
        one that ran into any was blocked. Left to the Runtime alone, such a session is sealed as interrupted hours
        later, and the center's online ledger then counts every card it was shown as a failure."""
        kind = str(event.data.get("kind") or "")
        if kind == "paused":
            return
        session = self._ctx.services.find_session(event.session_id)
        if session is None:
            self._forget(event.session_id)
            return
        async with state.lock:
            if state.ended:
                return
            pits = state.counts["reviewer_pits"]
            if kind == "completed":
                self.totals["verifier_with_pits" if pits else "verifier_without_pits"] += 1
                await self._finish(
                    state, session, "block" if pits else "complete", f"verifier:pits={pits}"
                )
            else:
                # stopped or failed for a reason of its own: it says about the goal what a worker's own exit would
                await self._finish(
                    state,
                    session,
                    *self._exit_sealing(kind, str(event.data.get("stop_reason") or "")),
                )
        self._forget(event.session_id)

    def _sealing(self, state: RecallSession) -> tuple[str | None, str]:
        """The goal signal and the reason to seal a session with: the node's verdict when it has one."""
        if state.verdict is not None:
            self.totals[f"verdict_{state.verdict}"] += 1
            return NODE_OPERATIONS.get(state.verdict), f"node:{state.verdict}"[:64]
        return self._exit_sealing(*state.outcome or ("", ""))

    @staticmethod
    def _exit_sealing(kind: str, reason: str) -> tuple[str | None, str]:
        """The goal signal of a session that stopped on its own, and the reason to seal it with."""
        return goal_operation(kind, reason), f"{kind}:{reason}"[:64]

    def _await_verdict(self, state: RecallSession, session: Any) -> None:
        """Hold the Runtime session open until the node this session executed has a verdict."""
        # the session may stop again while an earlier wait is still on: one wait at a time
        self._cancel_verdict_timer(state)
        state.verdict_timer = asyncio.create_task(self._seal_with_verdict(state, session))

    async def _seal_with_verdict(self, state: RecallSession, session: Any) -> None:
        """Look the node's verdict up at growing intervals; seal with it, or without it once the wait is over."""
        delay = VERDICT_FIRST_POLL_SECONDS
        waited = 0.0
        while True:
            await asyncio.sleep(delay)
            waited += delay
            delay = min(delay * 2, VERDICT_POLL_SECONDS)
            status = await asyncio.to_thread(self._node_verdict, session)
            if status not in NODE_TERMINAL and waited < VERDICT_WAIT_SECONDS:
                continue
            async with state.lock:
                state.verdict_timer = None
                if state.ended:
                    return
                if status in NODE_TERMINAL:
                    state.verdict = status
                else:
                    self.totals["verdict_timeout"] += 1
                await self._finish(state, session, *self._sealing(state))
            return

    def _node_verdict(self, session: Any) -> str | None:
        """The latest state the graph engine recorded for the node this session executed; None when it kept none."""
        resolver = self._ctx.services.events_db_resolver
        run_id = getattr(getattr(session, "config", None), "run_id", None)
        if resolver is None or not run_id:
            return None
        try:
            uri = f"{Path(resolver(session.id)).as_uri()}?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                rows = db.execute(NODE_VERDICT_QUERY, (run_id, NODE_HISTORY)).fetchall()
        except (OSError, SQLiteError, TypeError, ValueError):
            return None
        status = None
        for (data,) in rows:
            try:
                entry = json.loads(data)
            except ValueError:
                continue
            if (
                isinstance(entry, dict)
                and entry.get("workflow_controller_session_id") == session.id
            ):
                status = str(entry.get("status") or "") or None
        return status

    @staticmethod
    def _cancel_verdict_timer(state: RecallSession) -> None:
        if state.verdict_timer is not None:
            state.verdict_timer.cancel()
            state.verdict_timer = None

    async def _on_session_delete(self, event: Event) -> None:
        self._forget(event.session_id)

    def _forget(self, session_id: str) -> None:
        state = self.sessions.pop(session_id, None)
        if state is not None:
            self._cancel_verdict_timer(state)

    # ---- step recall: the opencode-side hook reports a finished tool call ----

    async def _on_hook_request(self, request: web.Request) -> web.Response:
        """The route on the kernel's hook server; it answers through the live plugin instance after a reload too."""
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = None
        live = None
        if getattr(self, "_ctx", None) is not None:
            live = self._ctx.services.plugin_by_name(self.config.name)
        return web.json_response(
            await (live or self).after_tool(body) if isinstance(body, dict) else {}
        )

    async def after_tool(self, body: dict[str, Any]) -> dict[str, Any]:
        """See the tool call the hook just reported: forward it, answer with the card for the model's next step."""
        self.totals["hook_calls"] += 1
        session = self._session_for_native(str(body.get("session_id") or ""))
        if session is None:
            self.totals["hook_untracked"] += 1
            return {}
        if self.client is None:
            # Nothing to report and no card to ask for: the hook only hands a graph node its fixed note.
            return await self._open_node(self._state_for(session.id, session), session) or {}
        state = self._state_for(session.id, session)
        observation = observe(body, iteration=state.iteration or 1)
        if observation is None:
            return {}
        if not observation.ok:
            observation = await self._review_failure(observation, body.get("output"))
        self._count_failure(observation)
        if state.reviewer:
            # A node's verifier re-runs the node's commands in the same environment, so it opens with the same cards;
            # what it observes is a check that did not pass, not a pit to recall a card for or to take a note of.
            # Its real failures are still kept: they decide the session's own outcome (see _seal_reviewer), and once
            # its Runtime session exists they are reported without asking for a card, so that the Runtime keeps their
            # signatures — the center reads from them whether the pit a card it was shown is about occurred all the same.
            async with state.lock:
                start = await self._open_node(state, session)
                if not observation.ok and not is_probe(observation.command, observation.exit_code):
                    state.note_pit(observation)
                    if state.handle is not None:
                        await self._event(
                            state,
                            session,
                            "tool.result",
                            observation.payload(state.root),
                            f"tool:{observation.call_ref}",
                            occurred_at=observation.at,
                        )
                return start or {}
        async with state.lock:
            # the node's opening (the fixed note, then the cards) comes before anything is reported: the Runtime pushes
            # at a session's start only while no failure is waiting for it
            start = await self._open_node(state, session)
            if not observation.ok:
                answer = await self._report_failure_at_step(state, session, observation)
            else:
                if observation.worth_forwarding():
                    await self._report_success_at_step(state, session, observation)
                answer = {}
            return _with_start(start, answer)

    async def _review_failure(self, observation: ToolObservation, output: Any) -> ToolObservation:
        """A failure the rule found with the model's judgement of whether it is a problem the agent has to deal with
        (``review.py``): the same failure when the model is off or not configured."""
        if not self.settings.review_failures:
            return observation
        client = self._summary_client()
        if client is None:
            return observation
        reviewed, review = await asyncio.to_thread(
            FailureReviewer(client).review, observation, output
        )
        if review is not None:
            self.totals[f"failure_review_{review.kind}"] += 1
        return reviewed

    def _count_failure(self, observation: ToolObservation) -> None:
        """Count a failure by how it was found: the exit status, a status the command printed, or a sign in its
        output — the last also by which sign. A negative-case suite meant to fail is counted on its own."""
        if observation.ok and observation.cause != EXPECTED:
            return
        key = (
            "failures_expected"
            if observation.cause == EXPECTED
            else f"failures_{observation.cause}"
        )
        self.totals[key] += 1
        if observation.cause_reason:
            self.totals[f"failure_sign_{observation.cause_reason}"] += 1

    def _fixed_note(self, state: RecallSession, session: Any) -> str | None:
        """The configured fixed note of a graph node's session, once per Runtime session; None when the node gets none."""
        path = self._notes_file(session)
        if path is None or state.note_given or not self.settings.inject:
            return None
        state.note_given = True
        text = read_fixed_note(path)
        if text is None:
            # one complaint per session: the file is looked at again at the next node, and the settings check names it
            state.note_error(
                "fixed_note",
                "notes_file_unreadable",
                f"读不到固定提示 {path}",
            )
            self.totals["fixed_note_failed"] += 1
            logger.warning(
                "crowdmemory: fixed note for %s not inserted: %s unreadable, empty or too long",
                session.id[:12],
                path,
            )
            return None
        self.totals["node_start_notes_injected"] += 1
        return fixed_note(text, reviewer=state.reviewer)

    def _notes_file(self, session: Any) -> Path | None:
        """The fixed note a graph node's session reads: the file listed for one of its tags, else the one file for every
        node; None when the node gets none (a session outside the graph, or nothing configured)."""
        tags = node_tags(_session_name(session))
        if not tags:
            return None
        by_tag = self.settings.node_start_notes_by_tag
        return next(
            (by_tag[tag] for tag in tags if tag in by_tag), self.settings.node_start_notes_file
        )

    async def _open_node(self, state: RecallSession, session: Any) -> dict[str, Any] | None:
        """What the hook inserts right after a graph node's first tool call: the fixed note (when configured) and the
        node's opening cards, as one injection whatever combination arrives."""
        note = self._fixed_note(state, session)
        cards = await self._push_at_node_start(state, session, note=note)
        if cards is not None or note is None:
            return cards
        state.record_push(state.iteration or 1, {"trigger": "fixed_note"}, where="node_start")
        logger.info(
            "crowdmemory: node-start fixed note for %s%s",
            session.id[:12],
            " [verifier]" if state.reviewer else "",
        )
        return {"inject": {"text": note, "record_refs": []}}

    async def _push_at_node_start(
        self, state: RecallSession, session: Any, *, note: str | None = None
    ) -> dict[str, Any] | None:
        """Ask once per Runtime session for the cards that suit the node the session has just begun (its executor's
        work, or the verifier's check of it); what the hook should insert after the node's first tool call, or nothing.
        ``note`` is the fixed note that goes in front of the cards in the same injection."""
        if state.start_asked or not (self.settings.inject and self.settings.node_start_push):
            return None
        state.start_asked = True
        tags = node_tags(str(getattr(getattr(session, "config", None), "name", "") or ""))
        if not tags:
            return None
        step = state.next_step()
        self.totals["node_start_asked"] += 1
        state.counts["node_start_asked"] += 1
        inject, _recall = await self._recall_before_step(
            state, session, step, query_text=" ".join(f"`{tag}`" for tag in tags)
        )
        if inject is None:
            return None
        refs = state.record_push(
            state.iteration or 1,
            inject,
            where="node_start",
            step=step,
            with_fixed_note=note is not None,
        )
        self.totals["node_start_pushed"] += 1
        state.counts["node_start_pushed"] += 1
        lead = reviewer_node_start_recall if state.reviewer else node_start_recall
        if state.reviewer:
            self.totals["node_start_pushed_to_verifier"] += 1
        logger.info(
            "crowdmemory: node-start recall for %s (%s)%s%s",
            session.id[:12],
            self._card_labels(inject),
            " [verifier]" if state.reviewer else "",
            " + fixed note" if note is not None else "",
        )
        text = lead(str(inject["text"]))
        return {"inject": {"text": note + "\n\n" + text if note else text, "record_refs": refs}}

    async def _report_failure_at_step(
        self, state: RecallSession, session: Any, observation: ToolObservation
    ) -> dict[str, Any]:
        """Report one failure the moment it happened and ask for the card; what the hook should insert, or nothing."""
        self.totals["hook_failures"] += 1
        if is_probe(observation.command, observation.exit_code):
            # a read-only command, or a status the agent printed: no pit and nothing to recall. It is reported
            # when the session ends — reported now, it would hang its signature on the next note.
            self.totals["hook_probes"] += 1
            self._remember_hooked(state, observation)
            state.hold(observation)
            return {}
        reply = await self._event(
            state,
            session,
            "tool.result",
            observation.payload(state.root),
            f"tool:{observation.call_ref}",
            occurred_at=observation.at,
        )
        if reply is None or not reply.ok:
            # not reported from here, so the kernel's own event for the call carries it at the boundary
            if reply is None or reply.outage:
                self.totals["dropped"] += 1
            return {}
        state.observe(observation)
        self._accepted(state, observation)
        self._remember_hooked(state, observation)
        # the pit taker sees the failure now: a note may be written when the worker has fixed it
        self._feed(state, observation)
        if not self.settings.inject:
            return {}
        step = state.next_step()
        inject = await self._ask_for_card(state, session, step, observation.call_ref)
        if inject is None:
            return {}
        refs = state.record_push(observation.iteration, inject, where="step", step=step)
        logger.info(
            "crowdmemory: step recall for %s at step %d (%s)",
            session.id[:12],
            step,
            self._card_labels(inject),
        )
        return {"inject": {"text": step_recall(str(inject["text"])), "record_refs": refs}}

    async def _report_success_at_step(
        self, state: RecallSession, session: Any, observation: ToolObservation
    ) -> None:
        """A tool call that went fine: from the session's first failure on it reaches the Runtime at once.

        The Runtime judges a note against the task's tool results in the order they arrive, so the order has to
        be the one the worker lived: a success held back until the boundary would come in after failures that
        happened later.
        """
        if not state.seen_failure:
            # before the first failure a success tells the Runtime nothing worth a call; the kernel's own
            # event of the call is dropped the same way
            self._remember_hooked(state, observation)
            return
        reply = await self._event(
            state,
            session,
            "tool.result",
            observation.payload(state.root),
            f"tool:{observation.call_ref}",
            occurred_at=observation.at,
        )
        if reply is None or not reply.ok:
            if reply is None or reply.outage:
                self.totals["dropped"] += 1
            return
        state.observe(observation)
        self._accepted(state, observation)
        self._remember_hooked(state, observation)
        await self._close_pit(state, session, observation)

    @staticmethod
    def _remember_hooked(state: RecallSession, observation: ToolObservation) -> None:
        """The kernel tells the same call again through its event stream: that report is not forwarded a second time."""
        state.remember_hooked_call(observation.call_id, time.monotonic())
        if observation.source == "main":
            # 主会话的事件用的是 part id，对不上调用 id：按“跑了什么”在随后的一分钟里认它
            state.remember_hooked(
                observation.tool, observation.command or observation.path, time.monotonic()
            )

    def _accepted(self, state: RecallSession, observation: ToolObservation) -> None:
        """Account for a tool result the Runtime took."""
        state.mark(observation.call_ref, "sent")
        self.totals["sent"] += 1
        state.counts["sent"] += 1
        if not observation.ok:
            state.seen_failure = True
            state.latest_real_failure = observation.call_ref

    def _feed(self, state: RecallSession, observation: ToolObservation) -> NoteDraft | None:
        """Show a forwarded tool result to the pit taker; the note for a pit that just closed, if any."""
        if not state.notes_enabled or state.taker is None:
            return None
        draft = state.taker.feed(observation)
        if draft is None:
            return None
        if draft.failure_ref != state.latest_real_failure:
            # another real failure came in between: the Runtime would hang this note on that one
            self.totals["notes_skipped"] += 1
            return None
        return draft

    async def _close_pit(
        self, state: RecallSession, session: Any, observation: ToolObservation
    ) -> None:
        """Write the note for a pit this tool result closed, unless the session wrote all it may."""
        draft = self._feed(state, observation)
        if draft is None:
            return
        if state.counts["notes_written"] >= MAX_NOTES_PER_SESSION:
            self.totals["notes_skipped"] += 1
            return
        # the note is about the fix this result proved: it is dated like the result, not like its sending
        await self._write_note(state, session, draft, at=observation.at)

    async def _write_note(
        self, state: RecallSession, session: Any, draft: NoteDraft, *, at: datetime | None = None
    ) -> None:
        """Send one note for a pit the worker fixed; the Runtime keeps it as a draft only if its own checks pass."""
        self.totals["notes_attempted"] += 1
        logger.info(
            "crowdmemory: note for %s (%s): %s",
            session.id[:12],
            draft.fix_kind,
            draft.title[:100],
        )
        reply = await self._event(
            state, session, "note", dict(draft.payload), f"note:{draft.failure_ref}", occurred_at=at
        )
        if reply is not None and reply.ok:
            state.record_note(draft, reply.result)
            self.totals["notes_written"] += 1
        else:
            self.totals["notes_failed"] += 1

    async def _send_held(self, state: RecallSession, session: Any) -> None:
        """Report the failures that were held back, now that no more notes will be written in this session."""
        held, state.held = state.held, []
        for index, observation in enumerate(held):
            reply = await self._event(
                state,
                session,
                "tool.result",
                observation.payload(state.root),
                f"tool:{observation.call_ref}",
                occurred_at=observation.at,
            )
            if reply is not None and reply.ok:
                state.mark(observation.call_ref, "sent")
                self.totals["sent"] += 1
                state.counts["sent"] += 1
                state.seen_failure = True
            elif reply is None or reply.outage:
                self._drop(state, held[index:])
                return
            else:
                state.mark(observation.call_ref, "dropped")

    @staticmethod
    def _note_where(session: Any) -> str:
        """The ``where`` of a note: which worker, in which directory, hit the pit. A graph node's tags go in backticks:
        the memory service reads them as the card's symbols, so the card can be pushed at the start of that node."""
        config = getattr(session, "config", None)
        name = str(getattr(config, "name", "") or "worker")
        cwd = str(getattr(config, "cwd", "") or "")
        tags = node_tags(name)
        place = f"{name}（节点 {' '.join(f'`{tag}`' for tag in tags)}）" if tags else name
        return f"{place}，目录 {cwd}" if cwd else place

    def _summary_client(self) -> SummaryClient | None:
        """The model the closing judgement asks; None when it is off or not configured. The token is read each time
        (from its file, or from the opencode provider's config) and never leaves this process."""
        settings = self.settings
        if not (settings.write_summary or settings.review_failures):
            return None
        token = summary_token(settings)
        if token is None:
            self.totals["summary_token_unreadable"] += 1
            logger.warning(
                "crowdmemory: closing judgement off, token file unreadable: %s",
                settings.summary_token_file,
            )
            return None
        return SummaryClient(
            summary_endpoint(settings),
            settings.summary_model,
            token,
            timeout=SUMMARY_TIMEOUT_SECONDS,
            headers=summary_headers(settings),
        )

    async def _resolve_node(self, state: RecallSession, session: Any) -> None:
        """At the node's end: decide for each pit still open whether the worker got the thing done another way,
        then write the card the verdict calls for — how it was got round, or that it was not (type pitfall, no
        fix: the failing command itself never passed again). Solved pits are written first."""
        client = self._summary_client() if self.settings.write_summary else None
        if client is None or not state.notes_enabled or state.taker is None:
            return
        pits = open_pits(state.taker)
        if not pits:
            return
        self.totals["summary_asked"] += 1
        began = time.monotonic()
        verdicts = await asyncio.to_thread(resolve_pits, client, pits)
        took = time.monotonic() - began
        # counted by verdict, and again with why: the share of each reason can then be read off the status
        self.totals.update(
            key
            for verdict in verdicts
            for key in (f"pits_{verdict.verdict}", f"pits_{verdict.verdict}_{verdict.why}")
        )
        logger.info(
            "crowdmemory: pits of %s resolved in %.0fs: %s",
            session.id[:12],
            took,
            dict(Counter(f"{v.verdict}/{v.basis}/{v.why}" for v in verdicts)),
        )
        where, root = self._note_where(session), state.root
        cards = [
            (verdict, note)
            for pit, verdict in zip(pits, verdicts, strict=True)
            if (note := resolution_note(pit, verdict, where=where, root=root)) is not None
        ]
        cards.sort(key=lambda card: card[0].verdict != SOLVED)
        for verdict, note in cards[:MAX_SUMMARY_NOTES]:
            reply = await self._event(
                state, session, "note", dict(note.payload), f"note:summary:{note.failure_ref}"
            )
            if reply is None or not reply.ok:
                self.totals["summary_failed"] += 1
                continue
            state.record_note(note, reply.result)
            self.totals["summary_notes"] += 1
            logger.info(
                "crowdmemory: %s note for %s: %s",
                verdict.verdict,
                session.id[:12],
                note.title[:100],
            )

    def _session_for_native(self, native_session_id: str) -> Any | None:
        """The tracked session an agent-runtime session id belongs to (the kernel remembers the mapping)."""
        lister = self._ctx.services.session_lister
        if not native_session_id or lister is None:
            return None
        for session in lister():
            if getattr(session, "native_session_id", None) == native_session_id:
                found = self._worker(session.id) or self._verifier(session.id)
                if found is not None:
                    return found
                if self.client is None and node_tags(_session_name(session)):
                    # no Runtime to talk to: the hook still serves the node's fixed note
                    return session
        return None

    # ---- sequencing ----

    @staticmethod
    def _card_labels(inject: dict[str, Any]) -> str:
        """``<ref> <title>`` for every injected card, for the log line that says which cards went in."""
        hits = inject.get("hits") if isinstance(inject.get("hits"), list) else []
        labels = [
            f"{str(hit.get('record_ref') or '?')[:20]} {str(hit.get('title') or '')[:60]}"
            for hit in hits
            if isinstance(hit, dict)
        ]
        return "; ".join(labels) or "no record"

    async def _recall_before_step(
        self, state: RecallSession, session: Any, step: int, *, query_text: str | None = None
    ) -> dict[str, Any] | None:
        """Ask the Runtime for what matches now: the injection (None when it pushes nothing) and the Runtime's
        account of that push (``outcome``, ``pushed``, ``withheld``; empty when the Runtime does not send one).
        With ``query_text`` the Runtime matches the node's tags instead of the failure that is waiting."""
        payload: dict[str, Any] = {"step": step}
        if query_text is not None:
            payload["query_text"] = query_text
        reply = await self._event(state, session, "step.before", payload, f"step:{step}")
        inject = reply.result.get("inject") if reply is not None and reply.ok else None
        if not isinstance(inject, dict) or not str(inject.get("text") or "").strip():
            inject = None
        # the Runtime's own account of the push: cards that matched and were held back are not a miss
        recall = reply.result.get("recall") if reply is not None and reply.ok else None
        recall = recall if isinstance(recall, dict) else {}
        return inject, recall

    async def _settle(self, state: RecallSession, session: Any) -> bool:
        """Hand the Runtime what it has not seen yet; False when it was not reached."""
        return await self._flush(state, session)

    async def _flush(self, state: RecallSession, session: Any) -> bool:
        """Forward what the window still holds, in the order the worker lived it.

        Results the hook already reported are left alone; failures that are no pit are held back until the
        session ends, and every result that closes a pit is followed by its note.
        Returns False when the Runtime was not reached, so the caller does not ask it for more.
        """
        observations = [
            item
            for item in flatten(state.window)
            if not state.reported(item.call_ref) and state.status(item.call_ref) != "held"
        ]
        if not observations:
            return True
        for observation in observations:
            if not observation.ok and is_probe(observation.command, observation.exit_code):
                state.hold(observation, remembered=True)
                continue
            state.mark(observation.call_ref, "skipped")
        forwardable = [
            item
            for item in observations
            if item.worth_forwarding() and state.status(item.call_ref) != "held"
        ]
        if not state.seen_failure:
            first_failure = next(
                (index for index, item in enumerate(forwardable) if not item.ok), None
            )
            if first_failure is None:
                self.totals["skipped"] += len(forwardable)
                return True
            forwardable = forwardable[first_failure:]
        deadline = asyncio.get_running_loop().time() + FLUSH_SECONDS
        for index, observation in enumerate(forwardable):
            reply: Reply | None
            if asyncio.get_running_loop().time() > deadline:
                reply = None
            else:
                reply = await self._event(
                    state,
                    session,
                    "tool.result",
                    observation.payload(state.root),
                    f"tool:{observation.call_ref}",
                    occurred_at=observation.at,
                )
            if reply is not None and reply.ok:
                self._accepted(state, observation)
                await self._close_pit(state, session, observation)
            elif reply is None or reply.outage:
                # nothing can reach the Runtime from here on: stop spending the worker's time
                self._drop(state, forwardable[index:])
                return False
            else:
                state.mark(observation.call_ref, "dropped")
        return True

    async def _ask_for_card(
        self, state: RecallSession, session: Any, step: int, failure: str
    ) -> dict[str, Any] | None:
        """Ask the Runtime for what matches a failure; None when it pushes nothing.

        Counted as ``recall_hit`` (a card was injected), ``recall_withheld`` (cards matched and every one was held
        back for the trial's control group) or ``recall_miss`` (nothing matched)."""
        self.totals["recall_asked"] += 1
        state.counts["recall_asked"] += 1
        state.remember_asked(failure)
        inject, recall = await self._recall_before_step(state, session, step)
        held = int(recall.get("withheld") or 0)
        verdict = (
            "recall_hit" if inject is not None else "recall_withheld" if held else "recall_miss"
        )
        self.totals[verdict] += 1
        state.counts[verdict] += 1
        return inject

    async def _finish(
        self, state: RecallSession, session: Any, operation: str | None, reason: str
    ) -> None:
        """Translate the outcome and seal the Runtime session; a session never reported leaves no trace."""
        self._cancel_verdict_timer(state)
        if state.handle is None:
            state.ended = True
            self._forget_binding(session)
            return
        if operation is not None:
            await self._event(
                state, session, "goal.changed", {"operation": operation}, f"goal:{operation}"
            )
        await self._event(state, session, "session.end", {"reason": reason}, "session.end")
        state.ended = True
        self._forget_binding(session)
        self.totals["ended"] += 1

    async def _event(
        self,
        state: RecallSession,
        session: Any,
        kind: str,
        payload: dict[str, Any],
        native_key: str,
        *,
        occurred_at: datetime | None = None,
    ) -> Reply | None:
        """Post one event for the bound Runtime session; None when no session can be bound.

        ``occurred_at`` is when the event happened, when the caller knows it (a tool result the kernel or the hook
        reported); an event the plugin raises here is dated by the clock.

        A refused binding (the Runtime lost or sealed the session) opens another Runtime session and
        retries the event once.
        """
        if not await self._bind(state, session):
            return None
        body = dict(payload, session_handle=state.handle)
        reply = await self._post(state, kind, body, native_key, occurred_at)
        if reply.code == "session_unbound":
            state.reopen()
            self._forget_binding(session)
            if not await self._bind(state, session):
                return None
            body["session_handle"] = state.handle
            reply = await self._post(state, kind, body, native_key, occurred_at)
        return reply

    async def _bind(self, state: RecallSession, session: Any) -> bool:
        """Make sure the state names a live Runtime session, starting one when it has to."""
        if state.handle is not None:
            return True
        if session is None:
            return False
        saved = _saved_binding(session)
        if saved is not None:
            state.adopt(str(saved["handle"]), str(saved["session_ref"]))
            # the capabilities were declared when this Runtime session started: keep writing notes only if it may
            if saved.get("notes") is True and state.taker is None:
                state.notes_enabled = True
                state.taker = NoteTaker(where=self._note_where(session))
            self.totals["reattached"] += 1
            return True
        cwd = getattr(session.config, "cwd", None)
        # what this Runtime session may do is fixed here: notes need their capabilities from the start
        state.notes_enabled = self.settings.write_notes and not state.reviewer
        state.taker = (
            NoteTaker(
                where=self._note_where(session), root=str(cwd) if isinstance(cwd, str) else ""
            )
            if state.notes_enabled
            else None
        )
        payload: dict[str, Any] = {
            "project": self.settings.project,
            "capabilities": [
                *CAPTURE_CAPABILITIES,
                *(["step_injection"] if self.settings.inject else []),
                *(NOTE_CAPABILITIES if state.notes_enabled else []),
            ],
            "adapter_version": f"opsbot-crowdmemory/{self.config.version}",
        }
        # what the session reports as its working directory: a graph run's directory (with snapshots the node session
        # itself works in a workspace of its own), any other session its own directory
        root = self._work_dir(session)
        if root is not None:
            payload["workspace_root"] = str(root.resolve())
            if self.settings.recall_mode == "all" and getattr(session.config, "run_id", None):
                _declare_always_push(root.resolve(), self.settings.always_push_marker)
        # the task's dimension values (which operator, which paradigms, which NPU): the Runtime keeps a card with
        # other values out only when the task states the dimension too
        dimensions = read_dimensions(
            parse_dimension_sources(self.settings.dimension_sources), self._work_dir(session)
        )
        if dimensions:
            payload["dimensions"] = dimensions
        reply = await self._post(state, "session.start", payload, "session.start")
        handle = reply.result.get("session_handle") if reply.ok else None
        if not isinstance(handle, str) or not handle:
            return False
        state.adopt(handle, state.session_ref)
        self.totals["bound"] += 1
        metadata = _metadata(session)
        if metadata is not None:
            metadata[METADATA_KEY] = {
                "handle": handle,
                "session_ref": state.session_ref,
                "generation": state.generation,
                "notes": state.notes_enabled,
            }
        return True

    def _work_dir(self, session: Any) -> Path | None:
        """Where the session's task runs: for a node of a graph run the run's work dir, looked up in the run record (with
        snapshots the node session works in a workspace of its own; without them its own directory is the run's); for
        any other session its own directory."""
        run_id = getattr(getattr(session, "config", None), "run_id", None)
        resolver = self._ctx.services.events_db_resolver
        if resolver is not None and run_id:
            try:
                uri = f"{Path(resolver(session.id)).as_uri()}?mode=ro"
                with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                    row = db.execute(
                        "SELECT work_dir FROM runs WHERE run_id = ?", (str(run_id),)
                    ).fetchone()
            except (OSError, SQLiteError, TypeError, ValueError):
                row = None
            if row and row[0]:
                return Path(str(row[0]))
        cwd = getattr(getattr(session, "config", None), "cwd", None)
        return Path(cwd) if isinstance(cwd, str) and cwd.strip() else None

    async def _post(
        self,
        state: RecallSession,
        kind: str,
        payload: dict[str, Any],
        native_key: str,
        occurred_at: datetime | None = None,
    ) -> Reply:
        """One envelope on the wire, dated ``occurred_at``; a degraded reply is counted and kept for the session view."""
        if self.client is None:
            return Reply(
                False, code="endpoint_not_configured", message="the plugin has no endpoint"
            )
        envelope = self.client.envelope(
            kind,
            payload,
            session_ref=state.session_ref,
            native_key=native_key,
            occurred_at=occurred_at,
        )
        reply = await self.client.send(envelope)
        self.totals["calls"] += 1
        if not reply.ok:
            state.note_error(kind, reply.code, reply.message)
            self.totals["errors"] += 1
            self.totals[f"code:{reply.code}"] += 1
            logger.debug(
                "crowdmemory: %s for %s degraded (%s: %s)",
                kind,
                state.session_id[:12],
                reply.code,
                reply.message,
            )
        return reply

    def _drop(self, state: RecallSession, observations: list[ToolObservation]) -> None:
        for observation in observations:
            state.mark(observation.call_ref, "dropped")
        self.totals["dropped"] += len(observations)

    def _forget_binding(self, session: Any) -> None:
        metadata = _metadata(session)
        if metadata is not None:
            metadata.pop(METADATA_KEY, None)

    # ---- session bookkeeping ----

    @staticmethod
    def _iteration_limit(session: Any) -> int:
        """How many iterations the loop lets this session run (its ``max_iterations``; 10 when unset)."""
        loop = getattr(getattr(session, "config", None), "loop", None)
        return int(getattr(loop, "max_iterations", None) or 10)

    def _worker(self, session_id: str) -> Any | None:
        """The session an event belongs to, when this plugin tracks it (one that does the work, with a Runtime to talk to)."""
        if self.client is None:
            return None
        session = self._ctx.services.find_session(session_id)
        if session is None:
            return None
        role = getattr(getattr(session, "config", None), "role", "worker")
        return session if role in DOING_ROLES else None

    def _verifier(self, session_id: str) -> Any | None:
        """The session an event belongs to when it is a graph node's verifier that gets the node's opening (cards or the
        fixed note); None when the verifier gets nothing and stays out of the plugin."""
        if self.client is None or not self.settings.inject:
            return None
        if (
            not self.settings.node_start_push
            and self.settings.node_start_notes_file is None
            and not self.settings.node_start_notes_by_tag
        ):
            return None
        session = self._ctx.services.find_session(session_id)
        if (
            session is None
            or getattr(getattr(session, "config", None), "role", None) != VERIFIER_ROLE
        ):
            return None
        name = str(getattr(getattr(session, "config", None), "name", "") or "")
        return session if node_tags(name) else None

    def _tracked_state(self, session_id: str) -> RecallSession | None:
        session = self._worker(session_id)
        return self._state_for(session_id, session) if session is not None else None

    def _state_for(self, session_id: str, session: Any) -> RecallSession:
        """The session's state, resuming the Runtime session a previous plugin instance bound it to."""
        state = self.sessions.get(session_id)
        if state is None:
            saved = _saved_binding(session)
            generation = saved.get("generation") if saved is not None else None
            cwd = str(getattr(getattr(session, "config", None), "cwd", "") or "")
            state = (
                RecallSession(
                    session_id=session_id,
                    session_ref=str(saved["session_ref"]),
                    generation=generation if isinstance(generation, int) else 0,
                    root=cwd,
                )
                if saved is not None
                else RecallSession(session_id=session_id, session_ref=f"{session_id}#1", root=cwd)
            )
        elif state.ended:
            state.reopen()
        state.reviewer = getattr(getattr(session, "config", None), "role", None) == VERIFIER_ROLE
        self.sessions[session_id] = state
        ended = [key for key, item in self.sessions.items() if item.ended]
        for key in ended[: max(0, len(ended) - ENDED_SESSIONS_KEPT)]:
            del self.sessions[key]
        verifiers = [key for key, item in self.sessions.items() if item.reviewer]
        for key in verifiers[: max(0, len(verifiers) - VERIFIER_STATES_KEPT)]:
            del self.sessions[key]
        return state

    # ---- views ----

    def config_view(self) -> dict[str, Any]:
        """The settings, the counters and the step-recall hook, for the status view."""
        return {
            "adapter_id": ADAPTER_ID,
            "endpoint": str(self.settings.endpoint) if self.settings.endpoint is not None else None,
            "project": self.settings.project,
            "inject": self.settings.inject,
            "write_notes": self.settings.write_notes,
            "node_start_push": self.settings.node_start_push,
            "node_start_notes_file": (
                str(self.settings.node_start_notes_file)
                if self.settings.node_start_notes_file is not None
                else None
            ),
            "node_start_notes_by_tag": {
                tag: str(path)
                for tag, path in sorted(self.settings.node_start_notes_by_tag.items())
            },
            "dimension_sources": self.settings.dimension_sources,
            "write_summary": self.settings.write_summary,
            "summary_model": self.settings.summary_model,
            "history_event_logs": [str(path) for path in self.settings.history_event_logs],
            "runtime_down": self.client.is_down() if self.client is not None else None,
            "totals": dict(self.totals),
            "step_hook": self.step_hook_view(),
        }

    def step_hook_view(self) -> dict[str, Any]:
        """The opencode-side hook file, the hook server it calls back, and the config line that loads the file."""
        server = getattr(getattr(self, "_ctx", None), "hook_server", None)
        url = f"http://{server.host}:{server.port}" if server is not None else None
        return {
            "file": str(HOOK_FILE),
            "url": url,
            "config": hook_config_line(url) if url else None,
        }

    def session_view(self, session_id: str) -> dict[str, Any] | None:
        """One session's recall view, or None when the plugin never saw the session."""
        state = self.sessions.get(session_id)
        return state.view() if state is not None else None

    def backflow_view(self, run_id: str) -> dict[str, Any]:
        """One run's backflow view: the console's event log, and the Runtime's files next to its socket."""
        root = (
            self._runtime_root()
        )  # left out when the endpoint cannot be read: the view then names it
        resolver = self._ctx.services.events_db_resolver
        if resolver is None:  # the kernel gave this plugin no event log to read
            return {
                "run_id": run_id,
                "error": "the console's event log is not available to plugins",
            }
        try:
            console_db = Path(resolver(run_id))
        except (TypeError, ValueError):
            console_db = None
        return backflow(
            run_id,
            open_read_only(console_db),
            root,
            self.settings.history_event_logs,
            own_log=console_db,
        )

    def cards_view(self, *, refresh: bool = False) -> dict[str, Any]:
        """The cards over every run, read again once the last reading is ``CARDS_TTL`` old or ``refresh`` is set:
        it walks every run, which takes seconds on a long event log."""
        if not refresh and self._cards is not None and time.time() - self._cards[0] < CARDS_TTL:
            return self._cards[1]
        resolver = self._ctx.services.events_db_resolver
        if resolver is None:  # the kernel gave this plugin no event log to read
            return {"error": "the console's event log is not available to plugins"}
        try:
            # the event log is one file whatever session is named: it lists every run
            console_db = Path(resolver(""))
        except (TypeError, ValueError):
            console_db = None
        view = backflow_cards(open_read_only(console_db), self._runtime_root())
        self._cards = (time.time(), view)
        return view

    def _runtime_root(self) -> Path | None:
        """The Runtime's directory, next to its socket; None when the endpoint cannot be read."""
        if self.settings.endpoint is None:
            return None
        with contextlib.suppress(EndpointError):
            return Path(load_endpoint(self.settings.endpoint).socket_path).parent
        return None

    def listing(self) -> list[dict[str, Any]]:
        """Every session the plugin remembers, most recently touched last."""
        return [state.summary() for state in self.sessions.values()]

    async def runtime_view(self) -> dict[str, Any]:
        """Whether the Runtime answers, and the few things about it worth showing: sync, sessions, outbox."""
        if self.client is None:
            return {"reachable": False, "code": "endpoint_not_configured"}
        ingress = await self.client.ingress_status()
        if not ingress.ok:
            return {"reachable": False, "code": ingress.code, "message": ingress.message[:300]}
        status = await self.client.runtime_status()
        shown = status.result if status.ok else {}
        sync = shown.get("release_sync")
        return {
            "reachable": True,
            "host_id": shown.get("host_id"),
            "sessions": ingress.result.get("sessions"),
            "recent_errors": list(ingress.result.get("recent_errors") or [])[-5:],
            "release": {
                name: {"status": item.get("status"), "release_commit": item.get("release_commit")}
                for name, item in sync.items()
                if isinstance(item, dict)
            }
            if isinstance(sync, dict)
            else {},
            "outbox": shown.get("outbox"),
        }


__all__ = ["ADAPTER_ID", "BridgeSettings", "CrowdMemoryPlugin"]
