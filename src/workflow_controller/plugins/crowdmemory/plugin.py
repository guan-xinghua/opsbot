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
import logging
import os
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from markupsafe import Markup

from workflow_controller.event.event_bus import InterceptResult
from workflow_controller.plugin.base import Plugin
from workflow_controller.session.events import EventType
from workflow_controller.support.tasks import spawn

from .bridge import (
    METADATA_KEY,
    RecallSession,
    SubagentStop,
    flatten,
    goal_operation,
    recall_feedback,
    undigested_failure,
)
from .client import IngressClient, Reply
from .opencode_parts import subagent_tool_parts
from .router import build_router
from .tools import ToolObservation, from_normalized_messages, from_opencode_part, from_tool_call

if TYPE_CHECKING:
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


@dataclass(frozen=True)
class BridgeSettings:
    """The plugin's ``config.yaml`` keys, rebuilt whenever the console saves them."""

    endpoint: Path | None
    project: str
    inject: bool
    opencode_db: Path | None
    timeout: float

    @classmethod
    def from_extra(cls, extra: dict[str, Any] | None) -> BridgeSettings:
        extra = extra or {}
        return cls(
            endpoint=_absolute(str(extra.get("endpoint") or "")),
            project=str(extra.get("project") or "work").strip()[:256] or "work",
            inject=_injects(extra.get("arm")),
            opencode_db=_absolute(str(extra.get("opencode_db") or "")),
            timeout=_positive_number(extra.get("timeout_seconds"), default=2.0),
        )


def _absolute(value: str) -> Path | None:
    return Path(value.strip()).expanduser().resolve() if value.strip() else None


