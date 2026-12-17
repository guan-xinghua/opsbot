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


def _minutes(start: float | None, end: float | None) -> float:
    """Whole minutes between two moments, never negative; 0 when either is missing."""
    if start is None or end is None:
        return 0.0
    return max(0.0, round((end - start) / 60))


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
            if entry.get("name") == "bash":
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
        pit["minutes"] = _minutes(pit["at"], end)
        pit["signatures"] = sorted(pit["signatures"])
    return session_pits


def read_memory(db: sqlite3.Connection, run: Mapping[str, Any]) -> dict[str, Any]:
    """What the Runtime keeps about the run's sessions: which memory session is which, what was shown, what failed,
    which pits followed and how long each lasted, and the notes the run's sessions took."""
    known = run["sessions"]
    handles: dict[str, str] = {}
    ended: dict[
        str, float | None
    ] = {}  # by console session: when it ended, None while a part of it is open
    for handle, ref, ended_at in db.execute(
        "SELECT session_handle, session_ref, ended_at FROM sessions"
    ):
        sid = str(ref).split("#")[0]
        if sid in known:
            handles[handle] = sid  # a session the Runtime took again has a handle a piece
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
    for created, kind, handle, record, payload in db.execute(
        "SELECT created_at, exposure_kind, session_handle, record_ref, payload_json FROM receipts "
        "WHERE kind = 'view_exposure' AND created_at >= ?",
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
            }
        )
    results: dict[str, list[tuple[float | None, Mapping[str, Any]]]] = defaultdict(list)
    for handle, payload, created in db.execute(
        "SELECT session_handle, event_json, created_at FROM evidence_events WHERE kind = 'result' "
        "AND created_at >= ? ORDER BY seq",
        (day,),
    ):
        if handle in handles:
            results[handles[handle]].append((to_epoch(created), json.loads(payload or "{}")))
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
    return {
        "exposures": sorted(exposures, key=lambda item: item["at"] or 0),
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
        for handle, payload, created in store.execute(
            "SELECT session_handle, event_json, created_at FROM evidence_events "
            f"WHERE kind = 'result' AND session_handle IN ({marks})",
            tuple(part),
        ):
            results[session_of[handle]].append((to_epoch(created), json.loads(payload or "{}")))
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


def read_outbox(runtime_root: Path, note_refs: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Where each of the run's notes stands on its way to the centre: sent, still on its way, or quarantined."""
    wanted = set(note_refs)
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
            if record in wanted and record not in found:
                found[record] = {
                    "state": "quarantined"
                    if state == "quarantine"
                    else "uploaded"
                    if state == "sent"
                    else "uploading",
                    "at": path.stat().st_mtime,
                    "raw_refs": [str(ref) for ref in draft.get("raw_refs") or []],
                    "topic_key": str(draft.get("topic_key") or ""),
                }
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
    return set(card["signatures"]) - shared - set(card["generic"])


def _own_pit(card: Mapping[str, Any], pit: Mapping[str, Any], shared: set[str]) -> bool:
    """Whether one pit is the one the card is about: a signature that names this card alone was among the pit's."""
    return bool(_identifying(card, shared) & set(pit["signatures"]))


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
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """A session's pits in two: those met before the card reached the session (all of them when it never did), and
    those met after it was delivered."""
    if delivered is None:
        return list(session_pits), []
    return (
        [pit for pit in session_pits if (pit["at"] or 0) <= delivered + RECALL_GRACE],
        [pit for pit in session_pits if (pit["at"] or 0) > delivered + RECALL_GRACE],
    )


def _judge_card(card: dict[str, Any], sessions, pits, calls, shared: set[str]) -> None:
    """Fill in what happened to one card in the run and whether the evidence says it helped, hurt, both or neither.

    A hit is the card's own pit: a signature only this card claims was among a failed command's. A pit met before the
    card reached the session is evidence for the card, whether it was withheld there or an after-failure recall
    brought it in on the strength of that very pit; one met after the card was delivered (at the session's start, or
    by such a recall) is evidence against it. A failed node attempt is charged to a withheld card only for the card's
    own pit in it — a node fails for many reasons, and every card withheld from that attempt would otherwise share
    the blame."""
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
    reasons: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    for sid, arms in card["sessions"].items():
        session = sessions[sid]
        arm = "pushed" if "pushed" in arms else "withheld"
        delivered = card["pushed_at"].get(sid)
        met, after = _split_pits(pits.get(sid, []), delivered)
        hits = {
            key: [pit for pit in group if _own_pit(card, pit, shared)]
            for key, group in (("withheld", met), ("pushed", after))
        }
        judged = bool(card["signatures"]) and bool(met or after)
        for key, group in (("withheld", met), ("pushed", after)):
            if card["signatures"] and group:
                own[key][1] += 1
                own[key][0] += bool(hits[key])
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
                    "own_pit": bool(hits["withheld"] or hits["pushed"]) if judged else None,
                    "followed": None if verdict is None else verdict == "followed",
                }
            )
        if verdict is not None:
            followed[arm][1] += 1
            followed[arm][0] += verdict == "followed"
        if delivered is not None and card["recall_at"].get(sid) != delivered:
            from_start[1] += 1
            from_start[0] += bool(hits["pushed"])
        if hits["pushed"]:
            cost["pushed"] += sum(pit["minutes"] for pit in hits["pushed"])
        if not hits["withheld"]:
            continue
        first, last = hits["withheld"][0], hits["withheld"][-1]
        failed = not session["verifier"] and session["attempt_status"] == "failed"
        # the attempt ended still in the card's pit: nothing after the pit got the node through
        stuck = failed and session["attempt_ended"] is not None and last.get("recovered") is None
        minutes = (
            _minutes(last["at"], session["attempt_ended"])
            if stuck
            else sum(pit["minutes"] for pit in hits["withheld"])
        )
        cost["withheld"] += minutes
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
    card["followed"] = followed
    card["from_start"] = from_start
    card["reasons"] = sorted(reasons, key=lambda reason: -(reason.get("minutes") or 0))
    card["history"] = history
    card["benefit"] = _benefit(card)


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
    lines = []
    for arm, name in (("withheld", "未下发的"), ("pushed", "已下发的")):
        if own[arm][0]:
            lost = f"，耗时 {_duration(cost[arm])}" if cost[arm] else ""
            lines.append(
                f"{name} {own[arm][1]} 个会话中 {own[arm][0]} 个出现对应故障{lost}"
                + ("（上限）" if arm == "withheld" and lost else "")
            )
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
                on_target = bool(_identifying(card, shared) & set(pit["signatures"]))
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


