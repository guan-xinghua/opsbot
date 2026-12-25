"""自己的坑能不能召回自己：用经验服务的规则，拿卡上写的报错去对坑出现时的失败。"""

import hashlib
import importlib.util
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
from workflow_controller.exam.criteria import Status
from workflow_controller.exam.ledger import Ledger
from workflow_controller.exam.model import Condition
from workflow_controller.exam.recall import SignatureRules, check_recall, stated_errors
from workflow_controller.exam.run_reader import RunReader
from workflow_controller.exam.spec import load_spec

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

CARD_TEXT = """写这个节点的产物时要守住的一条

## 用 SpecLoader 检查 golden.py 时，不要让它扫整个运行目录

- 什么时候用：想确认 golden.py 能被加载的时候。
- 会遇到什么：`UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5`，后面跟着一行
  `ERR99999 UNKNOWN application exception`。
- 怎么做：把 golden.py 单独拷到一个空目录再检查。
"""
STATED = "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5"
TRACEBACK = (
    f'Traceback (most recent call last):\n  File "check.py", line 3, in <module>\n{PIT_LINE}'
)
# 同一个坑的另一次失败：文件不同，报错里的字节和位置也不同
OTHER_FILE = "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb3 in position 9"


class FakeSignature:
    """规则代码的替身：带 ``Error`` 的一行算报错行，签名是去掉数字后那一行的指纹。"""

    ALGORITHM_ID = "fake-signature/v1"
    ERROR_LINE_ALGORITHM_ID = "fake-line/v1"
    AFFINITY_ALGORITHM_ID = "fake-affinity/v1"
    TIMEOUT_LINE = re.compile(r"^command timed out$")

    @staticmethod
    def _lines(text):
        return [line.strip() for line in str(text or "").splitlines() if "Error" in line]

    @classmethod
    def select_error_line(cls, text):
        lines = cls._lines(text)
        return lines[-1] if lines else None

    @classmethod
    def select_error_lines(cls, text):
        return cls._lines(text)

    @classmethod
    def stated_error_lines(cls, title, texts=()):
        found = cls.select_error_line(str(title or "").split(" → ")[0])
        return [found] if found else []

    @staticmethod
    def error_signature(line):
        if not line:
            return None
        return "sha256:" + hashlib.sha256(re.sub(r"\d+", "#", line).encode()).hexdigest()

    @staticmethod
    def error_detail(line):
        return None

    @staticmethod
    def error_affinity(failure_line, card_line):
        return None

    @staticmethod
    def timeout_agrees(failure_command, card_texts):
        return ""


@pytest.fixture
def rules() -> SignatureRules:
    return SignatureRules(
        SimpleNamespace(
            **{
                name: getattr(FakeSignature, name)
                for name in dir(FakeSignature)
                if not name.startswith("_")
            }
        )
    )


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


def test_every_failure_at_the_pit_recalls_a_card_that_states_its_error(spec_file, rules) -> None:
    spec = load_spec(spec_file)
    runs = read_on_lane(spec_file, no_card_runs(hits={1}), {"no_card-1-e": [call(TRACEBACK)]})

    checked = check_recall(spec, rules, runs, CARD_TEXT, spec.pits[0], FakeState.version)

    assert checked.stated == (STATED,)
    assert [moment.recalled for moment in checked.moments] == [True]
    assert checked.criterion().status is Status.PASSED
    assert "出现过 1 次失败，1 次能按报错找到这张卡" in checked.criterion().detail


def test_a_failure_whose_error_line_is_not_the_card_s_cannot_recall_it(spec_file, rules) -> None:
    """坑出现时报的不是卡上写的那一句：经验服务按报错找不到这张卡。"""
    spec = load_spec(spec_file)
    runs = read_on_lane(spec_file, no_card_runs(hits={1}), {"no_card-1-e": [call(OTHER_FILE)]})

    checked = check_recall(spec, rules, runs, CARD_TEXT, spec.pits[0], FakeState.version)

    assert checked.criterion().status is Status.FAILED
    assert (
        f"找不到的原因：输出里的报错行和卡上写的不一样，开头也不相近（输出里是「{OTHER_FILE}」）"
        in checked.criterion().detail
    )


