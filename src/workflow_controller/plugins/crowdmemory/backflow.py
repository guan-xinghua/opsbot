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
Runtime's outbox (the notes that were uploaded) and the Release the Runtime has activated (the cards, their
signatures, their trial state). Read-only throughout; a source that cannot be read is reported, not fatal.
"""

from __future__ import annotations

import datetime as dt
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
            "attempt_minutes": 0.0,
            "attempt_ended": None,
            "superseded": False,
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
    newest: dict[str, int] = {}  # the latest attempt each node reached
    for node, number in attempts:
        newest[node] = max(number, newest.get(node, 0))
    for attempt in attempts.values():
        attempt.pop("resumed")
        attempt["minutes"] = _minutes(attempt["started"], attempt["ended"])
        attempt["superseded"] = attempt["attempt"] < newest[attempt["node"]]
        session = sessions.get(str(attempt["session_id"]))
        if session is not None:
            session["attempt"] = attempt["attempt"]
            session["attempt_status"] = attempt["status"]
            session["attempt_minutes"] = attempt["minutes"]
            session["attempt_ended"] = attempt["ended"]
            session["superseded"] = attempt["superseded"]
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
    pits: dict[str, list[dict[str, Any]]] = {}
    for sid, events in results.items():
        events.sort(key=lambda item: item[0] or 0)  # the parts of one session, in time order
        open_pit = None
        session_pits = []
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
                    open_pit["commands"].append(
                        " ".join(str(event.get("command") or "").split())[:160]
                    )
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
            end = pit.get("recovered") or ended.get(sid) or last_result
            pit["minutes"] = _minutes(pit["at"], end)
            pit["signatures"] = sorted(pit["signatures"])
        pits[sid] = session_pits
    notes_of_run = []
    for record_ref, title, summary, kind, origin_ref, created, topic in db.execute(
        "SELECT record_ref, title, summary, type, origin_session_ref, created_at, topic_key FROM records"
    ):
        sid = str(origin_ref or "").split("#")[0]
        if sid in known:
            notes_of_run.append(
                {
                    "record_ref": record_ref,
                    "title": title or "",
                    "summary": summary or "",
                    "kind": kind,
                    "topic_key": topic,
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


def read_session_outcomes(db: sqlite3.Connection, memory: Mapping[str, Any]) -> dict[str, str]:
    """How the Runtime sealed each of the run's sessions: complete, block, stale_recovered, …"""
    if not memory["handles"]:
        return {}
    marks = ",".join("?" * len(memory["handles"]))
    statuses = {}
    for handle, status in db.execute(
        f"SELECT session_handle, domain_status FROM sessions WHERE session_handle IN ({marks})",
        tuple(memory["handles"]),
    ):
        statuses[memory["handles"][handle]] = str(status or "")
    return statuses


