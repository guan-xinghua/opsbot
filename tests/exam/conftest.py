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

"""考场测试共用的东西：一份考场定义、一次运行的造法。"""

from __future__ import annotations

import json
from typing import Any

import pytest
import yaml

import workflow_controller.exam.cli as cli
import workflow_controller.exam.pipeline as pipeline
from workflow_controller.exam.cards import ExamCard
from workflow_controller.exam.model import NO_CARD, Condition, ExamRun
from workflow_controller.exam.recall import Moment, RecallCheck
from workflow_controller.exam.replay import Answer
from workflow_controller.exam.run_reader import FailedCall
from workflow_controller.exam.settings import load_settings
from workflow_controller.exam.steps import open_exam
from workflow_controller.plugins.crowdmemory.tools import ToolObservation

PIT = "UnicodeDecodeError"
# 工具输出里坑的样子，能被考场定义里的正则搜到
PIT_LINE = "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5"
CARD = "不要扫整个运行目录"
IRRELEVANT = "无关卡:相对导入"


def make_run(
    condition: Condition,
    number: int = 1,
    *,
    card: str = "",
    passed: bool = True,
    pits: int = 0,
    rounds: int = 3,
    run_id: str | None = None,
    delivered: bool | None = True,
    followed: str | None = "reviewed",
    violated: str = "no",
) -> ExamRun:
    """造节点表里的一行。

    ``followed`` 是大模型评审的结论：默认当成评审过（带考卡的运行代理照卡做了，带无关的卡时没有照做），
    写成 None 表示还没有评审。
    """
    return ExamRun(
        run_id=run_id or f"{condition.value}-{number}",
        lane=f"exam-g1-{number}",
        condition=condition,
        card=card or (NO_CARD if condition is Condition.NO_CARD else CARD),
        state_version="copy:run-1",
        model="model-a",
        started_at="2026-12-23T01:00:00+00:00",
        finished_at="2026-12-23T01:20:00+00:00",
        status="completed" if passed else "failed",
        rounds=rounds,
        verdicts=("PASS",),
        executor_tool_calls=10,
        verifier_tool_calls=5,
        pit_counts={PIT: pits},
        work_dir=f"/lanes/exam-g1-{number}/runs/exam-gen-golden-exam-g1-{number}_{number}",
        note_delivered=delivered,
        card_text=(
            ""
            if condition is Condition.NO_CARD
            else card or (CARD if condition is Condition.CARD else IRRELEVANT)
        ),
        followed=_followed(condition, followed),
        violated=violated if condition is Condition.CARD else "",
        pit=PIT if condition is Condition.CARD and card in ("", CARD) else "",
        pit_pattern="UnicodeDecodeError: 'utf-8' codec" if condition is Condition.CARD else "",
        card_pin={"record_ref": "exam-card", "note": {"title": CARD}}
        if condition is Condition.CARD
        else {},
    )


def _followed(condition: Condition, followed: str | None) -> str:
    """这一行评审后的结论：不带卡的运行不评审；None 表示还没有评审。"""
    if condition is Condition.NO_CARD or followed is None:
        return ""
    if followed == "reviewed":
        return "yes" if condition is Condition.CARD else "no"
    return followed


def full_table(**overrides: Any) -> list[ExamRun]:
    """不带卡 10 次（默认 6 次踩到坑）、带卡 9 次、带无关的卡 5 次，六条标准都能通过的一张节点表。"""
    hits = overrides.pop("hits", {1, 2, 3, 4, 5, 6})
    with_card_pits = overrides.pop("with_card_pits", 0)
    irrelevant = overrides.pop("irrelevant", {})
    review = overrides.pop("review", {})
    return [
        *(make_run(Condition.NO_CARD, n, pits=1 if n in hits else 0) for n in range(1, 11)),
        *(make_run(Condition.CARD, n, pits=with_card_pits, **review) for n in range(1, 10)),
        *(
            make_run(Condition.IRRELEVANT_CARD, n, card=IRRELEVANT, **{**review, **irrelevant})
            for n in range(1, 6)
        ),
    ]


