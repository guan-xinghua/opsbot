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
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from workflow_controller.exam.console import ConsoleUnavailableError, LaneConsole
from workflow_controller.exam.delivery import (
    delivered_in_log,
    delivered_in_view,
    recalled_in_view,
)
from workflow_controller.exam.model import NO_CARD, NO_VERDICT_LINE, Condition, ExamRun
from workflow_controller.plugins.crowdmemory.failures import observe

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    from workflow_controller.exam.cards import Pit
    from workflow_controller.exam.spec import ExamSpec, LaneSpec
    from workflow_controller.plugins.crowdmemory.tools import ToolObservation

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


# 助手那边每次工具调用后，钩子会向插件报告的工具
TRACKED_TOOLS = frozenset(
    {"bash", "shell", "edit", "write", "multiedit", "applypatch", "apply_patch", "notebookedit"}
)
# 一次工具调用在会话记录里的编号；旧一点的记录写法不同
CALL_ID_KEYS = ("callID", "call_id")


@dataclass(frozen=True)
class Session:
    """一次运行里的一个会话：执行还是验证，控制台自己的会话编号，助手那边的会话编号。"""

    role: str
    own: str
    native: str


@dataclass(frozen=True)
class Trace:
    """一次运行里执行代理的那一段：它拿到的任务提示，和它依次说过的话、调用过的工具。"""

    prompt: str
    steps: tuple[dict[str, str], ...]


@dataclass(frozen=True)
class FailedCall:
    """一次运行里一次失败的工具调用，按插件把它报给经验服务时的样子（``observation``）。"""

    role: str
    observation: ToolObservation

    @property
    def tool(self) -> str:
        return self.observation.tool

    @property
    def command(self) -> str:
        return self.observation.command or ""

    @property
    def tail(self) -> str:
        """插件会报给经验服务的那一段输出。"""
        return self.observation.error_tail or ""