# ---- the Runtime's outbox and the Release ---------------------------------------------------------------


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
            self.cards[memory_id] = {
                "memory_id": memory_id,
                "version": entry.get("version"),
                "title": metadata.get("title") or "",
                "summary": metadata.get("summary") or "",
                "kind": metadata.get("kind") or content.get("kind") or "",
                "signatures": [
                    str(sig)
                    for sig in (applicability.get("observed") or {}).get("signatures") or []
                ],
                "evidence_refs": [str(ref) for ref in applicability.get("evidence_refs") or []],
                "trial": gate.get(memory_id),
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
# the same over all such cards of a run, on both sides, before the comparison is shown as a benefit
RUN_FOLLOW_MIN = {"pushed": 5, "withheld": 3}
TTK_RUN = re.compile(r"-m\s+ttk\s+(?:kernel|aclnn|geir|e2e|torch)\b")
TTK_INPUT = re.compile(r"(?:^|\s)(?:-i|--input)\s")
TTK_KERNEL = re.compile(r"-m\s+ttk\s+kernel\b")
BUILD = re.compile(r"(?:^|[;&|\s(])bash\s+(?:\S*/)?build\.sh")
INSTALL = re.compile(r"(?:^|[;&|\s(])bash\s+\S*custom_opp\S*\.run")
SOURCED = re.compile(r"(?:source|\.)\s+\S*set_env\.bash")
# Cards whose practice can be read off a session's shell commands, matched by memory id (the same across a card's
# versions); every other card is judged by its error signature only.
CARD_TTK_DEVICE = "problem-a03e89b014e7226a52bc091f31223140"
CARD_TTK_SOURCE = "problem-d0256df5b66e8266f5a37ca9f9acebd2"
CARD_PACKAGE_BUILD = "problem-caa9e02909f1cfbaac35d6547eafefd9"


def _ttk_run(command: str, mode: re.Pattern[str] = TTK_RUN) -> int | None:
    """Where in a command a TTK run on a case file starts; None when the command is not one."""
    run = mode.search(command)
    if run is None or not TTK_INPUT.search(command) or "--help" in command:
        return None
    return run.start()


def follows_ttk_device(calls: list[tuple[str, str]]) -> str | None:
    """Every TTK kernel run of the session names the platform and the logical device; None when it ran none."""
    runs = [command for command, _ in calls if _ttk_run(command, TTK_KERNEL) is not None]
    if not runs:
        return None
    return (
        "followed"
        if all("--plat" in command and "--devices" in command for command in runs)
        else "not_followed"
    )


def follows_ttk_source(calls: list[tuple[str, str]]) -> str | None:
    """The session's first TTK run loads the operator package first; None when it ran none."""
    for command, _ in calls:
        start = _ttk_run(command)
        if start is not None:
            return "followed" if SOURCED.search(command[:start]) else "not_followed"
    return None


def follows_package_build(calls: list[tuple[str, str]]) -> str | None:
    """build.sh names the SoC and the package's .run is installed with --force; None when the session did neither."""
    judged = False
    for command, _ in calls:
        if BUILD.search(command) and "grep" not in command[:60]:
            judged = True
            if "--soc" not in command:
                return "not_followed"
        if INSTALL.search(command) and "--force" not in command:
            return "not_followed"
    return "followed" if judged else None


FOLLOW_CHECKS = {
    CARD_TTK_DEVICE: follows_ttk_device,  # TTK kernel runs name --plat and --devices
    CARD_TTK_SOURCE: follows_ttk_source,  # the package is loaded before the first TTK run
    CARD_PACKAGE_BUILD: follows_package_build,  # build.sh --soc, the package's .run installed --force
}
EXECUTOR_ONLY = {CARD_PACKAGE_BUILD}  # a verifier runs a bare build.sh on purpose: it is checking


def _own_pit(card: Mapping[str, Any], pit: Mapping[str, Any], shared: set[str]) -> bool:
    """Whether one pit is the one the card is about: a signature only this card claims was among the pit's."""
    return bool(set(card["signatures"]) - shared & set(pit["signatures"]))


def _follows(
    card: Mapping[str, Any], session: Mapping[str, Any], calls: list[tuple[str, str]]
) -> str | None:
    """followed, not_followed or None (nothing in the session to judge by) for a card with a follow check."""
    check = FOLLOW_CHECKS.get(card["memory_id"] or "")
    if check is None or (session["verifier"] and card["memory_id"] in EXECUTOR_ONLY):
        return None
    return check(calls)


def _judge_card(card: dict[str, Any], sessions, pits, calls, shared: set[str]) -> None:
    """Fill in what happened to one card in the run and whether the evidence says it helped, hurt, both or neither.

    A hit is the card's own pit: a signature only this card claims was among a failed command's. A hit is evidence
    against the card only when the card was there to prevent it (pushed before the pit) and for it only when the
    card was withheld: the pit that brought a card in through an after-failure recall is not evidence against it.
    A failed node attempt is charged to the card only for the card's own pit in it — a node fails for many reasons,
    and every card withheld from that attempt would otherwise share the blame."""
    own = {
        "pushed": [0, 0],
        "withheld": [0, 0],
    }  # [sessions with a hit, sessions that had a failure to judge by]
    followed = {
        "pushed": [0, 0],
        "withheld": [0, 0],
    }  # [sessions that did as the card says, sessions with a command to judge by]
    first_try = {
        "pushed": [0, 0],
        "withheld": [0, 0],
    }  # [executor sessions whose node passed at the first attempt, ended ones]
    cost = {"pushed": 0.0, "withheld": 0.0}  # minutes lost to the card's own pit, by arm
    reasons: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    for sid, arms in card["sessions"].items():
        session = sessions[sid]
        arm = "pushed" if "pushed" in arms else "withheld"
        hits: list[Mapping[str, Any]] = []
        judged = False
        if card["signatures"]:
            pushed_at = card["pushed_at"].get(sid)
            candidates = [
                pit
                for pit in pits.get(sid, [])
                if arm == "withheld"
                or (pushed_at is not None and (pit["at"] or 0) > pushed_at + RECALL_GRACE)
            ]
            judged = bool(candidates)
            hits = [pit for pit in candidates if _own_pit(card, pit, shared)]
            if judged:
                own[arm][1] += 1
                own[arm][0] += bool(hits)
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
                    "at": card["shown_at"].get(sid),
                    "own_pit": bool(hits) if judged else None,
                    "followed": None if verdict is None else verdict == "followed",
                }
            )
        if verdict is not None:
            followed[arm][1] += 1
            followed[arm][0] += verdict == "followed"
        if (
            not session["verifier"]
            and session["attempt_status"] in ("passed", "failed")
            and not session[
                "superseded"
            ]  # an earlier attempt of a node that went on does not count again
        ):
            first_try[arm][1] += 1
            first_try[arm][0] += session["attempt"] == 1 and session["attempt_status"] == "passed"
        if not hits:
            continue
        if arm == "pushed":
            cost["pushed"] += sum(pit["minutes"] for pit in hits)
            continue
        failed = not session["verifier"] and session["attempt_status"] == "failed"
        # the attempt ended still in the card's pit: nothing after the pit got the node through
        stuck = (
            failed and session["attempt_ended"] is not None and hits[-1].get("recovered") is None
        )
        minutes = (
            _minutes(hits[-1]["at"], session["attempt_ended"])
            if stuck
            else sum(pit["minutes"] for pit in hits)
        )
        cost["withheld"] += minutes
        reasons.append(
            {
                "kind": "pit_without",
                "node": session["node"],
                "verifier": session["verifier"],
                "attempt": session["attempt"],
                "at": hits[0]["at"],
                "minutes": round(minutes),
                "failed_attempt": failed,
                "command": hits[0]["commands"][0] if hits[0]["commands"] else None,
            }
        )
    card["pits"] = own
    card["cost"] = {arm: round(minutes) for arm, minutes in cost.items()}
    card["first_try"] = first_try
    card["followed"] = followed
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

    For the card: its own pit in a session it was withheld from; the agent not doing as it says when withheld while
    every session it was pushed to did. Against it: the mirror image with the arms swapped. A card nothing can judge
    either way is neutral, however many times it was pushed."""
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
    """What there is to say about one card in this run, most telling first."""
    own, followed, cost = card["pits"], card["followed"], card["cost"]
    lines = []
    for arm, name in (("withheld", "卡被扣留的"), ("pushed", "推了的")):
        if own[arm][0]:
            lost = f"，这些坑花了 {_duration(cost[arm])}" if cost[arm] else ""
            lines.append(
                f"{name} {own[arm][1]} 个会话里 {own[arm][0]} 个踩了它讲的坑{lost}"
                + ("（上限）" if arm == "withheld" and lost else "")
            )
    for arm, name in (("withheld", "卡被扣留的"), ("pushed", "推了的")):
        missed = followed[arm][1] - followed[arm][0]
        if missed > 0:
            lines.append(f"{name} {followed[arm][1]} 个会话里 {missed} 个没照卡上的做法做")
        elif followed[arm][1]:
            lines.append(f"{name} {followed[arm][1]} 个会话都照做了")
    if card["origin"]:
        lines.append(f"这次运行在节点 {card['origin']['node']} 写的")
    return lines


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
                on_target = not card["signatures"] or bool(
                    set(card["signatures"]) - shared & set(pit["signatures"])
                )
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
                    "release": note["release"],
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
                        "attempt": reason.get("attempt"),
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


def _highlight(
    tone: str,
    kind: str,
    title: str,
    value: str | None,
    count: int,
    events: list[dict[str, Any]],
    detail: str,
    **extra: Any,
) -> dict[str, Any] | None:
    """One item of the benefits row; None when this run has nothing to show for it."""
    if value is None:
        return None
    return {
        "tone": tone,
        "kind": kind,
        "title": title,
        "value": value,
        "count": count,
        **extra,
        "events": events,
        "detail": detail,
    }


def _brief(events: list[Mapping[str, Any]], *keys: str) -> list[dict[str, Any]]:
    """The few fields of each event the benefits row lists."""
    return [{key: event.get(key) for key in keys} for event in events]


def _summary(
    exposures, sessions, cards, notes, pits, attempts, outcomes, timeline, failures, run_failed
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The highlights — what the memory did for the run and what it cost not to have it, each on evidence — and
    the plain counters."""
    without = sorted(
        (
            {**reason, "card": card["title"]}
            for card in cards.values()
            for reason in card["reasons"]
            if reason["kind"] == "pit_without"
        ),
        key=lambda reason: -(reason["minutes"] or 0),
    )
    recalls = [event for event in timeline if event["kind"] == "recall"]
    helped = [event for event in recalls if event["benefit"] == "positive"]
    withheld_recalls = [
        item
        for item in exposures
        if item["trigger"] == "after_failure" and item["kind"] == "withheld"
    ]
    harmful = [card for card in cards.values() if card["benefit"] in ("negative", "mixed")]
    not_followed = [
        (card, arm)
        for card in cards.values()
        for arm in ("withheld", "pushed")
        if card["followed"][arm][1] > card["followed"][arm][0]
    ]
    followed = _followed_counts(cards)
    (done, judged), (alone, unsupervised) = followed["pushed"], followed["withheld"]
    rejected = sorted(  # the node attempts the verifier refused, newest first
        (item for item in failures if not item["stopped"]),
        key=lambda item: item["at"] or 0,
        reverse=True,
    )
    library = [note for note in notes if note["in_library"]]
    by_state = Counter(note["state"] for note in notes)
    own_recalled = sum(note["recalled"] for note in notes)
    verifiers = [sid for sid, session in sessions.items() if session["verifier"]]
    sealed = [sid for sid in verifiers if outcomes.get(sid) in ("complete", "block")]
    clean = sum(1 for sid in sealed if outcomes[sid] == "complete")
    ended = [
        session
        for session in sessions.values()
        if not session["verifier"]
        and session["attempt_status"] in ("passed", "failed")
        and not session["superseded"]
    ]
    first = sum(
        1 for session in ended if session["attempt"] == 1 and session["attempt_status"] == "passed"
    )
    asked = [
        _highlight(
            "good",
            "saved",
            "没推卡时踩坑的代价",
            _cost(without) if without else None,
            len(without),
            without[:5],
            "卡被扣留的会话里踩了这张卡讲的坑（报错签名对得上）。代价是那些坑花的时间；那次节点尝试到结束都没从这个坑里出来时，是从踩坑到尝试结束的时间。这是上限：它假设推了就不会踩。",
        ),
        _highlight(
            # a benefit only when the sessions it was withheld from did as it says less often, and there are
            # enough of both to compare
            "good"
            if done
            and judged >= RUN_FOLLOW_MIN["pushed"]
            and unsupervised >= RUN_FOLLOW_MIN["withheld"]
            and done * unsupervised > alone * judged
            else "info",
            "followed",
            "推了卡，命令里照做的会话",
            f"{done}/{judged}" if done else None,
            done,
            [
                {
                    "card": card["title"],
                    "pushed": card["followed"]["pushed"],
                    "withheld": card["followed"]["withheld"],
                }
                for card in cards.values()
                if card["followed"]["pushed"][1] or card["followed"]["withheld"][1]
            ],
            f"做法能从命令里认出来的卡：推了的会话里照做的占比；扣留的会话没人提醒，自己照做的有 {alone}/{unsupervised}。"
            if unsupervised
            else "做法能从命令里认出来的卡：推了的会话里照做的占比；没有卡被扣留、又有命令可判的会话。",
            **({"withheld": f"{alone}/{unsupervised}"} if unsupervised else {}),
        ),
        _highlight(
            "good",
            "own_card_recalled",
            "这次运行写出的卡，当次又被推送",
            f"{own_recalled} 次" if own_recalled else None,
            own_recalled,
            _brief(
                [note for note in notes if note["recalled"]][:5],
                "node",
                "title",
                "recalled",
            ),
            "运行里写出的笔记进了卡库，又在同一次运行后面的节点被推送。",
        ),
        _highlight(
            "good",
            "recall_after_failure",
            "失败后命中卡，推了之后坑过去了",
            f"{len(helped)} 次" if helped else None,
            len(helped),
            _brief(helped[:5], "at", "node", "card", "command", "recovered_in"),
            f"命令失败后按报错签名匹配到卡并推送，之后命令恢复、{_duration(RECUR_WINDOW // 60)}内没有再踩同一个坑。推了没过去的 {len(recalls) - len(helped)} 次，命中被试验扣留的 {len(withheld_recalls)} 次。",
        ),
        _highlight(
            "good",
            "notes_in_library",
            "这次运行写回卡库的卡",
            f"{len(library)} 张" if library else None,
            len(library),
            _brief(library[:5], "node", "title"),
            f"运行里写了 {len(notes)} 篇笔记：进卡库 {len(library)}，已上传、卡库里还没有 {by_state['uploaded'] - len(library)}（核验中，或被中心的门拦下），上传中 {by_state['uploading']}，上传失败被搁置 {by_state['quarantined']}，还没上传 {by_state['not_uploaded']}。",
        ),
        _highlight(
            "bad",
            "failed_attempts",
            "这次运行失败，停在这些节点尝试上" if run_failed else "节点尝试失败",
            f"{len(rejected)} 次" if rejected else None,
            len(rejected),
            rejected[:6],
            "被复核否决的节点尝试，新的在前。摘录是复核结论里说哪一项没满足、原因在哪的几句，完整结论在会话页。被打断的尝试不计。",
        ),
        _highlight(
            "bad",
            "harm",
            "推了之后反而踩坑的卡",
            f"{len(harmful)} 张" if harmful else None,
            len(harmful),
            [
                {
                    "card": card["title"],
                    "pushed": card["pits"]["pushed"],
                    "withheld": card["pits"]["withheld"],
                }
                for card in harmful[:5]
            ],
            f"推了的会话里踩了这张卡讲的坑，而卡被扣留的会话里没有：至少 {HARM_MIN} 个推了的会话踩了才算，1 个不算。",
        ),
        _highlight(
            "bad",
            "not_followed",
            "卡到了，命令里没照做",
            f"{len(not_followed)} 次" if not_followed else None,
            len(not_followed),
            [{"card": card["title"], "arm": arm} for card, arm in not_followed[:5]],
            "有照做核对、而那个会话没照卡上的做法做的次数（推了没照做和扣留后没做对都在内）。",
        ),
        _highlight(
            "info",
            "verifiers_clean",
            "复核会话检查时没踩坑",
            f"{clean}/{len(sealed)}" if sealed else None,
            clean,
            [],
            "复核会话结束时按它自己的命令有没有真实失败计；只算报了结局的。",
            total=len(sealed),
        ),
        _highlight(
            "info",
            "first_try",
            "节点一次就过",
            f"{first}/{len(ended)}" if ended else None,
            first,
            [],
            "执行器第一次尝试就通过复核的节点，占已结束节点。",
            total=len(ended),
        ),
    ]
    pushed: Counter = Counter()
    withheld: Counter = Counter()
    for item in exposures:
        if item["trigger"] != "after_failure":
            target = pushed if item["kind"] == "pushed" else withheld
            target["verifier" if sessions[item["session_id"]]["verifier"] else "executor"] += 1
    counters = {
        "pushed": dict(pushed),
        "withheld": dict(withheld),
        "cards_shown": len(cards),
        "after_failure_pushed": len(recalls),
        "after_failure_withheld": len(withheld_recalls),
        "notes": len(notes),
        "notes_in_library": len(library),
        "pits": sum(len(items) for items in pits.values()),
        "pit_minutes": round(sum(pit["minutes"] for items in pits.values() for pit in items)),
        "verifiers": len(sealed),
        "verifiers_clean": clean,
        "nodes_ended": len(ended),
        "nodes_first_try": first,
        "failed_attempts": sum(1 for item in attempts if item["status"] == "failed"),
        "benefit": dict(Counter(card["benefit"] for card in cards.values())),
    }
    return [item for item in asked if item is not None], counters


