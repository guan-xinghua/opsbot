"""CrowdMemory 插件测试的公共夹具：Unix socket 上的假 Runtime，与接在真实 EventBus 上的插件。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web

from workflow_controller.event.event_bus import EventBus, InterceptResult
from workflow_controller.event.type_registry import EventTypeRegistry
from workflow_controller.plugin.base import PluginConfig
from workflow_controller.plugin.context import PluginContext, PluginServices
from workflow_controller.plugins.crowdmemory.plugin import CrowdMemoryPlugin
from workflow_controller.session.events import Event, EventType

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

TOKEN = "f" * 64
OK: tuple[int, dict[str, Any]] = (200, {"ok": True, "result": {}})
UNBOUND: tuple[int, dict[str, Any]] = (
    409,
    {
        "ok": False,
        "error": {"code": "session_unbound", "message": "session_ended", "retryable": False},
    },
)


class FakeRuntime:
    """Records what the plugin posts; each kind answers from its scripted replies, the last one repeating.

    ``expected_token`` and ``status_delay`` exist for the settings page's connection check: with the
    first set, a request carrying another token is refused; the second makes the status routes slow.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.script: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        self.endpoint: Path | None = None
        self.expected_token: str | None = None
        self.status_delay: float = 0.0

    def answer(self, kind: str, *replies: tuple[int, dict[str, Any]]) -> None:
        self.script[kind] = list(replies)

    def reply_to(self, kind: str, index: int) -> tuple[int, dict[str, Any]]:
        """The reply to the ``index``-th (0-based) request of a kind; the last scripted reply repeats.

        An unscripted ``session.start`` hands out a fresh handle, ``ash_1`` first.
        """
        if kind not in self.script and kind == "session.start":
            return 200, {"ok": True, "result": {"session_handle": f"ash_{index + 1}"}}
        queue = self.script.get(kind) or [OK]
        return queue[min(len(queue) - 1, index)]

    def kinds(self) -> list[str]:
        """The kinds in the order they arrived."""
        return [request["kind"] for request in self.requests]

    def sent(self, kind: str) -> list[dict[str, Any]]:
        """The envelopes of one kind, in order."""
        return [request["body"] for request in self.requests if request["kind"] == kind]

    def request(self, kind: str) -> dict[str, Any]:
        """The whole recorded request of the first envelope of a kind (headers included)."""
        return next(request for request in self.requests if request["kind"] == kind)


def _app(runtime: FakeRuntime) -> web.Application:
    async def events(request: web.Request) -> web.Response:
        kind = request.match_info["kind"]
        index = len(runtime.sent(kind))
        runtime.requests.append(
            {
                "kind": kind,
                "adapter": request.match_info["adapter_id"],
                "token": request.headers.get("X-CrowdMemory-Adapter-Token"),
                "major": request.headers.get("X-CrowdMemory-Protocol-Major"),
                "body": await request.json(),
            }
        )
        status, body = runtime.reply_to(kind, index)
        return web.json_response(body, status=status)

    async def ingress_status(request: web.Request) -> web.Response:
        if runtime.status_delay:
            await asyncio.sleep(runtime.status_delay)
        if (
            runtime.expected_token is not None
            and request.headers.get("X-CrowdMemory-Adapter-Token") != runtime.expected_token
        ):
            return web.json_response(
                {
                    "ok": False,
                    "error": {"code": "unauthorized", "message": "adapter_token_invalid"},
                },
                status=401,
            )
        return web.json_response({"ok": True, "result": {"sessions": {"active": 2}}})

    async def runtime_status(request: web.Request) -> web.Response:
        # the Runtime answers this route with its status object itself, not an ok/result envelope
        return web.json_response(
            {
                "host_id": "opsbot-e2e",
                "mode": "observe_shadow",
                "release_sync": {
                    "session-default": {
                        "status": "activated",
                        "release_commit": "rel-1",
                        "epoch_id": "e1",
                    }
                },
                "outbox": {"pending": 0, "sent": 3, "inflight": 0, "quarantine": 0},
            }
        )

    app = web.Application()
    app.router.add_post("/v1/agent-ingress/{adapter_id}/events/{kind}", events)
    app.router.add_get("/v1/agent-ingress/status", ingress_status)
    app.router.add_get("/v1/status", runtime_status)
    return app


async def start_fake_runtime(directory: Path) -> tuple[FakeRuntime, web.AppRunner]:
    """The fake Runtime listening on a Unix socket under ``directory``, with a trusted endpoint.json beside it."""
    directory.mkdir(parents=True, exist_ok=True)
    fake = FakeRuntime()
    runner = web.AppRunner(_app(fake))
    await runner.setup()
    socket_path = directory / "runtime.sock"
    await web.UnixSite(runner, path=str(socket_path)).start()
    token_file = directory / "adapter-token"
    token_file.write_text(TOKEN + "\n", encoding="utf-8")
    token_file.chmod(0o600)
    endpoint = directory / "endpoint.json"
    endpoint.write_text(
        json.dumps(
            {"socket_path": str(socket_path), "token_file": str(token_file), "protocol_major": 1}
        ),
        encoding="utf-8",
    )
    endpoint.chmod(0o600)
    fake.endpoint = endpoint
    return fake, runner


