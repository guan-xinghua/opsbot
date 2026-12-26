# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License ("License");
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

"""“自己的坑能不能召回自己”：考场请经验服务自己回答（重放），自己不下判断。

多数测试用一个替身的重放服务（``FakeHost``），看考场怎么取材料、怎么照经验服务的回答下结论。最后一个
测试起真的经验服务：环境变量 ``EXAM_REPLAY_PYTHON`` 指向一个装着 CrowdMemory（``crowdmemory_runtime``）
的 Python 时才跑。
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import ClassVar

import pytest
import yaml
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
import workflow_controller.exam.recall as recall
from workflow_controller.exam.card_note import PROJECT, RECORD_REF, library_note, published_note
from workflow_controller.exam.criteria import Status
from workflow_controller.exam.ledger import Ledger
from workflow_controller.exam.model import Condition
from workflow_controller.exam.recall import check_recall
from workflow_controller.exam.replay import Answer, ReplayHost, ReplayUnavailableError
from workflow_controller.exam.run_reader import RunReader
from workflow_controller.exam.spec import load_spec
from workflow_controller.plugins.crowdmemory.tools import ToolObservation

from tests.exam.conftest import (
    CARD,
    PIT,
    PIT_LINE,
    FakeState,
    call,
    full_table,
    text,
    write_databases,
)

PYTHON = Path("/srv/exam-replay/venv/bin/python")
CARD_TEXT = """写这个节点的产物时要守住的一条

## 用 SpecLoader 检查 golden.py 时，不要让它扫整个运行目录

- 什么时候用：想确认 golden.py 能被加载的时候。
- 会遇到什么：`UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5`，后面跟着一行
  `ERR99999 UNKNOWN application exception`。这不是 golden.py 的问题。
- 怎么做：把 golden.py 单独拷到一个空目录再检查。
  再换一种做法。
