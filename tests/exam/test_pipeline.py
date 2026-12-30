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

"""考一张卡的全过程：每一次都往前做到做不动为止，反复几次就把结论考出来。"""

from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
import workflow_controller.exam.pipeline as pipeline
from workflow_controller.exam.cards import ExamCard
from workflow_controller.exam.criteria import Status
from workflow_controller.exam.ledger import Ledger
from workflow_controller.exam.model import Condition
from workflow_controller.exam.review import load_batches
from workflow_controller.exam.settings import load_settings
from workflow_controller.exam.steps import open_exam

from tests.exam.conftest import PIT_LINE, make_run, tool, write_databases
from tests.exam.test_checkpoints import _console
from tests.exam.test_recall import CARD_OBJ, CARD_TEXT


@pytest.fixture
def consoles_up(monkeypatch) -> None:
    """三条线的控制台看起来都在运行、没有没结束的运行，启停什么都不做。"""
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    monkeypatch.setattr(cli.LaneConsole, "unfinished_runs", lambda self: [])
    monkeypatch.setattr(cli.LaneConsole, "wait_ready", lambda self: True)
    monkeypatch.setattr(cli.LaneConsole, "stop", lambda self: None)
    monkeypatch.setattr(cli.LaneConsole, "start", lambda self: None)


def _finish(spec, *, hits: int, stepped: int = 0) -> None:
    """把节点表里的运行都标成跑完：不带卡的里 ``hits`` 次踩到坑，带考卡的里 ``stepped`` 次踩到。"""
    rows = []
    seen = Counter()
    for run in Ledger(spec.ledger).load():
        seen[run.condition] += 1
        pits = 0
        if run.condition is Condition.NO_CARD:
            pits = int(seen[run.condition] <= hits)
        elif run.condition is Condition.CARD:
            pits = int(seen[run.condition] <= stepped)
        rows.append(
            replace(
                run,
                status="completed",
                finished_at="2026-12-30T00:00:00+00:00",
                pit_counts={CARD_OBJ.pit.name: pits} if pits else {},
                # 大模型评审的结论：带考卡时照卡做了，带无关的卡时没有照做
                followed="no" if run.condition is Condition.IRRELEVANT_CARD else "yes",
                note_delivered=True,
            )
        )
    Ledger(spec.ledger).save(rows)


def test_run_does_every_step_and_picks_up_where_it_left_off(
    settings_file, console, recall_passed, consoles_up
) -> None:
    """共用运行不够先补；够了自己问经验服务、发带卡运行；跑完再评审、出结论。"""
    settings = load_settings(settings_file)
    spec = open_exam(settings, "gen-golden")
    said: list[str] = []

    first = pipeline.run_card(settings, CARD_OBJ, echo=said.append)

    assert first.stage == "等运行跑完", said
    conditions = Counter(run.condition for run in Ledger(spec.ledger).load())
    assert conditions == {Condition.NO_CARD: 10, Condition.IRRELEVANT_CARD: 5}
    assert any(line.startswith("exam-a：控制台已") for line in said)

    _finish(spec, hits=5)
    second = pipeline.run_card(settings, CARD_OBJ, echo=said.append)

    assert second.stage == "等运行跑完"
    with_card = [run for run in Ledger(spec.ledger).load() if run.condition is Condition.CARD]
    # 坑不带卡时一半的运行踩到：带考卡按比例要 11 次；坑和发布后的记录都记在行上
    assert len(with_card) == 11
    assert all(
        (run.pit, run.pit_pattern, run.card_pin)
        == (CARD_OBJ.pit.name, CARD_OBJ.pit.pattern, CARD_OBJ.pin)
        for run in with_card
    )

    _finish(spec, hits=5)
    third = pipeline.run_card(settings, CARD_OBJ, echo=said.append)

    assert third.stage == "已出结论" and "可以上线" in third.verdict, third
    assert (spec.results_dir / f"{CARD_OBJ.name}.md").read_text(encoding="utf-8") == third.verdict


