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

"""知识回流视图：从控制台事件库、Runtime 的库和 outbox、当前 Release 重建一次运行的回流，并按证据判卡片有没有效果。"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workflow_controller.plugins.crowdmemory import backflow
from workflow_controller.plugins.crowdmemory.backflow import (
    CARD_PACKAGE_BUILD,
    CARD_TTK_DEVICE,
    CARD_TTK_SOURCE,
    build,
    follows_package_build,
    follows_ttk_device,
    follows_ttk_source,
)
from workflow_controller.plugins.crowdmemory.router import build_router

from tests.crowdmemory.conftest import make_plugin, plugin_context, unload, write_endpoint

if TYPE_CHECKING:
    from pathlib import Path

SIG = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
SHARED = "sha256:" + "c" * 64
RUN = "run1"


def _kept(path: Path, default: dict) -> dict:
    """What a JSON file holds, or ``default`` when it is not there yet."""
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


class Console:
    """The console's event log, with the tables the reader looks at."""

    def __init__(self, path: str = ":memory:") -> None:
        self.db = sqlite3.connect(
            path, isolation_level=None
        )  # at once: a reader may already be looking
        self.db.executescript(
            """
            CREATE TABLE runs (run_id TEXT, status TEXT, created_at TEXT, finished_at TEXT);
            CREATE TABLE run_sessions (run_id TEXT, session_id TEXT, role TEXT, context TEXT);
            CREATE TABLE run_events (
                id INTEGER PRIMARY KEY, run_id TEXT, event_type TEXT, data TEXT, created_at TEXT
            );
            CREATE TABLE events (
                id INTEGER PRIMARY KEY, run_id TEXT, session_id TEXT, event_type TEXT, data TEXT, created_at TEXT
            );
            """
        )

    def run(self, status: str = "running") -> None:
        self.db.execute(
            "INSERT INTO runs VALUES (?, ?, '2026-12-15T08:00:00Z', NULL)", (RUN, status)
        )

    def session(self, sid: str, node: str, *, verifier: bool = False) -> None:
        context = f"node={node}{'/verify' if verifier else ''}"
        self.db.execute(
            "INSERT INTO run_sessions VALUES (?, ?, ?, ?)",
            (RUN, sid, "verifier" if verifier else "executor", context),
        )

    def attempt(
        self,
        node: str,
        number: int,
        status: str,
        sid: str,
        start: str,
        end: str | None = None,
        created: str | None = None,
        reason: str | None = None,
    ) -> None:
        """A node_history record as the graph engine writes it: ``created`` is when it wrote the record, ``end`` the
        finished_at it carries (the engine keeps an earlier stop's value there while the attempt runs again),
        ``reason`` the failure_reason it notes when it gives an attempt up itself."""
        entry = {
            "node_id": node,
            "attempt": number,
            "status": status,
            "started_at": start,
            "finished_at": end,
            "workflow_controller_session_id": sid,
            "failure_reason": reason,
        }
        self.db.execute(
            "INSERT INTO run_events (run_id, event_type, data, created_at) VALUES (?, 'node_history', ?, ?)",
            (RUN, json.dumps(entry), created or end or start),
        )

    def say(self, sid: str, text: str, at: str) -> None:
        """An assistant message the session said, as the console's event log keeps it."""
        self.db.execute(
            "INSERT INTO events (run_id, session_id, event_type, data, created_at) VALUES (?, ?, 'assistant_message', ?, ?)",
            (RUN, sid, json.dumps({"content": [{"type": "text", "text": text}], "model": "m"}), at),
        )

    def call(
        self, sid: str, command: str, output: str = "", at: str = "2026-12-15 08:05:00"
    ) -> None:
        """One shell command of a session and its output, as the console's event log keeps them."""
        use = json.dumps({"id": "c", "name": "bash", "input": {"command": command}})
        result = json.dumps({"tool_use_id": "c", "content": output, "is_error": False})
        self.db.execute(
            "INSERT INTO events (run_id, session_id, event_type, data, created_at) VALUES (?, ?, 'tool_use', ?, ?)",
            (RUN, sid, use, at),
        )
        self.db.execute(
            "INSERT INTO events (run_id, session_id, event_type, data, created_at) VALUES (?, ?, 'tool_result', ?, ?)",
            (RUN, sid, result, at),
        )


class Store:
    """The Runtime's local store, with the tables the reader looks at."""

    def __init__(self, path: str = ":memory:") -> None:
        self.db = sqlite3.connect(path)
        self.db.executescript(
            """
            CREATE TABLE sessions (session_handle TEXT, session_ref TEXT, ended_at TEXT, domain_status TEXT, task_id TEXT);
            CREATE TABLE receipts (
                kind TEXT, exposure_kind TEXT, session_handle TEXT, record_ref TEXT, payload_json TEXT, created_at TEXT,
                task_id TEXT
            );
            CREATE TABLE evidence_events (
                seq INTEGER PRIMARY KEY, session_handle TEXT, kind TEXT, event_json TEXT, created_at TEXT,
                occurred_at TEXT
            );
            CREATE TABLE records (
                record_ref TEXT, title TEXT, summary TEXT, type TEXT, origin_session_ref TEXT, created_at TEXT, topic_key TEXT,
                content_json TEXT
            );
            CREATE TABLE memory_signature (signature TEXT, record_ref TEXT);
            """
        )
        self.handles: dict[str, str] = {}
        self.tasks = {}  # console session → the task the Runtime files its receipts under

    def session(self, sid: str, *, status: str | None = None, task: str | None = None) -> None:
        """One console session as the Runtime knows it; ``task`` is the task it belongs to (``task_<sid>`` unless given)."""
        self.handles[sid] = "h_" + sid
        self.tasks[sid] = task if task is not None else f"task_{sid}"
        self.db.execute(
            "INSERT INTO sessions VALUES (?, ?, NULL, ?, ?)",
            ("h_" + sid, f"{sid}#1", status, self.tasks[sid]),
        )

    def expose(
        self,
        sid: str,
        record: str,
        kind: str,
        at: str,
        *,
        trigger: str = "session_start",
        task: str = "",
    ) -> None:
        """A view exposure the Runtime kept, filed under ``task`` or else under the session's task."""
        payload = {"trigger": trigger, "dedupe_key": f"{kind}:{trigger}"}
        filed = task or self.tasks[sid]
        self.db.execute(
            "INSERT INTO receipts VALUES ('view_exposure', ?, ?, ?, ?, ?, ?)",
            (kind, self.handles[sid], record, json.dumps(payload), at, filed),
        )

    def result(
        self,
        sid: str,
        at: str,
        *,
        ok: bool,
        command: str = "make",
        code: int | None = 1,
        signature: str | None = None,
        happened: str | None = None,
    ) -> None:
        """One tool result the Runtime kept: a failed command unless ``ok``. ``at`` is when the Runtime received it,
        ``happened`` when it really happened (the envelope's ``occurred_at``; unknown unless given)."""
        event = {
            "kind": "result",
            "ok": ok,
            "command": command,
            "exit_code": 0 if ok else code,
            "error_signature": signature,
            "tool_name": "bash",
        }
        self.db.execute(
            "INSERT INTO evidence_events (session_handle, kind, event_json, created_at, occurred_at) "
            "VALUES (?, 'result', ?, ?, ?)",
            (self.handles[sid], json.dumps(event), at, happened),
        )

    def owns(self, record: str, *signatures: str) -> None:
        """The failures a record the Runtime keeps here answers."""
        self.db.executemany(
            "INSERT INTO memory_signature VALUES (?, ?)", [(item, record) for item in signatures]
        )

    def note(self, sid: str, record: str, title: str, at: str) -> None:
        """A note a session of the run wrote, with the text the Runtime keeps of it."""
        content = {
            "what": f"{title} 的现象",
            "why": "为什么会这样",
            "where": "节点 X",
            "learned": "做法一",
        }
        self.db.execute(
            "INSERT INTO records VALUES (?, ?, '', 'bugfix', ?, ?, 'bash/topic', ?)",
            (record, title, f"{sid}#1", at, json.dumps(content, ensure_ascii=False)),
        )


