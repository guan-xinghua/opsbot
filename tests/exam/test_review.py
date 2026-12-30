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

"""大模型评审：写记录、发起评审、把结论记进节点表，出结论时用这些结论。"""

import json
from dataclasses import replace
from pathlib import Path

from click.testing import CliRunner

import workflow_controller.exam.cli as cli
import workflow_controller.exam.pipeline as pipeline
from workflow_controller.exam.ledger import Ledger
from workflow_controller.exam.model import Condition
from workflow_controller.exam.review import (
    UNKNOWN,
    Trace,
    case_text,
    collect,
    load_batches,
    plan,
    read_verdict,
    review_root,
)
from workflow_controller.exam.run_reader import RunReader
from workflow_controller.exam.settings import load_settings
from workflow_controller.exam.steps import open_exam

from tests.exam.conftest import (
    CARD,
    IRRELEVANT,
    FakeState,
    full_table,
    text,
    tool,
    write_databases,
)

CARD_NAME = CARD
WAITING = {"followed": None}


def unreviewed(settings_file: Path) -> list:
    """节点表：评审过的不带卡的运行，和还没有评审的带考卡、带无关的卡的运行。"""
    lanes = ["exam-a", "exam-b", "exam-c"]
    return [
        replace(run, state_version=FakeState.version, lane=lanes[index % 3])
        for index, run in enumerate(full_table(review=WAITING))
    ]


def verdict(folder: Path, number: int, followed: str, evidence: str = "第1条") -> None:
    """模型给一份记录写出的结论。"""
    (folder / "verdicts").mkdir(parents=True, exist_ok=True)
    (folder / "verdicts" / f"verdict_{number}.txt").write_text(
        json.dumps({"case": number, "followed": followed, "violated": "no", "evidence": evidence}),
        encoding="utf-8",
    )


def healthy_lanes(monkeypatch) -> None:
    """让三条线的控制台看起来都在运行、没有没结束的运行。"""
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    monkeypatch.setattr(cli.LaneConsole, "list_runs", lambda self: [])


def test_runs_are_grouped_by_card_in_batches_of_four() -> None:
    rows = full_table(review=WAITING)

    chunks = plan(rows, skip=set())

    assert [len(chunk) for chunk in chunks] == [4, 4, 1, 4, 1]
    assert all(run.condition is Condition.CARD for run in chunks[0])
    assert all(run.condition is Condition.IRRELEVANT_CARD for run in chunks[-1])


def test_runs_that_need_no_review_or_are_already_taken_are_not_planned() -> None:
    rows = [
        replace(run, status="running") if run.run_id == "card-1" else run
        for run in full_table(review=WAITING)
    ]
    rows.append(replace(rows[10], run_id="card-old", void=True))
    rows.append(replace(rows[10], run_id="card-done", followed="yes"))

    chunks = plan(rows, skip={"card-2"})

    planned = [run.run_id for chunk in chunks for run in chunk]
    assert "no_card-1" not in planned
    assert "card-1" not in planned  # 还没跑完
    assert "card-old" not in planned  # 作废的
    assert "card-done" not in planned  # 已经评审过
    assert "card-2" not in planned  # 正在评审
    assert len(planned) == 12


def test_a_record_shows_the_card_the_prompt_and_what_the_agent_did() -> None:
    run = full_table()[10]
    trace = Trace(
        prompt="节点开始。报错出现时……",
        steps=(
            {"said": "我先看一下目录"},
            {"tool": "bash", "input": json.dumps({"command": "ls -la"}), "output": "a.py\nb.py"},
            {
                "tool": "edit",
                "input": json.dumps({"filePath": "/w/a.py", "new_string": "import os\n"}),
                "output": "",
            },
        ),
    )

    text_ = case_text(run, trace)

    assert text_.startswith("### 一、代理收到的卡")
    assert "不要扫整个运行目录" in text_
    assert "### 二、代理拿到的任务提示（节选）\n节点开始。报错出现时……" in text_
    assert "1. （代理说）我先看一下目录" in text_
    assert "2. [bash] ls -la  输出：a.py ⏎ b.py" in text_
    assert "3. [edit] /w/a.py  内容开头：import os ⏎ " in text_
    assert "节点通过；坑出现了 0 处" in text_


def test_a_record_without_a_session_says_so() -> None:
    assert "这次运行的会话记录已经找不到了" in case_text(full_table()[10], None)


