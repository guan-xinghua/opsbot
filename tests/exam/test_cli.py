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
import yaml
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
from workflow_controller.exam.ledger import Ledger
from workflow_controller.exam.model import NO_CARD, REQUIRED_CONDITIONS, Condition
from workflow_controller.exam.spec import load_spec

from tests.exam.conftest import (
    CARD,
    PIT,
    PIT_LINE,
    FakeState,
    full_table,
    make_run,
    tool,
    write_databases,
)

CARD_NAME = "不要扫整个运行目录"


@pytest.fixture
def card_file(tmp_path) -> Path:
    """一张写在文件里的考卡。"""
    path = tmp_path / "card.md"
    path.write_text(CARD, encoding="utf-8")
    return path


def test_launching_only_changes_the_note_and_never_the_registration(
    spec_file, console, card_file, monkeypatch
) -> None:
    """插件只在控制台启动时读登记：发起时改了登记，正在运行的控制台不知道，代理会收到别的提示。"""
    spec = load_spec(spec_file)
    lane = cli.Lane(spec, spec.lanes[Condition.CARD])
    lane.plugin_config.parent.mkdir(parents=True, exist_ok=True)
    lane.plugin_config.write_text("enabled: true\n", encoding="utf-8")
    lane.register_note()
    before = lane.plugin_config.read_text(encoding="utf-8")

    result = CliRunner().invoke(
        cli.exam,
        [
            "--spec",
            str(spec_file),
            "launch",
            "--condition",
            "card",
            "--card-file",
            str(card_file),
            "--card-name",
            CARD_NAME,
        ],
    )

    assert result.exit_code == 0, result.output
    assert lane.plugin_config.read_text(encoding="utf-8") == before
    assert CARD_NAME in lane.note_path.read_text(encoding="utf-8")


def test_launching_on_a_lane_without_a_registration_is_refused(
    spec_file, console, card_file
) -> None:
    spec = load_spec(spec_file)
    lane = cli.Lane(spec, spec.lanes[Condition.CARD])
    lane.plugin_config.parent.mkdir(parents=True, exist_ok=True)
    lane.plugin_config.write_text("enabled: true\n", encoding="utf-8")

    result = CliRunner().invoke(
        cli.exam,
        [
            "--spec",
            str(spec_file),
            "launch",
            "--condition",
            "card",
            "--card-file",
            str(card_file),
            "--card-name",
            CARD_NAME,
        ],
    )

    assert result.exit_code != 0
    assert "先运行 prepare" in result.output


def test_prepare_registers_the_note_and_restarts_an_idle_console(spec_file, monkeypatch) -> None:
    spec = load_spec(spec_file)
    calls = []
    for lane_spec in spec.lanes.values():
        lane = cli.Lane(spec, lane_spec)
        lane.plugin_config.parent.mkdir(parents=True, exist_ok=True)
        lane.plugin_config.write_text("enabled: true\n", encoding="utf-8")
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    monkeypatch.setattr(cli.LaneConsole, "unfinished_runs", lambda self: [])
    monkeypatch.setattr(
        cli.LaneConsole,
        "stop",
        lambda self: calls.append(("stop", self._lane.lane)) or "web stopped",
    )
    monkeypatch.setattr(
        cli.LaneConsole,
        "start",
        lambda self: calls.append(("start", self._lane.lane)) or "web up",
    )
    monkeypatch.setattr(cli.LaneConsole, "wait_ready", lambda self: True)

    result = CliRunner().invoke(cli.exam, ["--spec", str(spec_file), "prepare"])

    assert result.exit_code == 0, result.output
    assert [what for what, _ in calls] == ["stop", "start"] * 3
    assert result.output.count("已按新的提示登记重启") == 3
    for lane_spec in spec.lanes.values():
        lane = cli.Lane(spec, lane_spec)
        saved = yaml.safe_load(lane.plugin_config.read_text(encoding="utf-8"))
        assert saved["node_start_notes_by_tag"] == {"gen-golden": str(lane.note_path)}