def build(
    run: Mapping[str, Any],
    memory: Mapping[str, Any],
    outbox: Mapping[str, Mapping[str, Any]],
    release: Release | None,
    earlier: Mapping[str, list[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """The backflow view of one run from what was read; pure, so it can be tested on fixtures. ``earlier`` is what
    ``read_history`` found about the runs before this one, by record."""
    sessions = run["sessions"]
    exposures = [item for item in memory["exposures"] if item["session_id"] in sessions]
    pits = {sid: items for sid, items in memory["pits"].items() if sid in sessions}
    calls = {sid: items for sid, items in memory.get("calls", {}).items() if sid in sessions}
    library = release.cards if release else {}
    shared = release.shared if release else set()

    # the notes the run's sessions took, and where each stands on its way into the library
    notes = []
    for note in memory["notes"]:
        draft = outbox.get(note["record_ref"]) or {}
        memory_id = next(
            (
                candidate
                for candidate, card in library.items()
                if draft.get("raw_refs") and set(draft["raw_refs"]) & set(card["evidence_refs"])
            ),
            None,
        )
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
        """A card as first met in the run's exposures."""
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
    for record_ref, card in cards.items():
        memory_id = record_ref[len("rr_") :] if record_ref.startswith("rr_") else None
        released = library.get(memory_id) if memory_id else None
        card["memory_id"] = memory_id
        card["title"] = (released or {}).get("title") or record_ref
        card["summary"] = (released or {}).get("summary") or ""
        card["body"] = (released or {}).get("body") or {}
        card["ledger"] = ((released or {}).get("trial") or {}).get("outcome")
        card["signatures"] = (released or {}).get("signatures") or []
        card["generic"] = set((released or {}).get("generic") or [])
        origin = written.get(record_ref)
        card["origin"] = (
            {"kind": "this_run", "node": origin["node"], "at": origin["at"]} if origin else None
        )
        card["sessions"] = {sid: set(arms) for sid, arms in card["sessions"].items()}
        _judge_card(card, sessions, pits, calls, shared)
        card["earlier"] = _earlier(card, (earlier or {}).get(record_ref) or [], shared)
        card["evidence"] = _evidence(card)
        for key in ("pushed", "withheld", "after_failure"):
            card[key] = dict(card[key])
        card["sent_nodes"] = sorted(card["sent_nodes"])
        for key in ("sessions", "shown_at", "pushed_at", "recall_at", "from_start"):
            card.pop(key, None)
    for note in notes:  # the card this note became, shown again later in the run
        ref = "rr_" + note["memory_id"] if note["in_library"] else None
        note["recalled"] = (
            sum(
                1
                for item in exposures
                if item["record_ref"] == ref
                and item["kind"] == "pushed"
                and (item["at"] or 0) >= (note["at"] or 0)
            )
            if ref
            else 0
        )
    timeline = _timeline(exposures, sessions, cards, notes, pits, shared)
    for card in cards.values():
        for key in ("signatures", "generic", "reasons"):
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
    memory: dict[str, Any] = {"exposures": [], "pits": {}, "notes": [], "handles": {}}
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
            try:
                wanted = _wanted(memory["exposures"], run["sessions"])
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
        try:
            outbox = read_outbox(runtime_root, [note["record_ref"] for note in memory["notes"]])
        except OSError as exc:
            errors["outbox"] = f"unreadable: {type(exc).__name__}"
        release = load_release(runtime_root)
        if release.error:
            errors["release"] = release.error
    memory["calls"] = read_calls(console_db, run_id)
    memory["failures"] = read_failures(console_db, run)
    view = build(run, memory, outbox, release, earlier)
    view["errors"] = errors
    view["sources"]["history_logs"] = (
        history_logs  # how many consoles' event logs the comparison read
    )
    return view