def test_a_verdict_file_is_read_and_a_broken_one_is_not_taken(tmp_path) -> None:
    good = tmp_path / "good.txt"
    good.write_text('{"case": 1, "followed": "na", "violated": "yes", "evidence": "卡里只有提醒"}')
    broken = tmp_path / "broken.txt"
    broken.write_text("我觉得代理照卡做了")
    odd = tmp_path / "odd.txt"
    odd.write_text('{"case": 1, "followed": "maybe", "violated": "no", "evidence": ""}')

    assert read_verdict(good) == ("na", "yes", "卡里只有提醒")
    assert read_verdict(broken) == ("", "", "结论文件不是一行 JSON：我觉得代理照卡做了")
    assert read_verdict(odd)[0] == ""


def test_collect_writes_the_answers_into_the_table(settings_file) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")
    rows = unreviewed(settings_file)
    run_ids = [run.run_id for run in rows if run.condition is not Condition.NO_CARD]
    for name, lane_run, taken in (("r001", "j1", run_ids[:4]), ("r002", "j2", run_ids[4:8])):
        folder = review_root(spec) / name
        (folder / "verdicts").mkdir(parents=True)
        for number in range(1, len(taken) + 1):
            if name == "r002" and number == 4:
                continue  # r002 还差最后一份结论
            verdict(folder, number, "yes")
        (review_root(spec) / "batches.jsonl").open("a", encoding="utf-8").write(
            json.dumps({"name": name, "lane": "exam-b", "run_id": lane_run, "run_ids": taken})
            + "\n"
        )

    updated, open_batches = collect(spec, rows)

    answered = {run.run_id: run.followed for run in updated}
    assert [answered[run_id] for run_id in run_ids[:7]] == ["yes"] * 7
    assert answered[run_ids[7]] == ""  # r002 还差一份结论
    assert answered[run_ids[8]] == ""
    assert [batch.name for batch in open_batches] == ["r002"]
    assert all(run.review == "第1条" for run in updated if run.followed)


def test_runs_launched_before_the_card_text_was_recorded_cannot_be_reviewed(settings_file) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")
    rows = [replace(run, card_text="") for run in unreviewed(settings_file)]

    updated, _ = collect(spec, rows)

    card = next(run for run in updated if run.condition is Condition.CARD)
    assert card.followed == UNKNOWN
    assert "没有记下卡的原文" in card.review
    assert not any(run.followed for run in updated if run.condition is Condition.NO_CARD)


def test_an_irrelevant_card_run_without_the_recorded_text_takes_it_from_the_settings(
    settings_file,
) -> None:
    """带无关卡的运行，代理收到的卡就是机器设置里那一张：旧行没记原文时从那里补上，照样能评审。"""
    spec = open_exam(load_settings(settings_file), "gen-golden")
    rows = [replace(run, card_text="") for run in unreviewed(settings_file)]

    updated, _ = collect(spec, rows)

    irrelevant = next(run for run in updated if run.condition is Condition.IRRELEVANT_CARD)
    assert irrelevant.card_text == spec.irrelevant_card.read_text(encoding="utf-8")
    assert not irrelevant.followed

    # 以前因为没记原文被记成“评审不了”的，补上原文后重新排进评审
    marked = [
        replace(run, followed=UNKNOWN, review="发起时没有记下卡的原文，评审不了") for run in updated
    ]
    reopened, _ = collect(spec, marked)
    assert not any(run.followed for run in reopened if run.condition is Condition.IRRELEVANT_CARD)


def test_traces_come_from_the_executor_session_of_each_run(settings_file) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")
    write_databases(
        settings_file.parent / "lanes/exam-b",
        [{"run_id": "run-1"}, {"run_id": "run-2"}],
        {
            "run-1-e": [
                text('"$WORK_DIR/runs/x"'),
                text("节点开始。遇到报错时按卡上的做法处理。"),
                tool("ok"),
                text("我来改一下"),
            ],
            "run-1-v": [text("验证：PASS")],
        },
    )

    found = RunReader(spec, spec.lanes["card"], "snapshot:fake").traces(["run-1", "run-2"])

    assert set(found) == {"run-1", "run-2"}
    assert found["run-2"] == Trace(prompt="", steps=())  # 有会话、但里面什么都没记
    assert found["run-1"].prompt == "节点开始。遇到报错时按卡上的做法处理。"
    assert ["tool" in step for step in found["run-1"].steps] == [True, False]
    assert found["run-1"].steps[1] == {"said": "我来改一下"}
    assert not any(spec.scratch_dir.iterdir())  # 临时拷贝已经删掉


