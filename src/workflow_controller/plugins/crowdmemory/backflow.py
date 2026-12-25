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

"""What a run gave to the memory and what the memory did for it, rebuilt from what the console and the Runtime keep.

Nothing here reads the plugin's own memory: that forgets ended sessions. A run's backflow is read from the console's
event log (sessions, nodes, attempts), the Runtime's local store (exposures, tool results, the notes it took), the
Runtime's outbox (the notes that were uploaded), the Release the Runtime has activated (the cards, their
signatures, their trial state) and, for comparison, the earlier runs' sessions of the same nodes. Read-only throughout; a source that cannot be read is reported, not fatal.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .notes import is_probe
from .tools import SHELL_TOOLS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

TERMINAL = ("passed", "failed", "skipped", "stopped")
COMMAND_CHARS = 4000  # what of a command is kept for the follow checks
OUTPUT_CHARS = 6000  # what of an output is kept (its end: where an error shows)


def to_epoch(value: Any) -> float | None:
    """Seconds since the epoch of a timestamp as the console or the Runtime writes it; None when there is none."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.timestamp()


def _event_time(occurred_at: Any, created_at: Any) -> float | None:
    """When an evidence event happened, read as the Runtime reads it (``local_evidence.event_time``): the time the
    adapter gave (``occurred_at``) when the row has one that parses, else ``created_at``, when the Runtime received
    it. ``occurred_at`` is what ``client._stamp`` wrote into the envelope, so it parses here like every other time.

    ``created_at`` is late by however long the adapter held the result: to the end of a turn for results the kernel
    reports there, a whole session for failures held back on purpose. Taken as the time of the failure it opened
    pits late and made them look short, and put them after the recall that answered them, while exposures are
    written as they happen. Rows written before the column existed have no ``occurred_at``: for them the receive
    time is all there is."""
    return to_epoch(occurred_at) or to_epoch(created_at)


def _minutes(start: float | None, end: float | None) -> float:
    """Whole minutes between two moments, never negative; 0 when either is missing."""
    if start is None or end is None:
        return 0.0
    return max(0.0, round((end - start) / 60))


def _span(start: float | None, end: float | None) -> float | None:
    """Minutes between two moments, to a tenth, never negative; None when either is missing (an end not reached)."""
    if start is None or end is None:
        return None
    return round(max(0.0, end - start) / 60, 1)


def _tenths(start: float | None, end: float | None) -> float:
    """Minutes between two moments, to a tenth, never negative; 0 when either is missing."""
    return _span(start, end) or 0.0


def open_read_only(path: Path) -> sqlite3.Connection | None:
    """A read-only connection to a SQLite file; None when it cannot be opened."""
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None


# ---- the console: the run, its sessions, its node attempts ------------------------------------------------


