"""opencode 子会话的原始 tool part 读取：只读、按时间序、读不到就是空。"""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING

from workflow_controller.plugins.crowdmemory.opencode_parts import subagent_tool_parts

from tests.crowdmemory.conftest import opencode_store, opencode_tool_part

if TYPE_CHECKING:
    from pathlib import Path


def test_returns_the_subagents_tool_parts_in_time_order(tmp_path: Path) -> None:
    store = opencode_store(
        tmp_path / "opencode.db",
        [
            (
                "prt_3",
                "ses_child",
                30,
                opencode_tool_part("completed", "make", metadata={"exit": 1}),
            ),
            ("prt_1", "ses_child", 10, json.dumps({"type": "text", "text": "thinking"})),
            ("prt_9", "ses_other", 5, opencode_tool_part("completed", "make")),
            ("prt_2", "ses_child", 20, opencode_tool_part("completed", "ls")),
        ],
    )
    parts = subagent_tool_parts("ses_child", db_path=store)
    assert [part_id for part_id, _ in parts] == ["prt_2", "prt_3"]
    # the exit code the normalized stream drops is still there
    assert parts[1][1]["state"]["metadata"] == {"exit": 1}


def test_a_store_that_cannot_be_read_is_no_parts_at_all(tmp_path: Path) -> None:
    assert subagent_tool_parts("ses_child", db_path=tmp_path / "missing.db") == []

    unreadable = tmp_path / "unreadable.db"
    unreadable.write_bytes(b"this is not a database")
    assert subagent_tool_parts("ses_child", db_path=unreadable) == []

    no_table = tmp_path / "no-table.db"
    sqlite3.connect(no_table).close()
    assert subagent_tool_parts("ses_child", db_path=no_table) == []
