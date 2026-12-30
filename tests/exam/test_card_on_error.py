# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License ("the "License");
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

"""“报错以后才送卡”：第四种情况怎么配、怎么起只带一张卡的经验服务、怎么发起、怎么对照。# Copyright (c) 2026 Workflow Controller Contributors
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

"""

import json
import os
import signal
import sys
import textwrap
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
import workflow_controller.exam.pipeline as pipeline
from workflow_controller.exam import card_service
from workflow_controller.exam.card_service import CardServiceError, ServiceState
from workflow_controller.exam.contrast import contrast_rows, to_markdown
from workflow_controller.exam.delivery import recalled_in_view
from workflow_controller.exam.lanes import Card, Lane, card_for
from workflow_controller.exam.model import Condition, ExamRun, encode_run
from workflow_controller.exam.run_reader import RunReader
from workflow_controller.exam.settings import load_settings
from workflow_controller.exam.spec import SpecError
from workflow_controller.exam.steps import open_exam

from .conftest import FakeState, tool, write_databases

CARD = "库卡_rr_problem-abc"
PIT = "内核编译报错"


@pytest.fixture
def on_error_spec(settings_file):
    """在能用的考场定义上加第四条线（报错以后才送卡）和起服务用的 Python。"""
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    raw["lanes"]["gen-golden"][Condition.CARD_ON_ERROR.value] = {
        "lane": "exam-d",
        "web_port": 18663,
        "hook_port": 18863,
    }
    # 起服务用的 Python：由 fake_runtime 换成一个假的服务
    raw["replay"] = {"python": str(settings_file.parent / "replay-python")}
    settings_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    config = settings_file.parent / "lanes/exam-d/settings/plugins/crowdmemory/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("# 这条线的插件\nenabled: true\n", encoding="utf-8")
    return open_exam(load_settings(settings_file), "gen-golden")