@pytest.fixture
def settings_file(tmp_path):
    """一份能用的机器设置；考 gen-golden 这个步骤的三条线也建好。"""
    lanes = tmp_path / "lanes"
    for name in ("exam-a", "exam-b", "exam-c"):
        config = lanes / name / "settings/plugins/crowdmemory/config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text("enabled: true\n", encoding="utf-8")
        (lanes / name / "ports").write_text(
            f"{18660 + 'abc'.index(name[-1])} {18860 + 'abc'.index(name[-1])}\n", encoding="utf-8"
        )
    (tmp_path / "notes").mkdir()
    (tmp_path / "cards").mkdir()
    (tmp_path / "notes/common.md").write_text("共用的说明", encoding="utf-8")
    (tmp_path / "cards/irrelevant.md").write_text("要用相对导入", encoding="utf-8")
    (tmp_path / "cards/card.md").write_text("不要扫整个运行目录", encoding="utf-8")
    (tmp_path / "full.yaml").write_text(
        yaml.safe_dump(
            {
                "workflow": "op",
                "defaults": {"model": "x"},
                "nodes": [
                    {"id": "prepare", "prompt": "a"},
                    {"id": "gen-golden", "depends_on": ["prepare"], "prompt": "b"},
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (tmp_path / "exam-settings.yaml").write_text(
        yaml.safe_dump(
            {
                "lanes_root": "lanes",
                "ledger_root": "ledger",
                "generated_root": "generated",
                "workflow": "full.yaml",
                "common_note": "notes/common.md",
                "irrelevant_card": "cards/irrelevant.md",
                "starting_state": {
                    "snapshot_root": "snapshots",
                    "directories": {"gen-golden": "source/run-1"},
                    "exclude": [".opencode"],
                },
                "lanes": {
                    "gen-golden": {
                        condition.value: {
                            "lane": name,
                            "web_port": 18660 + index,
                            "hook_port": 18860 + index,
                        }
                        for index, (condition, name) in enumerate(
                            (
                                (Condition.NO_CARD, "exam-a"),
                                (Condition.CARD, "exam-b"),
                                (Condition.IRRELEVANT_CARD, "exam-c"),
                            )
                        )
                    }
                },
                "run": {
                    "model": "model-a",
                    "params": {"runtime": "opencode", "max_iterations": 3},
                    "hook_plugin": "hook.ts",
                    "opencode_provider": {
                        "vendor": {"models": {"model-a": {"options": {"thinking": "off"}}}}
                    },
                },
                "console": {
                    "start": ["bash", "{lanes_root}/../bin/wc.sh", "{lane}", "start"],
                    "stop": ["bash", "wc.sh", "{lane}", "stop"],
                    "status": ["bash", "wc.sh", "{lane}", "status"],
                },
                "console_log": "{lanes_root}/{lane}/logs/web.log",
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return tmp_path / "exam-settings.yaml"


def write_databases(
    lane_home, runs: list[dict[str, Any]], parts: dict[str, list[dict[str, Any]]]
) -> None:
    """按控制台和会话记录的样子造两个库。"""
    import sqlite3

    (lane_home / "console/.workflow-controller").mkdir(parents=True)
    (lane_home / "xdg/data/opencode").mkdir(parents=True)
    events = sqlite3.connect(lane_home / "console/.workflow-controller/events.db")
    events.execute(
        "CREATE TABLE runs (run_id, status, work_dir, params, created_at, finished_at, labels)"
    )
    events.execute(
        "CREATE TABLE run_sessions"
        " (run_id, role, native_session_id, attached_at, session_id, context)"
    )
    for index, run in enumerate(runs):
        events.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run["run_id"],
                run.get("status", "completed"),
                run.get("work_dir", ""),
                json.dumps({"model": run.get("model", "model-a")}),
                "2026-12-23T01:00:00+00:00",
                "2026-12-23T01:20:00+00:00",
                json.dumps({"name": run.get("label", "")}),
            ),
        )
        for role, session in (
            ("executor", f"{run['run_id']}-e"),
            ("verifier", f"{run['run_id']}-v"),
        ):
            events.execute(
                "INSERT INTO run_sessions VALUES (?, ?, ?, ?, ?, ?)",
                (
                    run["run_id"],
                    role,
                    session,
                    index,
                    f"own-{session}",
                    "node=gen-golden" + ("/verify" if role == "verifier" else ""),
                ),
            )
    events.commit()
    events.close()
    sessions = sqlite3.connect(lane_home / "xdg/data/opencode/opencode.db")
    sessions.execute("CREATE TABLE part (session_id, data)")
    for session, items in parts.items():
        for item in items:
            sessions.execute(
                "INSERT INTO part VALUES (?, ?)", (session, json.dumps(item, ensure_ascii=False))
            )
    sessions.commit()
    sessions.close()


def tool(output: str) -> dict[str, Any]:
    """一次工具调用的记录。"""
    return {"type": "tool", "state": {"output": output}}


def failed_call(tool: str, command: str, tail: str) -> ToolObservation:
    """一次失败的工具调用，按插件把它报给经验服务时的样子。"""
    return ToolObservation(
        call_ref="call-1",
        tool=tool,
        ok=False,
        source="hook",
        iteration=0,
        command=command,
        exit_code=1,
        error_tail=tail,
    )


def text(said: str) -> dict[str, Any]:
    """一段话的记录。"""
    return {"type": "text", "text": said}


def call(
    output: str, exit_code: int | None = 1, command: str = "python3 -c check"
) -> dict[str, Any]:
    """一次命令调用在会话记录里的样子；``exit_code`` 写成 0 是跑成功的命令。"""
    return {
        "type": "tool",
        "tool": "bash",
        "callID": "call-1",
        "state": {
            "status": "completed",
            "input": {"command": command},
            "output": output,
            "metadata": {"exit": exit_code, "output": output},
        },
    }


__all__ = [
    "CARD",
    "IRRELEVANT",
    "PIT",
    "PIT_LINE",
    "call",
    "full_table",
    "make_run",
    "settings_file",
    "text",
    "tool",
    "write_databases",
]


@pytest.fixture
def recall_passed(monkeypatch):
    """“自己的坑能召回自己”在出结论时当作通过：别的条目的测试不关心它怎么对（见 test_recall.py）。"""
    card = ExamCard.candidate(
        "## 测试用的卡\n\n- 会遇到什么：`" + PIT_LINE + "`\n- 怎么做：换个做法", "gen-golden", CARD
    )
    checked = RecallCheck(
        card=card,
        moments=(
            Moment(
                FailedCall("executor", failed_call("bash", "python3 -c check", PIT_LINE)),
                Answer("pushed", True, False, {}),
            ),
        ),
        unreadable=(),
        unreported=0,
    )
    monkeypatch.setattr(
        pipeline, "ask_service", lambda spec, runs, card, version: (card, checked.criterion())
    )
    return checked


class FakeState:
    """假的起始状态：只把目录建出来。"""

    has_snapshot = True
    version = "snapshot:fake"

    def prepare(self, target) -> None:
        target.mkdir(parents=True)


@pytest.fixture
def console(monkeypatch, settings_file) -> list[dict]:
    """假的控制台：记下每次发起的请求，按顺序返回运行编号。"""
    bodies = []

    def create(self, body):
        bodies.append(body)
        return {"run_id": f"run{len(bodies)}"}

    monkeypatch.setattr(cli.LaneConsole, "create_run", create)
    monkeypatch.setattr(pipeline, "build_starting_state", lambda spec: FakeState())
    spec = open_exam(load_settings(settings_file), "gen-golden")
    for lane_spec in spec.lanes.values():
        lane = cli.Lane(spec, lane_spec)
        lane.plugin_config.parent.mkdir(parents=True, exist_ok=True)
        lane.plugin_config.write_text("enabled: true\n", encoding="utf-8")
        lane.register_note()
    return bodies
