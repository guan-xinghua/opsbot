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

"""Thin client of CrowdMemory's ``memory-agent-ingress/v1`` route: HTTP over the Runtime's socket.

The envelope, the ``event_id`` derivation and the endpoint trust rules are the official clients'
(``crowdmemory_client.agent_ingress``, the DSH adapter's TS client). Nothing on the Runtime side ever
raises: each failure is a ``Reply`` that names its ``code``.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

PROTOCOL_MAJOR = 1
TOKEN_HEADER = "X-CrowdMemory-Adapter-Token"
PROTOCOL_HEADER = "X-CrowdMemory-Protocol-Major"
EVENT_ROUTE = "/v1/agent-ingress/{adapter_id}/events/{kind}"
INGRESS_STATUS_ROUTE = "/v1/agent-ingress/status"
RUNTIME_STATUS_ROUTE = "/v1/status"
ENDPOINT_FILENAME = "endpoint.json"
MAX_FILE_BYTES = 64 * 1024
COOLDOWN_SECONDS = 15.0


@dataclass(frozen=True)
class Reply:
    """A Runtime answer: ``ok`` with ``result``, or a degraded reply naming the ``code``."""

    ok: bool
    result: dict[str, Any] = field(default_factory=dict)
    code: str = ""
    message: str = ""
    # the Runtime could not be reached or did not answer as the protocol says (not a refused event)
    outage: bool = False


@dataclass(frozen=True)
class Endpoint:
    """Where the Runtime listens and the token that opens it."""

    socket_path: str
    token: str
    tcp: tuple[str, int] | None = None


class EndpointError(Exception):
    """The endpoint could not be read or trusted; ``code`` names the rule that refused it."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _owned(info: os.stat_result, *, allow_root: bool) -> bool:
    """Owned by this user (or root when allowed); always true where there are no UIDs."""
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return True
    return info.st_uid == getuid() or (allow_root and info.st_uid == 0)