def _pins(path: Path, *refs: str) -> Path:
    path.write_text(
        json.dumps(
            [
                {
                    "record_ref": ref,
                    "note": {"title": f"卡 {ref}", "what": "报错：x", "learned": "改 y"},
                }
                for ref in refs
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


# ---- 考场定义 ----


def test_the_fourth_lane_is_optional(settings_file) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")

    assert Condition.CARD_ON_ERROR not in spec.lanes


def test_the_fourth_lane_needs_the_replay_python(settings_file) -> None:
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    raw["lanes"]["gen-golden"][Condition.CARD_ON_ERROR.value] = {
        "lane": "exam-d",
        "web_port": 18663,
        "hook_port": 18863,
    }
    settings_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with pytest.raises(SpecError, match="card_on_error"):
        open_exam(load_settings(settings_file), "gen-golden")


def test_an_unknown_lane_is_still_explained(settings_file) -> None:
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    raw["lanes"]["gen-golden"]["maybe_card"] = raw["lanes"]["gen-golden"].pop("card")
    settings_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    with pytest.raises(ValueError, match="maybe_card"):
        open_exam(load_settings(settings_file), "gen-golden")


# ---- 线 ----


def test_no_card_is_put_in_the_note_when_the_card_comes_after_the_error(settings_file) -> None:
    irrelevant = Card("无关卡:irrelevant", "要用相对导入")

    assert card_for(Condition.CARD_ON_ERROR, Card("a", "卡"), irrelevant) is None
    assert card_for(Condition.CARD, Card("a", "卡"), irrelevant).name == "a"


def test_the_endpoint_is_changed_and_put_back_with_the_comments_kept(settings_file) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")
    lane = Lane(spec, spec.lanes[Condition.CARD])

    before = lane.endpoint()
    previous = lane.set_endpoint("/tmp/exam-card-service/endpoint.json")

    assert (before, previous) == ("", "")
    assert lane.endpoint() == "/tmp/exam-card-service/endpoint.json"
    assert lane.set_endpoint(previous) == "/tmp/exam-card-service/endpoint.json"
    assert lane.endpoint() == ""
    text = lane.plugin_config.read_text(encoding="utf-8")
    assert text.startswith("#") or "enabled: true" in text
    assert yaml.safe_load(text) == {"enabled": True}


# ---- 送到了没有 ----


def test_a_card_pushed_after_a_failed_step_counts_as_delivered() -> None:
    step = {"where": "step", "records": ["rr_problem-abc"], "cards": [{"record_ref": "rr"}]}
    opening = {"where": "node_start", "fixed_note": True}

    assert recalled_in_view({"pushes": [opening, step]}) is True
    assert recalled_in_view({"pushes": [opening]}) is False
    assert recalled_in_view({"pushes": []}) is False
    assert recalled_in_view({}) is None


def test_the_reader_looks_for_a_pushed_card_in_an_on_error_run(settings_file, monkeypatch) -> None:
    write_databases(
        settings_file.parent / "lanes/exam-b",
        [{"run_id": "r2", "label": f"考场 · gen-golden · 报错以后才送卡 · {CARD}"}],
        {"r2-e": [tool("ok")]},
    )
    spec = open_exam(load_settings(settings_file), "gen-golden")
    views = {
        "own-r2-e": {"pushes": [{"where": "node_start", "fixed_note": True}]},
    }
    monkeypatch.setattr(
        "workflow_controller.exam.run_reader.LaneConsole.recall_view",
        lambda self, key: views.get(key),
    )

    run = RunReader(spec, spec.lanes[Condition.CARD], "snapshot:current").read()[0]

    assert (run.condition, run.card, run.note_delivered) == (Condition.CARD_ON_ERROR, CARD, False)
    views["own-r2-e"]["pushes"].append({"where": "step", "records": ["rr_problem-abc"]})
    assert (
        RunReader(spec, spec.lanes[Condition.CARD], "snapshot:current").read()[0].note_delivered
        is True
    )


# ---- 服务 ----


@pytest.fixture
def fake_runtime(tmp_path, monkeypatch) -> list[str]:
    """一个假的经验服务：收到 serve-dev 就写下 endpoint.json，然后一直等着。"""
    script = tmp_path / "fake_runtime.py"
    script.write_text(
        textwrap.dedent(
            """
            import json, pathlib, sys, time
            root = pathlib.Path(sys.argv[sys.argv.index("--state-root") + 1])
            (root / "endpoint.json").write_text(json.dumps({"socket_path": "x"}))
            print("fake runtime ready", flush=True)
            while True:
                time.sleep(0.2)
            """
        ),
        encoding="utf-8",
    )
    wrapper = tmp_path / "replay-python"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    touched = []
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    monkeypatch.setattr(cli.LaneConsole, "unfinished_runs", lambda self: [])
    monkeypatch.setattr(cli.LaneConsole, "wait_ready", lambda self, timeout=90.0: True)
    monkeypatch.setattr(
        cli.LaneConsole, "stop", lambda self: touched.append(("stop", self._lane.lane)) or ""
    )
    monkeypatch.setattr(
        cli.LaneConsole,
        "start",
        lambda self: touched.append(("start", self._lane.lane)) or "",
    )
    return touched


def test_the_service_is_started_the_lane_is_wired_to_it_and_everything_is_undone(
    on_error_spec, tmp_path, fake_runtime
) -> None:
    spec = on_error_spec
    pins = _pins(tmp_path / "pins.json", "rr_problem-abc", "rr_problem-def")
    lane = Lane(spec, spec.lanes[Condition.CARD_ON_ERROR])

    state = card_service.start(spec, card_service.select_pin(pins, CARD), CARD)
    try:
        assert card_service.alive(state) is True
        assert Path(state.endpoint).is_file()
        assert (
            json.loads((Path(state.root) / "pins.json").read_text(encoding="utf-8"))[0][
                "record_ref"
            ]
            == "rr_problem-abc"
        )
        assert lane.endpoint() == state.endpoint
        assert fake_runtime == [("stop", "exam-d"), ("start", "exam-d")]
        with pytest.raises(CardServiceError, match="已经有一个服务"):
            card_service.start(spec, {"record_ref": "x"}, "另一张")
    finally:
        said = card_service.stop(spec)

    assert "已停" in said and "改回" in said
    assert card_service.load(spec) is None
    assert lane.endpoint() == ""
    assert not card_service.service_dir(spec).exists()
    assert fake_runtime[2:] == [("stop", "exam-d"), ("start", "exam-d")]
    assert card_service.stop(spec) == "没有记着正在运行的服务，不用停"


def test_a_service_that_is_already_gone_is_not_mistaken_for_a_live_one(
    on_error_spec, tmp_path, fake_runtime
) -> None:
    spec = on_error_spec
    state = card_service.start(spec, {"record_ref": "x"}, CARD)
    os.kill(state.pid, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while card_service.alive(state) and time.monotonic() < deadline:
        time.sleep(0.1)

    assert card_service.alive(state) is False
    assert "已经不在了" in card_service.stop(spec)
    assert Lane(spec, spec.lanes[Condition.CARD_ON_ERROR]).endpoint() == ""


def test_a_running_lane_stops_the_console_from_being_restarted(
    on_error_spec, fake_runtime, monkeypatch
) -> None:
    spec = on_error_spec
    monkeypatch.setattr(
        cli.LaneConsole, "unfinished_runs", lambda self: [{"run_id": "r1"}], raising=False
    )

    with pytest.raises(CardServiceError, match="还有运行没结束"):
        card_service.start(spec, {"record_ref": "x"}, CARD)
    assert card_service.load(spec) is None


def test_a_pin_is_picked_by_name_or_by_being_the_only_one(tmp_path) -> None:
    two = _pins(tmp_path / "two.json", "rr_problem-abc", "rr_problem-def")

    assert card_service.select_pin(two, CARD)["record_ref"] == "rr_problem-abc"
    assert card_service.select_pin(two, "rr_problem-def")["record_ref"] == "rr_problem-def"
    one = _pins(tmp_path / "one.json", "zzz")
    assert card_service.select_pin(one, CARD)["record_ref"] == "zzz"
    with pytest.raises(CardServiceError, match="没有 库卡_x 这张卡"):
        card_service.select_pin(two, "库卡_x")
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    with pytest.raises(CardServiceError, match="不是 JSON"):
        card_service.select_pin(tmp_path / "bad.json", CARD)


# ---- 发起 ----


def _service_present(monkeypatch, spec, endpoint: Path) -> None:
    """假装只带这张卡的服务在运行，这条线的插件接着它。"""
    monkeypatch.setattr(
        card_service,
        "load",
        lambda spec: ServiceState(
            pid=os.getpid(),
            root="",
            endpoint=str(endpoint),
            lane=spec.lanes[Condition.CARD_ON_ERROR].lane,
            card=CARD,
            previous_endpoint="",
        ),
    )
    monkeypatch.setattr(card_service, "alive", lambda state: True)
    Lane(spec, spec.lanes[Condition.CARD_ON_ERROR]).set_endpoint(str(endpoint))


def test_an_on_error_run_carries_the_card_only_in_the_service(
    settings_file, on_error_spec, monkeypatch, tmp_path
) -> None:
    spec = on_error_spec
    monkeypatch.setattr(pipeline, "build_starting_state", lambda spec: FakeState())
    bodies = []

    def create(self, body):
        bodies.append(body)
        return {"run_id": "run9"}

    monkeypatch.setattr(cli.LaneConsole, "create_run", create)
    lane = Lane(spec, spec.lanes[Condition.CARD_ON_ERROR])
    lane.register_note()
    pins = _pins(tmp_path / "pins.json", "rr_problem-abc")
    (tmp_path / "text.md").write_text("【群体记忆】以下记录与当前情况相关……", encoding="utf-8")

    # 服务没有起来：不发起，说清楚原因
    missing = CliRunner().invoke(
        cli.exam,
        [
            "--settings",
            str(settings_file),
            "launch",
            "--node",
            "gen-golden",
            "--condition",
            "card_on_error",
            "--card-pin-file",
            str(pins),
            "--card-name",
            CARD,
        ],
    )
    assert missing.exit_code != 0 and "service start" in missing.output
    assert bodies == []

    _service_present(monkeypatch, spec, tmp_path / "endpoint.json")
    result = CliRunner().invoke(
        cli.exam,
        [
            "--settings",
            str(settings_file),
            "launch",
            "--node",
            "gen-golden",
            "--condition",
            "card_on_error",
            "--card-pin-file",
            str(pins),
            "--card-name",
            CARD,
            "--card-text-file",
            str(tmp_path / "text.md"),
            "--runs",
            "2",
        ],
    )

    assert result.exit_code == 0, result.output
    assert [body["label"] for body in bodies] == [
        f"考场 · gen-golden · 报错以后才送卡 · {CARD}"
    ] * 2
    rows = [run for run in cli.Ledger(spec.ledger).load() if run.run_id == "run9"]
    assert [(run.condition, run.card, run.card_text) for run in rows[-1:]] == [
        (Condition.CARD_ON_ERROR, CARD, "【群体记忆】以下记录与当前情况相关……")
    ]
    # 提示里只有共用的说明：卡不在节点开始时给
    note = lane.note_path.read_text(encoding="utf-8")
    assert "共用的说明" in note and "卡 rr" not in note and "【群体记忆】" not in note


def test_an_on_error_run_refuses_a_service_that_carries_another_card(
    settings_file, on_error_spec, monkeypatch, tmp_path
) -> None:
    spec = on_error_spec
    monkeypatch.setattr(pipeline, "build_starting_state", lambda spec: FakeState())
    _service_present(monkeypatch, spec, tmp_path / "endpoint.json")
    Lane(spec, spec.lanes[Condition.CARD_ON_ERROR]).register_note()
    pins = _pins(tmp_path / "pins.json", "rr_problem-abc")
    result = CliRunner().invoke(
        cli.exam,
        [
            "--settings",
            str(settings_file),
            "launch",
            "--node",
            "gen-golden",
            "--condition",
            "card_on_error",
            "--card-pin-file",
            str(pins),
            "--card-name",
            "库卡_rr_problem-zzz",
        ],
    )

    assert result.exit_code != 0
    assert "经验服务里带着的是 库卡_rr_problem-abc" in result.output


def test_launch_all_leaves_the_on_error_lane_alone(settings_file, console) -> None:
    result = CliRunner().invoke(
        cli.exam,
        [
            "--settings",
            str(settings_file),
            "launch",
            "--node",
            "gen-golden",
            "--card-file",
            str(settings_file.parent / "cards/card.md"),
            "--card-name",
            "c",
        ],
    )

    assert result.exit_code == 0, result.output

    # “都发”只发三种情况：报错以后才送卡要先起服务，不跟着一起发
    assert [body["label"].split(" · ")[2] for body in console] == ["不带卡", "带考卡", "带无关的卡"]


# ---- 对照 ----


def _run(condition: Condition, **fields) -> ExamRun:
    base = dict(
        run_id=f"{condition.value}-{fields.pop('n', 0)}",
        lane="exam-a",
        condition=condition,
        card=CARD if condition is not Condition.NO_CARD else "无",
        state_version="v",
        model="m",
        started_at="2026-12-26T02:00:00+00:00",
        finished_at="2026-12-26T02:10:00+00:00",
        status="completed",
        rounds=1,
        verdicts=("PASS",),
        executor_tool_calls=10,
        verifier_tool_calls=2,
        pit_counts={PIT: 2},
        note_delivered=True,
    )
    return ExamRun(**{**base, **fields})


def test_contrast_puts_the_three_ways_of_giving_a_card_side_by_side() -> None:
    other = _run(Condition.CARD, n=1, card="别的卡")
    runs = [
        _run(Condition.NO_CARD, n=1, note_delivered=None),
        _run(Condition.NO_CARD, n=2, pit_counts={PIT: 4}, executor_tool_calls=20),
        _run(Condition.NO_CARD, n=3, void=True),
        _run(Condition.CARD, n=2, note_delivered=False),
        _run(
            Condition.CARD_ON_ERROR,
            n=1,
            pit_counts={PIT: 0},
            finished_at="2026-12-26T02:05:00+00:00",
            note_delivered=False,
        ),
        _run(Condition.CARD_ON_ERROR, n=2, note_delivered=True),
        other,
    ]

    rows = contrast_rows(runs, CARD, [PIT])

    assert [(row.condition, row.runs, row.passed) for row in rows] == [
        (Condition.NO_CARD, 2, 2),
        (Condition.CARD, 1, 1),
        (Condition.CARD_ON_ERROR, 2, 2),
    ]
    plain, opening, later = rows
    assert (plain.pits[PIT], plain.stepped[PIT], plain.tool_calls, plain.minutes) == (
        3.0,
        2,
        15.0,
        10.0,
    )
    # 不带卡的运行里“卡送到了没有”多半查不到（提示里本来就没有卡）：查到的那次记作送到了共用的说明
    assert (plain.delivered, plain.known) == (1, 1)
    assert (opening.delivered, opening.known) == (0, 1)
    assert (later.pits[PIT], later.stepped[PIT], later.minutes, later.delivered, later.known) == (
        1.0,
        1,
        7.5,
        1,
        2,
    )
    text = to_markdown(rows, CARD, [PIT])
    assert "| 不带卡 | 2 | 2 | 1.0 | 10.0 分钟 | 15.0 | 1 / 1 | 3.0 / 2 |" in text
    assert "| 报错以后才送卡 | 2 | 2 | 1.0 | 7.5 分钟 | 10.0 | 1 / 2 | 1.0 / 1 |" in text


def test_contrast_of_a_card_that_was_never_given_that_way_shows_dashes() -> None:
    text = to_markdown(contrast_rows([_run(Condition.NO_CARD)], CARD, [PIT]), CARD, [PIT])

    assert "| 带考卡 | 0 | 0 | — | — | — | — | — |" in text
    assert "| 不带卡 | 1 | 1 | 1.0 | 10.0 分钟 | 10.0 | 1 / 1 | 2.0 / 1 |" in text


def test_contrast_reads_the_rows_of_the_first_exam_from_its_own_table(
    settings_file, on_error_spec, monkeypatch, tmp_path
) -> None:
    """“报错以后才送卡”记在另一份节点表里：不带卡和带考卡的行从原来那份读进来。"""
    spec = on_error_spec
    monkeypatch.setattr(pipeline, "build_starting_state", lambda spec: FakeState())
    monkeypatch.setattr(pipeline, "refresh", lambda spec: 0)
    spec.ledger.parent.mkdir(parents=True, exist_ok=True)
    first = spec.ledger.parent / "gen-golden-first.jsonl"
    rows = [
        replace(_run(Condition.NO_CARD, n=1), state_version=FakeState.version, model="model-a"),
        replace(_run(Condition.CARD, n=1), state_version=FakeState.version, model="model-a"),
        replace(
            _run(Condition.CARD_ON_ERROR, n=1), state_version=FakeState.version, model="model-a"
        ),
        replace(
            _run(Condition.CARD_ON_ERROR, n=2),
            state_version="旧的起始状态",
            model="model-a",
        ),
    ]
    for path, mine in ((first, rows[:2]), (spec.ledger, rows[2:])):
        path.write_text("".join(encode_run(run) + "\n" for run in mine), encoding="utf-8")

    result = CliRunner().invoke(
        cli.exam,
        [
            "--settings",
            str(settings_file),
            "contrast",
            "--node",
            "gen-golden",
            "--card",
            CARD,
            "--pit",
            PIT,
            "--ledger",
            str(first),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "| 不带卡 | 1 | 1 |" in result.output
    assert "| 带考卡 | 1 | 1 |" in result.output
    # 起始状态换过的那次不算
    assert "| 报错以后才送卡 | 1 | 1 |" in result.output
