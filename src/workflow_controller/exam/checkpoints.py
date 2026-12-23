# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""一次真实运行留下的检查点：哪一份文件在哪个节点开始之前。

内核的快照插件在一个会话结束时把运行目录拍成一张快照（一个检查点）。节点由“执行”和
“验证”两个会话组成，所以某个节点的验证会话结束时留下的那张，就是下一个节点开始前的文件。

读的是控制台的事件库。它可能正在被控制台写入，所以先拷到临时目录再打开。
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# 检查点表里表示“这一张拍成了”的状态
OK_STATUS = "ok"
# 会话的归属写成 ``node=<节点名>``（执行），或 ``node=<节点名>/…``（验证、评判等围绕这个节点的会话）
CONTEXT_PREFIX = "node="
# 内核快照插件默认把检查点放在运行目录的这个位置（插件配置里的 snapshot_dir）
DEFAULT_SNAPSHOT_DIR = ".workflow-controller/snapshots"


@dataclass(frozen=True)
class Checkpoint:
    """一个检查点，以及它属于哪个节点的哪个会话。"""

    checkpoint_id: str
    node: str
    role: str
    trigger: str
    status: str
    git_ref: str
    file_count: int
    byte_size: int
    # 会话什么时候开始的；检查点什么时候记下的。控制台没有记时为 None
    attached_at: datetime | None
    created_at: datetime | None

    @property
    def ok(self) -> bool:
        """这一张拍成了，可以取出来。"""
        return self.status == OK_STATUS and bool(self.git_ref)


@dataclass(frozen=True)
class NodeStart:
    """一个节点开始前的文件：上一次拍成的检查点。"""

    node: str
    checkpoint_id: str
    git_ref: str
    # 检查点记下到这个节点的执行会话开始，隔了多少秒
    seconds_before: float | None


def read_checkpoints(events_db: Path, run_id: str | None = None) -> list[Checkpoint]:
    """读出一次运行（或者这个控制台上的全部运行）的检查点，按记下的时间先后排列。"""
    if not events_db.is_file():
        return []
    copy = _copied(events_db)
    try:
        events = sqlite3.connect(str(copy))
        try:
            if not _has_table(events, "checkpoints"):
                return []
            rows = events.execute(
                "SELECT c.session_id, c.checkpoint_id, c.trigger, c.status, c.git_ref,"
                " c.file_count, c.byte_size, c.created_at, s.role, s.context, s.attached_at"
                " FROM checkpoints c LEFT JOIN run_sessions s ON s.session_id = c.session_id"
                + (" WHERE s.run_id = ?" if run_id is not None else "")
                + " ORDER BY c.created_at",
                (run_id,) if run_id is not None else (),
            ).fetchall()
        finally:
            events.close()
    finally:
        shutil.rmtree(copy.parent, ignore_errors=True)
    found = []
    for (
        _session_id,
        checkpoint_id,
        trigger,
        status,
        git_ref,
        files,
        size,
        created,
        role,
        context,
        attached,
    ) in rows:
        found.append(
            Checkpoint(
                checkpoint_id=str(checkpoint_id),
                node=_node(context or ""),
                role=role or "",
                trigger=str(trigger or ""),
                status=str(status or ""),
                git_ref=str(git_ref or ""),
                file_count=int(files or 0),
                byte_size=int(size or 0),
                attached_at=_moment(attached),
                created_at=_moment(created),
            )
        )
    return found


def run_work_dir(events_db: Path, run_id: str) -> str | None:
    """一次运行的运行目录；控制台没有记下时为 None。"""
    copy = _copied(events_db)
    try:
        events = sqlite3.connect(str(copy))
        try:
            rows = events.execute(
                "SELECT work_dir FROM runs WHERE run_id = ?", (run_id,)
            ).fetchall()
        finally:
            events.close()
    finally:
        shutil.rmtree(copy.parent, ignore_errors=True)
    return str(rows[0][0]) if rows and rows[0][0] else None


def _copied(events_db: Path) -> Path:
    """把事件库（连同它的日志文件）拷到临时目录；用完后调用方删除这个目录。"""
    scratch = Path(tempfile.mkdtemp(prefix="exam-checkpoints-"))
    for suffix in ("", "-wal", "-shm"):
        source = events_db.parent / (events_db.name + suffix)
        if source.is_file():
            shutil.copy2(source, scratch / source.name)
    return scratch / events_db.name


def node_starts(checkpoints: list[Checkpoint]) -> list[NodeStart]:
    """每个节点第一次开始前的那张检查点：在它的执行会话第一次开始之前记下的、最近的一张拍成的检查点。

    一个节点的执行会话可能有几个（头一轮没通过时会再来一轮），只看最早的那一个。
    """
    first: dict[str, Checkpoint] = {}
    for own in checkpoints:
        if (
            own.role == "executor"
            and own.attached_at
            and (own.node not in first or own.attached_at < first[own.node].attached_at)
        ):
            first[own.node] = own
    starts = []
    for node, own in first.items():
        before = [
            item
            for item in checkpoints
            if item.ok and item.created_at and item.created_at <= own.attached_at
        ]
        if not before:
            continue
        latest = max(before, key=lambda item: item.created_at)
        starts.append(
            NodeStart(
                node,
                latest.checkpoint_id,
                latest.git_ref,
                round((own.attached_at - latest.created_at).total_seconds(), 1),
            )
        )
    return starts


def _has_table(events: sqlite3.Connection, name: str) -> bool:
    query = events.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,))
    return query.fetchone() is not None


def _node(context: str) -> str:
    """会话的归属里的节点名。"""
    if not context.startswith(CONTEXT_PREFIX):
        return context
    return context[len(CONTEXT_PREFIX) :].split("/", 1)[0]


def _moment(text: object) -> datetime | None:
    """控制台记下的时刻。检查点记的是带时区的 ISO 格式，会话的开始时刻记成不带时区的 UTC；
    没有记或者认不出时为 None。"""
    try:
        moment = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment
