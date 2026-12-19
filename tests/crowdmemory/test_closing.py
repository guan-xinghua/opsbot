"""节点收尾的关坑判断：规则找候选、模型下结论、程序核对证据，以及按结论写出的建议卡。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from workflow_controller.plugins.crowdmemory.closing import (
    ATTEMPTS,
    BY_MODEL,
    BY_RULE,
    BY_RULE_AND_MODEL,
    EVIDENCE_REJECTED,
    HEAD_STEPS,
    MAX_STEPS,
    MODEL_SILENT,
    MODEL_UNSOLVED,
    MODEL_UNSURE,
    NO_BASIS,
    NOT_NEEDED,
    SOLVED,
    SYSTEM_PROMPT,
    UNCONFIRMED,
    UNSOLVED,
    Closer,
    Verdict,
    _change,
    _Step,
    check_evidence,
    resolution_note,
    resolve_pits,
    rule_candidate,
    timeline,
)
from workflow_controller.plugins.crowdmemory.notes import NoteTaker
from workflow_controller.plugins.crowdmemory.summary import SummaryClient
from workflow_controller.plugins.crowdmemory.tools import ToolObservation

WHERE = "worker op-develop，节点 aclnn-impl"
ROOT = "/work/op"
MISSING = "ModuleNotFoundError: No module named 'numpy'"
PASS = "[==========] 29 tests from 3 test suites ran. [  PASSED  ] 29 tests."


def _bash(
    call_ref: str,
    command: str,
    *,
    ok: bool,
    output: str = "",
    error: str | None = None,
    exit_code: int | None = None,
) -> ToolObservation:
    return ToolObservation(
        call_ref=call_ref,
        tool="bash",
        ok=ok,
        source="main",
        iteration=1,
        command=command,
        exit_code=exit_code if not ok else 0,
        error_tail=error if not ok else None,
        output_tail=output or None,
    )


def _passing(command: str, output: str) -> _Step:
    """A record of ``command`` passing with ``output``."""
    return _Step(number=1, observation=_bash("c", command, ok=True, output=output), text="")


def _edit(call_ref: str, path: str, old: str, new: str) -> ToolObservation:
    return ToolObservation(
        call_ref=call_ref,
        tool="edit",
        ok=True,
        source="main",
        iteration=1,
        path=path,
        edit_old=old,
        edit_new=new,
    )


def _bypassed() -> NoteTaker:
    """编译失败，之后改了代码再编译通过（换了一条构建命令）、又跑了测试：失败那条没有原样重跑。"""
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(
        _bash(
            "f",
            "cd /work/op && bash build.sh 2>&1 | tail -20",
            ok=False,
            error="undefined reference to `foo'",
        )
    )
    taker.feed(_edit("e", f"{ROOT}/src/a.cpp", "int foo;", "int foo() { return 1; }"))
    taker.feed(
        _bash(
            "c1", "cd /work/op && bash op/build.sh 2>&1 | tail -5", ok=True, output="Build finished"
        )
    )
    taker.feed(
        _bash("c2", "cd /work/op && ./bin/op_tests --gtest_filter=Foo.*", ok=True, output=PASS)
    )
    return taker


def _pit():
    taker = _bypassed()
    pits = list(taker.pits.values())
    assert len(pits) == 1
    return pits[0]


def _client(
    replies: list[dict[str, Any]], requests: list[dict[str, Any]] | None = None, fail: bool = False
):
    """依次回答 ``replies`` 的模型；``fail`` 时每次都连不上。"""

    def transport(body: dict[str, Any]) -> str:
        if requests is not None:
            requests.append(body)
        if fail:
            raise OSError("model unreachable")
        prompt = body["messages"][1]["content"]
        context = prompt.startswith("【踩坑的那次失败】\n命令：\n") and "请判断" in prompt
        for reply in replies:
            if reply.get("_context", True) == context:
                replies.remove(reply)
                return json.dumps(
                    {k: v for k, v in reply.items() if not k.startswith("_")}, ensure_ascii=False
                )
        return json.dumps({"solved": "unsure", "resolved": "unsure"})

    return SummaryClient("http://model.invalid/v1", "closing-model", transport=transport)


def _resolve(client: SummaryClient) -> Verdict:
    return Closer(client).resolve(_pit())


def test_rule_finds_the_later_command_that_did_the_same_thing() -> None:
    candidate = rule_candidate(_pit())

    assert candidate is not None and candidate.call_ref == "c1"


def test_rule_does_not_pair_a_failing_import_with_an_unrelated_command() -> None:
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(_bash("f", "python3 -c 'import numpy'", ok=False, error=MISSING))
    taker.feed(_bash("c", "python3 -m pytest tests -q", ok=True, output=PASS))

    assert rule_candidate(next(iter(taker.pits.values()))) is None


def test_a_missing_module_is_solved_by_the_one_liner_that_imports_it() -> None:
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(_bash("f", "python3 -c 'import numpy'", ok=False, error=MISSING))
    taker.feed(
        _bash(
            "c", "python3 -c 'import numpy as np; print(np.__version__)'", ok=True, output="1.26.4"
        )
    )

    assert rule_candidate(next(iter(taker.pits.values()))).call_ref == "c"


def test_model_confirming_the_rule_s_pair_closes_the_pit_in_one_call() -> None:
    requests: list[dict[str, Any]] = []

    verdict = _resolve(
        _client(
            [{"_context": False, "resolved": "yes", "evidence_quote": "Build finished"}], requests
        )
    )

    assert (verdict.verdict, verdict.basis, verdict.proof.call_ref, verdict.quote) == (
        SOLVED,
        BY_RULE_AND_MODEL,
        "c1",
        "Build finished",
    )
    assert len(requests) == 1 and "【后来的一条命令】" in requests[0]["messages"][1]["content"]
    assert all(
        message == {"role": "system", "content": SYSTEM_PROMPT} or message["role"] == "user"
        for message in requests[0]["messages"]
    )


def test_a_rejected_pair_falls_through_to_the_whole_record() -> None:
    verdict = _resolve(
        _client(
            [
                {"_context": False, "resolved": "no", "reason": "构建通过不等于测试通过"},
                {
                    "_context": True,
                    "solved": "yes",
                    "where": "+3",
                    "evidence_quote": "[  PASSED  ] 29 tests.",
                    "how": "补上 foo 的定义后跑测试",
                },
            ]
        )
    )

    assert (verdict.verdict, verdict.basis, verdict.proof.call_ref, verdict.quote) == (
        SOLVED,
        BY_MODEL,
        "c2",
        "[  PASSED  ] 29 tests.",
    )


def test_unsolved_needs_two_matching_answers() -> None:
    twice_no = _resolve(
        _client([{"_context": True, "solved": "no"}, {"_context": True, "solved": "no"}])
    )
    no_then_evidence = _resolve(
        _client(
            [
                {"_context": True, "solved": "no"},
                {
                    "_context": True,
                    "solved": "yes",
                    "where": "+3",
                    "evidence_quote": "[  PASSED  ] 29 tests.",
                },
            ]
        )
    )
    no_then_sure = _resolve(
        _client(
            [{"_context": True, "solved": "no"}, {"_context": True, "solved": "yes", "where": "+1"}]
        )
    )

    assert (twice_no.verdict, twice_no.basis) == (UNSOLVED, BY_MODEL)
    assert (no_then_evidence.verdict, no_then_evidence.basis) == (SOLVED, BY_MODEL)
    assert no_then_sure.verdict == UNCONFIRMED and "模型第二次说解决了" in no_then_sure.reason
    assert twice_no == twice_no and twice_no.proof is None


def test_a_claim_of_solved_is_only_as_good_as_its_evidence() -> None:
    missing_step = {"solved": "yes", "where": "+99", "evidence_quote": "PASSED"}
    invented_quote = {"solved": "yes", "where": "+3", "evidence_quote": "All 29 tests passed"}
    quoting_failure = {"solved": "yes", "where": "+3", "evidence_quote": "[  PASSED  ] 29 tests."}
    a_file_change = {"solved": "yes", "where": "+1", "evidence_quote": "Build finished"}
    steps = timeline(_pit())

    assert check_evidence(None, "anything") == "没有指出是哪一条记录"
    assert "不在这条记录的输出里" in check_evidence(steps[2], invented_quote["evidence_quote"])
    assert check_evidence(steps[2], quoting_failure["evidence_quote"]) is None
    assert check_evidence(steps[0], a_file_change["evidence_quote"]) == "引用的是文件改动，不是命令"
    with_failure_words = replace(
        steps[2].observation, output_tail="本次运行失败项统计见附件\n全部通过"
    )
    step = replace(steps[2], observation=with_failure_words)
    assert check_evidence(step, "本次运行失败项统计见附件") == "引用的原文里有失败的字样"
    assert check_evidence(steps[2], "") == "没有引用输出原文"
    for reply in (missing_step, invented_quote, a_file_change):
        assert _resolve(_client([reply])).verdict == UNCONFIRMED


def test_output_that_still_shows_a_failure_proves_nothing() -> None:
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(
        _bash("f", "cd /w && make 2>&1 | tail -5", ok=False, error="undefined reference to `foo`")
    )
    taker.feed(
        _bash(
            "c",
            "cd /w && make 2>&1 | tail -5; echo EXIT=$?",
            ok=True,
            output="foo.cpp:1: undefined reference to `foo'\nEXIT=0",
        )
    )

    (step,) = timeline(next(iter(taker.pits.values())))

    assert check_evidence(step, "EXIT=0") == "引用的命令的输出里仍有失败"


def test_an_inline_script_proves_a_missing_module_and_nothing_else() -> None:
    # a script written on the spot that reads a file only repeats what is in the file; importing the module the
    # failure lacked is the one thing it can prove
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(
        _bash(
            "f",
            "python3 -c 'import shim'",
            ok=False,
            error="ModuleNotFoundError: No module named 'shim'",
        )
    )
    taker.feed(
        _bash(
            "c",
            "python3 -c \"import csv, json; rows = [r for r in csv.DictReader(open('result.csv'))]; print(rows)\"",
            ok=True,
            output="complex_l0_0012 -> PASS 100%",
        )
    )

    (step,) = timeline(next(iter(taker.pits.values())))

    assert (
        check_evidence(step, "complex_l0_0012 -> PASS 100%")
        == "引用的是当场写的、读数据文件再打印的脚本，只能说明文件里写了什么"
    )
    assert (
        check_evidence(step, "PASS 100%", missing_modules=frozenset({"shim"}))
        == "引用的是当场写的、读数据文件再打印的脚本，只能说明文件里写了什么"
    )
    assert check_evidence(step, "PASS 100%", missing_modules=frozenset({"csv"})) is None


def test_every_verdict_says_why_so_that_the_reasons_can_be_counted() -> None:
    """每个结论都带一个固定的原因代号：没能确认是因为模型没回答、说拿不准、两次说法不一，还是证据核对不过。"""
    silent = _resolve(_client([], fail=True))
    unsure = _resolve(_client([]))
    disagreeing = _resolve(_client([{"solved": "no"}, {"solved": "yes", "where": "+99"}]))
    unproven = _resolve(
        _client([{"solved": "yes", "where": "+2", "evidence_quote": "undefined reference"}])
    )

    assert [(v.verdict, v.why) for v in (silent, unsure, disagreeing, unproven)] == [
        (SOLVED, MODEL_SILENT),
        (UNCONFIRMED, MODEL_UNSURE),
        (UNCONFIRMED, EVIDENCE_REJECTED),
        (UNCONFIRMED, EVIDENCE_REJECTED),
    ]
    assert _resolve(_client([{"solved": "no"}, {"solved": "no"}])).why == MODEL_UNSOLVED


def test_without_a_model_the_rule_s_own_finding_stands() -> None:
    verdict = _resolve(_client([], fail=True))
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(_bash("f", "python3 -m pytest tests -q", ok=False, error="1 failed"))
    taker.feed(_bash("c", "python3 other.py", ok=True, output="done"))
    nothing = Closer(_client([], fail=True)).resolve(next(iter(taker.pits.values())))

    assert (verdict.verdict, verdict.basis, verdict.proof.call_ref) == (SOLVED, BY_RULE, "c1")
    assert (nothing.verdict, nothing.basis) == (UNCONFIRMED, NO_BASIS)


def test_a_failure_that_only_probed_the_environment_needs_no_card() -> None:
    verdict = _resolve(_client([{"_context": True, "solved": "not_needed"}]))
    pit = _pit()

    assert verdict.verdict == NOT_NEEDED
    assert resolution_note(pit, verdict, where=WHERE, root=ROOT) is None


def test_solved_card_shows_the_actions_and_the_step_that_proves_them() -> None:
    pit = _pit()
    verdict = Closer(
        _client([{"_context": False, "resolved": "yes", "evidence_quote": "Build finished"}])
    ).resolve(pit)
    note = resolution_note(pit, verdict, where=WHERE, root=ROOT)

    assert (verdict.verdict, verdict.basis) == (SOLVED, BY_RULE_AND_MODEL)
    assert note is not None and note.payload["type"] == "pitfall" and "fix" not in note.payload
    # the model named no way: the record does — the file changed before the build that passed
    assert note.title.endswith("→ 修改 a.cpp 后做成")
    learned = note.payload["content"]["learned"]
    assert "做法：" in learned and "- 修改 src/a.cpp" in learned and "验证：" in learned
    assert "bash op/build.sh" in learned and "Build finished" in learned
    assert note.payload["evidence_refs"] == ["call:f", "call:e", "call:c1"]


def test_unsolved_card_says_so_and_lists_what_was_tried() -> None:
    pit = _pit()
    verdict = Closer(
        _client([{"_context": True, "solved": "no"}, {"_context": True, "solved": "no"}])
    ).resolve(pit)
    note = resolution_note(pit, verdict, where=WHERE, root=ROOT)

    assert note is not None and note.title.endswith("→ 未确认解决")
    assert (
        "试过的做法" in note.payload["content"]["learned"]
        and "没有确认解决" in note.payload["content"]["learned"]
    )
    assert "验证：" not in note.payload["content"]["learned"]


def test_the_model_s_line_is_used_only_when_it_names_something_the_worker_did() -> None:
    pit = _pit()
    rejecting_pair = {"_context": False, "resolved": "no"}

    def judged(how: str) -> str:
        answers = [
            rejecting_pair,
            {
                "_context": True,
                "solved": "yes",
                "where": "+3",
                "evidence_quote": "[  PASSED  ] 29 tests.",
                "how": how,
            },
        ]
        note = resolution_note(pit, Closer(_client(answers)).resolve(pit), where=WHERE, root=ROOT)
        assert note is not None
        return note.title

    # the edit made ``foo`` a function: that is what the model may name. A compiler upgrade was never done, and
    # nothing here proves anything
    assert judged("补上 foo 的定义") == "undefined reference to `foo' → 补上 foo 的定义"
    assert judged("升级了编译器") == "undefined reference to `foo' → 修改 a.cpp 后做成"
    assert judged("补上 foo 的定义证明了问题") == "undefined reference to `foo' → 修改 a.cpp 后做成"


@pytest.mark.parametrize(
    ("failed", "succeeded", "how"),
    [
        ("bash build.sh", "bash build.sh --soc=ascend950", "加上 --soc=ascend950 后做成"),
        (
            "sed -n 1p $C/pkg_inc/a/b/op_tiling_context_builder.h",
            "sed -n 1p $C/x86_64-linux/include/exe_graph/runtime/op_tiling_context_builder.h",
            "改用 …/runtime/op_tiling_context_builder.h 后做成",
        ),
        ("python3 -m ttk geir -i cases.csv", "python3 -m ttk geir -i cases.csv", "换了做法后做成"),
        ("bash build.sh", None, "换了做法后做成"),
    ],
)
def test_the_way_is_read_off_the_two_commands_when_no_file_was_changed(
    failed: str, succeeded: str, how: str
) -> None:
    """没有改文件时，标题说出做成的那条命令比失败的那条多了或换了什么；两条一样就仍只说换了做法。"""
    assert _change(failed, succeeded) == how


def test_no_file_changed_names_the_option_the_later_command_added() -> None:
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(
        _bash("f", "cd /work/op && bash build.sh", ok=False, error="--soc parameter is required")
    )
    taker.feed(
        _bash("c", "cd /work/op && bash build.sh --soc=ascend950", ok=True, output="Build finished")
    )
    verdict = Closer(_client([], fail=True)).resolve(next(iter(taker.pits.values())))
    note = resolution_note(next(iter(taker.pits.values())), verdict, where=WHERE, root=ROOT)

    assert note is not None and note.title.endswith("→ 加上 --soc=ascend950 后做成")
    assert verdict.why == MODEL_SILENT


def test_a_long_record_keeps_its_numbers_and_its_head() -> None:
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(_bash("f", "cd /w && make", ok=False, error="Error 2"))
    for index in range(1, 200):
        taker.feed(
            _bash(f"c{index}", f"python3 step{index}.py", ok=True, output=f"step {index} done")
        )

    steps = timeline(next(iter(taker.pits.values())))

    assert len(steps) == MAX_STEPS
    assert [step.number for step in steps[:HEAD_STEPS]] == list(range(1, HEAD_STEPS + 1))
    assert steps[-1].number == 199 and steps == sorted(steps, key=lambda step: step.number)


def test_pits_are_judged_in_parallel_and_in_order() -> None:
    taker = NoteTaker(where=WHERE, root=ROOT)
    for name in ("a", "b", "c"):
        taker.feed(_bash(f"f-{name}", f"python3 run_{name}.py", ok=False, error="boom"))
        taker.feed(_bash(f"c-{name}", f"python3 other_{name}.py", ok=True, output="done"))
    pits = list(taker.pits.values())

    verdicts = resolve_pits(_client([], fail=True), pits)

    assert [verdict.verdict for verdict in verdicts] == [UNCONFIRMED] * 3


def test_a_model_that_never_answers_in_form_is_asked_twice() -> None:
    asked: list[dict[str, Any]] = []

    def transport(body: dict[str, Any]) -> str:
        asked.append(body)
        return "I would rather not say."

    verdict = Closer(
        SummaryClient("http://model.invalid/v1", "closing-model", transport=transport)
    ).resolve(_pit())

    assert (verdict.verdict, verdict.basis) == (SOLVED, BY_RULE)
    assert len(asked) == 2 * ATTEMPTS  # the pair question, then the whole record


def test_a_checker_whose_argument_comes_from_a_script_read_on_the_spot_is_a_real_run() -> None:
    # the script in $(…) only builds the checker's arguments; the checker is what shows the thing got done
    command = "cd /w && NAMES=$(python3 -c \"import json;print(json.load(open('selection.json'))['names'])\") && python3 check.py --cases \"$NAMES\""

    assert check_evidence(_passing(command, "status PASS"), "status PASS") is None