def _read_checked(
    path: str,
    name: str,
    *,
    untrusted: str,
    unavailable: str,
    trusted: Callable[[os.stat_result], bool],
    refusal: str,
) -> bytes:
    """A small regular file that passes ``trusted``, checked with lstat and again on the opened descriptor."""
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise EndpointError(unavailable, f"cannot read {name}: {type(exc).__name__}") from None
    if not stat.S_ISREG(info.st_mode):
        raise EndpointError(untrusted, f"{name} is not a regular file")
    if not trusted(info):
        raise EndpointError(untrusted, refusal)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        code = untrusted if exc.errno == errno.ELOOP else unavailable
        raise EndpointError(code, f"cannot open {name}: {type(exc).__name__}") from None
    try:
        opened = os.fstat(descriptor)
        same_file = (opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino)
        if not same_file or not stat.S_ISREG(opened.st_mode) or not trusted(opened):
            raise EndpointError(untrusted, f"{name} changed while it was opened")
        data = os.read(descriptor, MAX_FILE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(data) > MAX_FILE_BYTES:
        raise EndpointError(unavailable, f"{name} is larger than {MAX_FILE_BYTES} bytes")
    return data


def load_endpoint(endpoint: Path | str) -> Endpoint:
    """Read ``endpoint.json`` (the file itself or its directory) under the official clients' trust rules."""
    file = os.fspath(endpoint)
    if not os.path.isabs(file):
        raise EndpointError("endpoint_untrusted", "endpoint must be an absolute path")
    if os.path.isdir(file):
        file = os.path.join(file, ENDPOINT_FILENAME)
    directory = os.path.dirname(file)
    try:
        directory_info = os.stat(directory)
    except OSError as exc:
        raise EndpointError(
            "endpoint_unavailable", f"cannot read {file}: {type(exc).__name__}"
        ) from None
    if not _owned(directory_info, allow_root=True) or directory_info.st_mode & 0o002:
        raise EndpointError(
            "endpoint_untrusted",
            "the endpoint directory is not owned by this user or is world writable",
        )

    def endpoint_trusted(info: os.stat_result) -> bool:
        return _owned(info, allow_root=True) and not info.st_mode & 0o022

    raw = _read_checked(
        file,
        "endpoint.json",
        untrusted="endpoint_untrusted",
        unavailable="endpoint_unavailable",
        trusted=endpoint_trusted,
        refusal="endpoint.json is not owned by this user or is group/world writable",
    )
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise EndpointError("endpoint_unavailable", "endpoint.json is not JSON") from None
    if not isinstance(value, dict):
        raise EndpointError("endpoint_unavailable", "endpoint.json is not an object")
    major = value.get("protocol_major")
    if isinstance(major, bool) or major != PROTOCOL_MAJOR:
        raise EndpointError(
            "protocol_incompatible", f"Runtime protocol_major {major!r} != {PROTOCOL_MAJOR}"
        )
    socket_path, token_file = value.get("socket_path"), value.get("token_file")
    if not all(isinstance(item, str) and item for item in (socket_path, token_file)):
        raise EndpointError("endpoint_unavailable", "endpoint.json lacks socket_path/token_file")
    token_path = os.path.normpath(os.path.join(directory, token_file))
    try:
        real_directory = os.path.realpath(directory, strict=True)
        real_token_directory = os.path.realpath(os.path.dirname(token_path), strict=True)
    except OSError as exc:
        raise EndpointError(
            "token_unavailable", f"cannot read the token file: {type(exc).__name__}"
        ) from None
    if os.path.commonpath([real_directory, real_token_directory]) != real_directory:
        raise EndpointError(
            "token_untrusted", "token_file is not inside the endpoint.json directory"
        )

    def token_trusted(info: os.stat_result) -> bool:
        return _owned(info, allow_root=False) and not info.st_mode & 0o077

    token_raw = _read_checked(
        token_path,
        "token file",
        untrusted="token_untrusted",
        unavailable="token_unavailable",
        trusted=token_trusted,
        refusal="token_file must be owned by this user with mode 0600",
    )
    try:
        token = token_raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise EndpointError("token_unavailable", "token file is not UTF-8") from None
    if not token:
        raise EndpointError("token_unavailable", "token file is empty")
    tcp = value.get("tcp")
    address = (
        (tcp["host"], tcp["port"])
        if isinstance(tcp, dict)
        and isinstance(tcp.get("host"), str)
        and isinstance(tcp.get("port"), int)
        else None
    )
    return Endpoint(
        socket_path=os.path.normpath(os.path.join(directory, socket_path)), token=token, tcp=address
    )


def _parse(raw: str, *, bare: bool = False) -> Reply:
    """The wire body → ``Reply``; anything but ``{"ok": true, "result": {…}}`` is degraded.

    ``bare`` is for ``/v1/status``, which answers with the Runtime's status object itself.
    """
    try:
        value = json.loads(raw)
    except ValueError:
        return Reply(
            False, code="bad_response", message="the Runtime response is not JSON", outage=True
        )
    if bare and isinstance(value, dict):
        return Reply(True, result=value)
    if (
        isinstance(value, dict)
        and value.get("ok") is True
        and isinstance(value.get("result"), dict)
    ):
        return Reply(True, result=value["result"])
    error = (
        value.get("error")
        if isinstance(value, dict) and isinstance(value.get("error"), dict)
        else {}
    )
    code = error.get("code") if isinstance(error.get("code"), str) else "bad_response"
    return Reply(
        False,
        code=code,
        message=str(error.get("message") or "")[:500],
        outage=code == "bad_response",
    )


def _stamp(moment: datetime) -> str:
    """A moment as the envelope writes it, to the second; one without a timezone is read as UTC."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class IngressClient:
    """``send`` one event envelope, or ask the Runtime for its status; the endpoint file is re-read per request."""

    def __init__(
        self,
        endpoint: Path | str,
        adapter_id: str,
        *,
        timeout: float = 2.0,
        cooldown: float = COOLDOWN_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._endpoint = endpoint
        self.adapter_id = adapter_id
        self._timeout = timeout
        self._cooldown = cooldown
        self._now = now
        self._session: aiohttp.ClientSession | None = None
        self._target: Endpoint | None = None
        self.down_until = 0.0

    def envelope(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        session_ref: str,
        native_key: str,
        occurred_at: datetime | None = None,
    ) -> dict[str, Any]:
        """The canonical envelope; ``event_id`` = sha256 over it (sans id), a newline and the native key.

        ``occurred_at`` is when the event happened as the caller saw it. The clock stands in for what the plugin
        itself raises at that moment (a recall, a session's end) and for anything that carries no time.
        """
        moment = occurred_at or (self._now() if self._now is not None else datetime.now(UTC))
        body: dict[str, Any] = {
            "adapter_id": self.adapter_id,
            "session_ref": session_ref,
            "parent_ref": None,
            "occurred_at": _stamp(moment),
            "kind": kind,
            "payload": payload,
        }
        canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(f"{canonical}\n{native_key}".encode()).hexdigest()
        return {**body, "event_id": f"sha256:{digest}"}

    def is_down(self) -> bool:
        """True while the breaker is open after an outage."""
        return time.monotonic() < self.down_until

    async def send(self, envelope: dict[str, Any]) -> Reply:
        """Post one event; with the breaker open the reply is ``runtime_down`` without a round trip."""
        if self.is_down():
            return Reply(
                False, code="runtime_down", message="cooldown after a Runtime outage", outage=True
            )
        route = EVENT_ROUTE.format(adapter_id=self.adapter_id, kind=envelope["kind"])
        return await self._request("POST", route, envelope)

    async def ingress_status(self) -> Reply:
        """``GET /v1/agent-ingress/status``: sessions and recent errors of the agent ingress."""
        return await self._request("GET", INGRESS_STATUS_ROUTE, None)

    async def runtime_status(self) -> Reply:
        """``GET /v1/status``: the Runtime's own status (release sync, record counts), a bare object."""
        return await self._request("GET", RUNTIME_STATUS_ROUTE, None, bare=True)

    async def close(self) -> None:
        """Release the HTTP session (the plugin's ``uninstall`` calls it)."""
        session, self._session, self._target = self._session, None, None
        if session is not None:
            await session.close()

    async def _request(
        self, method: str, route: str, body: dict[str, Any] | None, *, bare: bool = False
    ) -> Reply:
        try:
            endpoint = load_endpoint(self._endpoint)
        except EndpointError as exc:
            return self._outage(Reply(False, code=exc.code, message=exc.message))
        try:
            session = await self._http_session(endpoint)
        except (aiohttp.ClientError, OSError) as exc:
            return self._outage(
                Reply(False, code="transport_error", message=f"{type(exc).__name__}: {exc}")
            )
        headers = {TOKEN_HEADER: endpoint.token, PROTOCOL_HEADER: str(PROTOCOL_MAJOR)}
        base = (
            f"http://{endpoint.tcp[0]}:{endpoint.tcp[1]}"
            if endpoint.tcp is not None
            else "http://localhost"
        )
        try:
            async with session.request(
                method, base + route, json=body, headers=headers
            ) as response:
                raw = await response.text()
        except TimeoutError:
            return self._outage(
                Reply(
                    False, code="timeout", message=f"{method} {route} exceeded {self._timeout:g}s"
                )
            )
        except (aiohttp.ClientError, OSError) as exc:
            return self._outage(
                Reply(False, code="transport_error", message=f"{type(exc).__name__}: {exc}")
            )
        return _parse(raw, bare=bare)

    async def _http_session(self, endpoint: Endpoint) -> aiohttp.ClientSession:
        """One session per endpoint; a restarted Runtime (new socket or token) gets a fresh one."""
        if self._session is not None and self._target == endpoint and not self._session.closed:
            return self._session
        await self.close()
        connector: aiohttp.BaseConnector = (
            aiohttp.TCPConnector()
            if endpoint.tcp is not None
            else aiohttp.UnixConnector(path=endpoint.socket_path)
        )
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(
                total=self._timeout, sock_connect=min(self._timeout, 1.0)
            ),
        )
        self._target = endpoint
        return self._session

    def _outage(self, reply: Reply) -> Reply:
        """Open the breaker and hand the reply back, marked as an outage."""
        self.down_until = time.monotonic() + self._cooldown
        return replace(reply, outage=True)
