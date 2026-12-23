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

"""读出考场里一次运行的过程：控制台记录里跑了几轮、结论是什么，会话记录里调了多少次工具、坑出现了几次。"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from workflow_controller.exam.console import ConsoleUnavailableError, LaneConsole
from workflow_controller.exam.delivery import delivered_in_log, delivered_in_view
from workflow_controller.exam.model import NO_CARD, NO_VERDICT_LINE, Condition, ExamRun

if TYPE_CHECKING:
    from workflow_controller.exam.spec import ExamSpec, LaneSpec

# 验证会话最后一段话里单独一行的 PASS/FAIL
VERDICT_LINE = re.compile(r"^\s*(PASS|FAIL)\s*$", re.M)
# 发起运行时写的标签：考场 · 节点 · 情况 · 卡名
LABEL = re.compile(
    r"^\s*考场\s*·\s*(?P<node>[^·]+?)\s*·\s*(?P<condition>[^·]+?)\s*(?:·\s*(?P<card>.+?)\s*)?$"
)


def _copy_database(source: Path, target: Path) -> bool:
    """把一个 SQLite 库（连同它的日志文件）拷到临时目录；源文件不存在时返回 False。"""
    if not source.is_file():
        return False
    for suffix in ("", "-wal", "-shm"):
        if (source.parent / (source.name + suffix)).is_file():
            shutil.copy2(
                source.parent / (source.name + suffix), target.parent / (target.name + suffix)
            )
    return True


def _parts(connection: sqlite3.Connection, session: str) -> list[dict[str, Any]]:
    items = []
    for (data,) in connection.execute(
        "SELECT data FROM part WHERE session_id = ? ORDER BY rowid", (session,)
    ):
        try:
            items.append(json.loads(data or "{}"))
        except ValueError:
            continue
    return items


@dataclass(frozen=True)
class Session:
    """一次运行里的一个会话：执行还是验证，控制台自己的会话编号，助手那边的会话编号。"""

    role: str
    own: str
    native: str


class RunReader:
    """读一条考场线上控制台已经记下的运行。"""

    def __init__(self, spec: ExamSpec, lane_spec: LaneSpec, state_version: str) -> None:
        """``state_version`` 是现在的起始状态版本：节点表里没有的运行（不是用考场命令发起的）按它记。"""
        self._spec = spec
        self._lane = lane_spec
        self._home = spec.lanes_root / lane_spec.lane
        self._state_version = state_version
        self._console = LaneConsole(spec, lane_spec)

    def read(self, known: dict[str, ExamRun] | None = None) -> list[ExamRun]:
        """读出这条线上的每一次运行。``known`` 是节点表里已有的行（按运行编号），用来认出每次运行是什么情况、用的哪张卡。"""
        known = known or {}
        self._spec.scratch_dir.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix="exam-read-", dir=self._spec.scratch_dir))
        try:
            if not _copy_database(
                self._home / "console/.workflow-controller/events.db", scratch / "events.db"
            ):
                return []
            _copy_database(self._home / "xdg/data/opencode/opencode.db", scratch / "opencode.db")
            events = sqlite3.connect(str(scratch / "events.db"))
            try:
                runs = events.execute(
                    "SELECT run_id, status, work_dir, params, created_at, finished_at FROM runs ORDER BY created_at"
                ).fetchall()
                labels = _labels(events)
                sessions: dict[str, list[Session]] = {}
                for run_id, role, native, own in events.execute(
                    "SELECT run_id, role, native_session_id, session_id FROM run_sessions"
                    " ORDER BY attached_at"
                ):
                    sessions.setdefault(str(run_id), []).append(
                        Session(role or "", str(own), str(native))
                    )
            finally:
                events.close()
            opencode = sqlite3.connect(str(scratch / "opencode.db"))
            try:
                found = []
                for run_id, status, work_dir, params, created, finished in runs:
                    run = self._one(
                        opencode,
                        run_id,
                        status,
                        work_dir,
                        params,
                        created,
                        finished,
                        _label_name(labels.get(str(run_id))),
                        known,
                        sessions,
                    )
                    if run is not None:
                        found.append(run)
                return found
            finally:
                opencode.close()
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def _one(
        self,
        opencode: sqlite3.Connection,
        run_id: str,
        status: str,
        work_dir: str,
        params: str | None,
        created: str | None,
        finished: str | None,
        label: str | None,
        known: dict[str, ExamRun],
        sessions: dict[str, list[Session]],
    ) -> ExamRun | None:
        identity = known.get(run_id)
        condition, card = (identity.condition, identity.card) if identity else self._identity(label)
        if condition is None:
            return None
        pit_counts = {pit.name: 0 for pit in self._spec.pits}
        calls = {"executor": 0, "verifier": 0}
        verdicts: list[str] = []
        delivered: list[bool | None] = []
        for session in sessions.get(run_id, []):
            role, native = session.role, session.native
            items = _parts(opencode, native)
            said = [
                str(part.get("text") or "")
                for part in items
                if part.get("type") == "text" and str(part.get("text") or "").strip()
            ]
            for part in items:
                if part.get("type") != "tool":
                    continue
                calls[role] = calls.get(role, 0) + 1
                self._count(pit_counts, str((part.get("state") or {}).get("output") or ""))
            if role == "executor":
                delivered.append(self._note_delivered(session, created, finished))
            if role == "verifier" and said:
                found = VERDICT_LINE.findall(said[-1])
                verdicts.append(found[-1] if found else NO_VERDICT_LINE)
                self._count(pit_counts, said[-1])
        return ExamRun(
            run_id=run_id,
            lane=self._lane.lane,
            condition=condition,
            card=card,
            state_version=identity.state_version if identity else self._state_version,
            model=identity.model if identity else _model(params),
            started_at=created or "",
            finished_at=finished,
            status=status,
            rounds=sum(1 for session in sessions.get(run_id, []) if session.role == "executor"),
            verdicts=tuple(verdicts),
            executor_tool_calls=calls["executor"],
            verifier_tool_calls=calls["verifier"],
            pit_counts=pit_counts,
            work_dir=work_dir,
            note_delivered=_any_known(delivered),
        )

    def _note_delivered(
        self, session: Session, created: str | None, finished: str | None
    ) -> bool | None:
        """节点开始的固定提示有没有送到这个会话里。

        先问召回插件的记录；控制台不记得这个会话（或者问不到控制台）时，退而看控制台的访问日志。
        """
        try:
            for key in (session.own, session.native):
                view = self._console.recall_view(key)
                if view is not None:
                    return delivered_in_view(view)
        except ConsoleUnavailableError:
            pass
        log = self._spec.console_log_for(self._lane)
        if log is None or not log.is_file() or created is None:
            return None
        return delivered_in_log(
            log.read_text(encoding="utf-8", errors="replace"), created, finished
        )

    def _identity(self, label: str | None) -> tuple[Condition | None, str]:
        """从运行标签里认出情况和卡名；认不出时返回空。"""
        match = LABEL.match(label or "")
        if match is None or match.group("node") != self._spec.node:
            return None, ""
        try:
            condition = Condition(_LABEL_TO_CONDITION[match.group("condition")])
        except KeyError:
            return None, ""
        return condition, match.group("card") or NO_CARD

    def _count(self, pit_counts: dict[str, int], text: str) -> None:
        for pit in self._spec.pits:
            if re.search(pit.pattern, text):
                pit_counts[pit.name] += 1


_LABEL_TO_CONDITION = {condition.label: condition.value for condition in Condition}


def _any_known(answers: list[bool | None]) -> bool | None:
    """几次会话的回答合成一个：有一次送到了就是送到了；都查不到才是查不到。"""
    if any(answer is True for answer in answers):
        return True
    if any(answer is False for answer in answers):
        return False
    return None


def _labels(events: sqlite3.Connection) -> dict[str, str]:
    """每个运行的标签原文；控制台的记录里没有这一栏时为空。"""
    try:
        return {
            str(run_id): str(text)
            for run_id, text in events.execute("SELECT run_id, labels FROM runs")
        }
    except sqlite3.Error:
        return {}


def _label_name(labels: Any) -> str | None:
    """控制台把运行标签存成一段 JSON，这里取出其中的名字。"""
    if not labels:
        return None
    try:
        value = json.loads(labels)
    except ValueError:
        return None
    return str(value.get("name", "")) if isinstance(value, dict) else None


def _model(params: str | None) -> str:
    try:
        value = json.loads(params or "{}")
    except ValueError:
        return ""
    return str(value.get("model", "")) if isinstance(value, dict) else ""
