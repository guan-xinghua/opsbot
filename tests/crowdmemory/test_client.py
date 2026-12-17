"""memory-agent-ingress/v1 薄客户端：事件体与 event_id、线上的请求、端点信任规则与降级。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from workflow_controller.plugins.crowdmemory.client import (
    Endpoint,
    EndpointError,
    IngressClient,
    Reply,
    load_endpoint,
)

from tests.crowdmemory.conftest import TOKEN, FakeRuntime, _app

PAYLOAD: dict[str, Any] = {
    "session_handle": "ash_x",
    "tool_name": "bash",
    "ok": False,
    "call_ref": "m1:t1",
    "error_tail": "ls: cannot access 'x'",
    "command": "ls x",
    "exit_code": 2,
}
# 官方客户端（crowdmemory_client.agent_ingress）对同一事件体与 native key 算出的值
GOLDEN_EVENT_ID = "sha256:4327111bb1cf28c3f0b703b4da70d701ac278407031af901826c5e62ad8d4d62"


def _clock() -> datetime:
    return datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _client(endpoint: Path) -> IngressClient:
    return IngressClient(endpoint, "opsbot", now=_clock)


def _envelope(client: IngressClient, native_key: str = "tool:m1:t1") -> dict[str, Any]:
    return client.envelope("tool.result", PAYLOAD, session_ref="abc123#1", native_key=native_key)


def _endpoint(
    directory: Path,
    *,
    socket_name: str = "runtime.sock",
    token_mode: int = 0o600,
    token_name: str = "adapter-token",
    endpoint_mode: int = 0o600,
    major: int = 1,
) -> Path:
    """An endpoint.json naming the given socket and token file."""
    token_file = directory / token_name
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(TOKEN + "\n", encoding="utf-8")
    token_file.chmod(token_mode)
    endpoint = directory / "endpoint.json"
    endpoint.write_text(
        json.dumps(
            {
                "socket_path": str(directory / socket_name),
                "token_file": token_name,
                "protocol_major": major,
            }
        ),
        encoding="utf-8",
    )
    endpoint.chmod(endpoint_mode)
    return endpoint


def test_event_id_is_the_official_clients_derivation() -> None:
    client = _client(Path("/nonexistent/endpoint.json"))
    envelope = _envelope(client)
    assert envelope["event_id"] == GOLDEN_EVENT_ID
    assert envelope["occurred_at"] == "2026-12-01T12:00:00Z"
    assert set(envelope) == {
        "adapter_id",
        "event_id",
        "session_ref",
        "parent_ref",
        "occurred_at",
        "kind",
        "payload",
    }
    # the native key is part of the id: the same payload under another key is another event
    assert _envelope(client, "tool:m1:t2")["event_id"] != GOLDEN_EVENT_ID


def test_an_event_is_dated_when_it_happened_and_the_id_follows_that_time() -> None:
    client = _client(Path("/nonexistent/endpoint.json"))
    happened = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    envelope = client.envelope(
        "tool.result",
        PAYLOAD,
        session_ref="abc123#1",
        native_key="tool:m1:t1",
        occurred_at=happened,
    )
    assert (
        envelope["occurred_at"] == "2026-12-01T08:00:00Z"
    )  # written in UTC whatever zone it came in
    body = {key: value for key, value in envelope.items() if key != "event_id"}
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert (
        envelope["event_id"]
        == "sha256:" + hashlib.sha256(f"{canonical}\ntool:m1:t1".encode()).hexdigest()
    )  # the same derivation as before, over the body with its own time
    naive = client.envelope(
        "tool.result",
        PAYLOAD,
        session_ref="abc123#1",
        native_key="tool:m1:t1",
        occurred_at=datetime(2026, 12, 1, 8),
    )
    assert naive["occurred_at"] == "2026-12-01T08:00:00Z"  # a time without a zone is UTC


def test_without_a_time_of_its_own_an_event_is_dated_by_the_clock() -> None:
    client = IngressClient(Path("/nonexistent/endpoint.json"), "opsbot")
    envelope = client.envelope(
        "tool.result", PAYLOAD, session_ref="abc123#1", native_key="tool:m1:t1"
    )
    sent = datetime.strptime(envelope["occurred_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert abs(sent - datetime.now(UTC)) < timedelta(minutes=1)


async def test_send_posts_the_envelope_with_the_token_and_protocol_headers(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("tool.result", (200, {"ok": True, "result": {"journal": 1}}))
    client = _client(runtime.endpoint)
    reply = await client.send(_envelope(client))
    await client.close()
    assert reply == Reply(True, {"journal": 1})
    request = runtime.request("tool.result")
    assert (request["adapter"], request["token"], request["major"]) == ("opsbot", TOKEN, "1")
    assert (request["body"]["kind"], request["body"]["payload"]) == ("tool.result", PAYLOAD)


async def test_the_endpoint_may_be_named_by_its_directory(runtime: FakeRuntime) -> None:
    client = _client(runtime.endpoint.parent)
    reply = await client.ingress_status()
    await client.close()
    assert reply == Reply(True, {"sessions": {"active": 2}})


async def test_a_refused_event_keeps_the_runtimes_code_and_leaves_the_breaker_closed(
    runtime: FakeRuntime,
) -> None:
    runtime.answer(
        "tool.result",
        (
            409,
            {
                "ok": False,
                "error": {
                    "code": "session_unbound",
                    "message": "session_ended",
                    "retryable": False,
                },
            },
        ),
    )
    client = _client(runtime.endpoint)
    reply = await client.send(_envelope(client))
    await client.close()
    assert reply == Reply(False, code="session_unbound", message="session_ended")
    assert not reply.outage
    assert not client.is_down()


async def test_a_runtime_that_went_away_opens_the_breaker(runtime: FakeRuntime) -> None:
    client = _client(runtime.endpoint)
    runtime.endpoint.unlink()  # the Runtime removes endpoint.json when it exits
    first = await client.send(_envelope(client))
    assert (first.ok, first.code, first.outage) == (False, "endpoint_unavailable", True)
    assert client.is_down()
    # no second round trip while the breaker is open
    assert (await client.send(_envelope(client))).code == "runtime_down"
    await client.close()


async def test_a_socket_nobody_answers_is_a_transport_error(tmp_path: Path) -> None:
    client = _client(_endpoint(tmp_path, socket_name="nobody.sock"))
    reply = await client.send(_envelope(client))
    await client.close()
    assert (reply.ok, reply.code, reply.outage) == (False, "transport_error", True)


async def test_a_loopback_tcp_endpoint_is_served_the_same_way(tmp_path: Path) -> None:
    fake = FakeRuntime()
    runner = web.AppRunner(_app(fake))
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    endpoint = _endpoint(tmp_path, socket_name="unused.sock")
    document = json.loads(endpoint.read_text(encoding="utf-8"))
    endpoint.write_text(
        json.dumps({**document, "tcp": {"host": "127.0.0.1", "port": runner.addresses[0][1]}}),
        encoding="utf-8",
    )
    endpoint.chmod(0o600)
    client = _client(endpoint)
    try:
        assert (await client.ingress_status()).ok
        assert fake.requests == []
    finally:
        await client.close()
        await runner.cleanup()


def test_a_trusted_endpoint_reads_its_socket_and_token(tmp_path: Path) -> None:
    loaded = load_endpoint(_endpoint(tmp_path))
    assert loaded == Endpoint(socket_path=str(tmp_path / "runtime.sock"), token=TOKEN)


def test_endpoint_trust_rules_name_the_rule_that_refused(tmp_path: Path) -> None:
    def refusal(endpoint: Path | str) -> str:
        with pytest.raises(EndpointError) as refused:
            load_endpoint(endpoint)
        return refused.value.code

    # the path must be absolute
    assert refusal("relative/endpoint.json") == "endpoint_untrusted"
    # the endpoint file must be there
    assert refusal(tmp_path / "missing.json") == "endpoint_unavailable"
    # the protocol major must be the one this client speaks
    assert refusal(_endpoint(tmp_path, major=2)) == "protocol_incompatible"
    # endpoint.json must not be writable by group or others
    assert refusal(_endpoint(tmp_path, endpoint_mode=0o666)) == "endpoint_untrusted"
    # the token file must resolve inside the endpoint directory
    assert refusal(_endpoint(tmp_path, token_name="../adapter-token")) == "token_untrusted"
    # the token must be readable by its owner only
    assert refusal(_endpoint(tmp_path, token_mode=0o644)) == "token_untrusted"