def _cost(without: list[Mapping[str, Any]]) -> str:
    """What the pits the memory was withheld from cost: the time when there is any, otherwise how many times."""
    minutes = round(sum(reason["minutes"] for reason in without))
    if minutes >= 1:
        return _duration(minutes)
    return f"{len(without)} 次，都在 1 分钟内"


def _followed_counts(cards: Mapping[str, Any]) -> dict[str, list[int]]:
    """Of the sessions that got a card with a follow check, or it was withheld from: how many did as the card says
    and how many had a command to judge by, per arm."""
    counts = {"pushed": [0, 0], "withheld": [0, 0]}
    for card in cards.values():
        for arm in counts:
            counts[arm][0] += card["followed"][arm][0]
            counts[arm][1] += card["followed"][arm][1]
    return counts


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
    "at",
    "state",
    "uploaded_at",
    "memory_id",
    "in_library",
    "recalled",
    "release",
    "published_at",
    "version",
)


def build(
    run: Mapping[str, Any],
    memory: Mapping[str, Any],
    outbox: Mapping[str, Mapping[str, Any]],
    release: Release | None,
) -> dict[str, Any]:
    """The backflow view of one run from what was read; pure, so it can be tested on fixtures."""
    sessions = run["sessions"]
    exposures = [item for item in memory["exposures"] if item["session_id"] in sessions]
    pits = {sid: items for sid, items in memory["pits"].items() if sid in sessions}
    calls = {sid: items for sid, items in memory.get("calls", {}).items() if sid in sessions}
    library = release.cards if release else {}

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
        note["version"] = (library.get(note["memory_id"]) or {}).get("version")
        if note["in_library"]:
            written["rr_" + note["memory_id"]] = note

    def new_card(record_ref: str, node: str | None = None) -> dict[str, Any]:
        """A card as first met in the run's exposures."""
        return {
            "record_ref": record_ref,
            "sessions": defaultdict(set),
            "shown_at": {},
            "pushed_at": {},
            "nodes": {node} - {None},
            "pushed": Counter(),
            "withheld": Counter(),
            "after_failure": Counter(),
        }

    cards: dict[str, dict[str, Any]] = {}
    for item in exposures:
        session = sessions[item["session_id"]]
        card = cards.setdefault(item["record_ref"], new_card(item["record_ref"]))
        sid = item["session_id"]
        at = item["at"] or 0
        card["sessions"][sid].add(item["kind"])
        card["nodes"].add(session["node"])
        card["shown_at"][sid] = min(at, card["shown_at"].get(sid, at))
        if item["kind"] == "pushed":  # whenever and however it reached the session
            card["pushed_at"][sid] = min(at, card["pushed_at"].get(sid, at))
        if item["trigger"] == "after_failure":
            card["after_failure"][item["kind"]] += 1
        else:
            card[item["kind"]]["verifier" if session["verifier"] else "executor"] += 1
    # a card written here counts even when the run did not show it again
    for ref, note in written.items():
        cards.setdefault(ref, new_card(ref, note["node"]))
    for record_ref, card in cards.items():
        memory_id = record_ref[len("rr_") :] if record_ref.startswith("rr_") else None
        released = library.get(memory_id) if memory_id else None
        card["memory_id"] = memory_id
        card["title"] = (released or {}).get("title") or record_ref
        card["summary"] = (released or {}).get("summary") or ""
        card["kind"] = (released or {}).get("kind") or ""
        card["ledger"] = ((released or {}).get("trial") or {}).get("outcome")
        card["signatures"] = (released or {}).get("signatures") or []
        origin = written.get(record_ref)
        card["origin"] = (
            {"kind": "this_run", "node": origin["node"], "at": origin["at"]} if origin else None
        )
        card["sessions"] = {sid: set(arms) for sid, arms in card["sessions"].items()}
        _judge_card(card, sessions, pits, calls, release.shared if release else set())
        card["evidence"] = _evidence(card)
        for key in ("pushed", "withheld", "after_failure"):
            card[key] = dict(card[key])
        card["nodes"] = sorted(card["nodes"])
        for key in ("sessions", "shown_at", "pushed_at"):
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
    view_notes = [{key: note[key] for key in NOTE_KEYS} for note in notes]
    timeline = _timeline(
        exposures, sessions, cards, view_notes, pits, release.shared if release else set()
    )
    highlights, counters = _summary(
        exposures,
        sessions,
        cards,
        view_notes,
        pits,
        run["attempts"],
        memory.get("outcomes") or {},
        timeline,
        memory.get("failures") or [],
        run["status"] == "failed",
    )
    for card in cards.values():
        card.pop("reasons")  # said already, in the timeline and the highlights
        card.pop("signatures")
    ordered = sorted(
        cards.values(),
        key=lambda item: (
            BENEFIT_ORDER.get(item["benefit"], 9),
            -len(item["history"]),
            item["title"],
        ),
    )
    return {
        "run_id": run["run_id"],
        "status": run["status"],
        "started": run["started"],
        "ended": run["ended"],
        "highlights": highlights,
        "counters": counters,
        "cards": ordered,
        "notes": view_notes,
        "timeline": timeline,
        "sources": {
            "release": release.id if release else None,
            "release_at": release.at if release else None,
        },
        "built_at": time.time(),
    }