def test_run_stops_with_a_verdict_when_the_pit_is_too_rare_or_the_card_is_not_pushed(
    settings_file, console, recall_passed, monkeypatch, consoles_up
) -> None:
    """坑不带卡时出现不到 30%，或者经验服务不送这张卡：不用带卡跑，直接出“不通过”。"""
    settings = load_settings(settings_file)
    spec = open_exam(settings, "gen-golden")
    pipeline.run_card(settings, CARD_OBJ, echo=lambda line: None)
    _finish(spec, hits=1)

    rare = pipeline.run_card(settings, CARD_OBJ, echo=lambda line: None)

    assert rare.stage == "已出结论" and "不通过" in rare.verdict, rare
    assert not [run for run in Ledger(spec.ledger).load() if run.condition is Condition.CARD]

    _finish(spec, hits=6)
    checked = recall_passed
    monkeypatch.setattr(
        pipeline,
        "ask_service",
        lambda spec, runs, card, version: (
            card,
            replace(checked.criterion(), status=Status.FAILED),
        ),
    )
    not_pushed = pipeline.run_card(settings, CARD_OBJ, echo=lambda line: None)

    assert not_pushed.stage == "已出结论" and "不通过" in not_pushed.verdict
    assert "经验服务没有在坑出现时送出这张卡" in not_pushed.notes[0]


def test_run_refuses_a_card_that_cannot_be_examined(settings_file, console, consoles_up) -> None:
    """卡上没有能认的报错，或者它的步骤在考场上还没有起点：说清楚原因，什么都不发起。"""
    settings = load_settings(settings_file)
    bare = ExamCard.candidate(
        "## 标题\n\n- 会遇到什么：文件读不进来。\n- 怎么做：换个编码。", "gen-golden"
    )

    assert pipeline.run_card(settings, bare, echo=lambda line: None).stage == "进不了考场"
    assert (
        pipeline.run_card(settings, replace(CARD_OBJ, node="prepare"), echo=lambda line: None).stage
        == "进不了考场"
    )
    assert console == []


def test_the_run_command_takes_a_card_file_or_a_library_id(
    settings_file, console, tmp_path, consoles_up
) -> None:
    """命令行上给一张卡（候选卡的文件要带 --node 说明来源步骤），考场把能做的先做掉。"""
    card_file = tmp_path / "card.md"
    card_file.write_text(CARD_TEXT, encoding="utf-8")

    result = CliRunner().invoke(
        cli.exam,
        ["--settings", str(settings_file), "run", "--card", str(card_file), "--node", "gen-golden"],
    )

    assert result.exit_code == 0, result.output
    assert "[card] 等运行跑完" in result.output
    assert "有 15 次运行还没结束" in result.output

    without_node = CliRunner().invoke(
        cli.exam, ["--settings", str(settings_file), "run", "--card", str(card_file)]
    )

    assert without_node.exit_code != 0 and "请用 --node 说明它来自哪个步骤" in without_node.output

    unknown = CliRunner().invoke(
        cli.exam, ["--settings", str(settings_file), "run", "--card", "problem-none"]
    )

    assert unknown.exit_code != 0 and "card_library" in unknown.output


def test_shared_runs_are_counted_against_the_pit_of_the_card_being_examined(
    settings_file, console, recall_passed, consoles_up
) -> None:
    """带考卡的运行还没发起时，节点表里没有记下这个坑：读共用运行时也要按正在考的这张卡的坑数。"""
    settings = load_settings(settings_file)
    spec = open_exam(settings, "gen-golden")
    pipeline.run_card(settings, CARD_OBJ, echo=lambda line: None)
    first = next(run for run in Ledger(spec.ledger).load() if run.run_id == "run1")
    # 行上还有别的卡考过的坑数出来的次数
    Ledger(spec.ledger).upsert([replace(first, pit_counts={"别的卡考过的坑": 2})])
    write_databases(
        settings_file.parent / "lanes" / first.lane,
        [{"run_id": "run1", "label": "看不懂的标签"}],
        {"run1-e": [tool(PIT_LINE)], "run1-v": [tool("x"), {"type": "text", "text": "PASS"}]},
    )

    pipeline.refresh(spec, (CARD_OBJ.pit,))

    row = next(run for run in Ledger(spec.ledger).load() if run.run_id == "run1")
    assert row.status == "completed" and row.pit_counts == {
        CARD_OBJ.pit.name: 1,
        "别的卡考过的坑": 2,
    }
    # 别的卡的运行不在这次评审的范围里
    Ledger(spec.ledger).upsert([make_run(Condition.CARD, 77)])
    pipeline.run_review(spec, card=CARD_OBJ.name, echo=lambda line: None)
    assert "card-77" not in {run_id for batch in load_batches(spec) for run_id in batch.run_ids}