def test_a_pit_that_never_shows_up_in_a_failed_call_cannot_recall_the_card(
    spec_file, rules
) -> None:
    """坑只出现在跑成功的命令输出和验证结论里：经验服务收不到这些失败。"""
    spec = load_spec(spec_file)
    runs = read_on_lane(
        spec_file,
        no_card_runs(hits={1}),
        {
            "no_card-1-e": [call(f"PASS\n{PIT_LINE}", exit_code=0)],
            "no_card-1-v": [text(f"复核时看到 {PIT_LINE}\n\nFAIL\n")],
        },
    )

    checked = check_recall(spec, rules, runs, CARD_TEXT, spec.pits[0], FakeState.version)

    assert (checked.moments, checked.unreported) == ((), 2)
    assert checked.criterion().status is Status.FAILED
    assert "坑出现了 2 处，但没有一处是一次失败的工具调用" in checked.criterion().detail


def test_a_card_has_to_state_its_error_where_the_rules_look_for_it(rules) -> None:
    unstated = "卡里没有写“会遇到什么”，或者里面没有写出报错的原文，按报错召回不了这张卡"

    assert stated_errors(CARD, rules) == ((), unstated)
    # 写了“会遇到什么”，但报错没有写出原文
    prose = "\n".join(
        line if "会遇到什么" not in line else "- 会遇到什么：文件读不进来。"
        for line in CARD_TEXT.splitlines()
        if "ERR99999" not in line
    )
    assert stated_errors(prose, rules) == ((), unstated)
    unrecognized = CARD_TEXT.replace(f"`{STATED}`", "`__init__.py`").replace(
        "`ERR99999 UNKNOWN application exception`", "一句说明"
    )
    assert stated_errors(unrecognized, rules)[1].startswith(
        "卡上写的报错，经验服务的规则认不出是报错"
    )
    # 写成“会出现什么”也是这一项
    assert stated_errors(CARD_TEXT.replace("会遇到什么", "会出现什么"), rules)[0] == (STATED,)


def test_runs_whose_session_record_is_gone_leave_the_check_open(spec_file, rules) -> None:
    spec = load_spec(spec_file)
    runs = no_card_runs(hits={1})

    checked = check_recall(spec, rules, runs, CARD_TEXT, spec.pits[0], FakeState.version)

    assert checked.unreadable == ("no_card-1",)
    assert checked.criterion().status is Status.UNDETERMINED
    assert "1 次的会话记录找不到了" in checked.criterion().detail


def test_without_a_run_that_stepped_in_the_pit_there_is_nothing_to_compare(
    spec_file, rules
) -> None:
    spec = load_spec(spec_file)
    runs = no_card_runs(hits=set())

    checked = check_recall(spec, rules, runs, CARD_TEXT, spec.pits[0], FakeState.version)

    assert checked.criterion().status is Status.UNDETERMINED
    assert "这个坑还没有出现" in checked.criterion().detail


def test_the_rules_ask_a_card_to_name_what_the_failure_line_names(rules) -> None:
    """报错行的签名对上了还不够：这一行提到具体文件时，卡上那一句也要提到同一个文件。"""
    rules._signature.error_detail = lambda line: (line.rsplit("/", 1)[-1].strip("'"),)
    stated = ("cannot access 'logs/1.log'",)

    assert rules.recalls(["cannot access 'logs/1.log'"], stated, "", []).route == "签名相同"
    # 签名里数字是一样的，但说的不是同一个文件
    assert rules.recalls(["cannot access 'logs/2.log'"], stated, "", []).reason.startswith(
        "报错行对上了，但卡上写的和这次失败提到的文件或数字不一样"
    )