def test_review_launches_batches_on_free_lanes_and_takes_the_answers_back(
    settings_file, console, monkeypatch
) -> None:
    args = ["--settings", str(settings_file)]
    Ledger(open_exam(load_settings(settings_file), "gen-golden").ledger).save(
        unreviewed(settings_file)
    )
    spec = open_exam(load_settings(settings_file), "gen-golden")
    healthy_lanes(monkeypatch)
    bodies = recording(monkeypatch)

    first = CliRunner().invoke(cli.exam, [*args, "review", "--node", "gen-golden"])

    assert "新记下 0 次评审结果" in first.output, first.output
    assert "还有 14 次没有评审结果" in first.output
    assert "跑完后运行 exam review 收回结论" in first.output
    assert len(bodies) == 3  # 三条线都空着，各发起一批
    assert [body["label"] for body in bodies] == [
        "考场评审 · gen-golden · r001",
        "考场评审 · gen-golden · r002",
        "考场评审 · gen-golden · r003",
    ]
    assert bodies[0]["params"] == {"runtime": "opencode", "max_iterations": 3, "model": "model-a"}
    assert bodies[0]["work_dir"] == str(review_root(spec) / "r001")
    assert (review_root(spec) / "workflow.yaml").is_file()
    case = (review_root(spec) / "r001/cases/case_1.txt").read_text(encoding="utf-8")
    assert "不要扫整个运行目录" in case
    assert "这次运行的会话记录已经找不到了" in case  # 这条线上还没有会话记录
    assert [batch.run_id for batch in load_batches(spec)] == ["j1", "j2", "j3"]
    assert not Ledger(spec.ledger).load()[10].followed

    # 前三批评审没有写出结论就结束了：再运行时这些运行重新排一批，不卡住
    CliRunner().invoke(cli.exam, [*args, "review", "--node", "gen-golden"])
    assert len(bodies) == 6
    assert bodies[3]["label"].endswith("r004")

    # 模型给 r004、r005 写出了结论
    for name in ("r004", "r005"):
        for number in range(1, 5):
            verdict(review_root(spec) / name, number, "yes")
    taken = CliRunner().invoke(cli.exam, [*args, "review", "--node", "gen-golden", "--evidence"])

    assert "新记下 8 次评审结果" in taken.output, taken.output
    assert "card-1  不要扫整个运行目录  照卡做：yes" in taken.output
    assert "依据：第1条" in taken.output
    rows = {run.run_id: run for run in Ledger(spec.ledger).load()}
    assert rows["card-1"].followed == "yes"
    assert rows["card-1"].violated == "no"
    assert rows["irrelevant_card-1"].followed == ""


def recording(monkeypatch) -> list[dict]:
    """记下发起的评审运行，按顺序给一个编号。"""
    bodies: list[dict] = []
    monkeypatch.setattr(
        cli.LaneConsole,
        "create_run",
        lambda self, body: bodies.append(body) or {"run_id": f"j{len(bodies)}"},
    )
    return bodies


def test_review_waits_until_every_card_run_has_an_answer(
    settings_file, console, monkeypatch
) -> None:
    """带 --wait：评审运行占着线；一批写出结论后，这条线空出来就接着发起下一批，直到都评审完。"""
    args = ["--settings", str(settings_file)]
    Ledger(open_exam(load_settings(settings_file), "gen-golden").ledger).save(
        unreviewed(settings_file)
    )
    running: dict[str, Path] = {}  # 还在跑的评审运行：编号 → 它的目录
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)
    monkeypatch.setattr(
        cli.LaneConsole,
        "list_runs",
        lambda self: [{"run_id": run_id, "status": "running"} for run_id in running],
    )
    recording(monkeypatch)
    real_create = cli.LaneConsole.create_run

    def create(self, body):
        answer = real_create(self, body)
        running[answer["run_id"]] = Path(body["work_dir"])
        return answer

    def a_little_later(seconds: float) -> None:
        """最早发起的那批评审这时写出了结论。"""
        del seconds
        run_id, folder = next(iter(running.items()))
        for case in sorted((folder / "cases").glob("case_*.txt")):
            text_ = case.read_text(encoding="utf-8")
            # 带考卡的运行里代理照卡做了；带无关的卡的运行里没有照无关的卡做
            followed = "yes" if "不要扫整个运行目录" in text_.split("### 二")[0] else "no"
            verdict(folder, int(case.stem.split("_")[1]), followed)
        del running[run_id]

    monkeypatch.setattr(cli.LaneConsole, "create_run", create)
    monkeypatch.setattr(pipeline.time, "sleep", a_little_later)

    done = CliRunner().invoke(
        cli.exam, [*args, "review", "--node", "gen-golden", "--wait", "--interval", "0"]
    )

    assert done.exit_code == 0, done.output
    assert "新记下 14 次评审结果；" in done.output, done.output
    assert "还有 0 次没有评审结果" in done.output
    assert (
        len(load_batches(open_exam(load_settings(settings_file), "gen-golden"))) == 5
    )  # 带考卡 9 次分三批，带无关的卡 5 次分两批
    assert all(
        run.followed
        for run in Ledger(open_exam(load_settings(settings_file), "gen-golden").ledger).load()
        if run.card_text
    )