def write_endpoint(directory: Path, socket_name: str, *, token: str = TOKEN) -> Path:
    """A trusted endpoint.json naming the given socket; nothing has to listen on it."""
    directory.mkdir(parents=True, exist_ok=True)
    token_file = directory / "adapter-token"
    token_file.write_text(token + "\n", encoding="utf-8")
    token_file.chmod(0o600)
    endpoint = directory / "endpoint.json"
    endpoint.write_text(
        json.dumps(
            {
                "socket_path": str(directory / socket_name),
                "token_file": "adapter-token",
                "protocol_major": 1,
            }
        ),
        encoding="utf-8",
    )
    endpoint.chmod(0o600)
    return endpoint


@pytest.fixture
async def runtime(tmp_path: Path) -> AsyncIterator[FakeRuntime]:
    """A Runtime listening on a Unix socket, with a trusted endpoint.json published next to its token."""
    fake, runner = await start_fake_runtime(tmp_path)
    yield fake
    await runner.cleanup()


class Worker:
    """A stand-in for a session: the fields the plugin reads."""

    def __init__(self, session_id: str = "s1", *, role: str = "worker") -> None:
        self.id = session_id
        self.config = SimpleNamespace(role=role, cwd=str(Path.cwd()), env_overrides={})
        self.plugin_metadata: dict[str, Any] = {}


class _Store:
    async def store(self, event: Event) -> None:
        return None

    async def store_run_event(self, event: Event) -> None:
        return None


def plugin_context(*sessions: Worker) -> PluginContext:
    """A real EventBus whose session pool holds the given sessions."""
    bus = EventBus(_Store(), EventTypeRegistry())
    pool = {session.id: session for session in sessions}
    return PluginContext(
        bus=bus,
        type_registry=bus.type_registry,
        hook_server=None,
        services=PluginServices(session_finder=pool.get),
    )


def make_plugin(settings: dict[str, Any]) -> CrowdMemoryPlugin:
    return CrowdMemoryPlugin(
        PluginConfig(name="crowdmemory", version="0.0.0", enabled=True, extra=settings), None
    )


def wire_plugin(
    runtime: FakeRuntime, *sessions: Worker, **settings: Any
) -> tuple[CrowdMemoryPlugin, EventBus]:
    """A plugin installed on a real EventBus, wired to the fake Runtime."""
    plugin = make_plugin({"endpoint": str(runtime.endpoint), **settings})
    context = plugin_context(*sessions)
    plugin.install(context)
    return plugin, context.bus


async def unload(plugin: CrowdMemoryPlugin) -> None:
    """Uninstall and let the HTTP session's close, which uninstall schedules, run to the end."""
    plugin.uninstall()
    await asyncio.sleep(0)


@pytest.fixture
async def harness(runtime: FakeRuntime) -> AsyncIterator[SimpleNamespace]:
    """The plugin wired to the fake Runtime, with one worker in the pool."""
    worker = Worker()
    plugin, bus = wire_plugin(runtime, worker)
    yield SimpleNamespace(plugin=plugin, bus=bus, worker=worker, runtime=runtime)
    await unload(plugin)


async def tool_call(
    bus: EventBus,
    worker: Worker,
    iteration: int,
    call_id: str,
    name: str,
    ok: bool,
    *,
    command: str | None = None,
    path: str | None = None,
    error: str | None = None,
) -> None:
    """Emit the TOOL_USE + TOOL_CALL pair a driver emits for one tool call."""
    tool_input: dict[str, Any] = {"command": command} if command else {"file_path": path}
    await bus.emit(
        Event.create(
            worker.id,
            iteration,
            EventType.TOOL_USE,
            {"id": call_id, "name": name, "input": tool_input},
        )
    )
    data: dict[str, Any] = {
        "tool_use_id": call_id,
        "name": name,
        "arg": command or path or "",
        "is_error": not ok,
    }
    if error is not None:
        data["error"] = error
    await bus.emit(Event.create(worker.id, iteration, EventType.TOOL_CALL, data))


async def boundary(bus: EventBus, worker: Worker, iteration: int) -> InterceptResult | None:
    """Emit the iteration_boundary control event and return the interceptors' verdict."""
    return await bus.emit(
        Event.create(worker.id, 0, "iteration_boundary", {"iteration": iteration})
    )


async def outcome(bus: EventBus, worker: Worker, kind: str, stop_reason: str | None) -> None:
    """Emit the SESSION_OUTCOME event a session emits when it stops running."""
    await bus.emit(
        Event.create(
            worker.id,
            1,
            EventType.SESSION_OUTCOME,
            {"session_id": worker.id, "kind": kind, "stop_reason": stop_reason},
        )
    )


def recall(
    text: str = "【群体记忆】pkg_inc 缺少 tiling_context.h：补齐安装列表",
) -> tuple[int, dict[str, Any]]:
    """A step.before reply that pushes one card."""
    return (
        200,
        {
            "ok": True,
            "result": {
                "inject": {
                    "text": text,
                    "record_refs": ["problem-1183514018f3a4770ce6c605a1d2ea29"],
                    "hits": [
                        {
                            "record_ref": "problem-1183514018f3a4770ce6c605a1d2ea29",
                            "title": "CANN pkg_inc 缺少 tiling_context.h",
                            "trust": "single_source",
                            "provenance_label": "agent_note",
                            "score": 0.62,
                            "reasons": [
                                {
                                    "signal": "error_signature",
                                    "value": "sha256:1dfb",
                                    "contribution": 0.3,
                                }
                            ],
                        }
                    ],
                    "trigger": "after_failure",
                }
            },
        },
    )
