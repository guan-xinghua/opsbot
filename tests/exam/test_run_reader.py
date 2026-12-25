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

"""从控制台记录和会话记录里读出一次运行的过程。"""

from workflow_controller.exam.console import ConsoleUnavailableError
from workflow_controller.exam.model import NO_CARD, Condition
from workflow_controller.exam.run_reader import RunReader
from workflow_controller.exam.spec import load_spec

from tests.exam.conftest import (
    CARD,
    IRRELEVANT,
    PIT,
    PIT_LINE,
    make_run,
    text,
    tool,
    write_databases,
)


def test_one_run_becomes_one_row_with_rounds_calls_pits_and_verdicts(spec_file) -> None:
    write_databases(
        spec_file.parent / "lanes/exam-a",
        [
            {
                "run_id": "r1",
                "work_dir": "/w/exam-gen-golden-exam-a_1",
                "label": "考场 · gen-golden · 不带卡",
            }
        ],
        {
            "r1-e": [tool(f"traceback\n{PIT_LINE}"), tool("ok"), text("做完了")],
            "r1-v": [tool(PIT_LINE), text("看一下\n\nFAIL\n")],
        },
    )
    spec = load_spec(spec_file)

    rows = RunReader(spec, spec.lanes[Condition.NO_CARD], "snapshot:current").read()

    assert len(rows) == 1
    run = rows[0]
    assert (run.run_id, run.condition, run.card, run.rounds) == (
        "r1",
        Condition.NO_CARD,
        NO_CARD,
        1,
    )
    assert (run.passed, run.verdicts, run.pit_counts) == (True, ("FAIL",), {PIT: 2})
    assert (run.executor_tool_calls, run.verifier_tool_calls, run.model) == (2, 1, "model-a")
    assert (run.state_version, run.work_dir) == ("snapshot:current", "/w/exam-gen-golden-exam-a_1")


def test_verifier_without_pass_fail_line_is_recorded_as_such(spec_file) -> None:
    write_databases(
        spec_file.parent / "lanes/exam-b",
        [{"run_id": "r2", "label": "考场 · gen-golden · 带考卡 · 不要扫整个运行目录"}],
        {"r2-v": [text("我觉得不行")]},
    )
    spec = load_spec(spec_file)

    run = RunReader(spec, spec.lanes[Condition.CARD], "snapshot:current").read()[0]

    assert (run.condition, run.card, run.verdicts) == (Condition.CARD, CARD, ("没有结论行",))


def test_the_ledger_says_what_a_run_is_when_its_label_does_not(spec_file) -> None:
    write_databases(
        spec_file.parent / "lanes/exam-c", [{"run_id": "r9", "label": "随便起的名字"}], {}
    )
    spec = load_spec(spec_file)
    known = {"r9": make_run(Condition.IRRELEVANT_CARD, 9, card=IRRELEVANT)}

    rows = RunReader(spec, spec.lanes[Condition.IRRELEVANT_CARD], "snapshot:current").read(known)

    assert [(run.condition, run.card) for run in rows] == [(Condition.IRRELEVANT_CARD, IRRELEVANT)]


def test_runs_that_nobody_can_identify_are_left_out_and_scratch_is_removed(spec_file) -> None:
    write_databases(spec_file.parent / "lanes/exam-b", [{"run_id": "r2", "label": "别的实验"}], {})
    spec = load_spec(spec_file)

    assert RunReader(spec, spec.lanes[Condition.CARD], "snapshot:current").read() == []
    assert list(spec.scratch_dir.iterdir()) == []


def test_a_lane_that_has_never_run_reads_as_empty(spec_file) -> None:
    spec = load_spec(spec_file)

    assert RunReader(spec, spec.lanes[Condition.NO_CARD], "snapshot:current").read() == []


def test_whether_the_note_arrived_is_read_from_the_plugin(spec_file, monkeypatch) -> None:
    write_databases(
        spec_file.parent / "lanes/exam-b",
        [{"run_id": "r2", "label": "考场 · gen-golden · 带考卡 · 不要扫整个运行目录"}],
        {"r2-e": [tool("ok")]},
    )
    spec = load_spec(spec_file)
    views = {"own-r2-e": {"pushes": [{"where": "node_start", "fixed_note": True}]}}

    def recall(self, session_id):
        return views.get(session_id)

    monkeypatch.setattr("workflow_controller.exam.run_reader.LaneConsole.recall_view", recall)

    run = RunReader(spec, spec.lanes[Condition.CARD], "snapshot:current").read()[0]

    assert run.note_delivered is True


def test_when_the_plugin_forgets_the_session_the_console_log_answers(
    spec_file, monkeypatch
) -> None:
    write_databases(
        spec_file.parent / "lanes/exam-b",
        [{"run_id": "r2", "label": "考场 · gen-golden · 带考卡 · 不要扫整个运行目录"}],
        {"r2-e": [tool("ok")]},
    )
    spec = load_spec(spec_file)
    monkeypatch.setattr(
        "workflow_controller.exam.run_reader.LaneConsole.recall_view", lambda self, key: None
    )
    log = spec_file.parent / "lanes/exam-b/logs/web.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        '127.0.0.1 [23/Dec/2026:01:00:10 +0000] "POST /plugins/crowdmemory/after-tool HTTP/1.1"'
        ' 200 6944 "-" "opencode/1.19.5"\n',
        encoding="utf-8",
    )

    run = RunReader(spec, spec.lanes[Condition.CARD], "snapshot:current").read()[0]

    assert run.note_delivered is True
    log.unlink()
    assert (
        RunReader(spec, spec.lanes[Condition.CARD], "snapshot:current").read()[0].note_delivered
        is None
    )


def test_a_console_that_does_not_answer_leaves_the_question_open(spec_file, monkeypatch) -> None:
    write_databases(
        spec_file.parent / "lanes/exam-b",
        [{"run_id": "r2", "label": "考场 · gen-golden · 带考卡"}],
        {},
    )
    spec = load_spec(spec_file)

    def recall(self, session_id):
        raise ConsoleUnavailableError("控制台接口没有应答")

    monkeypatch.setattr("workflow_controller.exam.run_reader.LaneConsole.recall_view", recall)

    assert (
        RunReader(spec, spec.lanes[Condition.CARD], "snapshot:current").read()[0].note_delivered
        is None
    )
