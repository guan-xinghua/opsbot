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

"""考场命令：发起、记表、出结论、清理。"""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
from workflow_controller.exam.ledger import Ledger
from workflow_controller.exam.model import NO_CARD, Condition
from workflow_controller.exam.spec import load_spec

from tests.exam.conftest import (
    CARD,
    PIT,
    PIT_LINE,
    full_table,
    tool,
    write_databases,
)

CARD_NAME = "不要扫整个运行目录"


class FakeState:
    """假的起始状态：只把目录建出来。"""

    has_snapshot = True
    version = "snapshot:fake"

    def prepare(self, target) -> None:
        target.mkdir(parents=True)


@pytest.fixture
def console(monkeypatch) -> list[dict]:
    """假的控制台：记下每次发起的请求，按顺序返回运行编号。"""
    bodies = []

    def create(self, body):
        bodies.append(body)
        return {"run_id": f"run{len(bodies)}"}

    monkeypatch.setattr(cli.LaneConsole, "create_run", create)
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())
    return bodies


def test_launch_starts_each_condition_with_its_own_card_and_a_fresh_state(
    spec_file, console
) -> None:
    result = CliRunner().invoke(
        cli.exam,
        [
            "--spec",
            str(spec_file),
            "launch",
            "--card-file",
            str(spec_file.parent / "cards/card.md"),
            "--card-name",
            CARD_NAME,
        ],
    )

    assert result.exit_code == 0, result.output
    spec = load_spec(spec_file)
    rows = Ledger(spec.ledger).load()
    assert [(run.condition, run.card, run.run_id, run.status) for run in rows] == [
        (Condition.NO_CARD, NO_CARD, "run1", "launched"),
        (Condition.CARD, CARD_NAME, "run2", "launched"),
        (Condition.IRRELEVANT_CARD, "无关卡:irrelevant", "run3", "launched"),
    ]
    assert {run.state_version for run in rows} == {FakeState.version}
    assert {run.model for run in rows} == {"model-a"}
    for body, condition in zip(console, list(Condition), strict=True):
        work = body["work_dir"]
        hook = json.loads((Path(work) / ".opencode/opencode.json").read_text())["plugin"][0][1]
        assert hook == {"url": f"http://localhost:{spec.lanes[condition].hook_port}"}
        assert body["params"]["model"] == "model-a"
        assert body["params"]["max_iterations"] == 3
        assert body["program_path"] == str(spec.workflow_path)
    assert console[1]["label"] == f"考场 · gen-golden · 带考卡 · {CARD_NAME}"
    assert CARD_NAME in (spec.generated_dir / "notes/exam-b/by-tag/gen-golden.md").read_text()
    assert "要用相对导入" in (spec.generated_dir / "notes/exam-c/by-tag/gen-golden.md").read_text()
    assert (
        "要用相对导入" not in (spec.generated_dir / "notes/exam-a/by-tag/gen-golden.md").read_text()
    )
    assert console[0]["work_dir"].endswith("exam-gen-golden-exam-a_1")


def test_launching_again_picks_the_next_free_number(spec_file, console) -> None:
    for _ in range(2):
        result = CliRunner().invoke(
            cli.exam, ["--spec", str(spec_file), "launch", "--condition", "no_card"]
        )
        assert result.exit_code == 0, result.output

    assert [body["work_dir"][-1] for body in console] == ["1", "2"]


def test_card_condition_needs_the_card(spec_file, console) -> None:
    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "launch", "--condition", "card"]
    )

    assert result.exit_code != 0
    assert console == []


def test_record_fills_in_what_the_console_and_sessions_saw(spec_file, console) -> None:
    args = ["--spec", str(spec_file)]
    CliRunner().invoke(cli.exam, [*args, "launch", "--condition", "no_card"])
    spec = load_spec(spec_file)
    write_databases(
        spec_file.parent / "lanes/exam-a",
        [{"run_id": "run1", "label": "看不懂的标签"}],
        {"run1-e": [tool(PIT_LINE)], "run1-v": [tool("x"), {"type": "text", "text": "PASS"}]},
    )

    result = CliRunner().invoke(cli.exam, [*args, "record"])

    assert result.exit_code == 0, result.output
    run = Ledger(spec.ledger).load()[0]
    assert (run.status, run.pit_counts, run.condition, run.card) == (
        "completed",
        {PIT: 1},
        Condition.NO_CARD,
        NO_CARD,
    )
    assert "新记 0 次，更新 1 次" in result.output
    assert "# 节点表：gen-golden" in result.output


def test_record_reads_a_run_that_was_started_outside_the_command(spec_file) -> None:
    spec = load_spec(spec_file)
    write_databases(
        spec_file.parent / "lanes/exam-b",
        [{"run_id": "old1", "label": f"考场 · gen-golden · 带考卡 · {CARD}"}],
        {"old1-e": [], "old1-v": [{"type": "text", "text": "FAIL"}]},
    )

    result = CliRunner().invoke(cli.exam, ["--spec", str(spec_file), "record"])

    assert result.exit_code == 0, result.output
    run = Ledger(spec.ledger).load()[0]
    assert (run.condition, run.card, run.verdicts) == (Condition.CARD, CARD, ("FAIL",))


def test_verdict_needs_the_runs_and_the_manual_checks(spec_file, console, tmp_path) -> None:
    args = ["--spec", str(spec_file)]
    out = tmp_path / "verdict.md"

    before = CliRunner().invoke(cli.exam, [*args, "verdict", "--card", CARD_NAME, "--pit", PIT])
    assert "运行次数不够" in before.output

    state_version = FakeState.version
    Ledger(spec_file.parent / "ledger/gen-golden.jsonl").upsert(
        [replace(run, state_version=state_version) for run in full_table()]
    )
    unchecked = CliRunner().invoke(
        cli.exam, [*args, "verdict", "--card", CARD_NAME, "--pit", PIT, "--out", str(out)]
    )
    assert "还不能出结论" in unchecked.output
    assert "还没有人工核对" in out.read_text()


def test_prune_only_deletes_finished_exam_runs_and_needs_a_yes(spec_file, console) -> None:
    args = ["--spec", str(spec_file)]
    CliRunner().invoke(cli.exam, [*args, "launch", "--condition", "no_card"])
    ledger = Ledger(load_spec(spec_file).ledger)
    row = ledger.load()[0]
    foreign = spec_file.parent / "lanes/exam-a/runs/other_1"
    foreign.mkdir()
    ledger.upsert([replace(row, finished_at="2026-12-23T01:30:00+00:00", work_dir=str(foreign))])

    listing = CliRunner().invoke(cli.exam, [*args, "prune"])
    assert "共 0 个目录" in listing.output

    ledger.upsert([replace(row, finished_at="2026-12-23T01:30:00+00:00")])
    assert "共 1 个目录" in CliRunner().invoke(cli.exam, [*args, "prune"]).output
    assert row.work_dir and (Path(row.work_dir)).exists()

    CliRunner().invoke(cli.exam, [*args, "prune", "--yes"])

    assert not Path(row.work_dir).exists()
    assert foreign.exists()


def test_status_reports_a_lane_whose_console_is_down(spec_file) -> None:
    result = CliRunner().invoke(cli.exam, ["--spec", str(spec_file), "status"])

    assert result.exit_code == 0
    assert result.output.count("控制台接口没有应答") == 3
