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

"""Raw tool parts of one opencode subagent session, read through the transcript layer's read-only store."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

from workflow_controller.transcript.opencode_store import open_ro_db, opencode_db_path, parse_part

if TYPE_CHECKING:
    from pathlib import Path

_TOOL_PARTS_SQL = "SELECT id, data FROM part WHERE session_id = ? ORDER BY time_created ASC, id ASC"


def subagent_tool_parts(
    sub_session_id: str,
    *,
    env: dict[str, str] | None = None,
    db_path: Path | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """``(part_id, part)`` for the subagent's tool parts in time order; empty when the store cannot be read."""
    if not sub_session_id:
        return []
    path = db_path if db_path is not None else opencode_db_path(env)
    if not path.is_file():
        return []
    connection = open_ro_db(path)
    if connection is None:
        return []
    try:
        rows = connection.execute(_TOOL_PARTS_SQL, (sub_session_id,)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    parts: list[tuple[str, dict[str, Any]]] = []
    for part_id, raw in rows:
        text = (
            raw
            if isinstance(raw, str)
            else (raw.decode("utf-8") if isinstance(raw, bytes) else None)
        )
        part = parse_part(text)
        if isinstance(part, dict) and part.get("type") == "tool":
            parts.append((str(part_id), part))
    return parts