- 怎么确认：检查能过。
- 不适用：golden.py 不是脚本时。
"""
STATED = "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5"
TRACEBACK = (
    f'Traceback (most recent call last):\n  File "check.py", line 3, in <module>\n{PIT_LINE}'
)
PUSHED = Answer("pushed", True, False, {"outcome": "pushed", "pushed": 1})
BELOW_FLOOR = Answer("below_floor", False, False, {"outcome": "below_floor", "pushed": 0})


class FakeHost:
    """重放服务的替身：记下收到的记录和失败，按事先给的回答答复。"""

    pins: ClassVar[list] = []
    observations: ClassVar[list] = []
    replies: ClassVar[list] = [PUSHED]

    def __init__(self, python: Path, scratch_dir: Path) -> None:
        self.python, self.scratch_dir = python, scratch_dir

    def start(self, pins) -> None:
        FakeHost.pins = list(pins)

    def ask(self, observations) -> list:
        FakeHost.observations = list(observations)
        return [
            FakeHost.replies[index % len(FakeHost.replies)] for index in range(len(observations))
        ]

    def __enter__(self):
        return self

    def __exit__(self, *_: object) -> None:
        return None


def with_replay(spec_file: Path, python: Path = PYTHON) -> None:
    """考场定义里写上重放用的 Python。"""
    raw = yaml.safe_load(spec_file.read_text(encoding="utf-8"))
    raw["replay"] = {"python": str(python)}
    spec_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")


def no_card_runs(**table) -> list:
    """不带卡的运行，都放在考场定义里的“不带卡”那条线上。"""
    return [
        replace(run, lane="exam-a", state_version=FakeState.version)
        for run in full_table(**table)
        if run.condition is Condition.NO_CARD
    ]


def read_on_lane(spec_file, runs, parts) -> list:
    """给这些运行造会话记录，再按考场的读法读回节点表里的行。"""
    write_databases(
        spec_file.parent / "lanes/exam-a",
        [
            {"run_id": run.run_id, "work_dir": run.work_dir, "label": "考场 · gen-golden · 不带卡"}
            for run in runs
        ],
        parts,
    )
    spec = load_spec(spec_file)
    reader = RunReader(spec, spec.lanes[Condition.NO_CARD], FakeState.version)
    return reader.read({run.run_id: run for run in runs})


def save_runs_with_failures(spec_file: Path) -> None:
    """一张六条标准都能通过的节点表，六次踩到坑的运行都在“不带卡”那条线上，并且留着会话记录。"""
    spec = load_spec(spec_file)
    Ledger(spec.ledger).save(
        [
            replace(
                run,
                lane="exam-a" if run.condition is Condition.NO_CARD else run.lane,
                state_version=FakeState.version,
            )
            for run in full_table()
        ]
    )
    write_databases(
        spec_file.parent / "lanes/exam-a",
        [
            {"run_id": f"no_card-{n}", "work_dir": f"/runs/no_card-{n}", "label": "x"}
            for n in range(1, 7)
        ],
        {f"no_card-{n}-e": [call(TRACEBACK)] for n in range(1, 7)},
    )


@pytest.fixture
def fake_host(monkeypatch) -> type[FakeHost]:
    FakeHost.pins, FakeHost.observations, FakeHost.replies = [], [], [PUSHED]
    monkeypatch.setattr(recall, "ReplayHost", FakeHost)
    return FakeHost


# --- 一张卡发布后的样子 ------------------------------------------------------------------------


def test_a_card_becomes_a_note_with_its_symptom_stated_as_error_lines() -> None:
    """卡发布后是一条笔记：标题是二级标题，现象里反引号内的每一句单列在“报错：”下，后面跟着原来的文字。"""
    note = published_note(CARD_TEXT)

    assert note.title == "用 SpecLoader 检查 golden.py 时，不要让它扫整个运行目录"
    assert note.errors == (STATED, "ERR99999 UNKNOWN application exception")
    assert note.what.splitlines() == [
        "报错：",
        STATED,
        "ERR99999 UNKNOWN application exception",
        "`UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5`，后面跟着一行 "
        "`ERR99999 UNKNOWN application exception`。这不是 golden.py 的问题。",
    ]
    assert (
        note.why == "什么时候用：想确认 golden.py 能被加载的时候。\n不适用：golden.py 不是脚本时。"
    )
    assert note.learned == (
        "怎么做：把 golden.py 单独拷到一个空目录再检查。 再换一种做法。\n怎么确认：检查能过。"
    )
    assert note.no_symptom is False


def test_a_card_symptom_without_any_quoted_text_is_kept_as_written() -> None:
    """“会出现什么”也算这一项；里面没有反引号时，现象就是这一项原来的文字。"""
    note = published_note("## 标题\n\n- 会出现什么：文件读不进来。\n- 怎么做：换个编码。")

    assert (note.errors, note.no_symptom) == ((), False)
    assert note.what == "文件读不进来。"
    assert published_note("## 标题\n\n- 怎么做：换个编码。").no_symptom is True


def test_the_note_is_handed_to_the_replay_host_as_a_published_card() -> None:
    """交给重放服务的是一张发布后的卡：记录号固定，项目是考场，签名由经验服务按发布规则算。"""
    pin = published_note(CARD_TEXT).pin(CARD)

    assert {key: pin[key] for key in ("record_ref", "topic_key", "project", "published")} == {
        "record_ref": RECORD_REF,
        "topic_key": f"{PROJECT}/{CARD}",
        "project": PROJECT,
        "published": True,
    }
    assert set(pin["note"]) == {
        "title",
        "type",
        "scope",
        "phase",
        "what",
        "why",
        "where",
        "learned",
    }
    assert "signatures" not in pin


# --- 库里的卡 ----------------------------------------------------------------------------------


# 卡库发布清单里的一条记录（节选）；代理在正式运行里收到的是经验服务按它整理出来的文字，不是这个样子
LIBRARY_PIN = {
    "record_ref": "rr_problem-abc",
    "topic_key": "work/rr_problem-abc",
    "project": "work",
    "published": True,
    "note": {
        "title": "内核编译报错以后怎么办",
        "type": "bugfix",
        "scope": "project",
        "phase": "session",
        "what": "RuntimeError: Kernel Compilation Error",
        "why": "什么时候用：改完算子定义编译不过的时候。",
        "where": "",
        "learned": "怎么做：重新运行 build.sh。",
    },
}
# 代理收到的文字：已经整理过，按四项式读不出“会遇到什么”
SENT_TEXT = "【群体记忆】以下记录与当前情况相关（按相关性排序，附出处与命中理由）：  [1] 内核编译报错以后怎么办 → 重新运行 build.sh。"


def test_a_library_record_becomes_a_note_without_looking_for_the_four_items() -> None:
    note = library_note(LIBRARY_PIN)

    assert (note.title, note.what, note.learned, note.errors) == (
        "内核编译报错以后怎么办",
        "RuntimeError: Kernel Compilation Error",
        "怎么做：重新运行 build.sh。",
        (),
    )
    assert note.no_symptom is False and note.from_library is True
    assert library_note({"record_ref": "x"}).no_symptom is True
    assert published_note(SENT_TEXT).no_symptom is True


def test_a_library_card_is_handed_to_the_service_as_its_record(spec_file, fake_host) -> None:
    """库里的卡：交给经验服务的是记录本身。按四项式去读代理收到的文字，读不出报错，经验服务一次也不会送出。"""
    spec = load_spec(spec_file)
    with_replay(spec_file)
    spec = load_spec(spec_file)
    runs = read_on_lane(spec_file, no_card_runs(hits={1}), {"no_card-1-e": [call(TRACEBACK)]})

    checked = check_recall(
        spec, runs, SENT_TEXT, CARD, spec.pits[0], FakeState.version, LIBRARY_PIN
    )

    assert checked.criterion().status is Status.PASSED
    assert fake_host.pins == [LIBRARY_PIN]
    assert "用的是库里的记录" in "\n".join(checked.evidence())
    # 不给记录时还是按四项式读代理收到的文字：读不到报错
    bare = check_recall(spec, runs, SENT_TEXT, CARD, spec.pits[0], FakeState.version)
    assert bare.note.no_symptom is True and fake_host.pins[-1]["record_ref"] == RECORD_REF


# --- 照经验服务的回答下结论 --------------------------------------------------------------------


def test_every_failure_at_the_pit_gets_the_card_from_the_service(spec_file, fake_host) -> None:
    spec = load_spec(spec_file)
    with_replay(spec_file)
    spec = load_spec(spec_file)
    runs = read_on_lane(spec_file, no_card_runs(hits={1}), {"no_card-1-e": [call(TRACEBACK)]})

    checked = check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    assert [moment.recalled for moment in checked.moments] == [True]
    assert checked.criterion().status is Status.PASSED
    assert "出现过 1 次失败，1 次经验服务把这张卡送了出来" in checked.criterion().detail
    # 考场只取材料：发过去的是这一张卡发布后的样子，和这一次失败按插件上报时的样子
    assert fake_host.pins == [checked.note.pin(CARD)]
    assert fake_host.observations == [checked.moments[0].call.observation]
    sent = fake_host.observations[0].payload()
    assert sent["ok"] is False and PIT_LINE in sent["error_tail"]
    assert sent["command"] == "python3 -c check"


def test_a_failure_the_service_does_not_push_the_card_for_fails_the_criterion(
    spec_file, fake_host
) -> None:
    """经验服务说这次没有送出这张卡：不通过，依据里是经验服务自己的说法。"""
    FakeHost.replies = [BELOW_FLOOR]
    spec = load_spec(spec_file)
    with_replay(spec_file)
    spec = load_spec(spec_file)
    runs = read_on_lane(spec_file, no_card_runs(hits={1}), {"no_card-1-e": [call(TRACEBACK)]})

    checked = check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    assert checked.criterion().status is Status.FAILED
    assert "0 次经验服务把这张卡送了出来；没送出来的原因：经验服务给这张卡的分数不到推送的门槛" in (
        checked.criterion().detail
    )


def test_a_card_that_holds_back_or_ranks_the_card_says_why(spec_file, fake_host) -> None:
    """命中了但被扣留、要送的文字超限：各有一句说法；反引号里什么都没写的卡附一句提醒。"""
    FakeHost.replies = [
        Answer("withheld", False, True, {"outcome": "withheld", "withheld": 1}),
        Answer("over_chars", False, False, {"outcome": "over_chars"}),
    ]
    spec = load_spec(spec_file)
    with_replay(spec_file)
    spec = load_spec(spec_file)
    runs = read_on_lane(
        spec_file, no_card_runs(hits={1, 2}), {f"no_card-{n}-e": [call(TRACEBACK)] for n in (1, 2)}
    )

    checked = check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    detail = checked.criterion().detail
    assert "经验服务选出了这张卡，但把它扣留了，没有送出" in detail
    assert "经验服务选出了这张卡，但要送的文字超出了上限，没有送出" in detail
    assert "反引号" not in detail

    bare = CARD_TEXT.replace("`" + STATED + "`", "读不出文件").replace(
        "`ERR99999 UNKNOWN application exception`", "还有一行提示"
    )
    checked = check_recall(spec, runs, bare, CARD, spec.pits[0], FakeState.version)

    assert "卡里“会遇到什么”这一项没有在反引号里写出报错的原文" in checked.criterion().detail


def test_a_pit_that_never_shows_up_in_a_failed_call_cannot_recall_the_card(
    spec_file, fake_host
) -> None:
    """坑只出现在跑成功的命令输出和验证结论里：经验服务收不到这些失败，也就不问它。"""
    spec = load_spec(spec_file)
    runs = read_on_lane(
        spec_file,
        no_card_runs(hits={1}),
        {
            "no_card-1-e": [call(f"PASS\n{PIT_LINE}", exit_code=0)],
            "no_card-1-v": [text(f"复核时看到 {PIT_LINE}\n\nFAIL\n")],
        },
    )

    checked = check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    assert (checked.moments, checked.unreported) == ((), 2)
    assert checked.criterion().status is Status.FAILED
    assert "坑出现了 2 处，但没有一处是一次失败的工具调用" in checked.criterion().detail
    assert fake_host.pins == []


def test_runs_whose_session_record_is_gone_leave_the_check_open(spec_file, fake_host) -> None:
    spec = load_spec(spec_file)
    runs = no_card_runs(hits={1})

    checked = check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    assert checked.unreadable == ("no_card-1",)
    assert checked.criterion().status is Status.UNDETERMINED
    assert "1 次的会话记录找不到了，没法问经验服务" in checked.criterion().detail


def test_without_a_run_that_stepped_in_the_pit_there_is_nothing_to_ask(
    spec_file, fake_host
) -> None:
    spec = load_spec(spec_file)
    runs = no_card_runs(hits=set())

    checked = check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    assert (checked.moments, checked.unreported) == ((), 0)
    assert checked.criterion().status is Status.UNDETERMINED
    assert "这个坑还没有出现，没有可以问经验服务的失败" in checked.criterion().detail


def test_a_failure_the_service_cannot_be_asked_about_leaves_the_check_open(
    spec_file, fake_host
) -> None:
    FakeHost.replies = [Answer("", False, False, {}, failed="session_unbound 会话失效")]
    spec = load_spec(spec_file)
    with_replay(spec_file)
    spec = load_spec(spec_file)
    runs = read_on_lane(spec_file, no_card_runs(hits={1}), {"no_card-1-e": [call(TRACEBACK)]})

    checked = check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    assert checked.criterion().status is Status.UNDETERMINED
    assert "没能问到经验服务：session_unbound 会话失效" in checked.criterion().detail


def test_without_a_replay_python_in_the_spec_nothing_can_be_asked(spec_file, fake_host) -> None:
    spec = load_spec(spec_file)
    runs = read_on_lane(spec_file, no_card_runs(hits={1}), {"no_card-1-e": [call(TRACEBACK)]})

    with pytest.raises(ReplayUnavailableError) as refused:
        check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    assert "考场定义里没有写 replay.python" in str(refused.value)
    assert fake_host.pins == []


def test_the_spec_reads_the_replay_python_and_refuses_a_replay_section_without_it(
    spec_file, tmp_path
) -> None:
    assert load_spec(spec_file).replay is None

    with_replay(spec_file, tmp_path / "venv/bin/python")

    assert load_spec(spec_file).replay.python == tmp_path / "venv/bin/python"

    raw = yaml.safe_load(spec_file.read_text(encoding="utf-8"))
    raw["replay"] = {"host": "x"}
    spec_file.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(ValueError, match="replay 一节里要写 python"):
        load_spec(spec_file)


# --- 起一个真的重放服务 -------------------------------------------------------------------------


def test_the_replay_host_refuses_a_python_that_is_not_there(tmp_path) -> None:
    with pytest.raises(ReplayUnavailableError, match=re.escape("replay.python 指的 Python 不存在")):
        ReplayHost(tmp_path / "none/bin/python", tmp_path).start([])


def test_the_replay_host_reports_a_service_that_exits_at_once(tmp_path) -> None:
    python = tmp_path / "python"
    python.write_text("#!/bin/sh\necho 'crowdmemory_runtime is not installed'\nexit 3\n")
    python.chmod(0o755)

    with pytest.raises(ReplayUnavailableError) as refused:
        ReplayHost(python, tmp_path / "scratch").start([{"topic_key": "k"}])

    assert "启动后就退出了：crowdmemory_runtime is not installed" in str(refused.value)
    assert list((tmp_path / "scratch").iterdir()) == []  # 状态目录已经删掉


def test_the_evidence_lists_what_the_service_said_for_each_failure(spec_file, fake_host) -> None:
    FakeHost.replies = [PUSHED, BELOW_FLOOR]
    spec = load_spec(spec_file)
    with_replay(spec_file)
    spec = load_spec(spec_file)
    runs = read_on_lane(
        spec_file, no_card_runs(hits={1, 2}), {f"no_card-{n}-e": [call(TRACEBACK)] for n in (1, 2)}
    )

    checked = check_recall(spec, runs, CARD_TEXT, CARD, spec.pits[0], FakeState.version)

    assert checked.evidence() == [
        "这张卡发布后的标题：用 SpecLoader 检查 golden.py 时，不要让它扫整个运行目录",
        f"卡里“会遇到什么”在反引号里写的：「{STATED}」、「ERR99999 UNKNOWN application exception」",
        "  executor  bash  命令：python3 -c check  经验服务的回答：送出了这张卡（pushed）",
        "  executor  bash  命令：python3 -c check  经验服务的回答：没有送出："
        "经验服务给这张卡的分数不到推送的门槛，没有送出（below_floor）",
    ]


def test_the_verdict_asks_the_service_and_shows_what_it_said(
    spec_file, fake_host, monkeypatch
) -> None:
    """出结论时当场问经验服务，不用人告诉它结果；加 --evidence 能看到每一次失败的回答。"""
    spec = load_spec(spec_file)
    with_replay(spec_file)
    spec = load_spec(spec_file)
    runs = [
        replace(
            run,
            lane="exam-a" if run.condition is Condition.NO_CARD else run.lane,
            state_version=FakeState.version,
            card_text=CARD_TEXT if run.condition is Condition.CARD else run.card_text,
            # 重新读记录后，不带卡的运行都是一轮（会话记录里只有一个执行会话）；别的组照它对齐
            rounds=1,
        )
        for run in full_table(hits={1, 2, 3, 4, 5, 6})
    ]
    no_card = [run for run in runs if run.condition is Condition.NO_CARD]
    Ledger(spec.ledger).save(runs)
    # 六次踩到坑的运行都还留着会话记录，每次都是一条失败的命令
    write_databases(
        spec_file.parent / "lanes/exam-a",
        [
            {"run_id": run.run_id, "work_dir": run.work_dir, "label": "考场 · gen-golden · 不带卡"}
            for run in no_card
        ],
        {f"no_card-{n}-e": [call(TRACEBACK)] for n in range(1, 7)},
    )
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())

    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "verdict", "--card", CARD, "--pit", PIT, "--evidence"]
    )

    assert "可以上线" in result.output, result.output
    assert (
        "| 1. 报错写得对，卡也送到了代理手里 | 通过 | 自己的坑能召回自己："
        "不带卡时这个坑出现过 6 次失败，6 次经验服务把这张卡送了出来；"
        "节点开始时提示送到了代理手里：9 次运行都收到了 |" in result.output
    )
    assert len(fake_host.observations) == 6
    assert result.output.count("  经验服务的回答：送出了这张卡（pushed）") == 6


def test_the_verdict_says_when_the_replay_python_is_not_configured(
    spec_file, fake_host, monkeypatch
) -> None:
    """有失败要问经验服务，考场定义里却没有写重放用的 Python：这一项不判，并说明缺什么。"""
    save_runs_with_failures(spec_file)
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())

    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "verdict", "--card", CARD, "--pit", PIT]
    )
    assert "还不能出结论" in result.output
    assert (
        "| 1. 报错写得对，卡也送到了代理手里 | 未判定 | "
        "自己的坑能召回自己：考场定义里没有写 replay.python（装着经验服务 CrowdMemory 的 "
        "Python），起不了重放用的经验服务；" in result.output
    )


def test_the_verdict_says_when_a_replay_service_cannot_be_started(spec_file, monkeypatch) -> None:
    with_replay(spec_file, Path("/srv/exam-replay/venv/bin/python"))
    save_runs_with_failures(spec_file)
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())

    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "verdict", "--card", CARD, "--pit", PIT]
    )
    assert (
        "| 1. 报错写得对，卡也送到了代理手里 | 未判定 | "
        "自己的坑能召回自己：考场定义里 replay.python 指的 Python 不存在："
        "/srv/exam-replay/venv/bin/python；" in result.output
    )


REAL_PYTHON = os.environ.get("EXAM_REPLAY_PYTHON")
KERNEL = "RuntimeError: Kernel Compilation Error: OpType Erf Kernel File "


@pytest.mark.skipif(
    not REAL_PYTHON or not Path(REAL_PYTHON).is_file() or sys.platform == "win32",
    reason="没有指定装着经验服务的 Python（EXAM_REPLAY_PYTHON）",
)
def test_the_real_service_answers_for_the_exam_cards(tmp_path) -> None:
    """用真的经验服务：报错照抄输出的卡，失败送过去时它把卡送出来；写成省略号的卡，它不送。"""
    good = (
        "## 检查 golden.py 时不要扫整个运行目录\n\n- 会遇到什么：`"
        + PIT_LINE
        + "`，后面还有一行。\n- 怎么做：换到空目录再检查。"
    )
    dotted = (
        "## 写入口时不要照模板写成占位的内容\n\n- 会遇到什么：`"
        + KERNEL
        + ".../op/op_kernel/erf_arch35.cpp!`\n- 怎么做：把入口改回原来的写法。"
    )
    outputs = {
        good: f'  File "codecs.py", line 1\n{PIT_LINE}\nERR99999 UNKNOWN application exception\n',
        dotted: KERNEL + "/w/op/op_kernel/erf_arch35.cpp!\n",
    }
    for card, output in outputs.items():
        host = ReplayHost(Path(REAL_PYTHON), tmp_path)
        try:
            host.start([published_note(card).pin("x")])
            answers = host.ask(
                [
                    ToolObservation(
                        call_ref="call-1",
                        tool="bash",
                        ok=False,
                        source="hook",
                        iteration=0,
                        command="python3 op_test.py",
                        exit_code=1,
                        error_tail=output,
                    )
                ]
            )
        finally:
            host.stop()

        assert answers[0].pushed is (card is good), answers[0]
    assert list(tmp_path.iterdir()) == []  # 服务停掉以后状态目录也删了


def test_the_verdict_takes_the_library_record_from_a_pin_file(
    spec_file, fake_host, monkeypatch, tmp_path
) -> None:
    """库里的卡出结论时用 --card-pin-file 给它的记录；文件里没有这张卡时说明是哪一张。"""
    spec = load_spec(spec_file)
    with_replay(spec_file)
    spec = load_spec(spec_file)
    runs = [
        replace(
            run,
            lane="exam-a" if run.condition is Condition.NO_CARD else run.lane,
            state_version=FakeState.version,
            card_text=SENT_TEXT if run.condition is Condition.CARD else run.card_text,
            rounds=1,
        )
        for run in full_table(hits={1, 2, 3, 4, 5, 6})
    ]
    no_card = [run for run in runs if run.condition is Condition.NO_CARD]
    Ledger(spec.ledger).save(runs)
    write_databases(
        spec_file.parent / "lanes/exam-a",
        [
            {"run_id": run.run_id, "work_dir": run.work_dir, "label": "考场 · gen-golden · 不带卡"}
            for run in no_card
        ],
        {f"no_card-{n}-e": [call(TRACEBACK)] for n in range(1, 7)},
    )
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps([LIBRARY_PIN], ensure_ascii=False), encoding="utf-8")
    command = [
        "--spec",
        str(spec_file),
        "verdict",
        "--card",
        CARD,
        "--pit",
        PIT,
        "--card-pin-file",
        str(pins),
    ]

    result = CliRunner().invoke(cli.exam, command)

    assert "6 次经验服务把这张卡送了出来" in result.output, result.output
    assert fake_host.pins == [LIBRARY_PIN]
    assert "| 1. 报错写得对，卡也送到了代理手里 | 通过 |" in result.output
    (tmp_path / "other.json").write_text(
        json.dumps([dict(LIBRARY_PIN, record_ref="zz"), dict(LIBRARY_PIN, record_ref="yy")]),
        encoding="utf-8",
    )
    wrong = CliRunner().invoke(cli.exam, [*command[:-1], str(tmp_path / "other.json")])
    # 文件里没有这张卡：这一条定不了，原因写在结论里
    assert "还不能出结论" in wrong.output and f"里没有 {CARD} 这张卡" in wrong.output