def _positive_number(value: Any, *, default: float) -> float:
    """A positive number, accepted as text too (the settings form sends strings); anything else is ``default``."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _injects(arm: Any) -> bool:
    """Whether the ``arm`` setting injects; YAML 1.1 reads a bare ``on`` / ``off`` as a boolean."""
    if isinstance(arm, bool):
        return arm
    return str(arm if arm is not None else "on").strip().lower() != "off"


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


class CrowdMemoryPlugin(Plugin):
    """Reports worker sessions to a CrowdMemory Runtime and injects the cards that match a failure."""

    def __init__(self, config: PluginConfig, config_path: Path | None) -> None:
        super().__init__(config, config_path)
        self.settings = BridgeSettings.from_extra(config.extra)
        self.client = self._new_client(self.settings)
        self.sessions: dict[str, RecallSession] = {}
        self.totals: Counter[str] = Counter()
        self._web_router = None

    @staticmethod
    def _new_client(settings: BridgeSettings) -> IngressClient | None:
        return (
            IngressClient(settings.endpoint, ADAPTER_ID, timeout=settings.timeout)
            if settings.endpoint is not None
            else None
        )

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
        bus.observe_awaited(EventType.TOOL_CALL, self._on_tool_call)
        bus.observe_awaited(EventType.SUBAGENT_STOP, self._on_subagent_stop)
        bus.observe_awaited(EventType.SESSION_OUTCOME, self._on_outcome)
        bus.observe_awaited("session_delete", self._on_session_delete)
        bus.intercept("iteration_boundary", self._on_boundary, priority=BOUNDARY_PRIORITY)
        if self.client is None:
            logger.warning("crowdmemory plugin loaded without an endpoint; recall stays inactive")
        else:
            logger.info(
                "crowdmemory plugin installed (endpoint=%s, project=%s, arm=%s)",
                self.settings.endpoint,
                self.settings.project,
                "on" if self.settings.inject else "off",
            )

    def uninstall(self) -> None:
        """Detach from the bus and release the HTTP session."""
        bus = self._ctx.bus
        bus.detach_awaited_observer(EventType.TOOL_USE, self._on_tool_use)
        bus.detach_awaited_observer(EventType.TOOL_CALL, self._on_tool_call)
        bus.detach_awaited_observer(EventType.SUBAGENT_STOP, self._on_subagent_stop)
        bus.detach_awaited_observer(EventType.SESSION_OUTCOME, self._on_outcome)
        bus.detach_awaited_observer("session_delete", self._on_session_delete)
        bus.detach_interceptor("iteration_boundary", self._on_boundary)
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

    async def _on_tool_call(self, event: Event) -> None:
        session = self._worker(event.session_id)
        if session is None:
            return
        state = self._state_for(event.session_id, session)
        data = event.data
        observation = from_tool_call(
            data,
            state.take_input(str(data.get("tool_use_id") or "")),
            iteration=event.iteration,
            fallback_ref=event.id,
        )
        if observation is not None:
            state.iteration = event.iteration or state.iteration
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
        fallback = (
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
            SubagentStop(agent_id=agent_id, agent_type=agent_type, fallback=fallback)
        )

    # ---- the boundary: read subagents, flush, and inject when a failure went unrecovered ----

    async def _on_boundary(self, event: Event) -> InterceptResult | None:
        session = self._worker(event.session_id)
        if session is None:
            return None
        state = self._state_for(event.session_id, session)
        iteration = int(event.data.get("iteration") or 0)
        async with state.lock:
            reachable = await self._settle(state, session)
            failure = undigested_failure(state.window)
            state.roll()
            if failure is None or not reachable or not self.settings.inject:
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
                return None
            inject = await self._recall_after_failure(state, session, iteration + 1)
            if inject is None:
                return None
            refs = state.record_push(iteration, inject)
            logger.info(
                "crowdmemory: recall for %s after iteration %d (%s)",
                event.session_id[:12],
                iteration,
                ", ".join(refs) or "no record",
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
            await self._finish(
                state, session, goal_operation(kind, reason), f"{kind}:{reason}"[:64]
            )

    async def _on_session_delete(self, event: Event) -> None:
        self.sessions.pop(event.session_id, None)

    # ---- sequencing ----

    async def _settle(self, state: RecallSession, session: Any) -> bool:
        """Bring the window up to date and hand the Runtime what it has not seen; False when it was not reached."""
        await self._read_subagents(state, session)
        return await self._flush(state, session)

    async def _read_subagents(self, state: RecallSession, session: Any) -> None:
        """Replace each stopped opencode subagent's normalized stream with its raw tool parts."""
        stops = [
            item
            for item in state.window
            if isinstance(item, SubagentStop) and item.fallback and item.observations is None
        ]
        if not stops:
            return
        env = {**os.environ, **(getattr(session.config, "env_overrides", None) or {})}
        db_path = self.settings.opencode_db
        for stop in stops:
            parts = await asyncio.to_thread(
                subagent_tool_parts, stop.agent_id, env=env, db_path=db_path
            )
            source = f"subagent:{stop.agent_type or 'unknown'}"
            observations = [
                observation
                for part_id, part in parts
                if (
                    observation := from_opencode_part(
                        part_id, part, source=source, iteration=state.iteration
                    )
                )
                is not None
            ]
            if observations:
                stop.observations = observations
            else:
                # the store is missing or has no parts for it: the normalized stream stands
                stop.degraded = "opencode_store_unreadable"

    async def _flush(self, state: RecallSession, session: Any) -> bool:
        """Forward the window's tool results; before the session's first failure only failures go out.

        Returns False when the Runtime was not reached, so the caller does not ask it for more.
        """
        observations = flatten(state.window)
        if not observations:
            return True
        for observation in observations:
            state.mark(observation.call_ref, "skipped")
        forwardable = [item for item in observations if item.worth_forwarding()]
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
                    observation.payload(),
                    f"tool:{observation.call_ref}",
                )
            if reply is not None and reply.ok:
                state.mark(observation.call_ref, "sent")
                self.totals["sent"] += 1
                state.counts["sent"] += 1
                state.seen_failure = state.seen_failure or not observation.ok
            elif reply is None or reply.outage:
                # nothing can reach the Runtime from here on: stop spending the worker's time
                self._drop(state, forwardable[index:])
                return False
            else:
                state.mark(observation.call_ref, "dropped")
        return True

    async def _recall_after_failure(
        self, state: RecallSession, session: Any, step: int
    ) -> dict[str, Any] | None:
        """Ask the Runtime for what matches the failure; None when it pushes nothing."""
        reply = await self._event(state, session, "step.before", {"step": step}, f"step:{step}")
        inject = reply.result.get("inject") if reply is not None and reply.ok else None
        if not isinstance(inject, dict) or not str(inject.get("text") or "").strip():
            return None
        return inject

    async def _finish(
        self, state: RecallSession, session: Any, operation: str | None, reason: str
    ) -> None:
        """Translate the outcome and seal the Runtime session; a session never reported leaves no trace."""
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
    ) -> Reply | None:
        """Post one event for the bound Runtime session; None when no session can be bound.

        A refused binding (the Runtime lost or sealed the session) opens another Runtime session and
        retries the event once.
        """
        if not await self._bind(state, session):
            return None
        body = dict(payload, session_handle=state.handle)
        reply = await self._post(state, kind, body, native_key)
        if reply.code == "session_unbound":
            state.reopen()
            self._forget_binding(session)
            if not await self._bind(state, session):
                return None
            body["session_handle"] = state.handle
            reply = await self._post(state, kind, body, native_key)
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
            self.totals["reattached"] += 1
            return True
        cwd = getattr(session.config, "cwd", None)
        payload: dict[str, Any] = {
            "project": self.settings.project,
            "capabilities": [
                *CAPTURE_CAPABILITIES,
                *(["step_injection"] if self.settings.inject else []),
            ],
            "adapter_version": f"opsbot-crowdmemory/{self.config.version}",
        }
        if isinstance(cwd, str) and cwd.strip():
            payload["workspace_root"] = str(Path(cwd).resolve())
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
            }
        return True

    async def _post(
        self, state: RecallSession, kind: str, payload: dict[str, Any], native_key: str
    ) -> Reply:
        """One envelope on the wire; a degraded reply is counted and kept for the session view."""
        if self.client is None:
            return Reply(
                False, code="endpoint_not_configured", message="the plugin has no endpoint"
            )
        envelope = self.client.envelope(
            kind, payload, session_ref=state.session_ref, native_key=native_key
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
        """The session an event belongs to, when this plugin tracks it (a worker, with a Runtime to talk to)."""
        if self.client is None:
            return None
        session = self._ctx.services.find_session(session_id)
        role = getattr(getattr(session, "config", None), "role", "worker")
        if session is None or role not in ("worker", ""):
            return None
        return session

    def _tracked_state(self, session_id: str) -> RecallSession | None:
        session = self._worker(session_id)
        return self._state_for(session_id, session) if session is not None else None

    def _state_for(self, session_id: str, session: Any) -> RecallSession:
        """The session's state, resuming the Runtime session a previous plugin instance bound it to."""
        state = self.sessions.get(session_id)
        if state is None:
            saved = _saved_binding(session)
            generation = saved.get("generation") if saved is not None else None
            state = (
                RecallSession(
                    session_id=session_id,
                    session_ref=str(saved["session_ref"]),
                    generation=generation if isinstance(generation, int) else 0,
                )
                if saved is not None
                else RecallSession(session_id=session_id, session_ref=f"{session_id}#1")
            )
        elif state.ended:
            state.reopen()
        self.sessions[session_id] = state
        ended = [key for key, item in self.sessions.items() if item.ended]
        for key in ended[: max(0, len(ended) - ENDED_SESSIONS_KEPT)]:
            del self.sessions[key]
        return state

    # ---- views ----

    def config_view(self) -> dict[str, Any]:
        """The settings and the counters, for the status view."""
        return {
            "adapter_id": ADAPTER_ID,
            "endpoint": str(self.settings.endpoint) if self.settings.endpoint is not None else None,
            "project": self.settings.project,
            "arm": "on" if self.settings.inject else "off",
            "opencode_db": str(self.settings.opencode_db)
            if self.settings.opencode_db is not None
            else None,
            "runtime_down": self.client.is_down() if self.client is not None else None,
            "totals": dict(self.totals),
        }

    def session_view(self, session_id: str) -> dict[str, Any] | None:
        """One session's recall view, or None when the plugin never saw the session."""
        state = self.sessions.get(session_id)
        return state.view() if state is not None else None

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
