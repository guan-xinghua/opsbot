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

    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            """
            CREATE TABLE sessions (session_handle TEXT, session_ref TEXT, ended_at TEXT, domain_status TEXT);
            CREATE TABLE receipts (
                kind TEXT, exposure_kind TEXT, session_handle TEXT, record_ref TEXT, payload_json TEXT, created_at TEXT
            );
            CREATE TABLE evidence_events (
                seq INTEGER PRIMARY KEY, session_handle TEXT, kind TEXT, event_json TEXT, created_at TEXT
            );
            CREATE TABLE records (
                record_ref TEXT, title TEXT, summary TEXT, type TEXT, origin_session_ref TEXT, created_at TEXT, topic_key TEXT
            );
            """
        )
        self.handles: dict[str, str] = {}

    def session(self, sid: str, *, status: str | None = None) -> None:
        self.handles[sid] = "h_" + sid
        self.db.execute(
            "INSERT INTO sessions VALUES (?, ?, NULL, ?)", ("h_" + sid, f"{sid}#1", status)
        )

    def expose(
        self, sid: str, record: str, kind: str, at: str, *, trigger: str = "session_start"
    ) -> None:
        payload = {"trigger": trigger, "dedupe_key": f"{kind}:{trigger}"}
        self.db.execute(
            "INSERT INTO receipts VALUES ('view_exposure', ?, ?, ?, ?, ?)",
            (kind, self.handles[sid], record, json.dumps(payload), at),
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
    ) -> None:
        """One tool result the Runtime kept: a failed command unless ``ok``."""
        event = {
            "kind": "result",
            "ok": ok,
            "command": command,
            "exit_code": 0 if ok else code,
            "error_signature": signature,
            "tool_name": "bash",
        }
        self.db.execute(
            "INSERT INTO evidence_events (session_handle, kind, event_json, created_at) VALUES (?, 'result', ?, ?)",
            (self.handles[sid], json.dumps(event), at),
        )

    def note(self, sid: str, record: str, title: str, at: str) -> None:
        self.db.execute(
            "INSERT INTO records VALUES (?, ?, '', 'bugfix', ?, ?, 'bash/topic')",
            (record, title, f"{sid}#1", at),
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
                        }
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
        """The view built from whatever was put into the console, the store and the files."""
        run = backflow.read_run(console.db, RUN)
        memory = backflow.read_memory(store.db, run)
        memory["outcomes"] = backflow.read_session_outcomes(store.db, memory)
        memory["calls"] = backflow.read_calls(console.db, RUN)
        memory["failures"] = backflow.read_failures(console.db, run)
        outbox = backflow.read_outbox(self.root, [note["record_ref"] for note in memory["notes"]])
        return build(run, memory, outbox, backflow.Release(self.root))


@pytest.fixture
def world(tmp_path: Path) -> tuple[Console, Store, Disk]:
    console, store = Console(), Store()
    console.run()
    return console, store, Disk(tmp_path)


def card_of(view: dict, memory_id: str) -> dict:
    return next(card for card in view["cards"] if card["memory_id"] == memory_id)


def highlight(view: dict, kind: str) -> dict | None:
    return next((item for item in view["highlights"] if item["kind"] == kind), None)


def events_of(view: dict, kind: str) -> list[dict]:
    return [event for event in view["timeline"] if event["kind"] == kind]


def test_epochs_are_read_from_every_form_the_console_and_the_runtime_write() -> None:
    expected = dt.datetime(2026, 12, 15, 8, 30, 5, tzinfo=dt.UTC).timestamp()
    assert backflow.to_epoch("2026-12-15T08:30:05Z") == expected
    assert backflow.to_epoch("2026-12-15 08:30:05") == expected
    assert backflow.to_epoch("2026-12-15T08:30:05+00:00") == expected
    assert backflow.to_epoch(expected) == expected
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
    assert (session["attempt_status"], session["attempt_minutes"]) == ("failed", 60)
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
        9,
        [SIG],
    )
    assert second["minutes"] == 0 and "recovered" not in second


def test_a_session_the_runtime_took_twice_is_read_as_one_timeline(world) -> None:
    console, store, _ = world
    console.session("e1", "kernel-bringup")
    store.session("e1")
    store.db.execute("INSERT INTO sessions VALUES ('h_e1_again', 'e1#2', NULL, NULL)")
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
        10,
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
        "卡被扣留的 1 个会话里 1 个踩了它讲的坑，这些坑花了 28 分钟（上限）"
    ]
    saved = highlight(view, "saved")
    assert (saved["value"], saved["tone"], saved["count"]) == ("28 分钟", "good", 1)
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


def test_a_pit_that_brought_a_card_in_is_not_held_against_it(world) -> None:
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
    store.result(
        "e1", "2026-12-15T08:11:00Z", ok=False, signature=OTHER
    )  # another pit: not this card's
    view = disk.read(console, store)
    card = card_of(view, CARD_TTK_DEVICE)
    assert card["benefit"] == "neutral"
    assert card["pits"] == {"pushed": [0, 1], "withheld": [0, 0]}
    assert card["after_failure"] == {"pushed": 1} and card["pushed"] == {}
    recall = events_of(view, "recall")[0]
    assert (recall["benefit"], recall["recovered_in"], recall["command"]) == ("positive", 4, "make")
    assert highlight(view, "recall_after_failure")["value"] == "1 次"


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
    assert highlight(view, "recall_after_failure") is None
    assert card_of(view, CARD_TTK_DEVICE)["pits"] == {"pushed": [1, 1], "withheld": [0, 0]}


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
    assert highlight(view, "saved") is None and highlight(view, "harm") is None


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
        "卡被扣留的 3 个会话里 1 个没照卡上的做法做",
        "推了的 5 个会话都照做了",
    ]
    assert [(row["session_id"], row["followed"], row["own_pit"]) for row in card["history"]][
        :2
    ] == [
        ("p1", True, None),
        ("p2", True, None),
    ]
    followed = highlight(view, "followed")
    assert (followed["tone"], followed["value"], followed["withheld"]) == ("good", "5/5", "2/3")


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
    followed = highlight(view, "followed")
    assert (followed["tone"], followed["value"], followed["withheld"]) == ("info", "1/1", "0/1")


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
        ([("bash custom_opp.run --install-path=x", "")], "not_followed"),
        ([("grep -n soc build.sh", ""), ("ls", "")], None),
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