def test_prepare_leaves_a_console_with_unfinished_runs_alone(spec_file, monkeypatch) -> None:
    spec = load_spec(spec_file)
    for lane_spec in spec.lanes.values():
        lane = cli.Lane(spec, lane_spec)
        lane.plugin_config.parent.mkdir(parents=True, exist_ok=True)
        lane.plugin_config.write_text("enabled: true\n", encoding="utf-8")
        lane.register_note()
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    monkeypatch.setattr(cli.LaneConsole, "unfinished_runs", lambda self: [{"status": "running"}])
    touched = []
    monkeypatch.setattr(cli.LaneConsole, "stop", lambda self: touched.append("stop"))
    monkeypatch.setattr(cli.LaneConsole, "start", lambda self: touched.append("start"))

    result = CliRunner().invoke(cli.exam, ["--spec", str(spec_file), "prepare"])

    assert result.exit_code == 0, result.output
    assert touched == []
    assert result.output.count("控制台没有重启") == 3


def test_prepare_leaves_the_registration_of_a_lane_with_unfinished_runs_alone(
    spec_file, monkeypatch
) -> None:
    spec = load_spec(spec_file)
    for lane_spec in spec.lanes.values():
        each = cli.Lane(spec, lane_spec)
        each.plugin_config.parent.mkdir(parents=True, exist_ok=True)
        each.plugin_config.write_text("enabled: true\n", encoding="utf-8")
    lane = cli.Lane(spec, spec.lanes[Condition.NO_CARD])
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    busy = spec.lanes[Condition.NO_CARD].lane
    monkeypatch.setattr(
        cli.LaneConsole,
        "unfinished_runs",
        lambda self: [{"status": "running"}] if self._lane.lane == busy else [],
    )
    touched = []
    monkeypatch.setattr(cli.LaneConsole, "stop", lambda self: touched.append("stop"))
    monkeypatch.setattr(cli.LaneConsole, "start", lambda self: touched.append("start"))

    result = CliRunner().invoke(cli.exam, ["--spec", str(spec_file), "prepare"])

    assert result.exit_code == 0, result.output
    assert "等它结束后再运行一次 prepare" in result.output
    # 有运行的那条线不动；另外两条线照常重启
    assert touched == ["stop", "start", "stop", "start"]
    # 正在跑的运行还按原来的登记走：这条线的登记没有被换成别的考场的
    assert yaml.safe_load(lane.plugin_config.read_text(encoding="utf-8")) == {"enabled": True}
    # 别的线上没有运行，照常登记
    other = cli.Lane(spec, spec.lanes[Condition.CARD])
    assert other.note_is_registered()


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
    for body, condition in zip(console, list(REQUIRED_CONDITIONS), strict=True):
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


def test_the_table_keeps_the_text_of_the_card_each_run_received(
    spec_file, console, card_file
) -> None:
    """节点表里“卡的原文”是这一次运行实际收到的那张：大模型评审照它判断代理有没有照卡做。"""
    result = CliRunner().invoke(
        cli.exam,
        [
            "--spec",
            str(spec_file),
            "launch",
            "--card-file",
            str(card_file),
            "--card-name",
            CARD_NAME,
        ],
    )

    assert result.exit_code == 0, result.output
    spec = load_spec(spec_file)
    rows = {run.condition: run.card_text for run in Ledger(spec.ledger).load()}
    assert rows == {
        Condition.NO_CARD: "",
        Condition.CARD: CARD,
        Condition.IRRELEVANT_CARD: "要用相对导入",
    }


def test_an_irrelevant_card_run_launched_alone_keeps_the_irrelevant_cards_text(
    spec_file, console
) -> None:
    """只发“带无关的卡”时没有考卡：节点表里记下的是无关卡的原文，这样的运行以后才评审得了。"""
    result = CliRunner().invoke(
        cli.exam,
        ["--spec", str(spec_file), "launch", "--condition", "irrelevant_card"],
    )

    assert result.exit_code == 0, result.output
    spec = load_spec(spec_file)
    rows = [(run.condition, run.card, run.card_text) for run in Ledger(spec.ledger).load()]
    assert rows == [(Condition.IRRELEVANT_CARD, "无关卡:irrelevant", "要用相对导入")]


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
    assert "新记 0 次" in result.output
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