def read_run(db: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """The run's record, its sessions and every node attempt with the executor session that made it."""
    row = db.execute(
        "SELECT status, created_at, finished_at FROM runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    if row is None:
        return None
    sessions: dict[str, dict[str, Any]] = {}
    for sid, context in db.execute(
        "SELECT session_id, context FROM run_sessions WHERE run_id = ?", (run_id,)
    ):
        name = str(context or "")
        node = name[5:] if name.startswith("node=") else name
        sessions[sid] = {
            "session_id": sid,
            "node": node.removesuffix("/verify"),
            "verifier": node.endswith("/verify"),
            "attempt": None,
            "attempt_status": None,
            "attempt_ended": None,
            "first_event": None,
            "last_event": None,
        }
    for sid, first, last in db.execute(
        "SELECT session_id, MIN(created_at), MAX(created_at) FROM events WHERE run_id = ? GROUP BY session_id",
        (run_id,),
    ):
        if sid in sessions:
            sessions[sid]["first_event"] = to_epoch(first)
            sessions[sid]["last_event"] = to_epoch(last)
    attempts: dict[tuple[str, int], dict[str, Any]] = {}
    for created, data in db.execute(
        "SELECT created_at, data FROM run_events WHERE run_id = ? AND event_type = 'node_history' ORDER BY id",
        (run_id,),
    ):
        entry = json.loads(data)
        key = (str(entry.get("node_id")), int(entry.get("attempt") or 0))
        attempt = attempts.setdefault(
            key,
            {
                "node": key[0],
                "attempt": key[1],
                "started": None,
                "resumed": None,  # when it last (re)started
                "ended": None,
                "status": "running",
                "reason": None,  # why the graph engine gave it up, when it says
                "session_id": entry.get("workflow_controller_session_id"),
            },
        )
        started = to_epoch(entry.get("started_at"))
        if started is not None:
            attempt["resumed"] = started
            if attempt["started"] is None or started < attempt["started"]:
                attempt["started"] = (
                    started  # a resumed attempt keeps its number: the first start is the real begin
                )
        if entry.get("status") in TERMINAL:
            attempt["status"] = entry["status"]
            attempt["reason"] = str(entry.get("failure_reason") or "") or attempt["reason"]
            recorded = to_epoch(created)
            finished = to_epoch(entry.get("finished_at"))
            # the engine leaves finished_at as an earlier stop set it while the attempt runs again: an end before
            # the attempt's last start, or after the record that reports it, is that leftover
            if finished is None or not (attempt["resumed"] or 0) <= finished <= recorded + 60:
                finished = recorded
            attempt["ended"] = finished
        elif attempt["status"] in TERMINAL:
            # the attempt was stopped and runs again under the same number: it is open once more
            attempt["status"] = "running"
            attempt["ended"] = None
    for attempt in attempts.values():
        attempt.pop("resumed")
        attempt["minutes"] = _minutes(attempt["started"], attempt["ended"])
        session = sessions.get(str(attempt["session_id"]))
        if session is not None:
            session["attempt"] = attempt["attempt"]
            session["attempt_status"] = attempt["status"]
            session["attempt_ended"] = attempt["ended"]
    return {
        "run_id": run_id,
        "status": row[0],
        "started": to_epoch(row[1]),
        "ended": to_epoch(row[2]),
        "sessions": sessions,
        "attempts": sorted(attempts.values(), key=lambda item: item["started"] or 0),
    }


def read_calls(db: sqlite3.Connection, run_id: str) -> dict[str, list[tuple[str, str]]]:
    """Each session's shell commands with the tail of their output, as the console's event log keeps them."""
    calls: dict[str, list[tuple[str, str]]] = defaultdict(list)
    open_calls: dict[Any, tuple[str, str]] = {}
    for sid, kind, data in db.execute(
        "SELECT session_id, event_type, data FROM events WHERE run_id = ? AND event_type IN ('tool_use', 'tool_result') "
        "ORDER BY id",
        (run_id,),
    ):
        entry = json.loads(data)
        if kind == "tool_use":
            if entry.get("name") in SHELL_TOOLS:
                command = " ".join(str((entry.get("input") or {}).get("command") or "").split())[
                    :COMMAND_CHARS
                ]
                open_calls[entry.get("id")] = (sid, command)
        else:
            opened = open_calls.pop(entry.get("tool_use_id"), None)
            if opened is None:
                continue
            content = entry.get("content")
            text = (
                content
                if isinstance(content, str)
                else " ".join(
                    str(part.get("text") or "")
                    for part in (content or [])
                    if isinstance(part, dict)
                )
            )
            calls[opened[0]].append((opened[1], (text or "")[-OUTPUT_CHARS:]))
    return calls


REPORT_CHARS = 320  # what of each line of a verifier's report the page keeps
REPORT_MIN_CHARS = 40  # a report is longer than a closing word or a tool-call line
UNMET = re.compile(r"NOT MET|未通过|不满足", re.IGNORECASE)
VERDICT = re.compile(r"Root cause|Overall verdict|根因|结论", re.IGNORECASE)


def _report_lines(text: str) -> list[str]:
    """The lines of a verifier's report that say what was not met and why; its opening lines when it names none."""
    body = re.sub(r"```.*?```", " ", text, flags=re.S)
    lines = [" ".join(line.lstrip("*#-> ").replace("**", "").split()) for line in body.splitlines()]
    lines = [line for line in lines if len(line) >= 12]
    picked = []
    for index, line in enumerate(lines):
        if VERDICT.search(line):
            # a line that only announces the cause ("Root cause / what the next run needs"): the paragraph under it says it
            heading = not line.endswith((".", ":", "。", "?", "!")) and index + 1 < len(lines)
            picked.append(lines[index + 1] if heading else line)
            break
    picked += [line for line in lines if UNMET.search(line)][:2]
    return [line[:REPORT_CHARS] for line in picked or lines[:2]]


def _last_report(db: sqlite3.Connection, run_id: str, sid: str) -> str:
    """The last substantial thing a session said, as plain text ("" when it kept nothing)."""
    for (data,) in db.execute(
        "SELECT data FROM events WHERE run_id = ? AND session_id = ? AND event_type = 'assistant_message' "
        "ORDER BY id DESC LIMIT 5",
        (run_id, sid),
    ):
        content = json.loads(data).get("content")
        text = (
            content
            if isinstance(content, str)
            else " ".join(
                str(part.get("text") or "") for part in (content or []) if isinstance(part, dict)
            )
        )
        if len(text) >= REPORT_MIN_CHARS:
            return text
    return ""


def read_failures(db: sqlite3.Connection, run: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The node attempts that did not pass — failed by the verifier, or stopped before it judged — each with the
    lines of the verifier's report that say what was not met and why; when no verifier judged it (the agent session
    never started, the run was stopped), the reason the graph engine recorded."""
    sessions = run["sessions"]
    failures = []
    for attempt in run["attempts"]:
        if attempt["status"] not in ("failed", "stopped"):
            continue
        verifier = None
        for sid, session in sessions.items():
            first = session["first_event"]
            if (
                session["verifier"]
                and session["node"] == attempt["node"]
                and first is not None
                and (attempt["started"] or 0) - 60 <= first <= (attempt["ended"] or first) + 60
            ):
                verifier = sid  # the last of the node's verifiers that began while this attempt ran
        report = _last_report(db, run["run_id"], verifier) if verifier else ""
        failures.append(
            {
                "node": attempt["node"],
                "attempt": attempt["attempt"],
                "stopped": attempt["status"] == "stopped",
                "at": attempt["ended"] or attempt["started"],
                "minutes": attempt["minutes"],
                "verifier": verifier,
                "verdict": _report_lines(report)
                if report
                else [attempt["reason"]]
                if attempt["reason"]
                else [],  # no verifier: what the engine said
            }
        )
    return failures


# ---- the Runtime's store: exposures, tool results, notes ---------------------------------------------------


def _find_pits(
    results: list[tuple[float | None, Mapping[str, Any]]], sid: str, ended: float | None
) -> list[dict[str, Any]]:
    """A session's pits from its tool results: one opens at a failed command that is not a look, and closes at the
    next command that does something and succeeds."""
    events = sorted(
        results, key=lambda item: item[0] or 0
    )  # the parts of one session, in time order
    open_pit: dict[str, Any] | None = None
    session_pits: list[dict[str, Any]] = []
    last_result = None
    for at, event in events:
        if event.get("ok") is False:
            if (
                is_probe(event.get("command"), event.get("exit_code"))
                and event.get("exit_code") != 124
            ):
                continue  # a look, not a pit
            if open_pit is None:
                open_pit = {
                    "session_id": sid,
                    "at": at,
                    "failed": 0,
                    "signatures": set(),
                    "commands": [],
                }
                session_pits.append(open_pit)
            open_pit["failed"] += 1
            if event.get("error_signature"):
                open_pit["signatures"].add(str(event["error_signature"]))
            if len(open_pit["commands"]) < 3:
                open_pit["commands"].append(" ".join(str(event.get("command") or "").split())[:160])
        elif (
            event.get("ok") is True
            and open_pit is not None
            and event.get("command")
            and not is_probe(event.get("command"))
        ):
            open_pit["recovered"] = at
            open_pit = None
        if at is not None:
            last_result = at
    for pit in session_pits:
        end = pit.get("recovered") or ended or last_result
        pit["minutes"] = _tenths(pit["at"], end)
        pit["ended"] = end  # when it was last seen open: recovered, or the end of what was kept
        pit["signatures"] = sorted(pit["signatures"])
    return session_pits


def _has_column(db: sqlite3.Connection, table: str, column: str) -> bool:
    """Whether a table of the store has a column: one a later Runtime added is missing until it opens the store."""
    return any(row[1] == column for row in db.execute(f"PRAGMA table_info({table})"))


def _task_column(db: sqlite3.Connection, table: str) -> str:
    """The select list for a table's ``task_id``: the column, or NULL in a store no new Runtime has opened."""
    return ", task_id" if _has_column(db, table, "task_id") else ", NULL"


def _sessions(db: sqlite3.Connection) -> list[tuple[Any, ...]]:
    """The Runtime's sessions: handle, the console session it is a piece of, when it ended, and its task."""
    task = _task_column(db, "sessions")
    return db.execute(
        f"SELECT session_handle, session_ref, ended_at{task} FROM sessions"
    ).fetchall()


def _results(
    db: sqlite3.Connection, clause: str, params: tuple[Any, ...]
) -> list[tuple[str, float | None, Mapping[str, Any]]]:
    """The tool results the Runtime kept, as ``(session handle, when it happened, event)``, for the rows of
    ``evidence_events`` that ``clause`` selects (its marks filled from ``params``), in arrival order."""
    dated = (
        ", occurred_at" if _has_column(db, "evidence_events", "occurred_at") else ", NULL"
    )  # a store no new Runtime has opened: its rows are all on their receive time
    rows = db.execute(
        f"SELECT session_handle, event_json, created_at{dated} FROM evidence_events "
        f"WHERE kind = 'result' AND {clause} ORDER BY seq",
        params,
    ).fetchall()
    return [
        (handle, _event_time(occurred, created), json.loads(payload or "{}"))
        for handle, payload, created, occurred in rows
    ]


def read_memory(db: sqlite3.Connection, run: Mapping[str, Any]) -> dict[str, Any]:
    """What the Runtime keeps about the run's sessions: which memory session is which, what was shown, what failed,
    which pits followed and how long each lasted, and the notes the run's sessions took."""
    known = run["sessions"]
    handles: dict[str, str] = {}
    tasks: dict[
        str, str
    ] = {}  # Runtime handle → the task it belongs to, as the raw receipts name it
    ended: dict[
        str, float | None
    ] = {}  # by console session: when it ended, None while a part of it is open
    for handle, ref, ended_at, task in _sessions(db):
        sid = str(ref).split("#")[0]
        if sid in known:
            handles[handle] = sid  # a session the Runtime took again has a handle a piece
            if task:
                tasks[handle] = str(task)
            at = to_epoch(ended_at)
            if sid not in ended or at is None:
                ended[sid] = at
            else:
                ended[sid] = max(at, ended[sid]) if ended[sid] is not None else None
    day = (
        dt.datetime.fromtimestamp(run["started"] or 0, tz=dt.UTC).strftime("%Y-%m-%d")
        if run["started"]
        else "1970-01-01"
    )
    exposures = []
    for created, kind, handle, record, payload, task in db.execute(
        "SELECT created_at, exposure_kind, session_handle, record_ref, payload_json"
        + _task_column(db, "receipts")
        + " FROM receipts WHERE kind = 'view_exposure' AND created_at >= ?",
        (day,),
    ):
        if handle not in handles or kind not in ("pushed", "withheld"):
            continue
        body = json.loads(payload or "{}")
        trigger = str(body.get("trigger") or "")
        if not trigger:
            trigger = (
                "after_failure"
                if "after_failure" in str(body.get("dedupe_key") or "")
                else "session_start"
            )
        exposures.append(
            {
                "at": to_epoch(created),
                "session_id": handles[handle],
                "record_ref": str(record),
                "kind": kind,
                "trigger": trigger,
                # the task this exposure is filed under in the raw receipts (``task_context_id``): what a reader of
                # those pairs it with; the receipt's own, else its session's
                "task_id": str(task) if task else tasks.get(handle),
            }
        )
    results: dict[str, list[tuple[float | None, Mapping[str, Any]]]] = defaultdict(list)
    # rows are picked by the receive time (a result is never received before it happened), dated by when it happened
    for handle, at, event in _results(db, "created_at >= ?", (day,)):
        if handle in handles:
            results[handles[handle]].append((at, event))
    pits = {sid: _find_pits(events, sid, ended.get(sid)) for sid, events in results.items()}
    notes_of_run = []
    for record_ref, title, kind, origin_ref, created, text in db.execute(
        "SELECT record_ref, title, type, origin_session_ref, created_at, content_json FROM records"
    ):
        sid = str(origin_ref or "").split("#")[0]
        if sid in known:
            try:
                content = json.loads(text or "{}")
            except ValueError:
                content = {}
            notes_of_run.append(
                {
                    "record_ref": record_ref,
                    "title": title or "",
                    "kind": kind,
                    "content": {
                        key: str(content.get(key) or "")
                        for key in ("what", "why", "where", "learned")
                    },
                    "session_id": sid,
                    "node": known[sid]["node"],
                    "at": to_epoch(created),
                }
            )
    notes_of_run.sort(key=lambda item: item["at"] or 0)
    # a record the Runtime keeps only here (a note some session took, not yet a card of the Release): its title,
    # summary and the failures it answers, as the Release gives them for a card. Read for every record the run
    # showed, held or wrote, and for every record that answers a failure the run met: a session that fell into a
    # record's pit without ever being offered the record met that card all the same
    local_cards: dict[str, dict[str, Any]] = {}
    wanted = {item["record_ref"] for item in exposures if not item["record_ref"].startswith("rr_")}
    wanted.update(note["record_ref"] for note in notes_of_run)
    seen = sorted({sig for items in pits.values() for pit in items for sig in pit["signatures"]})
    for index in range(
        0, len(seen), 500
    ):  # SQLite bounds the number of marks a statement may carry
        marks = ",".join("?" * len(seen[index : index + 500]))
        wanted.update(
            record
            for (record,) in db.execute(
                f"SELECT DISTINCT record_ref FROM memory_signature WHERE signature IN ({marks})",
                seen[index : index + 500],
            )
        )
    for record in sorted(wanted):
        row = db.execute(
            "SELECT title, summary FROM records WHERE record_ref = ?", (record,)
        ).fetchone()
        if (
            row is not None
        ):  # a name a receipt or a signature gives that the store no longer keeps is passed over
            local_cards[record] = {
                "title": row[0] or record,
                "summary": row[1] or "",
                "signatures": [
                    hit[0]
                    for hit in db.execute(
                        "SELECT signature FROM memory_signature WHERE record_ref = ?",
                        (record,),
                    )
                ],
            }
    return {
        "exposures": sorted(exposures, key=lambda item: item["at"] or 0),
        "local_cards": local_cards,
        "pits": pits,
        "notes": notes_of_run,
        "handles": handles,
    }


def _wanted(
    exposures: Iterable[Mapping[str, Any]], sessions: Mapping[str, Mapping[str, Any]]
) -> dict[str, set[tuple[str, bool]]]:
    """The work each card met in a run: the node and the role of every session it was shown to or held from."""
    wanted: dict[str, set[tuple[str, bool]]] = defaultdict(set)
    for item in exposures:
        session = sessions.get(item["session_id"])
        if session is not None:
            wanted[item["record_ref"]].add((session["node"], bool(session["verifier"])))
    return wanted


def read_history(
    console_db: sqlite3.Connection,
    store: sqlite3.Connection,
    run_id: str | None,
    wanted: Mapping[str, set[tuple[str, bool]]],
    started: float | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """For each card, the sessions of the runs before this one that did the work it met in this run (the same node,
    the same role): whether the card was pushed to the session at its start, and the pits the session fell into.
    A card not pushed at a session's start was absent there, whether it was withheld or did not exist yet.
    ``started`` is when this run began, for an event log that has no row for this run (another console's)."""
    if not wanted:
        return {}
    if started is None:
        began = console_db.execute(
            "SELECT created_at FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        started = to_epoch(began[0]) if began else None
    if started is None:
        return {}
    earlier = {
        run
        for run, created in console_db.execute("SELECT run_id, created_at FROM runs")
        if (to_epoch(created) or 0) < started
    }
    if not earlier:
        return {}
    roles = set().union(*wanted.values())
    handles: dict[str, list[str]] = defaultdict(
        list
    )  # console session -> the Runtime's handles of it
    session_of: dict[str, str] = {}  # Runtime handle -> console session
    for handle, ref in store.execute("SELECT session_handle, session_ref FROM sessions"):
        sid = str(ref).split("#")[0]
        handles[sid].append(handle)
        session_of[handle] = sid
    sids: dict[str, tuple[str, bool, str]] = {}  # console session -> node, verifier, run
    marks = ",".join("?" * len(earlier))
    for run, sid, context in console_db.execute(
        f"SELECT run_id, session_id, context FROM run_sessions WHERE run_id IN ({marks})",
        tuple(sorted(earlier)),
    ):
        name = str(context or "")
        node = name[5:] if name.startswith("node=") else name
        role = (node.removesuffix("/verify"), node.endswith("/verify"))
        if role in roles and sid in handles:
            sids[sid] = (*role, run)
    if not sids:
        return {}
    theirs = {handle for sid in sids for handle in handles[sid]}
    refs = sorted(wanted)
    shown: dict[tuple[str, str], list[tuple[float | None, str, str]]] = defaultdict(
        list
    )  # (session, card) -> when, pushed or withheld, trigger
    marks = ",".join("?" * len(refs))
    for handle, record, kind, payload, created in store.execute(
        "SELECT session_handle, record_ref, exposure_kind, payload_json, created_at "
        f"FROM receipts WHERE kind = 'view_exposure' AND record_ref IN ({marks})",
        tuple(refs),
    ):
        if handle not in theirs or kind not in ("pushed", "withheld"):
            continue
        body = json.loads(payload or "{}")
        trigger = str(body.get("trigger") or "")
        if not trigger:
            trigger = (
                "after_failure"
                if "after_failure" in str(body.get("dedupe_key") or "")
                else "session_start"
            )
        shown[(session_of[handle], record)].append((to_epoch(created), kind, trigger))
    results: dict[str, list[tuple[float | None, Mapping[str, Any]]]] = defaultdict(list)
    mine = sorted(theirs)
    for index in range(
        0, len(mine), 500
    ):  # SQLite bounds the number of marks a statement may carry
        part = mine[index : index + 500]
        marks = ",".join("?" * len(part))
        for handle, at, event in _results(store, f"session_handle IN ({marks})", tuple(part)):
            results[session_of[handle]].append((at, event))
    history: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sid, (node, verifier, run) in sids.items():
        pits = [
            {"at": pit["at"], "signatures": pit["signatures"]}
            for pit in _find_pits(results.get(sid, []), sid, None)
        ]
        for record in refs:
            if (node, verifier) not in wanted[record]:
                continue
            pushes = [
                at
                for at, kind, trigger in shown.get((sid, record), [])
                if kind == "pushed" and trigger != "after_failure"
            ]
            history[record].append(
                {"run": run, "start": min(pushes) if pushes else None, "pits": pits}
            )
    return history


def read_history_elsewhere(
    logs: Iterable[Path],
    store: sqlite3.Connection,
    started: float | None,
    wanted: Mapping[str, set[tuple[str, bool]]],
    own_log: Path | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], int, list[str]]:
    """The same comparison over other consoles' event logs, for consoles that run in parallel on one memory service
    and so share its store: what they add by record, how many logs were read, and the paths that could not be.
    The console's own log (``own_log``) is skipped when the setting lists it too, and so is a path listed twice: the
    setting is one file shared by consoles that can keep no setting of their own."""
    added: dict[str, list[dict[str, Any]]] = {}
    read = 0
    unreadable: list[str] = []
    seen: set[Path] = set()
    for path in logs:
        if path in seen:
            continue
        seen.add(path)
        if own_log is not None and _same_file(path, own_log):
            continue
        db = open_read_only(path)
        if db is None:
            unreadable.append(str(path))
            continue
        try:
            more = read_history(db, store, None, wanted, started=started)
        except sqlite3.Error:
            unreadable.append(str(path))
            continue
        finally:
            db.close()
        read += 1
        for record, rows in more.items():
            added.setdefault(record, []).extend(rows)
    return added, read, unreadable


def _same_file(first: Path, second: Path) -> bool:
    """Whether two paths name one file, as far as can be told without opening it."""
    try:
        return first.resolve() == second.resolve()
    except OSError:
        return False


def read_outbox(runtime_root: Path, record_refs: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Where each local record stands on its way to the centre: sent, still on its way, or quarantined. Read for the
    run's notes and for every local record the run met, published or not: the drafts tell which card it became."""
    wanted = set(record_refs)
    found: dict[str, dict[str, Any]] = {}
    for state in ("sent", "inflight", "pending", "quarantine"):
        folder = runtime_root / "outbox" / state
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("draft-*.json")):
            try:
                draft = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            record = str(draft.get("record_ref") or "")
            if record in wanted:
                # the revisions of one record cite different evidence: the card it became may cite any of it
                entry = found.setdefault(
                    record,
                    {
                        "state": "quarantined"
                        if state == "quarantine"
                        else "uploaded"
                        if state == "sent"
                        else "uploading",
                        "at": path.stat().st_mtime,
                        "raw_refs": [],
                        "topic_key": str(draft.get("topic_key") or ""),
                    },
                )
                entry["raw_refs"] = sorted(
                    set(entry["raw_refs"]) | {str(ref) for ref in draft.get("raw_refs") or []}
                )
    return found


class Release:
    """The cards of the Release the Runtime has activated, with their trial state and where each was first published."""

    def __init__(self, root: Path) -> None:
        self.id: str | None = None
        self.at: float | None = None
        self.cards: dict[str, dict[str, Any]] = {}
        self.first_seen: dict[str, tuple[str, float]] = {}
        # signatures more than one card claims: too generic to tell one card's own pit by
        self.shared: set[str] = set()
        self.error: str | None = None
        state = root / "state" / "release-sync.session-default.json"
        try:
            self.id = (
                str(json.loads(state.read_text(encoding="utf-8")).get("release_commit") or "")
                or None
            )
        except (OSError, ValueError) as exc:
            self.error = f"release state unreadable: {type(exc).__name__}"
            return
        folder = root / "releases" / (self.id or "")
        try:
            self._read(folder)
            for other in (
                sorted((root / "releases").iterdir()) if (root / "releases").is_dir() else []
            ):
                self._first_seen(other)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.error = f"release unreadable: {type(exc).__name__}: {exc}"
            self.cards = {}
            self.shared = set()

    def _read(self, folder: Path) -> None:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        gate = (manifest.get("gate") or {}).get("records") or {}
        index = json.loads((folder / "records" / "index.json").read_text(encoding="utf-8"))
        ready = folder / "READY"
        self.at = ready.stat().st_mtime if ready.exists() else None
        heads = {}
        for entry in index.get("records") or []:
            if entry.get("is_head") and entry.get("lifecycle", "active") == "active":
                heads[entry["memory_id"]] = entry
        for memory_id, entry in heads.items():
            base = folder / Path(str(entry.get("metadata_path") or "")).parent
            try:
                metadata = json.loads((base / "metadata.json").read_text(encoding="utf-8"))
                content = (
                    json.loads((base / "record.json").read_text(encoding="utf-8")).get("content")
                    or {}
                )
            except (OSError, ValueError):
                continue
            applicability = content.get("applicability") or metadata.get("applicability") or {}
            signatures = [
                str(sig) for sig in (applicability.get("observed") or {}).get("signatures") or []
            ]
            symptoms = [str(item.get("text") or "") for item in content.get("symptoms") or []]
            self.cards[memory_id] = {
                "memory_id": memory_id,
                "version": entry.get("version"),
                "title": metadata.get("title") or "",
                "summary": metadata.get("summary") or "",
                "kind": metadata.get("kind") or content.get("kind") or "",
                "signatures": signatures,
                "generic": generic_signatures(symptoms, signatures),
                "evidence_refs": [str(ref) for ref in applicability.get("evidence_refs") or []],
                "trial": gate.get(memory_id),
                "body": {  # what the card says: the symptom, the cause, what to do
                    "symptoms": symptoms,
                    "causes": [
                        str(claim.get("text") or "")
                        for claim in (content.get("diagnosis") or {}).get("claims") or []
                    ],
                    "steps": [
                        str(claim.get("text") or "")
                        for item in content.get("resolutions") or []
                        for claim in item.get("claims") or []
                    ],
                },
            }
        owners = Counter(sig for card in self.cards.values() for sig in card["signatures"])
        self.shared = {sig for sig, count in owners.items() if count > 1}

    def _first_seen(self, folder: Path) -> None:
        try:
            index = json.loads((folder / "records" / "index.json").read_text(encoding="utf-8"))
            ready = folder / "READY"
        except (OSError, ValueError):
            return
        at = ready.stat().st_mtime if ready.exists() else folder.stat().st_mtime
        for entry in index.get("records") or []:
            memory_id = str(entry.get("memory_id") or "")
            if memory_id and memory_id not in self.first_seen:
                self.first_seen[memory_id] = (folder.name, at)


_RELEASE: tuple[str, Release] | None = (
    None  # one Release is read per activation: it changes a few times a day
)


def load_release(runtime_root: Path) -> Release:
    """The activated Release, re-read only when its id changed."""
    global _RELEASE
    state = runtime_root / "state" / "release-sync.session-default.json"
    try:
        current = str(json.loads(state.read_text(encoding="utf-8")).get("release_commit") or "")
    except (OSError, ValueError):
        current = ""
    if _RELEASE is None or _RELEASE[0] != current or _RELEASE[1].error:
        _RELEASE = (current, Release(runtime_root))
    return _RELEASE[1]


# ---- putting it together --------------------------------------------------------------------------------

BENEFIT_ORDER = {"positive": 0, "negative": 1, "mixed": 2, "neutral": 3}
# seconds a card pushed after a failure needs to reach the agent before pits count against it
RECALL_GRACE = 5
# how long after the agent is out of a pit its own error may come back before the recall that answered it counts as
# having helped
RECUR_WINDOW = 600
# pushed sessions things went against the card in before it reads as harm: one session is noise
HARM_MIN = 2
# sessions a card must have been pushed to before "they did as it says" reads as the card's doing
CARD_FOLLOW_MIN = 2
TTK_INPUT = re.compile(r"(?:^|\s)(?:-i|--input)\s")
# what may stand before the program inside one simple command: a directory change, variables, options of a wrapper
_LEAD = re.compile(
    r"^(?:(?:cd|export|source|set|\.)\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+"
    r"|[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|\S*)\s+"
    r"|(?:sudo|time|nohup|setsid|env)\s+|nice\s+(?:-\S+\s+)*|timeout\s+(?:-\S+\s+)*\S+\s+)*"
)
TTK_START = re.compile(r"python[0-9.]*\s+-m\s+ttk\s+(?P<mode>kernel|aclnn|geir|e2e|torch)\b")
BUILD = re.compile(r"bash\s+(?:\S*/)?build\.sh(?P<args>.*)$", re.S)
# build.sh options that clean or describe and do not build: the SoC is not needed for them
BUILD_NO_BUILD = re.compile(r"--make_clean|--list-socs|--help|-h\b")
INSTALL = re.compile(r"bash\s+\S*custom_opp\S*\.run(?P<args>.*)$", re.S)
# .run options that look at the package without installing it: --force is not needed for them
INSTALL_NO_INSTALL = re.compile(r"--noexec|--list|--extract|--check|--info|--help|-h\b")
SOURCED = re.compile(r"(?:source|\.)\s+\S*set_env\.bash")
# Cards whose practice can be read off a session's shell commands, matched by memory id (the same across a card's
# versions); every other card is judged by its error signature only.
CARD_TTK_DEVICE = "problem-a03e89b014e7226a52bc091f31223140"
CARD_TTK_SOURCE = "problem-d0256df5b66e8266f5a37ca9f9acebd2"
CARD_PACKAGE_BUILD = "problem-caa9e02909f1cfbaac35d6547eafefd9"


def _simple_commands(command: str) -> list[tuple[int, str]]:
    """The simple commands a shell command runs one after another or in a pipeline: where each starts in the
    command, and the command without what stands before the program."""
    found = []
    for match in re.finditer(r"[^;&|\n]+", command):
        simple = match.group().lstrip()
        simple = _LEAD.sub("", simple)
        if simple:
            found.append((match.end() - len(simple.rstrip()), simple))
    return found


def _ttk_runs(command: str) -> list[int]:
    """Where in a shell command its TTK runs on a case file start.

    Only a simple command that starts Python counts: ``-m ttk`` inside quotes (a pattern given to grep or ps) is
    not a run. On 2026-12-16 a session that looked at the process list was read as one that ran its tests without
    loading the operator package."""
    runs = []
    for at, simple in _simple_commands(command):
        start = TTK_START.match(simple)
        if start is None:
            continue
        rest = simple[start.end("mode") :]
        if "--help" not in rest and TTK_INPUT.search(rest):
            runs.append(at + start.start("mode"))
    return runs


def follows_ttk_device(calls: list[tuple[str, str]]) -> str | None:
    """Every TTK kernel run of the session names the platform and the logical device; None when it ran none."""
    runs = []
    for command, _ in calls:
        for at in _ttk_runs(command):
            if command[at:].startswith("kernel"):
                runs.append(command[at:])
    if not runs:
        return None
    return (
        "followed"
        if all("--plat" in run and "--devices" in run for run in runs)
        else "not_followed"
    )


def follows_ttk_source(calls: list[tuple[str, str]]) -> str | None:
    """The session's first TTK run loads the operator package first; None when it ran none."""
    for command, _ in calls:
        for at in _ttk_runs(command):
            return "followed" if SOURCED.search(command[:at]) else "not_followed"
    return None


def follows_package_build(calls: list[tuple[str, str]]) -> str | None:
    """build.sh names the SoC and the package's .run is installed with --force; None when the session did neither.

    A build without the SoC counts against the session only when it never built with it: an agent that runs
    ``bash build.sh`` once to see it refuse and then builds properly did as the card says."""
    built = installed = refused = False
    for command, _ in calls:
        for _at, simple in _simple_commands(command):
            install = INSTALL.match(simple)
            if install and not INSTALL_NO_INSTALL.search(install["args"]):
                if "--force" not in install["args"]:
                    return "not_followed"
                installed = True
            build = BUILD.match(simple)
            if build is None or BUILD_NO_BUILD.search(build["args"]):
                continue
            if "--soc" in build["args"]:
                built = True
            else:
                refused = True
    if built or installed:
        return "followed"
    return "not_followed" if refused else None


FOLLOW_CHECKS = {
    CARD_TTK_DEVICE: follows_ttk_device,  # TTK kernel runs name --plat and --devices
    CARD_TTK_SOURCE: follows_ttk_source,  # the package is loaded before the first TTK run
    CARD_PACKAGE_BUILD: follows_package_build,  # build.sh --soc, the package's .run installed --force
}
EXECUTOR_ONLY = {CARD_PACKAGE_BUILD}  # a verifier runs a bare build.sh on purpose: it is checking


# --- which of a card's signatures name it -----------------------------------------------------------------------
# The Runtime hashes the first line of a failure's error tail (crowdmemory-error-signature/v1) after replacing
# paths, hex and digits, so ``KeyError: 0`` and ``KeyError: 12`` give one signature that any failed script can
# produce. The lines are recovered from the card's own symptoms and checked against its signatures by hash.
_SIG_STRIP = re.compile(
    r"^[ \t\u000b\u000c\u00a0\u3000\ufeff]+|[ \t\u000b\u000c\u00a0\u3000\ufeff]+$"
)
_SIG_PATH_STOP = (
    " \t\u000b\u000c\u00a0\u3000\ufeff'\"`:;,()[]{}<>|"
    "\uff0c\u3002\uff1a\uff1b\u3001\uff08\uff09\u3010\u3011\u300c\u300d\u300a\u300b\uff01\uff1f"
)
_SIG_PATH = re.compile(
    r"(?<![A-Za-z0-9_.~/\-])(?:~/[^" + _SIG_PATH_STOP + r"]*|/[^" + _SIG_PATH_STOP + r"]+)"
)
_SIG_HEX = re.compile(r"0[xX][0-9a-fA-F]+")
_SIG_DIGITS = re.compile(r"[0-9]+")
# the words an error line shares with every other one: what it repeats, never what it is about
_GENERIC_WORDS = frozenset(
    [
        "error",
        "exception",
        "failure",
        "traceback",
        "fail",
        "failed",
        "most",
        "recent",
        "call",
        "last",
        "no",
        "such",
        "file",
        "or",
        "directory",
        "not",
        "found",
        "command",
        "exit",
        "code",
        "returned",
        "non",
        "zero",
        "status",
        "invalid",
        "argument",
        "arguments",
        "operand",
        "unsupported",
        "object",
        "none",
        "null",
        "true",
        "false",
        "index",
        "out",
        "of",
        "range",
        "line",
        "column",
        "char",
        "at",
        "in",
        "on",
        "to",
        "for",
        "and",
        "with",
        "from",
        "by",
        "the",
        "an",
        "of",
        "is",
        "are",
        "was",
        "were",
        "must",
        "be",
        "all",
        "any",
        "has",
        "have",
        "had",
        "assertion",
        "assert",
        "expected",
        "actual",
        "permission",
        "denied",
        "segmentation",
        "fault",
        "core",
        "dumped",
        "aborted",
        "killed",
        "timeout",
        "timed",
        "terminated",
        "interrupted",
        "path",
    ]
)
_SIG_FENCE = re.compile(
    r"[`\u201c\u201d\u300c\u300d\u300e\u300f\u3002\uff1b\uff0c\u3001\uff08\uff09\u3010\u3011\u300a\u300b\uff1a\n]"
)
_SIG_ERROR_START = re.compile(r"[A-Za-z_.]*(?:error|exception|failure)\b", re.I)
_CJK_START = re.compile(r"[\u4e00-\u9fff]")


def _signature_line(text: str) -> str:
    """The line the Runtime hashes for an error's signature, normalized as its contract does ("" when there is none)."""
    for line in str(text or "").splitlines():
        normalized = _SIG_DIGITS.sub("#", _SIG_HEX.sub("#", _SIG_PATH.sub("<path>", line)))
        if _SIG_STRIP.sub("", normalized):
            return _SIG_STRIP.sub("", normalized)
    return ""


def _signature_of(text: str) -> str | None:
    """An error's signature as the Runtime computes it: ``sha256:`` of its normalized first line."""
    normalized = _signature_line(text)
    return (
        "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else None
    )


def _own_words(line: str) -> list[str]:
    """The words of a normalized error line that tell which failure it was."""
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_]+", line.lower()) + re.findall(
        r"[\u4e00-\u9fff]{2,}", line
    )
    return [
        word
        for word in words
        if word not in _GENERIC_WORDS and not word.endswith(("error", "exception"))
    ]


def generic_signatures(symptoms: list[str], signatures: list[str]) -> list[str]:
    """The signatures of a card whose error line keeps no word of the card's own: every failure with that line
    matches the card, so the line cannot tell the card's pit from another script's."""
    wanted = set(signatures)
    found = set()
    if not wanted:
        return []
    for text in symptoms:
        for piece in _SIG_FENCE.split(str(text or "")):
            for start in [0] + [match.start() for match in _SIG_ERROR_START.finditer(piece)]:
                tail = piece[start:].strip()
                if not tail:
                    continue
                ends = {len(tail), len(tail.rstrip(" .,;:!?"))}
                ends.update(match.start() for match in list(_CJK_START.finditer(tail))[:2])
                for end in ends:
                    if not tail[:end].strip():
                        continue
                    line = tail[:end]
                    digest = _signature_of(line)
                    if digest in wanted and not _own_words(_signature_line(line)):
                        found.add(digest)
    return sorted(found)


def _identifying(card: Mapping[str, Any], shared: set[str]) -> set[str]:
    """The card's signatures that name it: not one more cards claim, not an error line any failure can give."""
    # only a card of the Release is told its generic signatures; a local record has none marked
    return set(card["signatures"]) - shared - set(card.get("generic") or ())


def _own_pit(card: Mapping[str, Any], pit: Mapping[str, Any], shared: set[str]) -> bool:
    """Whether one pit is the one the card is about: a signature that names this card alone was among the pit's."""
    return bool(_identifying(card, shared) & set(pit["signatures"]))


def _met_by_pit(
    knowledge: Mapping[str, Mapping[str, Any]],
    pits: Mapping[str, list[Mapping[str, Any]]],
    shared: set[str],
) -> dict[str, set[str]]:
    """The sessions in which each card's own pit occurred, by canonical record_ref: a session the card was never
    offered still met the card when it fell into the card's pit. A card without a signature is never met this way."""
    met: dict[str, set[str]] = defaultdict(set)
    for record_ref, card in knowledge.items():
        if card["signatures"]:
            met[record_ref] = {
                sid
                for sid, items in pits.items()
                if any(_own_pit(card, pit, shared) for pit in items)
            }
    return met


def _follows(
    card: Mapping[str, Any], session: Mapping[str, Any], calls: list[tuple[str, str]]
) -> str | None:
    """followed, not_followed or None (nothing in the session to judge by) for a card with a follow check."""
    check = FOLLOW_CHECKS.get(card["memory_id"] or "")
    if check is None or (session["verifier"] and card["memory_id"] in EXECUTOR_ONLY):
        return None
    return check(calls)


def _split_pits(
    session_pits: list[Mapping[str, Any]], delivered: float | None
) -> dict[str, list[Mapping[str, Any]]]:
    """A session's pits by when each began against the card's arrival: ``without`` in a session the card never
    reached, ``open`` already open when the card reached the session (begun up to RECALL_GRACE after it counts as
    such: the card had no time to keep it away), ``after`` once the card was there."""
    groups: dict[str, list[Mapping[str, Any]]] = {"without": [], "open": [], "after": []}
    for pit in session_pits:
        if delivered is None:
            groups["without"].append(pit)
        elif (pit["at"] or 0) <= delivered + RECALL_GRACE:
            groups["open"].append(pit)
        else:
            groups["after"].append(pit)
    return groups


def _judge_card(card: dict[str, Any], sessions, pits, calls, shared: set[str]) -> None:
    """Fill in what happened to one card in the run and whether the evidence says it helped, hurt, both or neither.

    A hit is the card's own pit: a signature only this card claims was among a failed command's. A pit met before the
    card reached the session is evidence for the card, whether it was withheld there or an after-failure recall
    brought it in on the strength of that very pit; one met after the card was delivered (at the session's start, or
    by such a recall) is evidence against it. A failed node attempt is charged to a withheld card only for the card's
    own pit in it — a node fails for many reasons, and every card withheld from that attempt would otherwise share
    the blame.

    The card's own pits are put in three groups once, by where the card was when each began, and every reading is
    made of those groups. ``pits`` and ``cost`` keep to them by arm: pits met without the card against pits met
    with it. ``self_repair`` is the pits of the sessions the card never reached. ``with_card`` is every pit met in a
    session the card reached — those already open when it arrived (``truncated``, which is that part of it) and
    those that began afterwards. A pit open when the card arrived may have ended because of the card: its time
    is in ``with_card``, not in the ``self_repair`` baseline.

    A session the card was never offered (no receipt of it: it fell into the card's pit and the card was not there
    to be shown or held) is read on the side that had no card, like a session the card was withheld from. It is
    listed in ``history`` with no time of delivery."""
    own = {
        "pushed": [0, 0],
        "withheld": [0, 0],
    }  # [sessions with a hit, sessions that had a failure to judge by]: pits met after the card came, pits met without it
    followed = {
        "pushed": [0, 0],
        "withheld": [0, 0],
    }  # [sessions that did as the card says, sessions with a command to judge by]
    from_start = [
        0,
        0,
    ]  # sessions that had the card from their start: [with its pit after that, all of them]
    cost = {"pushed": 0.0, "withheld": 0.0}  # minutes lost to the card's own pit, by arm
    cost_without = 0.0  # the part of cost["withheld"] met in sessions the card never reached
    # the card's own pits by the group ``_split_pits`` puts each in: [pits, their minutes from beginning to end]
    tally = {key: [0, 0.0] for key in ("without", "open", "after")}
    reached_open = 0  # sessions the card reached while its own pit was open
    reasons: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    for sid, arms in card["sessions"].items():
        session = sessions[sid]
        arm = "pushed" if "pushed" in arms else "withheld"
        delivered = card["pushed_at"].get(sid)
        parts = _split_pits(pits.get(sid, []), delivered)
        hits = {
            key: [pit for pit in group if _own_pit(card, pit, shared)]
            for key, group in parts.items()
        }
        met, after = parts["without"] + parts["open"], parts["after"]
        without = (
            hits["without"] + hits["open"]
        )  # met while the card was not there, whether or not it came later
        judged = bool(card["signatures"]) and bool(met or after)
        for key, group in hits.items():
            tally[key][0] += len(group)
            tally[key][1] += sum(pit["minutes"] for pit in group)
        reached_open += bool(hits["open"])
        for key, group in (("withheld", met), ("pushed", after)):
            if card["signatures"] and group:
                own[key][1] += 1
                own[key][0] += bool(without if key == "withheld" else hits["after"])
        verdict = _follows(card, session, calls.get(sid, []))
        if judged or verdict is not None:
            history.append(
                {
                    "session_id": sid,
                    "node": session["node"],
                    "verifier": session["verifier"],
                    "attempt": session["attempt"],
                    "status": session["attempt_status"],
                    "arm": arm,
                    # the card reached this session only after a failure in it brought it in
                    "after_recall": arm == "pushed" and card["recall_at"].get(sid) == delivered,
                    "at": card["shown_at"].get(sid),
                    "own_pit": bool(without or hits["after"]) if judged else None,
                    "followed": None if verdict is None else verdict == "followed",
                }
            )
        if verdict is not None:
            followed[arm][1] += 1
            followed[arm][0] += verdict == "followed"
        if delivered is not None and card["recall_at"].get(sid) != delivered:
            from_start[1] += 1
            from_start[0] += bool(hits["after"])
        if hits["after"]:
            cost["pushed"] += sum(pit["minutes"] for pit in hits["after"])
        if not without:
            continue
        first, last = without[0], without[-1]
        failed = not session["verifier"] and session["attempt_status"] == "failed"
        # the attempt ended still in the card's pit: nothing after the pit got the node through
        stuck = failed and session["attempt_ended"] is not None and last.get("recovered") is None
        minutes = (
            _tenths(last["at"], session["attempt_ended"])
            if stuck
            else sum(pit["minutes"] for pit in without)
        )
        cost["withheld"] += minutes
        if delivered is None:
            cost_without += minutes
        reasons.append(
            {
                "kind": "pit_without",
                "node": session["node"],
                "verifier": session["verifier"],
                "attempt": session["attempt"],
                "at": first["at"],
                "minutes": round(minutes),
                "failed_attempt": failed,
                "command": first["commands"][0] if first["commands"] else None,
            }
        )
    # whether this run gave anything to measure the card by: its own pit was met in some session, or there was a
    # command of its own to see whether the agent did as it says. Without it a card that is neither positive nor
    # negative was not found wanting: its pit never came, so there was nothing to compare
    card["measured"] = bool(
        own["pushed"][0] + own["withheld"][0] + followed["pushed"][1] + followed["withheld"][1]
    )
    card["pits"] = own
    card["cost"] = {arm: round(minutes) for arm, minutes in cost.items()}
    # to a tenth: the pits of a run often last seconds, and whole minutes would read them all as nothing
    card["self_repair"] = {"pits": tally["without"][0], "minutes": round(tally["without"][1], 1)}
    card["truncated"] = {"pits": tally["open"][0], "minutes": round(tally["open"][1], 1)}
    # with_card charges every pit from its beginning, the part spent before the card arrived included: next to
    # self_repair it says how long one such pit costs a session in all when the card is there. A card that only
    # reaches a session after it has fallen into the pit is this way of recalling too: to leave the time before
    # it arrived out would flatter the card.
    card["with_card"] = {
        "pits": tally["open"][0] + tally["after"][0],
        "minutes": round(tally["open"][1] + tally["after"][1], 1),
    }
    card["reached_open"] = reached_open
    card["cost_without"] = round(cost_without)  # whole minutes, as cost
    card["followed"] = followed
    card["from_start"] = from_start
    card["reasons"] = sorted(reasons, key=lambda reason: -(reason.get("minutes") or 0))
    card["history"] = history
    card["benefit"] = _benefit(card)


def _card_uses(
    card: Mapping[str, Any], run_id: str, exposures, sessions, pits, shared: set[str]
) -> list[dict]:
    """One row for every time the run pushed the card, newest first: whether the session was in the card's own pit
    then, how long it stayed in it, and what the card's pits cost after that. Each row names the task the push was
    filed under (``task_id``): the raw receipts carry the same name as ``task_context_id``, so a reader of those
    pairs its own records with these rows by task, not by the clock."""
    uses: list[dict[str, Any]] = []
    for item in exposures:
        if item["record_ref"] != card["record_ref"] or item["kind"] != "pushed":
            continue
        session = sessions[item["session_id"]]
        session_pits = pits.get(item["session_id"], [])
        at = item["at"] or 0
        open_pit = _pit_at(session_pits, at)
        own_open = open_pit if open_pit and _own_pit(card, open_pit, shared) else None
        later = [
            pit
            for pit in session_pits
            if (pit["at"] or 0) > at + RECALL_GRACE and _own_pit(card, pit, shared)
        ]
        spans = [_span(pit["at"], pit.get("ended")) for pit in later]
        uses.append(
            {
                "at": item["at"],
                "trigger": item["trigger"],
                "node": session["node"],
                "run_id": run_id,
                "task_id": item.get("task_id"),
                "stuck_minutes": _span(own_open["at"], at) if own_open else None,
                # the pit open at that moment, the card's or another one's: how much of it was still to come
                "left_minutes": _span(at, open_pit.get("recovered")) if open_pit else None,
                "after_minutes": (
                    round(sum(span or 0.0 for span in spans), 1)
                    if later
                    else None  # no pit of the card's began after the push
                ),
            }
        )
    uses.sort(key=lambda use: -(use["at"] or 0))
    return uses


def _against(card: Mapping[str, Any], arm: str) -> int:
    """Sessions of one arm where things went against the card: its own pit, or the agent not doing as it says."""
    return card["pits"][arm][0] + card["followed"][arm][1] - card["followed"][arm][0]


def _judged(card: Mapping[str, Any], arm: str) -> int:
    """Sessions of one arm that could be judged either way."""
    return max(card["pits"][arm][1], card["followed"][arm][1])


def _benefit(card: Mapping[str, Any]) -> str:
    """positive, negative, mixed or neutral, on evidence only.

    For the card: its own pit met in a session before the card reached it; the agent not doing as it says when
    withheld while every session it was pushed to did. Against it: the mirror image with the arms swapped. A card
    nothing can judge either way is neutral, however many times it was pushed."""
    pushed, withheld = card["followed"]["pushed"], card["followed"]["withheld"]
    followed = (
        pushed[1] >= CARD_FOLLOW_MIN and pushed[0] == pushed[1] and withheld[1] > withheld[0]
    )  # every session it was pushed to did as it says, a session it was withheld from did not
    for_good = any(reason["kind"] == "pit_without" for reason in card["reasons"]) or followed
    for_bad = (
        _against(card, "pushed") >= HARM_MIN
        and _against(card, "withheld") == 0
        and _judged(card, "withheld") > 0
    )
    if for_good and for_bad:
        return "mixed"
    return "positive" if for_good else "negative" if for_bad else "neutral"


def _evidence(card: Mapping[str, Any]) -> list[str]:
    """What there is to say about one card in this run, most telling first, in the words a reader of the page
    knows (a card is delivered to the agent, or held back as the control)."""
    own, followed, cost = card["pits"], card["followed"], card["cost"]
    # pits met before the card reached the session are kept under "withheld", whether it never reached it or a
    # recall brought it in later; the page tells the two apart, the second being sessions that did get the card
    reached = card["reached_open"]
    never = [own["withheld"][slot] - reached for slot in (0, 1)]
    lines = []
    if never[0]:
        lost = f"，耗时 {_duration(card['cost_without'])}" if card["cost_without"] else ""
        lines.append(
            f"未下发的 {never[1]} 个会话中 {never[0]} 个出现对应故障{lost}"
            + ("（上限）" if lost else "")
        )
    if own["pushed"][0]:
        lost = f"，耗时 {_duration(cost['pushed'])}" if cost["pushed"] else ""
        lines.append(
            f"已下发的 {own['pushed'][1]} 个会话中 {own['pushed'][0]} 个出现对应故障{lost}"
        )
    if reached:
        lines.append(f"已下发的 {reached} 个会话在拿到卡之前已出现对应故障")
    started = card["from_start"]
    if started[1] and card["signatures"] and not started[0]:
        # delivered from the session's start, and its pit did not show: what there is to say when a card kept its pit away
        lines.append(f"已下发的 {started[1]} 个会话均未出现对应故障")
    earlier = card.get("earlier")
    if earlier:
        text = f"此前 {earlier['runs']} 次运行：未下发 {earlier['without'][1]} 个会话中 {earlier['without'][0]} 个出现对应故障"
        if earlier["with"][1]:
            text += f"；已下发 {earlier['with'][1]} 个会话中 {earlier['with'][0]} 个出现"
        lines.append(text)
    for arm, name in (("withheld", "未下发的"), ("pushed", "已下发的")):
        missed = followed[arm][1] - followed[arm][0]
        if missed > 0:
            lines.append(f"{name} {followed[arm][1]} 个会话中 {missed} 个未按卡片执行")
        elif followed[arm][1]:
            lines.append(f"{name} {followed[arm][1]} 个会话均按卡片执行")
    if card["origin"]:
        lines.append(f"本次运行产出（节点 {card['origin']['node']}）")
    return lines


def _earlier(
    card: Mapping[str, Any], sessions: list[Mapping[str, Any]] | None, shared: set[str]
) -> dict[str, Any] | None:
    """Over the runs before this one: in how many sessions of the work the card met in this run its own pit occurred,
    in those that had it from their start and in those that did not (``[with the pit, sessions]``); None when there
    is nothing to compare (a card without a signature of its own, or no earlier session of that work)."""
    if not card["signatures"] or not sessions:
        return None
    tally = {"with": [0, 0], "without": [0, 0]}
    runs: set[str] = set()
    for session in sessions:
        runs.add(session["run"])
        start = session["start"]
        arm = "with" if start is not None else "without"
        tally[arm][1] += 1
        tally[arm][0] += any(
            _own_pit(card, pit, shared)
            for pit in session["pits"]
            if start is None or (pit["at"] or 0) > start + RECALL_GRACE
        )
    return {"runs": len(runs), **tally}


def _pit_at(pits: list[Mapping[str, Any]], at: float) -> Mapping[str, Any] | None:
    """The pit that was open at a moment."""
    for pit in reversed(pits):
        if (pit["at"] or 0) <= at and (pit.get("recovered") is None or pit["recovered"] >= at):
            return pit
    return None


def _came_back(pit: Mapping[str, Any], session_pits: list[Mapping[str, Any]]) -> bool:
    """Whether the pit's own error failed again within RECUR_WINDOW of the agent getting out of it."""
    signatures = set(pit["signatures"])
    return bool(signatures) and any(
        signatures & set(later["signatures"])
        and (later["at"] or 0) <= pit["recovered"] + RECUR_WINDOW
        for later in session_pits
        if (later["at"] or 0) > (pit["at"] or 0)
    )


def _timeline(exposures, sessions, cards, notes, pits, shared: set[str]) -> list[dict[str, Any]]:
    """Everything that moved between the run and the memory, in time order; ``benefit`` marks what is evidence."""
    events: list[dict[str, Any]] = []
    for item in exposures:
        session = sessions[item["session_id"]]
        card = cards.get(item["record_ref"]) or {}
        event: dict[str, Any] = {
            "at": item["at"],
            "kind": item["kind"],
            "trigger": item["trigger"],
            "node": session["node"],
            "verifier": session["verifier"],
            "card": card.get("title") or item["record_ref"],
            "record_ref": item["record_ref"],
            "benefit": "neutral",
        }
        if item["trigger"] == "after_failure":
            later = pits.get(item["session_id"], [])
            pit = _pit_at(later, item["at"] or 0)
            event["command"] = pit["commands"][0] if pit and pit["commands"] else None
            if item["kind"] == "pushed":
                # a recall helped when it was this card's pit (a card with signatures is matched by one only it
                # claims), the agent got out of it and the same error did not come straight back
                out = pit.get("recovered") if pit else None
                # no pit at that moment (its record has not arrived, or this session's cannot be read): nothing
                # to match the card against and no way out to time, so the recall is told as neither help nor harm
                on_target = bool(pit and _identifying(card, shared) & set(pit["signatures"]))
                event.update(
                    kind="recall",
                    recovered_in=round(out - pit["at"]) if out else None,
                    benefit="positive"
                    if out and on_target and not _came_back(pit, later)
                    else "neutral",
                )
        events.append(event)
    for note in notes:
        title = note["title"] or note["record_ref"]
        common = {"node": note["node"], "note": title, "record_ref": note["record_ref"]}
        events.append({"at": note["at"], "kind": "note", "benefit": "neutral", **common})
        if note["uploaded_at"]:
            events.append(
                {
                    "at": note["uploaded_at"],
                    "kind": "uploaded",
                    "benefit": "neutral",
                    **common,
                }
            )
        if note["published_at"]:
            events.append(
                {
                    "at": note["published_at"],
                    "kind": "published",
                    "benefit": "positive",
                    **common,
                }
            )
    for card in cards.values():
        for reason in card["reasons"]:
            if reason["kind"] == "pit_without":
                events.append(
                    {
                        "at": reason.get("at"),
                        "kind": "pit_without",
                        "node": reason["node"],
                        "verifier": reason["verifier"],
                        "card": card["title"] or card["record_ref"],
                        "record_ref": card["record_ref"],
                        "minutes": reason.get("minutes", 0),
                        "failed_attempt": reason["failed_attempt"],
                        "command": reason.get("command"),
                        "benefit": "positive",
                    }
                )
    events.sort(key=lambda item: (item["at"] is None, item["at"] or 0))
    return events


def _duration(minutes: float) -> str:
    """Minutes as people read them: 42 分钟, 3 小时 12 分, 2 天 1 小时."""
    minutes = round(minutes)
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 小时" if hours else f"{days} 天"


NOTE_KEYS = (
    "record_ref",
    "title",
    "kind",
    "node",
    "content",
    "at",
    "state",
    "uploaded_at",
    "memory_id",
    "in_library",
    "recalled",
    "release",
    "published_at",
)


def merge_identities(
    local_cards: Mapping[str, Mapping[str, Any]],
    outbox: Mapping[str, Mapping[str, Any]],
    library: Mapping[str, Mapping[str, Any]],
) -> dict[str, str]:
    """The canonical record_ref of each local record: ``rr_<memory_id>`` for a note that was published as a card of
    the Release (its uploaded draft cites evidence the card cites too), its own ``lr_…`` otherwise. One piece of
    knowledge then has one name in a view, whatever the Runtime called it when it showed it."""
    alias = {}
    for record in local_cards:
        cited = set((outbox.get(record) or {}).get("raw_refs") or [])
        alias[record] = next(
            (
                "rr_" + memory_id
                for memory_id, card in library.items()
                if cited & set(card["evidence_refs"])
            ),
            record,
        )
    return alias


def _known_cards(
    library: Mapping[str, Mapping[str, Any]],
    local_cards: Mapping[str, Mapping[str, Any]],
    alias: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Every card the run may have met, by canonical record_ref: the Release's cards and the Runtime's local records,
    with the title, the summary and the signatures of all that is that card. A card of the Release keeps its own
    title and takes the signatures of the notes published as it; a note that is no card keeps its own name."""
    known = {
        "rr_" + memory_id: {
            "title": card["title"],
            "summary": card["summary"],
            "signatures": list(card["signatures"]),
        }
        for memory_id, card in library.items()
    }
    for record, card in local_cards.items():
        ref = alias.get(record, record)
        entry = known.get(ref)
        if entry is None:  # a note that is no card of the Release keeps its own name
            entry = known[ref] = {
                "title": card["title"],
                "summary": card["summary"],
                "signatures": [],
            }
        entry["signatures"] = sorted(set(entry["signatures"]) | set(card["signatures"]))
    return known


def build(
    run: Mapping[str, Any],
    memory: Mapping[str, Any],
    outbox: Mapping[str, Mapping[str, Any]],
    release: Release | None,
    earlier: Mapping[str, list[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """The backflow view of one run from what was read; pure, so it can be tested on fixtures. ``earlier`` is what
    ``read_history`` found about the runs before this one, by canonical record."""
    sessions = run["sessions"]
    library = release.cards if release else {}
    shared = release.shared if release else set()
    local_cards = memory.get("local_cards") or {}  # what the Runtime keeps from its own records
    # identity: a note published as a card is that card, under the card's name
    alias = merge_identities(local_cards, outbox, library)
    knowledge = _known_cards(library, local_cards, alias)
    exposures = [
        {**item, "record_ref": alias.get(item["record_ref"], item["record_ref"])}
        for item in memory["exposures"]
        if item["session_id"] in sessions
    ]
    pits = {sid: items for sid, items in memory["pits"].items() if sid in sessions}
    calls = {sid: items for sid, items in memory.get("calls", {}).items() if sid in sessions}

    # the notes the run's sessions took, and where each stands on its way into the library
    notes = []
    for note in memory["notes"]:
        draft = outbox.get(note["record_ref"]) or {}
        ref = alias.get(note["record_ref"], note["record_ref"])
        memory_id = ref[len("rr_") :] if ref.startswith("rr_") else None
        notes.append(
            {
                **note,
                "state": draft.get("state", "not_uploaded"),
                "uploaded_at": draft.get("at"),
                "memory_id": memory_id,
                "in_library": memory_id is not None,
                "recalled": 0,
            }
        )
    notes.sort(key=lambda item: item["at"] or 0)
    written: dict[str, dict[str, Any]] = {}
    for note in notes:
        first = (
            release.first_seen.get(note["memory_id"]) if (release and note["memory_id"]) else None
        )
        note["release"] = first[0] if first else None
        note["published_at"] = first[1] if first else None
        if note["in_library"]:
            written["rr_" + note["memory_id"]] = note

    def new_card(record_ref: str) -> dict[str, Any]:
        """A card as first met in the run."""
        return {
            "record_ref": record_ref,
            "sessions": defaultdict(set),
            "shown_at": {},
            "pushed_at": {},
            "recall_at": {},  # when an after-failure recall first brought the card into the session
            "sent_nodes": set(),
            "pushed": Counter(),
            "withheld": Counter(),
            "after_failure": Counter(),
        }

    cards: dict[str, dict[str, Any]] = {}
    pushed: Counter = Counter()
    withheld: Counter = Counter()
    after_failure: Counter = Counter()
    for item in exposures:
        session = sessions[item["session_id"]]
        card = cards.setdefault(item["record_ref"], new_card(item["record_ref"]))
        sid = item["session_id"]
        at = item["at"] or 0
        who = "verifier" if session["verifier"] else "executor"
        card["sessions"][sid].add(item["kind"])
        card["shown_at"][sid] = min(at, card["shown_at"].get(sid, at))
        (pushed if item["kind"] == "pushed" else withheld)[who] += 1
        if item["kind"] == "pushed":  # whenever and however it reached the session
            card["pushed_at"][sid] = min(at, card["pushed_at"].get(sid, at))
            card["sent_nodes"].add(session["node"])
            if item["trigger"] == "after_failure":
                card["recall_at"][sid] = min(at, card["recall_at"].get(sid, at))
        if item["trigger"] == "after_failure":
            card["after_failure"][item["kind"]] += 1
            after_failure[item["kind"]] += 1
        else:
            card[item["kind"]][who] += 1
    # a card written here counts even when the run did not show it again
    for ref in written:
        cards.setdefault(ref, new_card(ref))
    # a card whose own pit occurred in a session it was never offered: the session met it without it, so the card
    # is in the view with no push and no withholding to its name, saying that its pit came N times and it was
    # not there once
    for ref, met in _met_by_pit(knowledge, pits, shared).items():
        card = cards.setdefault(ref, new_card(ref))
        for sid in met:
            card["sessions"].setdefault(sid, set())
    for record_ref, card in cards.items():
        memory_id = record_ref[len("rr_") :] if record_ref.startswith("rr_") else None
        released = library.get(memory_id) if memory_id else None
        known = knowledge.get(record_ref) or {}
        card["memory_id"] = memory_id
        card["title"] = known.get("title") or record_ref
        card["summary"] = known.get("summary") or ""
        card["body"] = (released or {}).get("body") or {}
        card["ledger"] = ((released or {}).get("trial") or {}).get("outcome")
        card["signatures"] = known.get("signatures") or []
        card["generic"] = set((released or {}).get("generic") or [])
        origin = written.get(record_ref)
        card["origin"] = (
            {"kind": "this_run", "node": origin["node"], "at": origin["at"]} if origin else None
        )
        card["sessions"] = {sid: set(arms) for sid, arms in card["sessions"].items()}
        card["met"] = len(
            card["sessions"]
        )  # sessions it was shown to, held from, or in which its own pit came
        _judge_card(card, sessions, pits, calls, shared)
        card["uses"] = _card_uses(card, run["run_id"], exposures, sessions, pits, shared)
        card["earlier"] = _earlier(card, (earlier or {}).get(record_ref) or [], shared)
        card["evidence"] = _evidence(card)
        for key in ("pushed", "withheld", "after_failure"):
            card[key] = dict(card[key])
        card["sent_nodes"] = sorted(card["sent_nodes"])
        for key in ("sessions", "shown_at", "pushed_at", "recall_at"):
            card.pop(key, None)
    for note in notes:  # this note, or the card it became, shown again later in the run
        ref = "rr_" + note["memory_id"] if note["in_library"] else note["record_ref"]
        note["recalled"] = sum(
            1
            for item in exposures
            if item["record_ref"] == ref
            and item["kind"] == "pushed"
            and (item["at"] or 0) >= (note["at"] or 0)
        )
    timeline = _timeline(exposures, sessions, cards, notes, pits, shared)
    for card in cards.values():
        for key in ("signatures", "generic", "reasons", "reached_open", "cost_without"):
            card.pop(key)
    # the node attempts the verifier refused, newest first; the ones stopped before it judged are not refused
    refused = sorted(
        (
            {key: value for key, value in item.items() if key != "stopped"}
            for item in memory.get("failures") or []
            if not item["stopped"]
        ),
        key=lambda item: item["at"] or 0,
        reverse=True,
    )
    return {
        "run_id": run["run_id"],
        "status": run["status"],
        "started": run["started"],
        "ended": run["ended"],
        "refused_attempts": refused,
        "counters": {
            "pushed": dict(pushed),
            "withheld": dict(withheld),
            "after_failure_pushed": after_failure["pushed"],
            "after_failure_withheld": after_failure["withheld"],
        },
        "cards": sorted(
            cards.values(),
            key=lambda item: (
                BENEFIT_ORDER.get(item["benefit"], 9),
                -len(item["history"]),
                item["title"],
            ),
        ),
        "notes": [{key: note[key] for key in NOTE_KEYS} for note in notes],
        "timeline": timeline,
        "sources": {
            "release": release.id if release else None,
            "release_at": release.at if release else None,
        },
        "built_at": time.time(),
    }


def backflow(
    run_id: str,
    console_db: sqlite3.Connection | None,
    runtime_root: Path | None,
    other_logs: Iterable[Path] = (),
    own_log: Path | None = None,
) -> dict[str, Any]:
    """The backflow view of one run, read from the console's event log and the Runtime's files; ``errors`` names what
    could not be read. ``other_logs`` are other consoles' event logs: with several consoles on one memory service,
    the runs before this one are spread over them; ``own_log`` is this console's own, skipped among them.
    ``error`` alone, with no view, when the run cannot be read at all."""
    if console_db is None:
        return {"run_id": run_id, "error": "the console's event log is unreadable"}
    run = read_run(console_db, run_id)
    if run is None:
        return {"run_id": run_id, "error": "run not found"}
    errors: dict[str, str] = {}
    memory: dict[str, Any] = {
        "exposures": [],
        "local_cards": {},
        "pits": {},
        "notes": [],
        "handles": {},
    }
    earlier: dict[str, list[dict[str, Any]]] = {}
    outbox: dict[str, dict[str, Any]] = {}
    release = None
    history_logs = 0
    if runtime_root is None:
        errors["runtime"] = (
            "the plugin has no endpoint: the Runtime's store, outbox and Release were not read"
        )
    else:
        store = open_read_only(runtime_root / "crowdmemory" / "local-memory.sqlite3")
        if store is None:
            errors["store"] = "Runtime store unreadable"
        else:
            try:
                memory = read_memory(store, run)
            except sqlite3.Error as exc:
                errors["store"] = f"Runtime store unreadable: {type(exc).__name__}"
        release = load_release(runtime_root)
        if release.error:
            errors["release"] = release.error
        try:
            outbox = read_outbox(
                runtime_root,
                [note["record_ref"] for note in memory["notes"]] + list(memory["local_cards"]),
            )
        except OSError as exc:
            errors["outbox"] = f"unreadable: {type(exc).__name__}"
        if store is not None:
            # the runs before are compared on the cards' canonical names
            alias = merge_identities(memory["local_cards"], outbox, release.cards)
            shown = [
                {**item, "record_ref": alias.get(item["record_ref"], item["record_ref"])}
                for item in memory["exposures"]
            ]
            try:
                wanted = _wanted(shown, run["sessions"])
                earlier = read_history(console_db, store, run_id, wanted)
                history_logs = 1
                added, read, unreadable = read_history_elsewhere(
                    other_logs, store, run["started"], wanted, own_log
                )
                history_logs += read
                for record, rows in added.items():
                    earlier.setdefault(record, []).extend(rows)
                if unreadable:
                    errors["history"] = (
                        f"{len(unreadable)} other event logs unreadable: "
                        + ", ".join(unreadable)[:300]
                    )
            except sqlite3.Error as exc:
                errors["history"] = f"earlier runs unreadable: {type(exc).__name__}"
            finally:
                store.close()
    memory["calls"] = read_calls(console_db, run_id)
    memory["failures"] = read_failures(console_db, run)
    view = build(run, memory, outbox, release, earlier)
    view["errors"] = errors
    view["sources"]["history_logs"] = (
        history_logs  # how many consoles' event logs the comparison read
    )
    return view


# ---- every run: the cards folded over all of them -----------------------------------------------------------

CARDS_TTL = 60  # seconds the folded view is kept before it is read again

USES_KEPT = 200  # the most recent pushes of a card the folded view keeps

CARD_KEYS = (
    "record_ref",
    "memory_id",
    "title",
    "runs",
    "sessions",
    "pushed",
    "withheld",
    "after_failure",
    "pits",
    "cost",
    "followed",
    "from_start",
    "self_repair",
    "with_card",
    "truncated",
    "uses",
    "benefits",
    "sent_nodes",
)
BENEFITS = ("positive", "negative", "mixed", "neutral")


def fold_cards(views: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The cards of every run in one view: what each card met (the sessions it was shown to, held from, or in which
    its own pit came), what its own pit cost in the sessions it reached and in those it was held from, how long the
    agent took in the pits it met without the card and in those it met with it, every push of the card, and how many runs judged it positive,
    negative, both or neither. Pure, so it can be tested on views alone."""
    cards: dict[str, dict[str, Any]] = {}
    counters: dict[str, Counter] = {key: Counter() for key in ("pushed", "withheld")}
    after_failure: Counter = Counter()
    runs: list[dict[str, Any]] = []
    sources: dict[str, Any] = {}
    errors: dict[str, dict[str, str]] = {}
    for view in views:
        run_id = str(view.get("run_id") or "")
        runs.append(
            {
                "run_id": run_id,
                "status": view.get("status"),
                "started": view.get("started"),
                "ended": view.get("ended"),
            }
        )
        if view.get("errors"):
            errors[run_id] = dict(view["errors"])
        if view.get("sources"):
            sources.update(view["sources"])
        for key in counters:
            counters[key].update(view.get("counters", {}).get(key) or {})
        after_failure["pushed"] += (view.get("counters") or {}).get("after_failure_pushed") or 0
        after_failure["withheld"] += (view.get("counters") or {}).get("after_failure_withheld") or 0
        for card in view.get("cards") or []:
            folded = cards.setdefault(
                card["record_ref"],
                {
                    "record_ref": card["record_ref"],
                    "memory_id": card.get("memory_id"),
                    "title": card.get("title") or card["record_ref"],
                    "runs": 0,
                    "sessions": 0,
                    "pushed": Counter(),
                    "withheld": Counter(),
                    "after_failure": Counter(),
                    "pits": {arm: [0, 0] for arm in ("pushed", "withheld")},
                    "cost": {"pushed": 0, "withheld": 0},
                    "followed": {arm: [0, 0] for arm in ("pushed", "withheld")},
                    "from_start": [0, 0],
                    "self_repair": {"pits": 0, "minutes": 0},
                    "with_card": {"pits": 0, "minutes": 0},
                    "truncated": {"pits": 0, "minutes": 0},
                    "uses": [],
                    "benefits": dict.fromkeys(BENEFITS, 0),
                    "sent_nodes": set(),
                },
            )
            folded["runs"] += 1
            folded["sessions"] += card["met"]
            for key in ("self_repair", "with_card", "truncated"):
                for slot in ("pits", "minutes"):
                    folded[key][slot] += (card.get(key) or {}).get(slot) or 0
            folded["uses"].extend(card.get("uses") or [])
            for key in ("pushed", "withheld", "after_failure"):
                folded[key].update(card.get(key) or {})
            for arm in ("pushed", "withheld"):
                for slot in (0, 1):
                    folded["pits"][arm][slot] += card["pits"][arm][slot]
                    folded["followed"][arm][slot] += card["followed"][arm][slot]
                folded["cost"][arm] += card["cost"][arm]
            for slot in (0, 1):
                folded["from_start"][slot] += card["from_start"][slot]
            benefit = card.get("benefit") or "neutral"
            folded["benefits"][benefit if benefit in BENEFITS else "neutral"] += 1
            folded["sent_nodes"].update(card.get("sent_nodes") or [])
    listed = []
    for folded in cards.values():
        # rounded once at the end: the tenths of many runs add up to more digits than there are
        for key in ("self_repair", "with_card", "truncated"):
            folded[key]["minutes"] = round(folded[key]["minutes"], 1)
        folded["uses"] = sorted(folded["uses"], key=lambda use: -(use["at"] or 0))[:USES_KEPT]
        item = {
            key: folded[key]
            for key in CARD_KEYS
            if key not in ("pushed", "withheld", "after_failure")
        }
        for key in ("pushed", "withheld", "after_failure"):
            item[key] = dict(folded[key])
        item["sent_nodes"] = sorted(folded["sent_nodes"])
        listed.append(item)
    listed.sort(
        key=lambda item: (
            BENEFIT_ORDER.get(_benefit_over_runs(item["benefits"]), 9),
            -item["sessions"],
            item["title"],
        )
    )
    return {
        "runs": runs,
        "counters": {key: dict(value) for key, value in counters.items()}
        | {
            "after_failure_pushed": after_failure["pushed"],
            "after_failure_withheld": after_failure["withheld"],
        },
        "totals": {
            "cards": len(listed),
            "pits": {
                arm: [
                    sum(item["pits"][arm][0] for item in listed),
                    sum(item["pits"][arm][1] for item in listed),
                ]
                for arm in ("pushed", "withheld")
            },
            "cost": {
                arm: sum(item["cost"][arm] for item in listed) for arm in ("pushed", "withheld")
            },
            "benefits": {
                label: sum(item["benefits"][label] for item in listed) for label in BENEFITS
            },
        },
        "cards": listed,
        "sources": sources,
        "errors": errors,
        "built_at": time.time(),
    }


def _benefit_over_runs(benefits: Mapping[str, int]) -> str:
    """One label for a card judged over several runs: what it was judged most often; neutral last, ties to the
    worse side."""
    return max(
        BENEFITS,
        key=lambda label: (benefits.get(label, 0), label != "neutral", -BENEFIT_ORDER[label]),
    )


def backflow_cards(
    console_db: sqlite3.Connection | None, runtime_root: Path | None
) -> dict[str, Any]:
    """The cards over every run the console's event log knows; ``error`` alone when the log cannot be read."""
    if console_db is None:
        return {"error": "the console's event log is unreadable"}
    try:
        run_ids = [
            str(row[0]) for row in console_db.execute("SELECT run_id FROM runs ORDER BY created_at")
        ]
    except sqlite3.Error as exc:
        return {"error": f"the console's event log is unreadable: {type(exc).__name__}"}
    views = []
    for run_id in run_ids:
        view = backflow(run_id, console_db, runtime_root)
        if "error" not in view:  # a run the log no longer has: nothing of it to fold
            views.append(view)
    return fold_cards(views)