def test_the_rules_give_a_timeout_card_only_to_the_kind_of_command_it_names(rules) -> None:
    stated_command = "运行下面的命令失败：find . -name x"
    rules._signature.timeout_agrees = lambda command, texts: (
        "搜索" if "find" in (command or "") and texts == [stated_command] else ""
    )
    stated = ("command timed out",)

    assert (
        rules.recalls(["command timed out"], stated, "find .", [stated_command]).route == "签名相同"
    )
    assert rules.recalls(["command timed out"], stated, "find .", []).reason.startswith(
        "报错行说的是命令超时"
    )
    assert rules.recalls([], stated, "", []).reason == "输出里挑不出报错行"


def test_the_rules_also_find_the_card_when_the_error_begins_the_same_way(rules) -> None:
    """签名不同（例如卡上的路径写成了省略号），但两边的开头相同：经验服务照样按报错找到这张卡。"""
    stated = ("RuntimeError: Kernel Compilation Error: OpType Erf Kernel File .../erf.cpp!",)
    failure = ["RuntimeError: Kernel Compilation Error: OpType Erf Kernel File /runs/w/erf.cpp!"]

    assert rules.recalls(failure, stated, "", []).reason.__contains__("开头也不相近")

    rules.affinity = lambda failure_line, stated_line: (
        "Kernel" in failure_line and "Kernel" in stated_line
    )
    (match,) = [rules.recalls(failure, stated, "", [])]

    assert match.route == "开头相近"
    # 开头相近这条路也只看提到同样文件的句子
    # 路径第一个字母不同：开头相近这条路也只比较提到同样文件的句子
    rules._signature.error_detail = lambda line: (line.split("File ")[1][:1],)
    assert rules.recalls(failure, stated, "", []).reason.__contains__("开头也不相近")


def test_the_verdict_judges_the_recall_itself_and_shows_how(spec_file, rules, monkeypatch) -> None:
    """出结论时当场核对，不用人告诉它结果；加 --evidence 能看到每一次失败是怎么对的。"""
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
    monkeypatch.setattr(cli, "load_rules", lambda: rules)

    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "verdict", "--card", CARD, "--pit", PIT, "--evidence"]
    )

    assert "可以上线" in result.output, result.output
    assert (
        "| 1. 报错写得对，卡也送到了代理手里 | 通过 | 自己的坑能召回自己："
        "不带卡时这个坑出现过 6 次失败，6 次能按报错找到这张卡（规则：fake-signature/v1、fake-line/v1、fake-affinity/v1）；"
        "节点开始时提示送到了代理手里：9 次运行都收到了 |" in result.output
    )
    assert f"卡上写的报错（规则认出来的）：{STATED}" in result.output
    assert (
        "  executor  bash  命令：python3 -c check  "
        f"输出里的报错行：「{PIT_LINE}」  能找到（签名相同）" in result.output
    )
    assert result.output.count("  能找到（签名相同）\n") == 6


def test_the_verdict_says_when_the_rules_are_missing(spec_file, monkeypatch) -> None:
    """运行环境里没有经验服务的规则代码时，这一项不判，并说明缺什么。"""

    def missing():
        raise cli.RulesUnavailableError("考场命令的运行环境里没有经验服务的规则代码")

    spec = load_spec(spec_file)
    Ledger(spec.ledger).save(
        [replace(run, state_version=FakeState.version) for run in full_table()]
    )
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())
    monkeypatch.setattr(cli, "load_rules", missing)

    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "verdict", "--card", CARD, "--pit", PIT]
    )

    assert "还不能出结论" in result.output
    assert (
        "| 未判定 | 自己的坑能召回自己：考场命令的运行环境里没有经验服务的规则代码" in result.output
    )


