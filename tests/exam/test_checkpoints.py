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

"""一次真实运行留下的检查点，和每个节点开始前的那一张。"""

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
from workflow_controller.exam.checkpoints import node_starts, read_checkpoints, run_work_dir
from workflow_controller.exam.ledger import Ledger
from workflow_controller.exam.model import Condition
from workflow_controller.exam.settings import load_settings
from workflow_controller.exam.steps import NoStartingPointError, open_exam, starting_state_of

from tests.exam.conftest import make_run

# 一个节点两个会话（执行、验证），每个会话结束时拍一张
SESSIONS = [
    # 会话编号, 角色, 归属, 开始时刻, 检查点状态, 检查点编号, 检查点时刻
    (
        "s1",
        "executor",
        "node=a",
        "2026-12-23 06:00:00",
        "ok",
        "r1",
        "2026-12-23T06:01:00+00:00",
    ),
    (
        "s2",
        "verifier",
        "node=a/verify",
        "2026-12-23T06:01:05+00:00",
        "timeout",
        "",
        "2026-12-23T06:01:35+00:00",
    ),
    (
        "s3",
        "executor",
        "node=b",
        "2026-12-23T06:01:40+00:00",
        "ok",
        "r3",
        "2026-12-23T06:03:00+00:00",
    ),
    (
        "s4",
        "verifier",
        "node=b/verify",
        "2026-12-23T06:03:10+00:00",
        "ok",
        "r4",
        "2026-12-23T06:03:40+00:00",
    ),
    (
        "s5",
        "executor",
        "node=c",
        "2026-12-23T06:03:45+00:00",
        "ok",
        "r5",
        "2026-12-23T06:05:00+00:00",
    ),
    # 评判会话也围着节点 c；节点 c 头一轮没通过，执行会话又来了一轮
    (
        "s6",
        "verifier",
        "node=c/verdict",
        "2026-12-23T06:05:05+00:00",
        "ok",
        "r6",
        "2026-12-23T06:05:20+00:00",
    ),
    (
        "s7",
        "executor",
        "node=c",
        "2026-12-23T06:05:25+00:00",
        "ok",
        "r7",
        "2026-12-23T06:07:00+00:00",
    ),
]


def _console(tmp_path: Path) -> Path:
    """一个控制台的事件库。"""
    path = tmp_path / "lane/console/.workflow-controller/events.db"
    path.parent.mkdir(parents=True)
    events = sqlite3.connect(path)
    events.execute("CREATE TABLE runs (run_id, status, work_dir)")
    events.execute("CREATE TABLE run_sessions (run_id, session_id, role, context, attached_at)")
    events.execute(
        "CREATE TABLE checkpoints (session_id, checkpoint_id, trigger, status, git_ref,"
        " file_count, byte_size, created_at)"
    )
    events.execute("INSERT INTO runs VALUES ('run1', 'completed', '/lanes/lane/runs/full_1')")
    for index, (session, role, context, attached, status, ref, created) in enumerate(SESSIONS):
        events.execute(
            "INSERT INTO run_sessions VALUES ('run1', ?, ?, ?, ?)",
            (session, role, context, attached),
        )
        events.execute(
            "INSERT INTO checkpoints VALUES (?, ?, 'session_complete', ?, ?, ?, ?, ?)",
            (session, f"cp{index}", status, ref, 10, 100, created),
        )
    events.commit()
    events.close()
    return path


def test_each_session_leaves_one_checkpoint_and_the_last_one_before_a_node_is_its_start(
    tmp_path,
) -> None:
    found = read_checkpoints(_console(tmp_path), "run1")

    assert [(item.node, item.role, item.ok) for item in found] == [
        ("a", "executor", True),
        ("a", "verifier", False),
        ("b", "executor", True),
        ("b", "verifier", True),
        ("c", "executor", True),
        ("c", "verifier", True),
        ("c", "executor", True),
    ]
    # 节点 a 的验证没拍成，所以节点 b 开始前的文件是 a 的执行结束时那张；节点 c 只看它第一轮开始的时候
    assert [(item.node, item.git_ref, item.seconds_before) for item in node_starts(found)] == [
        ("b", "r1", 40.0),
        ("c", "r4", 5.0),
    ]


def test_a_console_without_the_checkpoint_table_reads_as_empty(tmp_path) -> None:
    path = tmp_path / "events.db"
    events = sqlite3.connect(path)
    events.execute("CREATE TABLE run_sessions (run_id, session_id)")
    events.close()

    assert read_checkpoints(path) == []
    assert read_checkpoints(tmp_path / "missing.db") == []
    assert run_work_dir(_console(tmp_path), "run1") == "/lanes/lane/runs/full_1"


def test_cli_lists_checkpoints_and_prints_the_source_of_one_node(settings_file, tmp_path) -> None:
    """机器设置指着一次完整运行：不写 --node 列出全部检查点，写了就给出那个节点开始前的一张。"""
    path = _console(tmp_path)
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    raw["starting_state"] = {
        "snapshot_root": "snapshots",
        "checkpoints": {"events_db": str(path), "run_id": "run1"},
    }
    settings_file.write_text(yaml.safe_dump(raw), encoding="utf-8")
    args = ["--settings", str(settings_file), "checkpoints"]

    listing = CliRunner().invoke(cli.exam, args)
    assert listing.exit_code == 0, listing.output
    assert "检查点 7 个：拍成 6 个，没拍成 1 个" in listing.output
    assert "| b | cp0 | 40.0 秒 | r1 |" in listing.output

    source = CliRunner().invoke(cli.exam, [*args, "--node", "c"])
    assert source.exit_code == 0, source.output
    assert "git_ref: r4" in source.output
    assert "snapshot_dir: /lanes/lane/runs/full_1/.workflow-controller/snapshots" in source.output

    missing = CliRunner().invoke(cli.exam, [*args, "--node", "a"])
    assert missing.exit_code != 0
    assert "没有找到节点 a 开始之前的检查点" in missing.output


def test_a_checkpoint_index_without_the_run_id_says_that_is_what_is_missing(
    settings_file, tmp_path
) -> None:
    """检查点里的文件要从完整运行的目录里取：没写 run_id 时说清楚缺的是它，不说成没有这个节点。"""
    path = _console(tmp_path)
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    raw["starting_state"] = {
        "snapshot_root": "snapshots",
        "checkpoints": {"events_db": str(path)},
    }
    settings_file.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(NoStartingPointError, match=r"没有写 run_id.*节点 c 的检查点是 r4"):
        starting_state_of(load_settings(settings_file), "c")


def test_a_command_without_a_settings_file_says_so(tmp_path, monkeypatch) -> None:
    """找不到机器设置时给一句话，不打印程序错误。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WORKFLOW_CONTROLLER_EXAM_SETTINGS", raising=False)

    result = CliRunner().invoke(cli.exam, ["status", "--node", "gen-golden"])

    assert result.exit_code == 2
    assert "读不了机器设置" in result.output
    assert "Traceback" not in result.output


@pytest.mark.usefixtures("settings_file")
def test_prune_skips_a_run_directory_that_is_already_gone(settings_file, monkeypatch) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")
    work = spec.lanes_root / "exam-a/runs/exam-gen-golden-exam-a_1"
    Ledger(spec.ledger).upsert([replace(make_run(Condition.NO_CARD, 1), work_dir=str(work))])

    result = CliRunner().invoke(
        cli.exam, ["--settings", str(settings_file), "prune", "--node", "gen-golden", "--yes"]
    )

    assert result.exit_code == 0, result.output
    assert "共 1 个目录" in result.output