def test_verdict_needs_the_runs_and_the_review(spec_file, console, tmp_path, recall_passed) -> None:
    args = ["--spec", str(spec_file)]
    out = tmp_path / "verdict.md"

    before = CliRunner().invoke(cli.exam, [*args, "verdict", "--card", CARD_NAME, "--pit", PIT])
    assert "运行次数不够" in before.output

    state_version = FakeState.version
    Ledger(spec_file.parent / "ledger/gen-golden.jsonl").upsert(
        [replace(run, state_version=state_version) for run in full_table(review={"followed": None})]
    )
    unchecked = CliRunner().invoke(
        cli.exam, [*args, "verdict", "--card", CARD_NAME, "--pit", PIT, "--out", str(out)]
    )
    assert "还不能出结论" in unchecked.output
    assert "还没有评审结果" in out.read_text()

    # 评审结果由 exam review 记进节点表（见 test_review.py）
    Ledger(spec_file.parent / "ledger/gen-golden.jsonl").save(
        [replace(run, state_version=state_version) for run in full_table()]
    )
    reviewed = CliRunner().invoke(cli.exam, [*args, "verdict", "--card", CARD_NAME, "--pit", PIT])
    assert "可以上线" in reviewed.output, reviewed.output
    assert "大模型评审：9 次运行里 9 次照卡做" in reviewed.output
    assert (
        "| 通过 | 自己的坑能召回自己：不带卡时这个坑出现过 1 次失败，1 次经验服务把这张卡送了出来；"
        "节点开始时提示送到了代理手里：9 次运行都收到了 |" in reviewed.output
    )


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


def test_a_run_can_be_voided_from_the_command_line(spec_file) -> None:
    ledger = Ledger(load_spec(spec_file).ledger)
    ledger.upsert([make_run(Condition.CARD, 1)])
    args = ["--spec", str(spec_file)]

    done = CliRunner().invoke(
        cli.exam,
        [*args, "void", "--run-id", make_run(Condition.CARD, 1).run_id, "--reason", "带的卡不对"],
    )
    missing = CliRunner().invoke(
        cli.exam, [*args, "void", "--run-id", "no-such-run", "--reason", "x"]
    )

    assert done.exit_code == 0, done.output
    assert "已标成作废：带的卡不对" in done.output
    row = ledger.load()[0]
    assert row.void is True and row.void_reason == "带的卡不对"
    assert missing.exit_code != 0
    assert "节点表里没有运行 no-such-run" in missing.output

    undone = CliRunner().invoke(cli.exam, [*args, "void", "--run-id", row.run_id, "--undo"])

    assert undone.exit_code == 0, undone.output
    assert ledger.load()[0].void is False


def test_the_verdict_reads_the_lanes_again_first(spec_file, console) -> None:
    """出结论前先把节点表更新一遍：上一次记录时还在跑的运行，现在跑完了，要按现在的结果算。"""
    args = ["--spec", str(spec_file)]
    CliRunner().invoke(cli.exam, [*args, "launch", "--condition", "no_card"])
    spec = load_spec(spec_file)
    CliRunner().invoke(cli.exam, [*args, "record"])
    assert Ledger(spec.ledger).load()[0].status == "launched"
    write_databases(
        spec_file.parent / "lanes/exam-a",
        [{"run_id": Ledger(spec.ledger).load()[0].run_id, "label": "看不懂的标签"}],
        {},
    )

    CliRunner().invoke(cli.exam, [*args, "verdict", "--card", CARD_NAME, "--pit", PIT])

    assert Ledger(spec.ledger).load()[0].status == "completed"