class Disk:
    """The Runtime's files: its outbox, the Release it activated and the earlier ones."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.releases = root / "releases"
        self.state = root / "state"
        self.state.mkdir(parents=True)
        self.outbox = root / "outbox"
        (self.outbox / "sent").mkdir(parents=True)

    def activate(self, release: str) -> None:
        """Make the Runtime's state file point at a Release."""
        state = self.state / "release-sync.session-default.json"
        state.write_text(json.dumps({"release_commit": release}), encoding="utf-8")

    def card(
        self,
        release: str,
        memory_id: str,
        title: str,
        *,
        signatures: list[str] | None = None,
        refs: list[str] | None = None,
        symptom: str | None = None,
    ) -> None:
        """One more card in a Release: its index entry, gate record, metadata and content."""
        base = self.releases / release
        folder = base / "records" / memory_id / "1"
        folder.mkdir(parents=True, exist_ok=True)
        (base / "READY").touch()
        index = _kept(base / "records" / "index.json", {"records": []})
        index["records"].append(
            {
                "memory_id": memory_id,
                "is_head": True,
                "lifecycle": "active",
                "metadata_path": f"records/{memory_id}/1/metadata.json",
            }
        )
        (base / "records" / "index.json").write_text(json.dumps(index), encoding="utf-8")
        manifest = _kept(base / "manifest.json", {"gate": {"records": {}}})
        manifest["gate"]["records"][memory_id] = {"outcome": "trial"}
        (base / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (folder / "metadata.json").write_text(
            json.dumps({"title": title, "summary": "", "kind": "bugfix"}), encoding="utf-8"
        )
        (folder / "record.json").write_text(
            json.dumps(
                {
                    "content": {
                        "applicability": {
                            "observed": {"signatures": signatures or []},
                            "evidence_refs": refs or [],
                        },
                        "symptoms": [{"text": symptom or f"{title} 时的现象"}],
                        "diagnosis": {"claims": [{"text": "原因是这样"}]},
                        "resolutions": [
                            {"claims": [{"text": "第一步这样做"}, {"text": "第二步那样做"}]}
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )

    def upload(self, record: str, refs: list[str] | None = None, state: str = "sent") -> None:
        """A note's draft as it stands in the outbox."""
        folder = self.outbox / state
        folder.mkdir(parents=True, exist_ok=True)
        draft = {"record_ref": record, "raw_refs": refs or []}
        (folder / f"draft-{record}.json").write_text(json.dumps(draft), encoding="utf-8")

    def read(self, console: Console, store: Store) -> dict:
        """The view built from whatever was put into the console, the store and the files, read as ``backflow``
        reads them."""
        run = backflow.read_run(console.db, RUN)
        memory = backflow.read_memory(store.db, run)
        memory["calls"] = backflow.read_calls(console.db, RUN)
        memory["failures"] = backflow.read_failures(console.db, run)
        outbox = backflow.read_outbox(
            self.root,
            [note["record_ref"] for note in memory["notes"]] + list(memory["local_cards"]),
        )
        release = backflow.Release(self.root)
        alias = backflow.merge_identities(memory["local_cards"], outbox, release.cards)
        shown = [
            {**item, "record_ref": alias.get(item["record_ref"], item["record_ref"])}
            for item in memory["exposures"]
        ]
        earlier = backflow.read_history(
            console.db, store.db, RUN, backflow._wanted(shown, run["sessions"])
        )
        return build(run, memory, outbox, release, earlier)


class Earlier:
    """A run before the one the page is open on: its row among the console's runs, and its sessions."""

    def __init__(
        self, console: Console, store: Store, run_id: str, created: str = "2026-12-14T08:00:00Z"
    ) -> None:
        self.console, self.store, self.run_id = console, store, run_id
        console.db.execute("INSERT INTO runs VALUES (?, 'completed', ?, NULL)", (run_id, created))

    def session(self, sid: str, node: str, *, verifier: bool = False) -> None:
        self.console.db.execute(
            "INSERT INTO run_sessions VALUES (?, ?, ?, ?)",
            (
                self.run_id,
                sid,
                "verifier" if verifier else "executor",
                f"node={node}{'/verify' if verifier else ''}",
            ),
        )
        self.store.session(sid)


@pytest.fixture
def world(tmp_path: Path) -> tuple[Console, Store, Disk]:
    console, store = Console(), Store()
    console.run()
    return console, store, Disk(tmp_path)


def card_of(view: dict, memory_id: str) -> dict:
    return next(card for card in view["cards"] if card["memory_id"] == memory_id)


def refused(view: dict) -> list[dict]:
    """The node attempts the verifier refused, as the view lists them (newest first)."""
    return view["refused_attempts"]


def events_of(view: dict, kind: str) -> list[dict]:
    return [event for event in view["timeline"] if event["kind"] == kind]


def test_epochs_are_read_from_every_form_the_console_and_the_runtime_write() -> None:
    expected = dt.datetime(2026, 12, 15, 8, 30, 5, tzinfo=dt.UTC).timestamp()
    assert backflow.to_epoch("2026-12-15T08:30:05Z") == expected
    assert backflow.to_epoch("2026-12-15 08:30:05") == expected
    assert backflow.to_epoch("2026-12-15T08:30:05+00:00") == expected
    assert backflow.to_epoch(expected) == expected
    assert (
        backflow.to_epoch("2026-12-15T08:30:05.123456Z") == expected + 0.123456
    )  # as the Runtime stores occurred_at
    assert backflow.to_epoch(None) is None and backflow.to_epoch("soon") is None


def test_the_run_is_read_with_its_sessions_and_its_node_attempts(world) -> None:
    console, _, _ = world
    console.session("e1", "gen-golden")
    console.session("v1", "gen-golden", verifier=True)
    # stopped for a redeploy, then run again under the same number and failed by the verifier: the engine keeps the
    # earlier stop's finished_at in the later records
    console.attempt("gen-golden", 1, "running", "e1", "2026-12-15T08:10:00Z")
    console.attempt(
        "gen-golden", 1, "stopped", "e1", "2026-12-15T08:10:00Z", "2026-12-15T08:30:00Z"
    )
    console.attempt(
        "gen-golden", 1, "running", "e1", "2026-12-15T08:35:00Z", "2026-12-15T08:30:00Z"
    )
    console.attempt(
        "gen-golden",
        1,
        "failed",
        "e1",
        "2026-12-15T08:35:00Z",
        "2026-12-15T08:30:00Z",
        "2026-12-15T09:10:00Z",
    )
    run = backflow.read_run(console.db, RUN)
    assert run["status"] == "running" and set(run["sessions"]) == {"e1", "v1"}
    assert run["sessions"]["v1"]["verifier"] and run["sessions"]["v1"]["node"] == "gen-golden"
    session = run["sessions"]["e1"]
    assert session["attempt_status"] == "failed" and run["attempts"][0]["minutes"] == 60
    assert "resumed" not in run["attempts"][0]
    assert backflow.read_run(console.db, "no-such-run") is None


def test_a_pit_lasts_until_a_command_that_does_something_succeeds_and_a_look_is_no_pit(
    world,
) -> None:
    console, store, _ = world
    console.session("e1", "build")
    store.session("e1")
    store.result(
        "e1", "2026-12-15T08:10:00Z", ok=False, command="ls -la build", code=2
    )  # only looking
    store.result("e1", "2026-12-15T08:11:00Z", ok=False, command="make", signature=SIG)
    store.result(
        "e1", "2026-12-15T08:12:00Z", ok=True, command="ls -la build"
    )  # a look that worked: the pit is still open
    store.result(
        "e1", "2026-12-15T08:13:00Z", ok=False, command="make test"
    )  # the same pit, going on
    store.result("e1", "2026-12-15T08:20:00Z", ok=True, command="make")
    store.result(
        "e1", "2026-12-15T08:30:00Z", ok=False, command="sleep 900", code=124
    )  # killed by the tool: a pit
    memory = backflow.read_memory(store.db, backflow.read_run(console.db, RUN))
    first, second = memory["pits"]["e1"]
    assert (len(memory["pits"]["e1"]), first["failed"], first["minutes"], first["signatures"]) == (
        2,
        2,
        9.0,
        [SIG],
    )
    assert second["minutes"] == 0 and "recovered" not in second


def test_a_pit_is_dated_by_when_the_result_happened_not_when_the_runtime_received_it(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    console.session("e1", "kernel-bringup")
    store.session("e1")
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    # the kernel reported both at the end of the turn: twelve and eight minutes after they happened
    store.result(
        "e1",
        "2026-12-15T08:22:00Z",
        ok=False,
        signature=SIG,
        happened="2026-12-15T08:10:00Z",
    )
    store.result("e1", "2026-12-15T08:33:00Z", ok=True, happened="2026-12-15T08:25:00Z")
    # the recall that answered the failure went out at 08:20: by the receive time it would come before the pit
    store.expose(
        "e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:20:00Z", trigger="after_failure"
    )
    at = backflow.to_epoch
    pit = backflow.read_memory(store.db, backflow.read_run(console.db, RUN))["pits"]["e1"][0]
    assert (pit["at"], pit["recovered"], pit["minutes"]) == (
        at("2026-12-15T08:10:00Z"),
        at("2026-12-15T08:25:00Z"),
        15.0,
    )
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    assert (card["uses"][0]["stuck_minutes"], card["uses"][0]["left_minutes"]) == (10.0, 5.0)
    # open ten minutes before the card came: not time the agent took on its own, but cut short by the card
    assert card["self_repair"] == {"pits": 0, "minutes": 0.0}
    assert card["truncated"] == {"pits": 1, "minutes": 15.0}


@pytest.mark.parametrize("column", [True, False], ids=["unknown", "no column"])
def test_a_result_without_the_time_it_happened_is_dated_by_when_the_runtime_received_it(
    world, column: bool
) -> None:
    """occurred_at 为 NULL 的行（列出现之前写的）；以及还没有这一列的库（新 Runtime 尚未打开过）。"""
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    console.session("w1", "kernel-bringup")
    store.session("w1")
    store.expose("w1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.result("w1", "2026-12-15T08:12:00Z", ok=False, signature=SIG)
    store.result("w1", "2026-12-15T08:20:00Z", ok=True)
    old = Earlier(console, store, "run0")  # the runs before are read the same way
    old.session("a1", "kernel-bringup")
    store.result("a1", "2026-12-14T08:12:00Z", ok=False, signature=SIG)
    if not column:
        store.db.execute("ALTER TABLE evidence_events DROP COLUMN occurred_at")
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    assert card["self_repair"] == {"pits": 1, "minutes": 8.0}
    assert card["cost"]["withheld"] == 8
    assert card["earlier"] == {"runs": 1, "with": [0, 0], "without": [1, 1]}


def test_a_session_the_runtime_took_twice_is_read_as_one_timeline(world) -> None:
    console, store, _ = world
    console.session("e1", "kernel-bringup")
    store.session("e1")
    store.db.execute("INSERT INTO sessions VALUES ('h_e1_again', 'e1#2', NULL, NULL, 'task_e1')")
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.db.execute(  # the failure was got out of after the Runtime had taken the session again
        "INSERT INTO evidence_events (session_handle, kind, event_json, created_at) "
        "VALUES ('h_e1_again', 'result', ?, '2026-12-15T08:20:00Z')",
        (json.dumps({"ok": True, "command": "make", "exit_code": 0, "tool_name": "bash"}),),
    )
    memory = backflow.read_memory(store.db, backflow.read_run(console.db, RUN))
    (pit,) = memory["pits"]["e1"]
    assert (pit["recovered"], pit["minutes"]) == (
        backflow.to_epoch("2026-12-15T08:20:00Z"),
        10.0,
    )


def test_a_card_whose_own_pit_was_hit_while_it_was_withheld_helped(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    for sid in ("p1", "w1"):
        console.session(sid, "kernel-bringup")
        store.session(sid)
    console.attempt(
        "kernel-bringup", 1, "failed", "w1", "2026-12-15T08:10:00Z", "2026-12-15T08:40:00Z"
    )
    store.expose("p1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    store.expose("w1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.result(
        "w1", "2026-12-15T08:12:00Z", ok=False, signature=SIG
    )  # never got out: the attempt failed on it
    view = disk.read(console, store)
    card = card_of(view, CARD_TTK_DEVICE)
    assert card["benefit"] == "positive"
    assert card["pits"] == {
        "pushed": [0, 0],
        "withheld": [1, 1],
    }  # nothing failed in p1: nothing to judge
    assert card["cost"] == {"pushed": 0, "withheld": 28}
    assert card["evidence"] == [
        "未下发的 1 个会话中 1 个出现对应故障，耗时 28 分钟（上限）",
        "已下发的 1 个会话均未出现对应故障",
    ]
    assert card["history"][0]["after_recall"] is False
    event = events_of(view, "pit_without")[0]
    assert (event["minutes"], event["failed_attempt"], event["node"]) == (
        28,
        True,
        "kernel-bringup",
    )
    row = card["history"][0]
    assert (row["session_id"], row["arm"], row["own_pit"], row["followed"], row["status"]) == (
        "w1",
        "withheld",
        True,
        None,
        "failed",
    )


def test_a_signature_more_than_one_card_claims_tells_neither_cards_pit(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", "problem-first", "first", signatures=[SHARED])
    disk.card("r1", "problem-second", "second", signatures=[SHARED])
    disk.card("r1", CARD_TTK_DEVICE, "specific", signatures=[SHARED, SIG])
    console.session("w1", "kernel-bringup")
    store.session("w1")
    for record in ("rr_problem-first", "rr_problem-second", "rr_" + CARD_TTK_DEVICE):
        store.expose("w1", record, "withheld", "2026-12-15T08:05:00Z")
    store.result("w1", "2026-12-15T08:12:00Z", ok=False, signature=SHARED)  # the generic error only
    view = disk.read(console, store)
    assert [card["benefit"] for card in view["cards"]] == ["neutral", "neutral", "neutral"]
    store.result(
        "w1", "2026-12-15T08:20:00Z", ok=False, signature=SIG
    )  # the error only the TTK card claims
    view = disk.read(console, store)
    assert card_of(view, CARD_TTK_DEVICE)["benefit"] == "positive"
    assert card_of(view, "problem-first")["benefit"] == "neutral"


def test_an_error_line_without_a_word_of_the_cards_own_tells_no_pit(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card(
        "r1",
        "problem-numeric-key",
        "读 route_cases.json 时报 KeyError: 0",
        signatures=[backflow._signature_of("KeyError: 0")],
        symptom="读 route_cases.json 时报 KeyError: 0，脚本退出。",
    )
    disk.card(
        "r1",
        "problem-named-key",
        "KeyError: 'cst_tiling_key'",
        signatures=[backflow._signature_of("KeyError: 'cst_tiling_key'")],
        symptom="按 cst_tiling_key 读结果表后报 KeyError: 'cst_tiling_key'",
    )
    console.session("w1", "kernel-impl:branch-1-run-50pct")
    store.session("w1")
    for memory_id in ("problem-numeric-key", "problem-named-key"):
        store.expose("w1", "rr_" + memory_id, "withheld", "2026-12-15T08:05:00Z")
    store.result(  # another script's numeric key: the same line as the first card's, not its pit
        "w1",
        "2026-12-15T08:12:00Z",
        ok=False,
        signature=backflow._signature_of("KeyError: 12"),
    )
    view = disk.read(console, store)
    assert card_of(view, "problem-numeric-key")["benefit"] == "neutral"
    assert card_of(view, "problem-numeric-key")["pits"] == {
        "pushed": [0, 0],
        "withheld": [0, 1],
    }
    store.result(
        "w1",
        "2026-12-15T08:20:00Z",
        ok=False,
        signature=backflow._signature_of("KeyError: 'cst_tiling_key'"),
    )
    card = card_of(disk.read(console, store), "problem-named-key")
    assert card["benefit"] == "positive" and card["pits"]["withheld"] == [1, 1]


def test_a_pit_the_agent_got_out_of_is_charged_only_its_own_minutes(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    console.session("w1", "kernel-bringup")
    store.session("w1")
    # the attempt failed later, for another reason
    console.attempt(
        "kernel-bringup", 1, "failed", "w1", "2026-12-15T08:10:00Z", "2026-12-15T08:40:00Z"
    )
    store.expose("w1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.result("w1", "2026-12-15T08:12:00Z", ok=False, signature=SIG)
    store.result("w1", "2026-12-15T08:13:00Z", ok=True)
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    assert card["cost"]["withheld"] == 1 and card["benefit"] == "positive"


def test_the_pit_that_brought_a_card_in_counts_for_it(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    console.session("e1", "kernel-bringup")
    store.session("e1")
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.expose(
        "e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:10:01Z", trigger="after_failure"
    )
    store.result("e1", "2026-12-15T08:10:04Z", ok=True)
    store.result(
        "e1", "2026-12-15T08:11:00Z", ok=False, signature=OTHER
    )  # another pit after the card came: not this card's
    view = disk.read(console, store)
    card = card_of(view, CARD_TTK_DEVICE)
    # held back at the start, the pit came: the card is what the run did without, and what got it out
    assert card["benefit"] == "positive"
    assert card["pits"] == {"pushed": [0, 1], "withheld": [1, 1]}
    assert card["cost"] == {"pushed": 0, "withheld": 0}
    # the session did get the card: its pit is not told as one of the sessions left without it
    assert card["evidence"] == ["已下发的 1 个会话在拿到卡之前已出现对应故障"]
    assert card["with_card"] == {"pits": 1, "minutes": 0.1}  # the pit in all, to a tenth
    assert card["after_failure"] == {"pushed": 1} and card["pushed"] == {}
    assert card["history"] == [
        {
            "session_id": "e1",
            "node": "kernel-bringup",
            "verifier": False,
            "attempt": None,
            "status": None,
            "arm": "pushed",
            "after_recall": True,
            "at": backflow.to_epoch("2026-12-15T08:05:00Z"),
            "own_pit": True,
            "followed": None,
        }
    ]
    assert [(event["kind"], event["benefit"]) for event in view["timeline"]] == [
        ("withheld", "neutral"),
        ("pit_without", "positive"),
        ("recall", "positive"),
    ]


def test_a_note_the_runtime_showed_in_place_of_a_card_is_judged_like_one(world) -> None:
    """本机笔记不在卡库里：运行时把它当卡下发时，标题和它对应的故障取自运行时本机库。"""
    console, store, disk = world
    console.session("e1", "gen-post")
    store.session("e1")
    store.note(
        "e0", "lr_note", "ValueError: unsupported format character → 已修复", "2026-12-15T07:00:00Z"
    )
    store.owns("lr_note", SIG)
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.expose("e1", "lr_note", "pushed", "2026-12-15T08:10:01Z", trigger="after_failure")
    store.result("e1", "2026-12-15T08:10:04Z", ok=True)
    view = disk.read(console, store)
    (card,) = view["cards"]
    assert card["record_ref"] == "lr_note" and card["memory_id"] is None
    assert card["title"] == "ValueError: unsupported format character → 已修复"
    assert card["benefit"] == "positive"
    # the pit came before the note did, as with any after-failure recall: it is what the session met without it
    assert card["pits"] == {"pushed": [0, 0], "withheld": [1, 1]}


def test_a_recall_after_which_the_same_error_comes_straight_back_did_not_help(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    console.session("e1", "kernel-bringup")
    store.session("e1")
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.expose(
        "e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:10:01Z", trigger="after_failure"
    )
    store.result("e1", "2026-12-15T08:10:04Z", ok=True)
    store.result("e1", "2026-12-15T08:11:00Z", ok=False, signature=SIG)  # the card did not take
    view = disk.read(console, store)
    assert events_of(view, "recall")[0]["benefit"] == "neutral"
    # the first pit was met without the card, the second with it: each is charged where it belongs
    card = card_of(view, CARD_TTK_DEVICE)
    assert card["pits"] == {"pushed": [1, 1], "withheld": [1, 1]}
    assert card["benefit"] == "positive"  # one session against it is not harm
    assert card["history"][0]["own_pit"] is True


def test_a_recall_of_a_card_without_a_signature_of_its_own_is_not_said_to_help(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    console.session("e1", "kernel-bringup")
    store.session("e1")
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    # an advice card, or one the Release no longer holds: nothing ties this failure to it
    store.expose(
        "e1", "rr_problem-advice", "pushed", "2026-12-15T08:10:01Z", trigger="after_failure"
    )
    store.result("e1", "2026-12-15T08:10:04Z", ok=True)
    view = disk.read(console, store)
    assert [(event["benefit"], event["recovered_in"]) for event in events_of(view, "recall")] == [
        ("neutral", 4)
    ]


def test_a_recall_after_a_failure_whose_record_is_not_there_yet_is_told_and_breaks_nothing(
    world,
) -> None:
    """失败后下发的回执到了，坑的记录却还没到（或这个会话里读不到）：时间线照常给出这次召回，页面不报错。"""
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    console.session("e1", "kernel-bringup")
    store.session("e1")
    store.expose(
        "e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:10:01Z", trigger="after_failure"
    )
    view = disk.read(console, store)
    assert [
        (event["benefit"], event["recovered_in"], event["command"])
        for event in events_of(view, "recall")
    ] == [("neutral", None, None)]


def test_a_delivered_card_whose_pit_showed_is_not_said_to_have_kept_it_away(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    for sid in ("p1", "p2"):
        console.session(sid, "kernel-bringup")
        store.session(sid)
        store.expose(sid, "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    store.result("p1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.result("p1", "2026-12-15T08:10:04Z", ok=True)
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    assert card["pits"] == {"pushed": [1, 1], "withheld": [0, 0]}
    assert card["evidence"] == ["已下发的 1 个会话中 1 个出现对应故障"]


def test_only_the_pits_the_agent_met_without_the_card_are_its_own_repair_time(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    for sid in ("w1", "e1"):
        console.session(sid, "kernel-bringup")
        store.session(sid)
    store.expose("w1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    # two pits in a session that never got the card: walked from start to end by the agent alone
    for opened, closed in (("08:10:00", "08:19:00"), ("08:30:00", "08:40:00")):
        store.result("w1", f"2026-12-15T{opened}Z", ok=False, signature=SIG)
        store.result("w1", f"2026-12-15T{closed}Z", ok=True)
    # the same in a session where a recall brought the card in while the pit was open
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.expose(
        "e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:20:00Z", trigger="after_failure"
    )
    store.result("e1", "2026-12-15T08:25:00Z", ok=True)  # the card was there for the last 5 minutes
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    assert card["self_repair"] == {"pits": 2, "minutes": 19.0}
    assert card["truncated"] == {"pits": 1, "minutes": 15.0}
    # with_card reads a figure where cost.pushed has nothing: the pit was met in a session that had the card
    assert card["with_card"] == {"pits": 1, "minutes": 15.0}
    # the figures by arm are as they were: the pit a recall answered still reads as met without the card
    assert card["cost"] == {"pushed": 0, "withheld": 34}
    assert card["pits"]["withheld"] == [2, 2]


def test_with_card_counts_each_own_pit_of_a_reached_session_once_from_its_beginning(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    for sid in ("w1", "e1", "p1"):
        console.session(sid, "kernel-bringup")
        store.session(sid)
    store.expose("w1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.result("w1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.result(
        "w1", "2026-12-15T08:20:00Z", ok=True
    )  # ten minutes on its own: the card never came
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.expose(
        "e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:20:00Z", trigger="after_failure"
    )
    store.result("e1", "2026-12-15T08:25:00Z", ok=True)  # open ten minutes before the card came
    store.result(
        "e1", "2026-12-15T08:40:00Z", ok=False, signature=SIG
    )  # and one with the card there
    store.result("e1", "2026-12-15T08:50:00Z", ok=True)
    store.expose("p1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")  # from the start
    store.result("p1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.result("p1", "2026-12-15T08:12:00Z", ok=True)
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    assert card["self_repair"] == {"pits": 1, "minutes": 10.0}
    # the same pit in all, the part before the card arrived included; a pit met from the start is one of them
    assert card["with_card"] == {"pits": 3, "minutes": 27.0}
    assert card["truncated"] == {
        "pits": 1,
        "minutes": 15.0,
    }  # the part of it already open at the arrival
    assert card["from_start"] == [1, 1]
    assert card["cost"] == {"pushed": 12, "withheld": 25}  # whole minutes, by arm, as before
    # the session that got the card by recall is not told among those left without it, nor is its time
    assert card["evidence"] == [
        "未下发的 1 个会话中 1 个出现对应故障，耗时 10 分钟（上限）",
        "已下发的 2 个会话中 2 个出现对应故障，耗时 12 分钟",
        "已下发的 1 个会话在拿到卡之前已出现对应故障",
    ]


def test_a_session_that_fell_into_a_cards_pit_without_a_receipt_of_it_met_the_card(
    world,
) -> None:
    """运行 101–109 的形状：会话掉进卡对应的坑，运行时既没有下发也没有扣留这张卡（没有它的回执）。"""
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    disk.card(
        "r1", CARD_TTK_SOURCE, "advice"
    )  # no signature of its own: no pit can say a session met it
    console.session("e1", "kernel-bringup")
    store.session("e1")
    console.attempt(
        "kernel-bringup", 1, "passed", "e1", "2026-12-15T08:00:00Z", "2026-12-15T08:12:00Z"
    )
    store.result("e1", "2026-12-15T08:10:18Z", ok=False, signature=SIG)  # 42 seconds on its own
    store.result("e1", "2026-12-15T08:11:00Z", ok=True)
    view = disk.read(console, store)
    (card,) = view["cards"]
    assert card["record_ref"] == "rr_" + CARD_TTK_DEVICE
    # met once, with no push and no withholding to its name
    assert (card["met"], card["pushed"], card["withheld"]) == (1, {}, {})
    assert view["counters"] == {
        "pushed": {},
        "withheld": {},
        "after_failure_pushed": 0,
        "after_failure_withheld": 0,
    }
    # like a session the card was withheld from, and with no time it reached the session
    assert card["pits"] == {"pushed": [0, 0], "withheld": [1, 1]}
    assert card["cost"] == {"pushed": 0, "withheld": 1}
    assert card["self_repair"] == {"pits": 1, "minutes": 0.7}  # a tenth, not a whole minute
    assert card["truncated"] == {"pits": 0, "minutes": 0.0}
    assert card["history"] == [
        {
            "session_id": "e1",
            "node": "kernel-bringup",
            "verifier": False,
            "attempt": 1,
            "status": "passed",
            "arm": "withheld",
            "after_recall": False,
            "at": None,
            "own_pit": True,
            "followed": None,
        }
    ]
    assert card["uses"] == []
    assert [(event["kind"], event["at"]) for event in view["timeline"]] == [
        ("pit_without", backflow.to_epoch("2026-12-15T08:10:18Z"))
    ]


def test_a_run_is_followed_from_the_pit_it_wrote_a_note_about_to_the_card_it_became(world) -> None:
    """运行 101 的形状：写笔记的会话自己掉过坑；笔记上传后成了卡库里的一张卡。"""
    console, store, disk = world
    disk.activate("r1")
    disk.card(
        "r1",
        "problem-new",
        "ValueError: unsupported format character → 已修复",
        refs=["sha256:env"],
    )
    disk.upload("lr_note", refs=["sha256:env"])
    console.session("e1", "gen-post")
    store.session("e1")
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.result("e1", "2026-12-15T08:10:39Z", ok=True)
    store.note("e1", "lr_note", "ValueError → fixed", "2026-12-15T08:12:00Z")
    store.owns("lr_note", SIG)
    view = disk.read(console, store)
    (card,) = view["cards"]
    # one identity: the card of the Release, with the note's failure among its own
    assert (card["record_ref"], card["memory_id"]) == ("rr_problem-new", "problem-new")
    assert card["title"] == "ValueError: unsupported format character → 已修复"
    assert card["origin"] == {
        "kind": "this_run",
        "node": "gen-post",
        "at": backflow.to_epoch("2026-12-15T08:12:00Z"),
    }
    assert card["self_repair"] == {"pits": 1, "minutes": 0.7}
    assert (card["pushed"], card["withheld"], card["met"]) == ({}, {}, 1)
    (note,) = view["notes"]
    assert (note["record_ref"], note["in_library"], note["memory_id"]) == (
        "lr_note",
        True,
        "problem-new",
    )


def test_a_later_runs_recall_of_a_published_note_is_read_as_a_recall_of_its_card(world) -> None:
    """运行 202–209 的形状：发卡之前，运行时按本机笔记的编号召回；回流把它记到它变成的那张卡上。"""
    console, store, disk = world
    disk.activate("r1")
    disk.card(
        "r1",
        "problem-new",
        "ValueError: unsupported format character → 已修复",
        refs=["sha256:env"],
    )
    # the revisions of the note's draft cite different evidence: the card cites the later one's
    disk.upload("lr_note", refs=["sha256:first-try"])
    (disk.outbox / "sent" / "draft-lr_note-2.json").write_text(
        json.dumps({"record_ref": "lr_note", "raw_refs": ["sha256:env"]}), encoding="utf-8"
    )
    console.session("e1", "gen-post")
    store.session("e1")
    store.note(
        "e0", "lr_note", "ValueError → fixed", "2026-12-15T07:00:00Z"
    )  # an earlier run's note
    store.owns("lr_note", SIG)
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.expose("e1", "lr_note", "pushed", "2026-12-15T08:10:30Z", trigger="after_failure")
    store.result("e1", "2026-12-15T08:11:00Z", ok=True)
    view = disk.read(console, store)
    (card,) = view["cards"]
    assert (card["record_ref"], card["memory_id"], card["title"]) == (
        "rr_problem-new",
        "problem-new",
        "ValueError: unsupported format character → 已修复",
    )
    assert card["pushed"] == {} and card["after_failure"] == {"pushed": 1}
    assert card["uses"] == [
        {
            "at": backflow.to_epoch("2026-12-15T08:10:30Z"),
            "trigger": "after_failure",
            "node": "gen-post",
            "run_id": RUN,
            "task_id": "task_e1",
            "stuck_minutes": 0.5,
            "left_minutes": 0.5,
            "after_minutes": None,
        }
    ]
    assert card["truncated"] == {"pits": 1, "minutes": 1.0}
    assert card["self_repair"] == {"pits": 0, "minutes": 0.0}
    assert card["history"] == [
        {
            "session_id": "e1",
            "node": "gen-post",
            "verifier": False,
            "attempt": None,
            "status": None,
            "arm": "pushed",
            "after_recall": True,
            "at": backflow.to_epoch("2026-12-15T08:10:30Z"),
            "own_pit": True,
            "followed": None,
        }
    ]
    assert {event["record_ref"] for event in view["timeline"]} == {"rr_problem-new"}
    assert view["notes"] == []  # the note was not written in this run


def test_a_note_that_is_no_card_keeps_its_own_name_when_its_pit_comes_without_a_receipt(
    world,
) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", "problem-new", "card", refs=["sha256:env"])
    console.session("e1", "gen-post")
    store.session("e1")
    store.note("e0", "lr_note", "ValueError → fixed", "2026-12-15T07:00:00Z")  # never uploaded
    store.owns("lr_note", SIG)
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.result("e1", "2026-12-15T08:10:24Z", ok=True)
    view = disk.read(console, store)
    (card,) = view["cards"]
    assert (card["record_ref"], card["memory_id"]) == ("lr_note", None)
    assert card["title"] == "ValueError → fixed"  # the note's own words
    assert card["self_repair"] == {"pits": 1, "minutes": 0.4}


def test_every_push_of_a_card_says_what_the_session_was_in_and_what_came_after(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    for sid in ("e1", "p1", "p2"):
        console.session(sid, "kernel-bringup")
        store.session(sid)
    at = backflow.to_epoch
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.result("e1", "2026-12-15T08:10:00Z", ok=False, signature=SIG)
    store.expose(
        "e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:20:00Z", trigger="after_failure"
    )
    store.result("e1", "2026-12-15T08:25:00Z", ok=True)
    store.result("e1", "2026-12-15T08:40:00Z", ok=False, signature=SIG)  # the card did not take
    store.result("e1", "2026-12-15T08:50:00Z", ok=True)
    store.expose("p1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")  # nothing failed
    store.expose("p2", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    store.result("p2", "2026-12-15T08:10:00Z", ok=False, signature=OTHER)  # another card's pit
    store.expose("p2", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:12:00Z")
    store.result("p2", "2026-12-15T08:30:00Z", ok=True)
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    node = "kernel-bringup"
    assert card["uses"] == [
        {
            "at": at("2026-12-15T08:20:00Z"),
            "trigger": "after_failure",
            "node": node,
            "run_id": RUN,
            "task_id": "task_e1",
            "stuck_minutes": 10.0,
            "left_minutes": 5.0,
            "after_minutes": 10.0,
        },
        # in another card's pit: not stuck in this one's, but how long that pit still lasted is told all the same
        {
            "at": at("2026-12-15T08:12:00Z"),
            "trigger": "session_start",
            "node": node,
            "run_id": RUN,
            "task_id": "task_p2",
            "stuck_minutes": None,
            "left_minutes": 18.0,
            "after_minutes": None,
        },
        {
            "at": at("2026-12-15T08:05:00Z"),
            "trigger": "session_start",
            "node": node,
            "run_id": RUN,
            "task_id": "task_p1",
            "stuck_minutes": None,
            "left_minutes": None,
            "after_minutes": None,
        },
        {
            "at": at("2026-12-15T08:05:00Z"),
            "trigger": "session_start",
            "node": node,
            "run_id": RUN,
            "task_id": "task_p2",
            "stuck_minutes": None,
            "left_minutes": None,
            "after_minutes": None,
        },
    ]


def test_the_runs_before_this_one_say_how_often_the_pit_shows_without_the_card(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SHARED, SIG])
    disk.card("r1", "problem-advice", "advice")  # no signature of its own
    disk.card("r1", "problem-other", "other", signatures=[OTHER, SHARED])  # SHARED is generic
    for sid in ("e1", "v1"):
        console.session(sid, "kernel-bringup", verifier=sid == "v1")
        store.session(sid)
    console.session("x1", "aclnn-impl-smoke")
    store.session("x1")
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    store.expose("v1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.expose("e1", "rr_problem-advice", "pushed", "2026-12-15T08:05:00Z")
    store.expose("x1", "rr_problem-other", "withheld", "2026-12-15T08:05:00Z")
    old = Earlier(console, store, "run0")
    old.session("a1", "kernel-bringup")
    old.session("a2", "kernel-bringup")
    old.session("a3", "kernel-bringup", verifier=True)
    old.session("b1", "kernel-bringup")
    old.session("b2", "kernel-bringup")
    old.session("c1", "aclnn-impl-smoke")
    store.expose("b1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-14T08:05:00Z")
    store.expose("b2", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-14T08:05:00Z")
    store.result("a1", "2026-12-14T08:12:00Z", ok=False, signature=SIG)  # without the card
    store.result("a2", "2026-12-14T08:12:00Z", ok=False, signature=SHARED)  # the generic error only
    store.result(
        "a3", "2026-12-14T08:12:00Z", ok=False, signature=SIG
    )  # the verifier's own session
    store.result("b1", "2026-12-14T08:12:00Z", ok=False, signature=SIG)  # with the card, and still
    store.result(
        "c1", "2026-12-14T08:12:00Z", ok=False, signature=OTHER
    )  # other work: counted for its own card only
    older = Earlier(console, store, "run-1", created="2026-12-13T08:00:00Z")
    older.session("z1", "kernel-bringup")
    store.result("z1", "2026-12-13T08:12:00Z", ok=False, signature=SIG)
    later = Earlier(console, store, "run2", created="2026-12-16T08:00:00Z")
    later.session("n1", "kernel-bringup")
    store.result("n1", "2026-12-16T08:12:00Z", ok=False, signature=SIG)  # a later run: not compared
    view = disk.read(console, store)
    card = card_of(view, CARD_TTK_DEVICE)
    # the two earlier runs' sessions of the work this card met here (the node's executors, and its verifiers): 4
    # without the card, 3 with the pit; 2 with it from the start, 1 with the pit all the same
    assert card["earlier"] == {"runs": 2, "with": [1, 2], "without": [3, 4]}
    assert card["evidence"] == [
        "已下发的 1 个会话均未出现对应故障",
        "此前 2 次运行：未下发 4 个会话中 3 个出现对应故障；已下发 2 个会话中 1 个出现",
    ]
    # a card only held back is compared on the same grounds; one without a signature of its own cannot be
    assert card_of(view, "problem-other")["earlier"] == {
        "runs": 1,
        "with": [0, 0],
        "without": [1, 1],
    }
    assert card_of(view, "problem-advice")["earlier"] is None
    assert card_of(view, "problem-advice")["evidence"] == []


def test_a_run_nothing_came_before_has_no_earlier_runs_to_compare_with(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    console.session("e1", "kernel-bringup")
    store.session("e1")
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    later = Earlier(console, store, "run2", created="2026-12-16T08:00:00Z")
    later.session("n1", "kernel-bringup")
    store.result("n1", "2026-12-16T08:12:00Z", ok=False, signature=SIG)
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    assert card["earlier"] is None
    assert card["evidence"] == ["已下发的 1 个会话均未出现对应故障"]


def test_the_runs_before_this_one_are_also_read_from_other_consoles_event_logs(
    tmp_path: Path,
) -> None:
    # two consoles on one memory service: the run the page is open on is in this console's event log, the run before
    # it in another's; the plugin names the other logs in its settings
    runtime = tmp_path / "runtime"
    disk = Disk(runtime)
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    (runtime / "crowdmemory").mkdir()
    store = Store(str(runtime / "crowdmemory" / "local-memory.sqlite3"))
    here = Console(str(tmp_path / "here.db"))
    here.run()
    here.session("e1", "kernel-bringup")
    store.session("e1")
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    there = Console(str(tmp_path / "there.db"))
    old = Earlier(there, store, "run0")
    old.session("a1", "kernel-bringup")
    store.result("a1", "2026-12-14T08:12:00Z", ok=False, signature=SIG)  # without the card
    store.db.commit()  # a file-backed store is read through another connection
    view = backflow.backflow(
        RUN, here.db, runtime, [tmp_path / "there.db", tmp_path / "nowhere.db"]
    )
    assert set(view["errors"]) == {"history"}
    assert card_of(view, CARD_TTK_DEVICE)["earlier"] == {
        "runs": 1,
        "with": [0, 0],
        "without": [1, 1],
    }
    assert view["sources"]["history_logs"] == 2  # this console's and the other one's
    assert "nowhere.db" in view["errors"]["history"]
    alone = backflow.backflow(RUN, here.db, runtime)
    assert card_of(alone, CARD_TTK_DEVICE)["earlier"] is None  # not named in the settings: not read
    assert alone["sources"]["history_logs"] == 1 and "history" not in alone["errors"]


def test_a_console_that_shares_its_settings_skips_its_own_log_among_those_listed(
    tmp_path: Path,
) -> None:
    # consoles that read one settings file all list every console's log; a console must not read its own twice
    runtime = tmp_path / "runtime"
    disk = Disk(runtime)
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    (runtime / "crowdmemory").mkdir()
    store = Store(str(runtime / "crowdmemory" / "local-memory.sqlite3"))
    here = Console(str(tmp_path / "here.db"))
    here.run()
    here.session("e1", "kernel-bringup")
    store.session("e1")
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    there = Console(str(tmp_path / "there.db"))
    for console, run_id, sid in ((here, "run-1", "z1"), (there, "run0", "a1")):
        Earlier(console, store, run_id).session(sid, "kernel-bringup")
        store.result(sid, "2026-12-14T08:12:00Z", ok=False, signature=SIG)  # without the card
    store.db.commit()
    every = [tmp_path / "here.db", tmp_path / "there.db", tmp_path / "there.db"]
    view = backflow.backflow(RUN, here.db, runtime, every, own_log=tmp_path / "here.db")
    assert card_of(view, CARD_TTK_DEVICE)["earlier"] == {
        "runs": 2,
        "with": [0, 0],
        "without": [2, 2],
    }
    assert view["sources"]["history_logs"] == 2 and "history" not in view["errors"]
    twice = backflow.backflow(RUN, here.db, runtime, every)  # not told which is its own
    assert card_of(twice, CARD_TTK_DEVICE)["earlier"]["without"] == [3, 3]
    assert twice["sources"]["history_logs"] == 3


def test_a_card_whose_pit_came_in_this_run_is_told_apart_from_one_whose_pit_never_came(
    world,
) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", "problem-met", "met", signatures=[SIG])
    disk.card("r1", "problem-unmet", "unmet", signatures=[OTHER])
    disk.card("r1", "problem-advice", "advice")
    for sid in ("e1", "e2"):
        console.session(sid, "kernel-bringup")
        store.session(sid)
    for record in ("rr_problem-met", "rr_problem-unmet", "rr_problem-advice"):
        store.expose("e1", record, "pushed", "2026-12-15T08:05:00Z")
        store.expose("e2", record, "withheld", "2026-12-15T08:05:00Z")
    store.result(
        "e1", "2026-12-15T08:12:00Z", ok=False, signature=SIG
    )  # met's own pit, with the card there
    view = disk.read(console, store)
    met, unmet, advice = (
        card_of(view, name) for name in ("problem-met", "problem-unmet", "problem-advice")
    )
    assert (met["benefit"], met["measured"]) == (
        "neutral",
        True,
    )  # one session against it: short of 负面
    assert met["evidence"] == ["已下发的 1 个会话中 1 个出现对应故障"]
    # the other card's pit is not this card's: there was a failure in the session, but nothing of this card's to compare
    assert (unmet["benefit"], unmet["measured"]) == ("neutral", False)
    assert unmet["evidence"] == ["已下发的 1 个会话均未出现对应故障"]
    assert (advice["benefit"], advice["measured"]) == (
        "neutral",
        False,
    )  # nothing of its own to look for at all


def test_a_node_failure_is_not_blamed_on_every_card_withheld_from_it(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    for memory_id in (CARD_TTK_DEVICE, CARD_TTK_SOURCE, CARD_PACKAGE_BUILD):
        disk.card("r1", memory_id, memory_id)
    for sid, node in (
        ("e1", "kernel-bringup"),
        ("e2", "kernel-bringup"),
        ("e3", "aclnn-impl-smoke"),
    ):
        console.session(sid, node)
        store.session(sid)
    console.attempt(
        "kernel-bringup", 1, "failed", "e1", "2026-12-15T08:10:00Z", "2026-12-15T08:40:00Z"
    )
    console.attempt(
        "kernel-bringup", 2, "passed", "e2", "2026-12-15T08:45:00Z", "2026-12-15T09:00:00Z"
    )
    console.attempt(
        "aclnn-impl-smoke", 1, "passed", "e3", "2026-12-15T09:10:00Z", "2026-12-15T09:20:00Z"
    )
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.expose("e2", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:44:00Z")
    store.expose("e1", "rr_" + CARD_TTK_SOURCE, "withheld", "2026-12-15T08:05:00Z")
    store.expose("e2", "rr_" + CARD_TTK_SOURCE, "pushed", "2026-12-15T08:44:00Z")
    store.expose(
        "e3", "rr_" + CARD_PACKAGE_BUILD, "pushed", "2026-12-15T09:09:00Z"
    )  # a passing node only
    store.result("e1", "2026-12-15T08:20:00Z", ok=False, signature=OTHER)
    view = disk.read(console, store)
    shown = (CARD_TTK_DEVICE, CARD_TTK_SOURCE, CARD_PACKAGE_BUILD)
    verdicts = {memory_id: card_of(view, memory_id)["benefit"] for memory_id in shown}
    assert verdicts == dict.fromkeys(shown, "neutral")


def test_whether_the_agent_did_as_the_card_says_is_read_off_its_commands(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "ttk flags")
    right = "cd kit && source set_env.bash && python3 -m ttk kernel -i cases.csv --plat Ascend950PR_957b --devices 0"
    wrong = "python3 -m ttk kernel -i cases.csv --devices 5"
    for number in range(1, 6):  # five sessions got the card and all did as it says
        sid = f"p{number}"
        console.session(sid, "kernel-bringup")
        store.session(sid)
        console.call(sid, right)
        store.expose(sid, "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    for number, command in enumerate(
        (right, right, wrong), 1
    ):  # three went without it, one of them wrong
        sid = f"w{number}"
        console.session(sid, "kernel-bringup")
        store.session(sid)
        console.call(sid, command)
        store.expose(sid, "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    view = disk.read(console, store)
    card = card_of(view, CARD_TTK_DEVICE)
    assert card["followed"] == {"pushed": [5, 5], "withheld": [2, 3]}
    assert card["benefit"] == "positive"
    assert card["evidence"] == [
        "未下发的 3 个会话中 1 个未按卡片执行",
        "已下发的 5 个会话均按卡片执行",
    ]
    assert [(row["session_id"], row["followed"], row["own_pit"]) for row in card["history"]][
        :2
    ] == [
        ("p1", True, None),
        ("p2", True, None),
    ]


def test_one_session_on_a_side_is_too_little_to_call_following_the_cards_doing(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "ttk flags")
    right = "python3 -m ttk kernel -i cases.csv --plat P --devices 0"
    for sid, kind, command in (
        ("p1", "pushed", right),
        ("w1", "withheld", "python3 -m ttk kernel -i cases.csv --devices 5"),
    ):
        console.session(sid, "kernel-bringup")
        store.session(sid)
        console.call(sid, command)
        store.expose(sid, "rr_" + CARD_TTK_DEVICE, kind, "2026-12-15T08:05:00Z")
    view = disk.read(console, store)
    assert card_of(view, CARD_TTK_DEVICE)["benefit"] == "neutral"
    assert card_of(view, CARD_TTK_DEVICE)["followed"] == {"pushed": [1, 1], "withheld": [0, 1]}


@pytest.mark.parametrize(
    ("calls", "expected"),
    [
        ([("python3 -m ttk kernel -i c.csv --plat P --devices 0", "")], "followed"),
        (
            [
                ("python3 -m ttk kernel -i c.csv --plat P", ""),
                ("python3 -m ttk aclnn -i s.csv", ""),
            ],
            "not_followed",
        ),
        ([("python3 -m ttk aclnn -i s.csv", ""), ("python3 -m ttk kernel --help", "")], None),
        # a look at the process list quotes the run; it is not one
        ([("ps aux | grep '[p]ython3 -m ttk kernel' -i'; ls -lai", "")], None),
    ],
)
def test_ttk_kernel_runs_count_only_when_they_carry_both_flags(calls, expected) -> None:
    assert follows_ttk_device(calls) == expected


@pytest.mark.parametrize(
    ("calls", "expected"),
    [
        ([(". dev-package/bin/set_env.bash && python3 -m ttk aclnn -i s.csv", "")], "followed"),
        (
            [
                ("python3 -m ttk aclnn -i s.csv", ""),
                ("source x/set_env.bash && python3 -m ttk aclnn -i s.csv", ""),
            ],
            "not_followed",
        ),
        ([("python3 -m ttk aclnn -i s.csv; source set_env.bash", "")], "not_followed"),
        # a look at the process list quotes the run; it is not one
        (
            [
                ("ps aux | grep '[p]ython3 -m ttk aclnn'; ls -lai", ""),
                ("source x/set_env.bash && python3 -m ttk aclnn -i s.csv", ""),
            ],
            "followed",
        ),
        ([("ls", "")], None),
    ],
)
def test_the_package_is_loaded_before_the_first_ttk_run(calls, expected) -> None:
    assert follows_ttk_source(calls) == expected


@pytest.mark.parametrize(
    ("calls", "expected"),
    [
        ([("bash build.sh --soc=ascend950", ""), ("bash custom_opp.run --force", "")], "followed"),
        ([("bash build.sh", "")], "not_followed"),
        # asked for the usage first, then built as the card says
        (
            [
                ("cd op && bash build.sh 2>&1 | tail -5", ""),
                ("bash build.sh --soc=ascend950 -j8 > /tmp/b.log 2>&1; echo EXIT=$?", ""),
            ],
            "followed",
        ),
        (
            [
                ("bash build.sh --make_clean > /tmp/c.log 2>&1", ""),
                ("bash custom_opp.run --quiet --force --install-path=x", ""),
            ],
            "followed",
        ),
        (
            [("bash custom_opp.run --install-path=x", ""), ("bash custom_opp.run --force", "")],
            "not_followed",
        ),
        # looked inside the package first: that is not an installation
        (
            [
                ("bash custom_opp.run --noexec --target .", ""),
                ("bash custom_opp.run --list", ""),
                ("bash custom_opp.run --quiet --install-path=x --force", ""),
            ],
            "followed",
        ),
        ([("echo a; grep -n SOC op/build.sh", ""), ("ls", "")], None),
    ],
)
def test_the_package_is_built_and_installed_as_the_card_says(calls, expected) -> None:
    assert follows_package_build(calls) == expected


def test_a_verifier_running_a_bare_build_is_not_counted_against_the_build_card(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_PACKAGE_BUILD, "soc force")
    console.session("v1", "kernel-bringup", verifier=True)
    store.session("v1")
    console.call("v1", "bash build.sh")
    store.expose("v1", "rr_" + CARD_PACKAGE_BUILD, "pushed", "2026-12-15T08:05:00Z")
    card = card_of(disk.read(console, store), CARD_PACKAGE_BUILD)
    assert card["followed"] == {"pushed": [0, 0], "withheld": [0, 0]} and card["history"] == []


def test_one_session_that_did_not_follow_a_card_is_not_harm(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_PACKAGE_BUILD, "soc force")
    for sid, node, command in (
        ("p1", "setup-op-package", "bash build.sh --soc=a"),
        ("p2", "update-opdef", "bash build.sh"),
        ("w1", "aclnn-impl-smoke", "bash build.sh --soc=a"),
    ):
        console.session(sid, node)
        store.session(sid)
        console.call(sid, command)
    store.expose("p1", "rr_" + CARD_PACKAGE_BUILD, "pushed", "2026-12-15T08:05:00Z")
    store.expose("p2", "rr_" + CARD_PACKAGE_BUILD, "pushed", "2026-12-15T08:15:00Z")
    store.expose("w1", "rr_" + CARD_PACKAGE_BUILD, "withheld", "2026-12-15T08:25:00Z")
    view = disk.read(console, store)
    assert card_of(view, CARD_PACKAGE_BUILD)["benefit"] == "neutral"
    assert card_of(view, CARD_PACKAGE_BUILD)["evidence"] == [
        "未下发的 1 个会话均按卡片执行",  # the control did as the card says anyway: no credit for it
        "已下发的 2 个会话中 1 个未按卡片执行",
    ]


def test_a_note_is_followed_from_the_session_to_the_library_and_back(world) -> None:
    console, store, disk = world
    disk.activate("r2")
    disk.card("r1", "problem-new", "written here", refs=["sha256:env"])
    disk.card("r2", "problem-new", "written here", refs=["sha256:env"])
    disk.upload("lr_note", refs=["sha256:env"])
    for sid, node in (("e1", "gen-golden"), ("e2", "blackbox-smoke")):
        console.session(sid, node)
        store.session(sid)
    store.note("e1", "lr_note", "written here", "2026-12-15T08:30:00Z")
    store.expose("e2", "rr_problem-new", "pushed", "2026-12-15T09:00:00Z")
    store.expose(
        "e1", "rr_problem-new", "pushed", "2026-12-15T08:20:00Z"
    )  # before the note existed: not a recall of it
    view = disk.read(console, store)
    note = view["notes"][0]
    assert (note["state"], note["in_library"], note["release"], note["recalled"]) == (
        "uploaded",
        True,
        "r1",
        1,
    )
    card = card_of(view, "problem-new")
    assert card["origin"] == {"kind": "this_run", "node": "gen-golden", "at": note["at"]}
    assert note["content"]["what"] == "written here 的现象"  # the note can be read in full
    assert card["body"] == {  # and so can the card it became
        "symptoms": ["written here 时的现象"],
        "causes": ["原因是这样"],
        "steps": ["第一步这样做", "第二步那样做"],
    }
    assert card["sent_nodes"] == [  # the nodes of the sessions it was sent to in this run
        "blackbox-smoke",
        "gen-golden",
    ]
    assert (
        card["benefit"] == "neutral"
    )  # written here and shown again is the loop, not proof that it helps
    assert card["evidence"] == ["本次运行产出（节点 gen-golden）"]
    assert [event["kind"] for event in events_of(view, "published")] == ["published"]


def test_a_note_still_on_its_way_is_told_from_one_that_arrived(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    console.session("e1", "gen-golden")
    store.session("e1")
    store.note("e1", "lr_sent", "sent", "2026-12-15T08:30:00Z")
    store.note("e1", "lr_wait", "waiting", "2026-12-15T08:31:00Z")
    store.note("e1", "lr_stuck", "stuck", "2026-12-15T08:32:00Z")
    store.note("e1", "lr_none", "never sent", "2026-12-15T08:33:00Z")
    disk.upload("lr_sent")
    disk.upload("lr_wait", state="pending")
    disk.upload("lr_stuck", state="quarantine")
    view = disk.read(console, store)
    assert [note["state"] for note in view["notes"]] == [
        "uploaded",
        "uploading",
        "quarantined",
        "not_uploaded",
    ]
    assert not any(note["in_library"] for note in view["notes"])
    assert view["sources"]["release"] == "r1"


def test_cards_are_listed_with_what_helped_first_and_what_hurt_next_and_what_tells_nothing_last(
    world,
) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "helped", signatures=[SIG])
    disk.card("r1", CARD_PACKAGE_BUILD, "hurt", signatures=[OTHER])
    disk.card("r1", CARD_TTK_SOURCE, "nothing to tell", signatures=[SIG + "c"])
    for sid, node in (
        ("e1", "kernel-bringup"),
        ("e2", "run-20pct"),
        ("e3", "run-20pct"),
        ("w1", "run-20pct"),
    ):
        console.session(sid, node)
        store.session(sid)
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "withheld", "2026-12-15T08:05:00Z")
    store.expose("e1", "rr_" + CARD_PACKAGE_BUILD, "pushed", "2026-12-15T08:05:00Z")
    store.expose("e1", "rr_" + CARD_TTK_SOURCE, "pushed", "2026-12-15T08:05:00Z")
    store.result("e1", "2026-12-15T08:20:00Z", ok=False, signature=SIG)
    for sid in ("e2", "e3"):
        store.expose(sid, "rr_" + CARD_PACKAGE_BUILD, "pushed", "2026-12-15T08:40:00Z")
        store.result(sid, "2026-12-15T08:50:00Z", ok=False, signature=OTHER)
    store.expose(
        "w1", "rr_" + CARD_PACKAGE_BUILD, "withheld", "2026-12-15T08:40:00Z"
    )  # without the card: no such pit
    store.result("w1", "2026-12-15T08:50:00Z", ok=False, signature=SIG)
    view = disk.read(console, store)
    assert [card["benefit"] for card in view["cards"]] == ["positive", "negative", "neutral"]


def test_the_attempts_the_verifier_refused_are_listed_with_what_it_concluded(world) -> None:
    console, _, disk = world
    disk.activate("r1")
    console.session("e1", "implement-tiling")
    console.session("v1", "implement-tiling", verifier=True)
    console.session("e2", "implement-tiling")
    console.session("v2", "implement-tiling", verifier=True)
    console.session("e3", "geir-testcase-gen")
    console.attempt(
        "implement-tiling", 1, "failed", "e1", "2026-12-15T14:44:00Z", "2026-12-15T16:48:00Z"
    )
    console.attempt(
        "implement-tiling", 2, "failed", "e2", "2026-12-15T16:48:05Z", "2026-12-15T17:01:00Z"
    )
    console.attempt(
        "geir-testcase-gen", 1, "stopped", "e3", "2026-12-15T15:00:00Z", "2026-12-15T15:05:00Z"
    )
    console.call(
        "v1", "bash run.sh", "", at="2026-12-15 16:32:10"
    )  # the verifier begins inside attempt 1
    console.say(
        "v1",
        "## Verification Report — [implement-tiling]\n\n### Facts established\n\n"
        "```\nExpected equality of these values:\n  exp.split.ubSplitIdx\n```\n"
        "- **Item 1 — Green baseline fully green: NOT MET.** Observed: exit 1.\n"
        "- **Item 2 — Loaded-library evidence: MET.**\n"
        "### Root cause / what the next run needs\n\n"
        "The executor delivered only the harness and stopped mid-file.\n"
        "**Overall verdict:** the test file contradicts its own oracle; no implementation can pass.\n\nFAIL",
        "2026-12-15 16:48:00",
    )
    console.say("v1", "FAIL", "2026-12-15 16:48:01")  # the closing word after the report
    console.say(
        "v2",
        "Verdict report — [implement-tiling]\n\n1. Green baseline — NOT MET.\n\nFAIL",
        "2026-12-15 17:00:55",
    )
    console.attempt(  # the agent session never started: no verifier, the engine's reason is all there is
        "kernel-bringup",
        1,
        "failed",
        None,
        "2026-12-15T17:20:00Z",
        reason="agent session 出生失败: provider 1 worker validation failed",
    )
    run = backflow.read_run(console.db, RUN)
    failures = backflow.read_failures(console.db, run)
    assert [
        (item["node"], item["attempt"], item["stopped"], item["verifier"]) for item in failures
    ] == [  # in the order the attempts began
        ("implement-tiling", 1, False, "v1"),
        ("geir-testcase-gen", 1, True, None),
        ("implement-tiling", 2, False, "v2"),
        ("kernel-bringup", 1, False, None),
    ]
    first, second = failures[0], failures[2]
    assert first[
        "verdict"
    ] == [  # the paragraph under the heading that announces the cause, then what was not met
        "The executor delivered only the harness and stopped mid-file.",
        "Item 1 — Green baseline fully green: NOT MET. Observed: exit 1.",
    ]
    assert (first["minutes"], first["at"]) == (
        124,
        backflow.to_epoch("2026-12-15T16:48:00Z"),
    )
    assert second["verdict"] == ["1. Green baseline — NOT MET."]
    assert failures[1]["verdict"] == []  # nothing judged the attempt that was stopped
    assert failures[3]["verdict"] == [  # no verifier: the engine's own reason stands in
        "agent session 出生失败: provider 1 worker validation failed"
    ]


def test_the_view_lists_the_attempts_the_verifier_refused(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    console.session("e1", "implement-tiling")
    console.session("v1", "implement-tiling", verifier=True)
    console.attempt(
        "implement-tiling", 1, "failed", "e1", "2026-12-15T16:40:00Z", "2026-12-15T16:48:00Z"
    )
    console.call("v1", "bash run.sh", at="2026-12-15 16:40:00")
    console.say("v1", "## Verdict\n\n1. Green baseline — NOT MET.\n\nFAIL", "2026-12-15 16:48:00")
    view = disk.read(console, store)
    assert [(item["node"], item["verifier"], item["verdict"]) for item in refused(view)] == [
        ("implement-tiling", "v1", ["1. Green baseline — NOT MET."])
    ]
    assert set(refused(view)[0]) == {  # what the run page's header shows: no internal flags
        "node",
        "attempt",
        "at",
        "minutes",
        "verifier",
        "verdict",
    }


def test_an_attempt_nobody_judged_is_not_a_refused_one(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    console.session("e1", "implement-tiling")
    console.attempt(
        "implement-tiling", 1, "stopped", "e1", "2026-12-15T16:40:00Z", "2026-12-15T16:48:00Z"
    )
    assert refused(disk.read(console, store)) == []


def test_the_release_is_read_again_when_the_runtime_activates_another_one(
    world, monkeypatch
) -> None:
    _, _, disk = world
    monkeypatch.setattr(backflow, "_RELEASE", None)
    disk.activate("r1")
    disk.card("r1", "problem-old", "old")
    assert backflow.load_release(disk.root).id == "r1"
    disk.activate("r2")
    disk.card("r2", "problem-old", "old")
    disk.card("r2", "problem-new", "new")
    release = backflow.load_release(disk.root)
    assert release.id == "r2" and set(release.cards) == {"problem-old", "problem-new"}
    assert (
        release.first_seen["problem-old"][0] == "r1"
        and release.first_seen["problem-new"][0] == "r2"
    )


def test_sources_that_cannot_be_read_are_named_not_fatal(world, tmp_path: Path) -> None:
    console, _, _ = world
    console.session("e1", "gen-golden")
    view = backflow.backflow(RUN, console.db, tmp_path / "no-runtime")
    assert (
        set(view["errors"]) == {"store", "release"}
        and view["cards"] == []
        and view["refused_attempts"] == []
    )
    view = backflow.backflow(RUN, console.db, None)  # the plugin has no endpoint
    assert set(view["errors"]) == {"runtime"} and view["timeline"] == []
    missing = backflow.backflow("no-such-run", console.db, tmp_path)
    assert missing == {"run_id": "no-such-run", "error": "run not found"}


async def test_the_run_page_gets_its_view_over_http_and_is_told_what_could_not_be_read(
    tmp_path: Path,
) -> None:
    log = tmp_path / "events.db"
    console = Console(str(log))
    console.run()
    console.session("e1", "gen-golden")
    root = tmp_path / "runtime"  # no Runtime store and no Release here: the view names both
    plugin = make_plugin({"endpoint": str(write_endpoint(root, "runtime.sock"))})
    plugin.install(plugin_context(events_db=log))
    app = FastAPI()
    app.include_router(build_router(lambda: plugin))
    client = TestClient(app)
    reply = client.get(f"/api/v1/plugins/crowdmemory/runs/{RUN}/backflow")
    assert reply.status_code == 200
    view = reply.json()
    assert (view["status"], set(view["errors"])) == ("running", {"store", "release"})
    assert client.get("/api/v1/plugins/crowdmemory/runs/nobody/backflow").status_code == 404
    await unload(plugin)

    blind = make_plugin({})  # a kernel that gives its plugins no event log
    blind.install(plugin_context())
    app = FastAPI()
    app.include_router(build_router(lambda: blind))
    reply = TestClient(app).get(f"/api/v1/plugins/crowdmemory/runs/{RUN}/backflow")
    assert reply.status_code == 503 and "event log" in reply.json()["detail"]
    await unload(blind)


def test_the_cards_of_every_run_are_folded_into_one_view(tmp_path: Path) -> None:
    console, disk = Console(), Disk(tmp_path)
    console.run()
    console.db.execute(
        "INSERT INTO runs VALUES ('run2', 'completed', '2026-12-15T09:00:00Z', NULL)"
    )
    disk.activate("r-cards")  # an id of its own: a Release is kept by id across readings
    disk.card("r-cards", CARD_TTK_DEVICE, "card", signatures=[SIG])
    store_dir = disk.root / "crowdmemory"  # where the reader takes the Runtime's store from
    store_dir.mkdir()
    store = Store(str(store_dir / "local-memory.sqlite3"))
    for run_id, sid, kind in ((RUN, "p1", "pushed"), ("run2", "w1", "withheld")):
        console.db.execute(
            "INSERT INTO run_sessions VALUES (?, ?, 'executor', 'node=kernel-bringup')",
            (run_id, sid),
        )
        store.session(sid)
        store.expose(sid, "rr_" + CARD_TTK_DEVICE, kind, "2026-12-15T08:05:00Z")
    store.result("w1", "2026-12-15T08:12:00Z", ok=False, signature=SIG)  # its pit, without the card
    store.result("w1", "2026-12-15T08:20:00Z", ok=True)
    store.db.commit()  # the reader opens the store for itself
    view = backflow.backflow_cards(console.db, disk.root)
    assert [run["run_id"] for run in view["runs"]] == [RUN, "run2"]  # oldest first
    assert len(view["cards"]) == 1
    card = view["cards"][0]
    assert (card["runs"], card["sessions"], card["title"]) == (2, 2, "card")
    assert card["pits"] == {"pushed": [0, 0], "withheld": [1, 1]}
    assert card["cost"] == {"pushed": 0, "withheld": 8}
    assert card["benefits"] == {
        "positive": 1,
        "negative": 0,
        "mixed": 0,
        "neutral": 1,
    }  # once per run
    assert card["pushed"] == {"executor": 1} and card["withheld"] == {"executor": 1}
    assert view["counters"]["withheld"] == {"executor": 1}
    assert view["totals"] == {
        "cards": 1,
        "pits": {"pushed": [0, 0], "withheld": [1, 1]},
        "cost": {"pushed": 0, "withheld": 8},
        "benefits": {"positive": 1, "negative": 0, "mixed": 0, "neutral": 1},
    }
    assert "body" not in card and "history" not in card  # the folded view stays small
    assert view["sources"]["release"] == "r-cards" and view["errors"] == {}


def test_the_pushes_and_the_repair_times_of_a_card_are_folded_over_the_runs() -> None:
    def view(run_id: str, pushes: int, first: float, repair: float = 9.0) -> dict:
        return {
            "run_id": run_id,
            "cards": [
                {
                    "record_ref": "rr_card",
                    "title": "card",
                    "met": 1,
                    "pits": {"pushed": [0, 0], "withheld": [0, 0]},
                    "cost": {"pushed": 0, "withheld": 0},
                    "followed": {"pushed": [0, 0], "withheld": [0, 0]},
                    "from_start": [0, 0],
                    "self_repair": {"pits": 1, "minutes": repair},
                    "with_card": {"pits": pushes + 1, "minutes": 3.3},
                    "truncated": {"pits": pushes, "minutes": 2.0},
                    "uses": [
                        {"at": first + index, "run_id": run_id, "stuck_minutes": 1.5}
                        for index in range(pushes)
                    ],
                }
            ],
        }

    folded = backflow.fold_cards([view("run1", 150, 1000.0), view("run2", 100, 900.0)])
    (card,) = folded["cards"]
    assert card["self_repair"] == {"pits": 2, "minutes": 18.0}
    assert card["with_card"] == {
        "pits": 252,
        "minutes": 6.6,
    }  # pits and minutes added as the others are
    assert card["truncated"] == {"pits": 250, "minutes": 4.0}
    # rounded once at the end: the tenths of many runs do not add digits
    tenths = backflow.fold_cards([view(f"run{number}", 0, 0.0, repair=0.1) for number in (1, 2, 3)])
    assert tenths["cards"][0]["self_repair"] == {"pits": 3, "minutes": 0.3}
    assert len(card["uses"]) == 200  # the latest 200 of 250 pushes, newest first
    assert [use["at"] for use in card["uses"][:2]] == [1149.0, 1148.0]
    assert [use["at"] for use in card["uses"][-2:]] == [951.0, 950.0]


async def test_the_folded_cards_are_served_over_http_and_kept_for_a_minute(tmp_path: Path) -> None:
    log = tmp_path / "events.db"
    console = Console(str(log))
    console.run()
    root = tmp_path / "runtime"  # no Runtime store and no Release here: the view names both
    plugin = make_plugin({"endpoint": str(write_endpoint(root, "runtime.sock"))})
    plugin.install(plugin_context(events_db=log))
    app = FastAPI()
    app.include_router(build_router(lambda: plugin))
    client = TestClient(app)
    view = client.get("/api/v1/plugins/crowdmemory/backflow/cards").json()
    assert [run["run_id"] for run in view["runs"]] == [RUN]
    assert set(view["errors"][RUN]) == {"store", "release"}
    console.db.execute("INSERT INTO runs VALUES ('later', 'running', '2026-12-16T08:00:00Z', NULL)")
    assert len(client.get("/api/v1/plugins/crowdmemory/backflow/cards").json()["runs"]) == 1  # kept
    assert (
        len(client.get("/api/v1/plugins/crowdmemory/backflow/cards?refresh=true").json()["runs"])
        == 2
    )
    await unload(plugin)


def test_every_push_names_the_task_its_receipt_is_filed_under(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_TTK_DEVICE, "card", signatures=[SIG])
    # two sessions of the run, the second one's push close after the first: told apart by task, not by the clock
    console.session("e1", "kernel-bringup")
    store.session("e1", task="task_first")
    console.session("e2", "kernel-bringup")
    store.session("e2")
    store.expose("e1", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:00Z")
    store.expose("e2", "rr_" + CARD_TTK_DEVICE, "pushed", "2026-12-15T08:05:40Z")
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    at = backflow.to_epoch
    assert [(use["task_id"], use["at"]) for use in card["uses"]] == [
        ("task_e2", at("2026-12-15T08:05:40Z")),
        ("task_first", at("2026-12-15T08:05:00Z")),
    ]
    # a receipt the Runtime kept before it filed receipts under tasks: its session's task stands in
    store.db.execute("UPDATE receipts SET task_id = NULL")
    card = card_of(disk.read(console, store), CARD_TTK_DEVICE)
    assert [use["task_id"] for use in card["uses"]] == ["task_e2", "task_first"]
    # a store with no task at all (a Runtime that does not keep them): the row has none to name
    store.db.execute("UPDATE sessions SET task_id = NULL")
    assert [
        use["task_id"] for use in card_of(disk.read(console, store), CARD_TTK_DEVICE)["uses"]
    ] == [None, None]