def test_review_leaves_a_busy_lane_alone(settings_file, console, monkeypatch) -> None:
    args = ["--settings", str(settings_file)]
    Ledger(open_exam(load_settings(settings_file), "gen-golden").ledger).save(
        unreviewed(settings_file)
    )
    # 第一条线上有一次考场的运行还没结束
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: True)

    def list_runs(self):
        return [{"run_id": "exam-run", "status": "running"}] if self._lane.lane == "exam-a" else []

    monkeypatch.setattr(cli.LaneConsole, "list_runs", list_runs)
    bodies = recording(monkeypatch)

    CliRunner().invoke(cli.exam, [*args, "review", "--node", "gen-golden"])

    assert [body["work_dir"].rsplit("/", 1)[-1] for body in bodies] == ["r001", "r002"]
    assert [
        batch.lane for batch in load_batches(open_exam(load_settings(settings_file), "gen-golden"))
    ] == ["exam-b", "exam-c"]


def test_the_verdict_uses_the_review_and_waits_for_it(
    settings_file, console, monkeypatch, recall_passed
) -> None:
    args = ["--settings", str(settings_file)]
    Ledger(open_exam(load_settings(settings_file), "gen-golden").ledger).save(
        unreviewed(settings_file)
    )
    healthy_lanes(monkeypatch)
    monkeypatch.setattr(pipeline.time, "sleep", lambda seconds: None)
    real_create = cli.LaneConsole.create_run

    def create(self, body):
        answer = real_create(self, body)
        folder = Path(body["work_dir"])
        for case in sorted((folder / "cases").glob("case_*.txt")):
            number = int(case.stem.split("_")[1])
            text_ = case.read_text(encoding="utf-8")
            # 带考卡的运行里代理照卡做了；带无关的卡的运行里没有照无关的卡做
            followed = "yes" if "不要扫整个运行目录" in text_.split("### 二")[0] else "no"
            verdict(folder, number, followed, "第1条：代理执行了卡上的命令")
        return answer

    monkeypatch.setattr(cli.LaneConsole, "create_run", create)

    waiting = CliRunner().invoke(
        cli.exam, [*args, "verdict", "--node", "gen-golden", "--card", CARD_NAME]
    )
    assert "9 次运行还没有评审结果" in waiting.output

    CliRunner().invoke(
        cli.exam, [*args, "review", "--node", "gen-golden", "--wait", "--interval", "0"]
    )
    judged = CliRunner().invoke(
        cli.exam, [*args, "verdict", "--node", "gen-golden", "--card", CARD_NAME]
    )

    assert "可以上线" in judged.output, judged.output
    assert "大模型评审：9 次运行里 9 次照卡做" in judged.output
    assert "5 次运行里 5 次没有照无关的卡做" in judged.output
    assert IRRELEVANT not in judged.output


def test_a_lane_whose_console_is_down_is_not_used(settings_file, console, monkeypatch) -> None:
    args = ["--settings", str(settings_file)]
    Ledger(open_exam(load_settings(settings_file), "gen-golden").ledger).save(
        unreviewed(settings_file)
    )
    monkeypatch.setattr(cli.LaneConsole, "healthy", lambda self: self._lane.lane != "exam-b")
    monkeypatch.setattr(cli.LaneConsole, "list_runs", lambda self: [])
    recording(monkeypatch)

    CliRunner().invoke(cli.exam, [*args, "review", "--node", "gen-golden"])

    assert sorted(
        batch.lane for batch in load_batches(open_exam(load_settings(settings_file), "gen-golden"))
    ) == [
        "exam-a",
        "exam-c",
    ]