def backflow(
    run_id: str, console_db: sqlite3.Connection | None, runtime_root: Path | None
) -> dict[str, Any]:
    """The backflow view of one run, read from the console's event log and the Runtime's files; ``errors`` names what
    could not be read. ``error`` alone, with no view, when the run cannot be read at all."""
    if console_db is None:
        return {"run_id": run_id, "error": "the console's event log is unreadable"}
    run = read_run(console_db, run_id)
    if run is None:
        return {"run_id": run_id, "error": "run not found"}
    errors: dict[str, str] = {}
    memory: dict[str, Any] = {
        "exposures": [],
        "pits": {},
        "notes": [],
        "handles": {},
        "outcomes": {},
    }
    outbox: dict[str, dict[str, Any]] = {}
    release = None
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
                memory["outcomes"] = read_session_outcomes(store, memory)
            except sqlite3.Error as exc:
                errors["store"] = f"Runtime store unreadable: {type(exc).__name__}"
            finally:
                store.close()
            memory.setdefault("outcomes", {})
        try:
            outbox = read_outbox(runtime_root, [note["record_ref"] for note in memory["notes"]])
        except OSError as exc:
            errors["outbox"] = f"unreadable: {type(exc).__name__}"
        release = load_release(runtime_root)
        if release.error:
            errors["release"] = release.error
    memory["calls"] = read_calls(console_db, run_id)
    memory["failures"] = read_failures(console_db, run)
    view = build(run, memory, outbox, release)
    view["errors"] = errors
    return view