def test_record_also_reads_lanes_whose_runs_are_in_the_table(spec_file, console) -> None:
    """同一张节点表由两份考场定义共用时，用其中一份记录，另一份的线上跑过的运行也要更新。"""
    args = ["--spec", str(spec_file)]
    CliRunner().invoke(cli.exam, [*args, "launch", "--condition", "no_card"])
    spec = load_spec(spec_file)
    CliRunner().invoke(cli.exam, [*args, "record"])
    row = Ledger(spec.ledger).load()[0]
    other = spec_file.parent / "lanes/exam-d"
    (other / "ports").parent.mkdir(parents=True)
    (other / "ports").write_text("18699 18899\n", encoding="utf-8")
    ledger = Ledger(spec.ledger)
    ledger.save([replace(row, lane="exam-d")])
    write_databases(other, [{"run_id": row.run_id, "label": "看不懂的标签"}], {})

    CliRunner().invoke(cli.exam, [*args, "record"])

    assert ledger.load()[0].status == "completed"


def test_launching_on_a_lane_whose_console_is_down_says_to_prepare(
    console, monkeypatch, spec_file
) -> None:
    """控制台没在运行时给一句话，不打印一长串报错。"""

    def refuse(*_args, **_kwargs):
        raise cli.ConsoleUnavailableError("控制台接口没有应答")

    monkeypatch.setattr(cli.LaneConsole, "create_run", refuse)

    done = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "launch", "--condition", "no_card"]
    )

    assert done.exit_code != 0
    assert "这条考场线的控制台没在运行，先运行 workflow-controller-exam prepare" in done.output
    assert "Traceback" not in done.output


def test_launch_refuses_when_the_disk_is_nearly_full(spec_file, console, monkeypatch) -> None:
    """考场线所在的磁盘剩得不多时不发起运行，并说明剩了多少。"""
    monkeypatch.setattr(
        cli.shutil,
        "disk_usage",
        lambda path: type("Usage", (), {"free": 12 * 1024**3})(),
    )

    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "launch", "--condition", "no_card"]
    )

    assert result.exit_code != 0
    assert "只剩 12 G，不到 40 G，不发起运行" in result.output
    assert console == []


def test_launch_goes_ahead_when_the_disk_has_enough_space(spec_file, console) -> None:
    """剩下的空间够时照常发起；考场定义里可以改这个线。"""
    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "launch", "--condition", "no_card"]
    )

    assert result.exit_code == 0, result.output
    assert len(console) == 1


def test_wait_returns_when_every_run_has_finished_and_refreshes_the_table(
    spec_file, monkeypatch
) -> None:
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    monkeypatch.setattr(cli.LaneConsole, "unfinished_runs", lambda self: [])
    refreshed = []
    monkeypatch.setattr(cli, "refresh", lambda spec: refreshed.append(spec.node) or 3)

    result = CliRunner().invoke(cli.exam, ["--spec", str(spec_file), "wait"])

    assert result.exit_code == 0, result.output
    assert "都跑完了" in result.output and "节点表更新了 3 次运行" in result.output
    assert refreshed == ["gen-golden"]


def test_wait_reports_what_is_still_running_and_gives_up_after_the_timeout(
    spec_file, monkeypatch
) -> None:
    busy = "exam-b"
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    monkeypatch.setattr(
        cli.LaneConsole,
        "unfinished_runs",
        lambda self: [{"status": "running"}] * 2 if self._lane.lane == busy else [],
    )
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)

    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "wait", "--timeout", "0", "--interval", "0"]
    )

    assert result.exit_code != 0
    assert "还有 2 次运行没结束：exam-b 2 次" in result.output
    assert "等了 0 分钟" in result.output


def test_a_spec_whose_lane_ports_disagree_with_the_lane_directory_is_rejected(spec_file) -> None:
    """复用别的线的定义时只改了名字、没改端口：读定义时就报错。"""
    ports = spec_file.parent / "lanes/exam-b/ports"
    ports.write_text("19999 18861\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"考场线 exam-b 的端口对不上.*19999"):
        load_spec(spec_file)


def test_lane_ports_are_checked_only_when_the_lane_directory_records_them(spec_file) -> None:
    """线的目录里没有 ports 文件时不检查，线还没建好的环境里也能读定义。"""
    load_spec(spec_file)