def test_following_a_card_is_a_benefit_only_when_more_do_so_than_without_it(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    disk.card("r1", CARD_PACKAGE_BUILD, "soc force")
    for sid, node, command, kind in (
        ("p1", "setup-op-package", "bash build.sh", "pushed"),
        ("w1", "setup-op-package", "bash build.sh --soc=a", "withheld"),
    ):
        console.session(sid, node)
        store.session(sid)
        console.call(sid, command)
        store.expose(sid, "rr_" + CARD_PACKAGE_BUILD, kind, "2026-12-15T08:05:00Z")
    assert (
        highlight(disk.read(console, store), "followed") is None
    )  # nobody followed: nothing to boast of
    assert highlight(disk.read(console, store), "not_followed")["value"] == "1 次"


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
    assert highlight(view, "harm") is None
    assert highlight(view, "not_followed")["value"] == "1 次"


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
    assert (
        card["benefit"] == "neutral"
    )  # written here and shown again is the loop, not proof that it helps
    assert card["evidence"] == ["这次运行在节点 gen-golden 写的"]
    assert [event["kind"] for event in events_of(view, "published")] == ["published"]
    assert highlight(view, "own_card_recalled")["value"] == "1 次"
    assert highlight(view, "notes_in_library")["value"] == "1 张"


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
    assert view["counters"]["notes_in_library"] == 0 and view["sources"]["release"] == "r1"
    assert highlight(view, "notes_in_library") is None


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
    assert view["counters"]["benefit"] == {"positive": 1, "negative": 1, "neutral": 1}
    assert [(item["tone"], item["kind"]) for item in view["highlights"]] == [
        ("good", "saved"),
        ("bad", "harm"),
    ]


def test_a_node_that_needed_a_second_attempt_is_counted_once(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    console.session("e1", "kernel-bringup")
    console.session("e2", "kernel-bringup")
    console.attempt(
        "kernel-bringup", 1, "failed", "e1", "2026-12-15T08:10:00Z", "2026-12-15T08:40:00Z"
    )
    console.attempt(
        "kernel-bringup", 2, "passed", "e2", "2026-12-15T08:45:00Z", "2026-12-15T09:00:00Z"
    )
    view = disk.read(console, store)
    assert (highlight(view, "first_try")["value"], view["counters"]["nodes_ended"]) == ("0/1", 1)
    assert view["counters"]["failed_attempts"] == 1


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


def test_the_refused_attempts_are_one_of_the_readings_and_name_the_stopped_run(world) -> None:
    console, _, disk = world
    disk.activate("r1")
    console.session("e1", "implement-tiling")
    console.session("v1", "implement-tiling", verifier=True)
    console.attempt(
        "implement-tiling", 1, "failed", "e1", "2026-12-15T16:40:00Z", "2026-12-15T16:48:00Z"
    )
    console.call("v1", "bash run.sh", at="2026-12-15 16:40:00")
    console.say("v1", "## Verdict\n\n1. Green baseline — NOT MET.\n\nFAIL", "2026-12-15 16:48:00")
    run = backflow.read_run(console.db, RUN)
    memory = {
        "exposures": [],
        "pits": {},
        "notes": {},
        "calls": {},
        "failures": backflow.read_failures(console.db, run),
    }
    reading = highlight(build(run, memory, {}, None), "failed_attempts")
    assert (reading["tone"], reading["title"], reading["value"]) == ("bad", "节点尝试失败", "1 次")
    assert (
        reading["events"][0]["node"],
        reading["events"][0]["verifier"],
        reading["events"][0]["verdict"],
    ) == (
        "implement-tiling",
        "v1",
        ["1. Green baseline — NOT MET."],
    )
    run["status"] = "failed"
    assert (
        highlight(build(run, memory, {}, None), "failed_attempts")["title"]
        == "这次运行失败，停在这些节点尝试上"
    )
    run["attempts"][0]["status"] = "stopped"  # an attempt nobody judged is no reading
    memory["failures"] = backflow.read_failures(console.db, run)
    assert highlight(build(run, memory, {}, None), "failed_attempts") is None


def test_verifiers_count_only_when_the_runtime_sealed_them_with_an_outcome(world) -> None:
    console, store, disk = world
    disk.activate("r1")
    console.session("v1", "gen-golden", verifier=True)
    console.session(
        "v2", "gen-golden", verifier=True
    )  # sealed as interrupted, before verifier outcomes existed
    store.session("v1", status="complete")
    store.session("v2", status="stale_recovered")
    store.expose("v1", "rr_x", "withheld", "2026-12-15T08:05:00Z")
    view = disk.read(console, store)
    clean = highlight(view, "verifiers_clean")
    assert (clean["value"], clean["tone"], clean["total"]) == ("1/1", "info", 1)
    assert view["counters"]["verifiers"] == 1 and view["counters"]["pushed"] == {}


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
        and view["highlights"] == []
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