def test_the_step_command_shows_where_the_starting_point_of_a_node_comes_from(
    settings_file, tmp_path
) -> None:
    """起点是检查点时，写明是哪一张、在哪个快照仓里。"""
    path = _console(tmp_path)
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    raw["starting_state"] = {
        "snapshot_root": "snapshots",
        "checkpoints": {"events_db": str(path), "run_id": "run1"},
    }
    settings_file.write_text(yaml.safe_dump(raw), encoding="utf-8")

    result = CliRunner().invoke(cli.exam, ["--settings", str(settings_file), "step", "--node", "c"])

    assert result.exit_code == 0, result.output
    assert (
        "起点：检查点 r4（/lanes/lane/runs/full_1/.workflow-controller/snapshots）" in result.output
    )


def test_runs_are_launched_in_waves_that_fit_on_the_disk(
    settings_file, console, monkeypatch
) -> None:
    """数据盘是共用的：剩下的空间留够 min_free_gb 以后，按每次运行约 run_size_gb 算这次最多发起几次。"""
    settings = load_settings(settings_file)
    spec = open_exam(settings, "gen-golden")
    # 剩 51.2 G，要留 40 G，每次 2.8 G：放得下 4 次
    monkeypatch.setattr(
        pipeline.shutil, "disk_usage", lambda _path: SimpleNamespace(free=51.2 * 1024**3)
    )

    assert pipeline.room_for_runs(spec) == 4
    assert len(pipeline.launch_runs(spec, Condition.NO_CARD, 10)) == 4


def test_run_with_wait_keeps_launching_in_waves_until_enough_card_runs_have_finished(
    settings_file, console, recall_passed, consoles_up, monkeypatch
) -> None:
    """加 --wait：一批放不下时分几批发，每批等它跑完再发下一批，发够了才评审、出结论。"""
    settings = load_settings(settings_file)
    spec = open_exam(settings, "gen-golden")
    pipeline.run_card(settings, CARD_OBJ, echo=lambda line: None)
    _finish(spec, hits=5)
    monkeypatch.setattr(pipeline, "room_for_runs", lambda spec: 6)
    # 等待 = 这批运行都跑完（都不踩坑、评审都照卡做）
    monkeypatch.setattr(
        pipeline, "wait_for_runs", lambda spec, timeout, interval, echo: _finish(spec, hits=5)
    )

    result = pipeline.run_card(settings, CARD_OBJ, wait=True, echo=lambda line: None)

    assert result.stage == "已出结论" and "可以上线" in result.verdict, result
    assert len([run for run in Ledger(spec.ledger).load() if run.condition is Condition.CARD]) == 11


def test_the_verdict_is_judged_on_the_rows_the_review_just_updated(
    settings_file, console, recall_passed, consoles_up, monkeypatch
) -> None:
    """评审把“照卡做”记进节点表以后，出结论要用最新的行，不能用评审前读的那份。"""
    settings = load_settings(settings_file)
    spec = open_exam(settings, "gen-golden")
    pipeline.run_card(settings, CARD_OBJ, echo=lambda line: None)
    _finish(spec, hits=5)
    # 等待 = 这批运行都跑完；评审 = 带考卡的行都记成照卡做
    monkeypatch.setattr(
        pipeline, "wait_for_runs", lambda spec, timeout, interval, echo: _finish(spec, hits=5)
    )

    def reviewed(spec, *, keep_waiting, timeout, interval, echo, card):
        rows = Ledger(spec.ledger).load()
        Ledger(spec.ledger).upsert(
            [replace(run, followed="yes") for run in rows if run.condition is Condition.CARD]
        )
        return len(rows), []

    monkeypatch.setattr(pipeline, "run_review", reviewed)

    result = pipeline.run_card(settings, CARD_OBJ, wait=True, echo=lambda line: None)

    assert "代理照卡做 | 通过 | 大模型评审：11 次运行里 11 次照卡做" in result.verdict, (
        result.verdict
    )