def test_the_verdict_says_when_the_card_text_was_never_recorded(spec_file, monkeypatch) -> None:
    """节点表里没有这张卡的原文（带卡的运行是旧版本发起的）：没法核对，这一项不判。"""
    spec = load_spec(spec_file)
    Ledger(spec.ledger).save(
        [replace(run, state_version=FakeState.version, card_text="") for run in full_table()]
    )
    monkeypatch.setattr(cli, "build_starting_state", lambda spec: FakeState())

    result = CliRunner().invoke(
        cli.exam, ["--spec", str(spec_file), "verdict", "--card", CARD, "--pit", PIT]
    )

    assert "| 未判定 | 自己的坑能召回自己：节点表里没有记下这张卡的原文" in result.output


def test_the_real_rules_recall_the_exam_card_from_the_real_failure() -> None:
    """经验服务真实的规则代码：12 月 23 日人工核对过的那张卡，和坑出现时的那一行输出。"""
    signature = pytest.importorskip("crowdmemory_contracts.signature")
    rules = SignatureRules(signature)
    real = "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xd5 in position 43: invalid continuation byte"
    card = (
        "## 用 SpecLoader 或 TestSpecManager 检查 golden.py 时，不要让它扫整个运行目录\n\n"
        f"- 会遇到什么：`{real}`，后面跟着一行 `ERR99999 UNKNOWN application exception`。\n"
    )
    output = (
        '  File "/usr/lib/python3/codec.py", line 339, in decode\n'
        "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xd5 in position 43: invalid continuation byte\n"
        "ERR99999 UNKNOWN application exception\n"
    )

    stated, unstated = stated_errors(card, rules)

    assert unstated == ""
    assert stated == (real, "ERR99999 UNKNOWN application exception")
    assert rules.failure_lines(output) == [real]
    assert (
        rules.recalls(rules.failure_lines(output), stated, "python3 -c check", [card]).route
        == "签名相同"
    )
    # 规则算签名时把数字和十六进制数看成一样的：换了一个编码不对的文件，经验服务照样给出这张卡。
    # 卡里“不适用”那一栏写的条件，经验服务判断召回时看不到
    other = output.replace("0xd5 in position 43", "0xb3 in position 7")
    assert rules.recalls(rules.failure_lines(other), stated, "", [card]).route == "签名相同"
    # 报错根本不是这一类时才找不到
    assert rules.recalls(
        rules.failure_lines("KeyError: 'golden'"), stated, "", [card]
    ).reason.startswith("输出里的报错行和卡上写的不一样")


def test_the_real_rules_do_not_find_a_card_whose_path_was_written_as_dots() -> None:
    """卡上的报错把路径写成了省略号：签名对不上，开头也不同（没加引号的路径算报错内容），按报错找不到这张卡。"""
    signature = pytest.importorskip("crowdmemory_contracts.signature")
    rules = SignatureRules(signature)
    failure = rules.failure_lines(
        "Traceback (most recent call last):\nRuntimeError: Kernel Compilation Error: OpType Erf Kernel File "
        "/data1/x/runs/w/op/op_kernel/erf_arch35.cpp!\n"
    )
    dotted = (
        "RuntimeError: Kernel Compilation Error: OpType Erf Kernel File .../op/op_kernel/erf_arch35.cpp!",
    )

    assert rules.recalls(failure, dotted, "", []).reason.startswith(
        "输出里的报错行和卡上写的不一样，开头也不相近"
    )
    # 照抄输出里的那一行就能对上
    assert rules.recalls(failure, failure, "", []).route == "签名相同"


def test_importing_the_rules_is_reported_when_they_are_not_installed() -> None:
    """环境里没有规则代码时，``load_rules`` 说的就是 ``verdict`` 显示的那句话。"""
    if importlib.util.find_spec("crowdmemory_contracts"):
        pytest.skip("这个环境里装着经验服务的规则代码")
    from workflow_controller.exam.recall import RulesUnavailableError, load_rules

    with pytest.raises(RulesUnavailableError, match="crowdmemory-contracts"):
        load_rules()