class RunReader:
    """读一条考场线上控制台已经记下的运行。"""

    def __init__(
        self,
        spec: ExamSpec,
        lane_spec: LaneSpec,
        state_version: str,
        pits: Sequence[Pit] = (),
    ) -> None:
        """``state_version`` 是现在的起始状态版本：节点表里没有的运行（不是用考场命令发起的）按它记。

        ``pits`` 是读每一次运行时要数的坑：同一步骤的各张卡各有自己的坑，一次读出来各数各的。
        """
        self._spec = spec
        self._lane = lane_spec
        self._home = spec.lanes_root / lane_spec.lane
        self._state_version = state_version
        self._console = LaneConsole(spec, lane_spec)
        self._pits = tuple(pits)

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

    def traces(self, run_ids: Collection[str]) -> dict[str, Trace]:
        """读出几次运行里执行代理的那一段，给大模型评审用。

        ``steps`` 里每一项是一个工具调用（``tool``、``input``、``output``）或者代理说的一段话（``said``）。
        会话记录已经不在了的运行不在结果里。
        """
        found: dict[str, Trace] = {}
        with self._opened(run_ids) as opened:
            if opened is None:
                return {}
            opencode, sessions = opened
            for run_id, by_role in sessions.items():
                natives = [item.native for item in by_role if item.role == "executor"]
                if natives:
                    found[run_id] = self._trace(opencode, natives)
        return found

    def failed_calls(self, run_ids: Collection[str], pattern: str) -> dict[str, list[FailedCall]]:
        """几次运行里，输出里搜得到 ``pattern``、并且失败了的工具调用：经验服务会收到这些失败。

        哪次调用算失败，和插件收到钩子的报告后认定的完全一样（``failures.observe``）。
        会话记录已经不在了的运行不在结果里。
        """
        found: dict[str, list[FailedCall]] = {}
        with self._opened(run_ids) as opened:
            if opened is None:
                return {}
            opencode, sessions = opened
            for run_id, by_role in sessions.items():
                # 会话记录还在的运行都给出一项，哪怕这一次失败也没有：调用方靠它分清“没有失败”和“记录找不到了”
                found[run_id] = [
                    call
                    for session in by_role
                    for call in self._failed_calls(opencode, session, pattern)
                ]
            return found

    @contextmanager
    def _opened(
        self, run_ids: Collection[str]
    ) -> Iterator[tuple[sqlite3.Connection, dict[str, list[Session]]] | None]:
        """把这条线的两个库拷到临时目录后打开，给出会话库和这些运行各自的会话；库拷不到时给出 ``None``。"""
        if not run_ids:
            yield None
            return
        self._spec.scratch_dir.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix="exam-read-", dir=self._spec.scratch_dir))
        try:
            if not _copy_database(
                self._home / "console/.workflow-controller/events.db", scratch / "events.db"
            ):
                yield None
                return
            if not _copy_database(
                self._home / "xdg/data/opencode/opencode.db", scratch / "opencode.db"
            ):
                yield None
                return
            events = sqlite3.connect(str(scratch / "events.db"))
            try:
                wanted = set(run_ids)
                sessions: dict[str, list[Session]] = {}
                for run_id, role, native, own in events.execute(
                    "SELECT run_id, role, native_session_id, session_id FROM run_sessions"
                    " ORDER BY attached_at"
                ):
                    if str(run_id) in wanted:
                        sessions.setdefault(str(run_id), []).append(
                            Session(role or "", str(own), str(native))
                        )
            finally:
                events.close()
            opencode = sqlite3.connect(str(scratch / "opencode.db"))
            try:
                yield opencode, sessions
            finally:
                opencode.close()
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def _failed_calls(
        self, opencode: sqlite3.Connection, session: Session, pattern: str
    ) -> list[FailedCall]:
        calls = []
        for index, part in enumerate(_parts(opencode, session.native)):
            if part.get("type") != "tool":
                continue
            state = part.get("state") or {}
            output = str(state.get("output") or "")
            tool = str(part.get("tool") or "").lower()
            if tool not in TRACKED_TOOLS or not re.search(pattern, output):
                continue
            seen = observe(_hook_body(part, index), iteration=0)
            if seen is not None and not seen.ok and seen.error_tail:
                calls.append(FailedCall(session.role, seen))
        return calls

    def _trace(self, opencode: sqlite3.Connection, natives: list[str]) -> Trace:
        prompt = ""
        steps: list[dict[str, str]] = []
        for native in natives:
            for part in _parts(opencode, native):
                if part.get("type") == "tool":
                    state = part.get("state") or {}
                    steps.append(
                        {
                            "tool": str(part.get("tool") or ""),
                            "input": json.dumps(state.get("input") or {}, ensure_ascii=False),
                            "output": str(state.get("output") or ""),
                        }
                    )
                elif part.get("type") == "text":
                    said = str(part.get("text") or "").strip()
                    if not said:
                        continue
                    if not prompt and _looks_like_prompt(said):
                        # 任务提示是执行代理收到的第一段长文字；节选给评审看
                        prompt = said[:9000]
                    elif not said.startswith('"$WORK_DIR'):
                        # 以 "$WORK_DIR 开头的是任务提示的另一种记法，不是代理说的话
                        steps.append({"said": said[:700]})
        return Trace(prompt=prompt, steps=tuple(steps))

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
        pit_counts = {pit.name: 0 for pit in self._pits}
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
                delivered.append(
                    self._note_delivered(
                        session, created, finished, condition is Condition.CARD_ON_ERROR
                    )
                )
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
        self, session: Session, created: str | None, finished: str | None, on_error: bool = False
    ) -> bool | None:
        """卡有没有送到这个会话里：固定提示是节点开始时送的（``on_error`` 为假），按报错召回的卡是报错
        以后送的（``on_error`` 为真）。

        先问召回插件的记录；控制台不记得这个会话（或者问不到控制台）时，退而看控制台的访问日志。
        """
        try:
            for key in (session.own, session.native):
                view = self._console.recall_view(key)
                if view is not None:
                    return recalled_in_view(view) if on_error else delivered_in_view(view)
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
        for pit in self._pits:
            if re.search(pit.pattern, text):
                pit_counts[pit.name] += 1


_LABEL_TO_CONDITION = {condition.label: condition.value for condition in Condition}


def _hook_body(part: dict[str, Any], index: int) -> dict[str, Any]:
    """把会话记录里的一次工具调用，写成钩子向插件报告时的样子（``opencode_recall.ts``）。"""
    state = part.get("state") or {}
    exit_code = (state.get("metadata") or {}).get("exit")
    call_id = next((str(part.get(key)) for key in CALL_ID_KEYS if part.get(key)), "")
    return {
        "tool": str(part.get("tool") or "").lower(),
        "call_id": call_id or f"part-{index}",
        "args": state.get("input") or {},
        "exit": exit_code if isinstance(exit_code, int) else None,
        "output": str(state.get("output") or "")[-8000:],
        "error": str(state["error"])[:2000] if state.get("error") else None,
    }


def _looks_like_prompt(said: str) -> bool:
    """一段文字像不像执行代理拿到的任务提示：节点开始的固定提示里带有卡，所以会提到报错、做法或者无关的卡。"""
    return "报错" in said or "做法" in said or "无关" in said or len(said) > 400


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
