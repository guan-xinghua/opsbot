"""工具观察的归一化：主会话的 TOOL_CALL、子代理的归一化消息流、钩子报来的工具调用、被掩盖的失败。"""

from __future__ import annotations

import pytest

from workflow_controller.plugins.crowdmemory.failures import observe
from workflow_controller.plugins.crowdmemory.tools import (
    DOER_TOOLS,
    OUTPUT_FAILURE_EXIT,
    OUTPUT_TAIL_CHARS,
    TOOL_TIMEOUT_EXIT,
    ToolObservation,
    from_hook_call,
    from_normalized_messages,
    from_tool_call,
    masked_exit,
    output_failure,
)

from tests.crowdmemory.conftest import MASKED_TTK

TRACEBACK = "Traceback (most recent call last):\nModuleNotFoundError: No module named 'numpy'\n"
# what opencode's bash tool prints when it kills a command that overran the timeout it was given
KILLED_OUTPUT = (
    "PID=3938189\n\n\n<shell_metadata>\nshell tool terminated command after exceeding timeout 120000 ms. "
    "If this command is expected to take longer and is not waiting for interactive input, retry with a larger "
    "timeout value in milliseconds.\n</shell_metadata>"
)


def test_tool_call_takes_its_command_from_the_earlier_tool_use() -> None:
    observation = from_tool_call(
        {
            "tool_use_id": "t1",
            "name": "Bash",
            "arg": "ls x",
            "is_error": True,
            "error": "ls: cannot access 'x'",
        },
        {"command": "ls x"},
        iteration=2,
        fallback_ref="event-1",
    )
    assert observation is not None
    assert (observation.call_ref, observation.tool, observation.ok, observation.source) == (
        "m2:t1",
        "bash",
        False,
        "main",
    )
    assert observation.command == "ls x"
    assert observation.error_tail == "ls: cannot access 'x'"
    assert observation.payload() == {
        "tool_name": "bash",
        "ok": False,
        "call_ref": "m2:t1",
        "command": "ls x",
        "error_tail": "ls: cannot access 'x'",
    }


def test_tool_call_without_a_tool_use_keeps_the_tail_of_a_long_error() -> None:
    observation = from_tool_call(
        {
            "tool_use_id": "",
            "name": "bash",
            "arg": "make",
            "is_error": True,
            "error": "head" + "x" * 5000 + "tail",
        },
        None,
        iteration=1,
        fallback_ref="event-9",
    )
    assert observation is not None
    assert (observation.call_ref, observation.command) == ("m1:event-9", "make")
    assert observation.error_tail is not None
    assert len(observation.error_tail) == 4096
    assert observation.error_tail.endswith("tail")


def test_normalized_stream_pairs_calls_with_results_and_trusts_is_error() -> None:
    messages = [
        {"type": "tool_use", "name": "bash", "id": "c1", "input": {"command": "make"}},
        {"type": "tool_result", "tool_use_id": "c1", "content": "Error: x", "is_error": False},
        {"type": "text", "text": "thinking"},
        {"type": "tool_use", "name": "Edit", "id": "c2", "input": {"file_path": "a.cpp"}},
        {
            "type": "tool_result",
            "tool_use_id": "c2",
            "content": "Could not find oldString",
            "is_error": True,
        },
        {"type": "tool_result", "tool_use_id": "orphan", "content": "no call", "is_error": True},
    ]
    observations = from_normalized_messages(
        messages, source="subagent:developer", iteration=4, agent_key="ses_12345678"
    )
    assert [(item.tool, item.ok, item.call_ref) for item in observations] == [
        ("bash", True, "s4:ses_12345678:c1"),
        ("edit", False, "s4:ses_12345678:c2"),
    ]
    assert (observations[0].command, observations[1].path) == ("make", "a.cpp")
    assert observations[1].error_tail == "Could not find oldString"


def test_opencode_2_names_the_shell_tool_shell() -> None:
    failed = from_hook_call(
        {
            "call_id": "c1",
            "tool": "shell",
            "args": {"command": "python3 gen.py"},
            "exit": 1,
            "output": "ValueError: unsupported format character '/' (0x2f) at index 10",
        },
        iteration=1,
    )
    (seen,) = from_normalized_messages(
        [
            {
                "type": "tool_use",
                "name": "shell",
                "id": "c2",
                "input": {"command": "python3 gen.py"},
            },
            {"type": "tool_result", "tool_use_id": "c2", "content": "written", "is_error": False},
        ],
        source="subagent:developer",
        iteration=2,
        agent_key="ses_12345678",
    )
    assert (failed.tool, failed.ok, failed.command) == ("shell", False, "python3 gen.py")
    assert "unsupported format character" in failed.error_tail
    assert (seen.tool, seen.ok, seen.command) == ("shell", True, "python3 gen.py")
    assert "shell" in DOER_TOOLS


def test_a_python_traceback_is_a_failure_even_without_an_exit_status() -> None:
    """没装钩子的 opencode 2.0 不带退出码：python 命令输出里的 Traceback 就是失败的定论。"""
    traceback = (
        "Traceback (most recent call last):\n"
        '  File "gen.py", line 5, in <module>\n'
        "ValueError: unsupported format character '/' (0x2f) at index 10\n"
    )
    (failed, fixed, noisy) = from_normalized_messages(
        [
            {
                "type": "tool_use",
                "name": "shell",
                "id": "c1",
                "input": {"command": "python3 gen.py"},
            },
            {"type": "tool_result", "tool_use_id": "c1", "content": traceback, "is_error": False},
            {
                "type": "tool_use",
                "name": "shell",
                "id": "c2",
                "input": {"command": "python3 gen.py"},
            },
            {"type": "tool_result", "tool_use_id": "c2", "content": "ok", "is_error": False},
            {
                "type": "tool_use",
                "name": "shell",
                "id": "c3",
                "input": {"command": "grep -c Error log"},
            },
            {"type": "tool_result", "tool_use_id": "c3", "content": "Error: x", "is_error": False},
        ],
        source="subagent:developer",
        iteration=1,
        agent_key="ses_12345678",
    )
    assert [(item.ok, item.exit_code, item.error_tail) for item in (failed, fixed)] == [
        (
            False,
            OUTPUT_FAILURE_EXIT,
            "ValueError: unsupported format character '/' (0x2f) at index 10",
        ),
        (True, None, None),
    ]
    assert noisy.ok  # 不是 python 命令：输出里带 Error 字样不算


def test_only_failures_and_successes_that_name_what_they_did_are_forwarded() -> None:
    def observation(call_ref: str, ok: bool, **extra: str) -> ToolObservation:
        return ToolObservation(
            call_ref=call_ref, tool="bash", ok=ok, source="main", iteration=1, **extra
        )

    assert observation("failed", ok=False).worth_forwarding()
    assert observation("ran", ok=True, command="make").worth_forwarding()
    assert observation("wrote", ok=True, path="a.cpp").worth_forwarding()
    assert not observation("read", ok=True).worth_forwarding()


def test_only_write_tools_name_a_file_the_runtime_will_take_as_written() -> None:
    # Runtime 把“成功且带 path”记作 file_write：读文件不能被记成写文件
    read = from_tool_call(
        {"tool_use_id": "t1", "name": "Read", "arg": "x.h", "is_error": False},
        {"file_path": "x.h"},
        iteration=1,
        fallback_ref="event-1",
    )
    written = from_tool_call(
        {"tool_use_id": "t2", "name": "Write", "arg": "y.h", "is_error": False},
        {"file_path": "y.h"},
        iteration=1,
        fallback_ref="event-1",
    )
    assert read is not None and written is not None
    assert read.path is None
    assert not read.worth_forwarding()
    assert written.path == "y.h"


# ---- a failure the shell's own exit status hid ----


@pytest.mark.parametrize(
    ("command", "output", "expected"),
    [
        # a graph run's real command: the failing step wrote a log, the echo made the shell exit 0
        (MASKED_TTK, "kernel exit=1\n", 1),
        (MASKED_TTK.replace("kernel", "info"), "info exit=0\n", None),
        ('make 2>&1 | tail -20; echo "[exit code: $?]"', "…\n[exit code: 2]\n", 2),
        ("pytest -q; echo status=$?", "status=0", None),
        ('cmd; rc=$?; echo "exit status: $rc"', "exit status: 7", 7),
        ('cmd; echo "exit=$?" | tee out.txt', "exit=1", 1),
        ('cmd; echo "a; exit=$?"', "a; exit=3", 3),
        ('cmd\necho "rc: $?"', "rc: 9\n\n\n", 9),
        # the agent's own label glued to the status word, as a run whose output went to a log reports it
        ('cmd > log 2>&1; RC=$?; echo "KERNEL_EXIT=$RC"', "KERNEL_EXIT=1", 1),
        ('cmd; s=$?; echo "build.status=$s"', "build.status=2", 2),
        # a status printed for each attempt of a loop that then succeeded is not a failure
        (
            'for i in 1 2 3; do cmd && break; echo "status: $?"; done; echo done',
            "status: 1\nstatus: 0\ndone\n",
            None,
        ),
        # looking at a failure (a log, an earlier traceback) is not failing
        ("cat exit-codes.txt", "kernel => exit 1\n", None),
        ("cat kernel.log", TRACEBACK, None),
        ("python3 -c 'import numpy' 2>&1; echo ---", TRACEBACK + "---", None),
        # the status is not the last line, or the line is not a status
        ("cmd; echo rc=$?", "rc=1\nmore output\n", None),
        ("cmd; echo " + "x" * 90 + " exit=$?", "x" * 90 + " exit=1", None),
        # letters glued to the status word without a separator are some other word
        ('cmd; echo "Xexit=$?"', "Xexit=1", None),
        ("cmd; echo exit=$?", "", None),
        ("cmd; s=$?; echo done rc=$s ok", "done rc=4 ok", None),
        ('name=foo; cmd; echo "exit=$name"', "exit=5", None),
    ],
    ids=[
        "real-failure",
        "real-success",
        "native-form",
        "zero-status",
        "saved-then-echoed",
        "piped-to-tee",
        "separator-in-quotes",
        "newline-separated",
        "label-glued-underscore",
        "label-glued-dot",
        "retry-loop",
        "log-viewer",
        "traceback-viewer",
        "traceback-then-echo",
        "not-last-line",
        "label-too-long",
        "letters-glued-to-status-word",
        "no-output",
        "text-after-status",
        "not-a-status-variable",
    ],
)
def test_a_status_the_agent_echoed_is_a_failure_only_when_the_command_prints_it_last(
    command: str, output: str, expected: int | None
) -> None:
    assert masked_exit(command, output) == expected


def test_a_tool_call_whose_output_prints_a_nonzero_status_is_a_failure() -> None:
    data = {"tool_use_id": "t1", "name": "bash", "arg": MASKED_TTK, "is_error": False}
    hidden = from_tool_call(
        data, {"command": MASKED_TTK}, iteration=1, fallback_ref="event-1", output="kernel exit=1\n"
    )
    fine = from_tool_call(data, {"command": MASKED_TTK}, iteration=1, fallback_ref="event-1")

    assert hidden is not None and fine is not None
    assert (hidden.ok, hidden.exit_code, hidden.error_tail) == (False, 1, "kernel exit=1")
    # without the output (a driver that carries none) the call is what the runtime says it is
    assert (fine.ok, fine.exit_code, fine.error_tail) == (True, None, None)


def test_a_subagent_result_that_prints_a_nonzero_status_is_a_failure() -> None:
    observations = from_normalized_messages(
        [
            {"type": "tool_use", "name": "bash", "id": "c1", "input": {"command": MASKED_TTK}},
            {
                "type": "tool_result",
                "tool_use_id": "c1",
                "content": "kernel exit=1",
                "is_error": False,
            },
        ],
        source="subagent:developer",
        iteration=2,
        agent_key="ses_12345678",
    )
    assert [(item.ok, item.exit_code, item.call_id) for item in observations] == [(False, 1, "c1")]


# ---- a tool call as the opencode-side hook reports it ----


def test_a_hook_call_is_an_observation_with_its_exit_status() -> None:
    failed = from_hook_call(
        {
            "session_id": "ses_root",
            "native_session_id": "ses_child",
            "subagent": True,
            "call_id": "call_1",
            "tool": "bash",
            "args": {"command": "ls x"},
            "exit": 2,
            "output": "ls: cannot access 'x': No such file or directory\n",
        },
        iteration=3,
    )
    passed = from_hook_call(
        {
            "call_id": "call_2",
            "tool": "bash",
            "args": {"command": "ls"},
            "exit": 0,
            "output": "a\n",
        },
        iteration=3,
    )
    masked = from_hook_call(
        {
            "call_id": "call_3",
            "tool": "bash",
            "args": {"command": MASKED_TTK},
            "exit": 0,
            "output": "kernel exit=1",
        },
        iteration=3,
    )

    assert failed is not None and passed is not None and masked is not None
    # the runtime's call id travels with the observation and never goes to the Runtime
    assert (failed.call_id, passed.call_id, masked.call_id) == ("call_1", "call_2", "call_3")
    assert "call_1" not in failed.payload()
    assert (failed.call_ref, failed.ok, failed.exit_code, failed.source) == (
        "h3:call_1",
        False,
        2,
        "subagent:opencode",
    )
    assert failed.error_tail is not None and failed.error_tail.startswith("ls: cannot access")
    assert (passed.ok, passed.exit_code, passed.source, passed.error_tail) == (
        True,
        0,
        "main",
        None,
    )
    assert (masked.ok, masked.exit_code, masked.error_tail) == (False, 1, "kernel exit=1")


def test_a_command_the_tool_killed_for_exceeding_its_timeout_is_a_failure() -> None:
    # the tool reports no integer exit status then; only its notice at the end of the output says what happened
    def body(exit: object, output: str) -> dict[str, object]:
        return {
            "call_id": "c",
            "tool": "bash",
            "args": {"command": "nohup bash run.sh & echo PID=$!"},
            "exit": exit,
            "output": output,
        }

    for exit in (None, 0):
        killed = from_hook_call(body(exit, KILLED_OUTPUT), iteration=1)
        assert killed is not None and (killed.ok, killed.exit_code) == (False, TOOL_TIMEOUT_EXIT)
    # the same sentence inside the output, with more output after it, is something the command printed
    printed = from_hook_call(body(0, "earlier:\n" + KILLED_OUTPUT + "\nthen more"), iteration=1)
    assert printed is not None and (printed.ok, printed.exit_code) == (True, 0)
    event = from_tool_call(
        {"tool_use_id": "t", "name": "bash", "is_error": True, "error": KILLED_OUTPUT},
        {"command": "find / -name x"},
        iteration=1,
        fallback_ref="event",
    )
    assert event is not None and (event.ok, event.exit_code) == (False, TOOL_TIMEOUT_EXIT)


@pytest.mark.parametrize(
    ("command", "output", "line"),
    [
        (
            "python3 -m ttk kernel -i cases.csv",
            "Testcase case00000 finished: precision_status=PASS\n"
            '    self.api_call("rtSetDevice", f"on device {device_id}", …)\n'
            "RuntimeError: Runtime API Call rtSetDevice() Failed: ACL_ERROR_RT_INVALID_DEVICEID, on device 5 costs 0.005 seconds\n",
            "RuntimeError: Runtime API Call rtSetDevice() Failed: ACL_ERROR_RT_INVALID_DEVICEID, on device 5 costs 0.005 seconds",
        ),
        (
            "python3 -m ttk aclnn -i suite.csv",
            "2026-12-14 07:29:42,130 [INFO] [1387170 MP case00016] [instance.py:1532]: Testcase case00000 finished: precision_status=GOLDEN_FAILURE\n",
            "TTK testcase finished: precision_status=GOLDEN_FAILURE",
        ),
        (
            "python3 parse_result.py result_l1.csv --expect-total 3 | tail -5",
            "total=1 pass=1 fail=0 skip=0\nMISMATCH: total 1 != expected 3\nGATE: FAIL\n",
            "check failed: GATE: FAIL",
        ),
    ],
    ids=["runtime_api_error", "golden_failure", "gate_failed"],
)
def test_a_failure_the_output_states_behind_a_zero_exit_code_is_a_failure(
    command: str, output: str, line: str
) -> None:
    # TTK prints a runtime API error and still exits 0; a checker's verdict goes through a pipe: the exit code says
    # nothing, the output does. The stated line is the error line, so that the Runtime signs the pit.
    stated = from_hook_call(
        {
            "call_id": "c1",
            "tool": "bash",
            "args": {"command": command},
            "exit": 0,
            "output": output,
        },
        iteration=1,
    )
    kernel_event = from_tool_call(
        {"tool_use_id": "t1", "name": "bash", "is_error": False},
        {"command": command},
        iteration=1,
        fallback_ref="e1",
        output=output,
    )
    assert (stated.ok, stated.exit_code, stated.error_tail) == (False, OUTPUT_FAILURE_EXIT, line)
    assert (kernel_event.ok, kernel_event.exit_code, kernel_event.error_tail) == (
        False,
        OUTPUT_FAILURE_EXIT,
        line,
    )


@pytest.mark.parametrize(
    ("command", "output"),
    [
        (
            "python3 -m ttk aclnn -i suite.csv",
            "… Testcase aclnnXlogy_L2_D005 finished: precision_status=FAIL\n",
        ),
        (
            "python3 -m ttk kernel -i cases.csv",
            "… Testcase case00015 finished: precision_status=FAILURE\n",
        ),
        ("cat RECORD.md", "crosscheck gate rc=1\nGATE: FAIL\n"),
        ("grep -n GATE phase1.log", "12:GATE: FAIL\n"),
    ],
    ids=["negative_testcase", "precision_failure", "record_read_back", "log_searched"],
)
def test_only_what_the_program_itself_prints_counts_and_an_expected_red_is_no_failure(
    command: str, output: str
) -> None:
    # a negative testcase is meant to fail, and TTK prints the same line as for a real precision failure; a record or
    # a log read back names a gate that failed earlier
    assert output_failure(command, output) is None


@pytest.mark.parametrize(
    "body",
    [{"tool": "bash"}, {"call_id": "c"}],
    ids=["no-call-id", "no-tool"],
)
def test_a_hook_call_without_a_tool_or_a_call_id_is_ignored(body: dict[str, object]) -> None:
    assert from_hook_call(body, iteration=1) is None


def test_a_file_under_the_workers_directory_is_reported_by_its_path_there() -> None:
    root = "/work/op"
    under = from_tool_call(
        {"tool_use_id": "t1", "name": "write", "arg": "/work/op/src/a.cpp", "is_error": False},
        {"file_path": "/work/op/src/a.cpp"},
        iteration=1,
        fallback_ref="e1",
    )
    elsewhere = from_tool_call(
        {"tool_use_id": "t2", "name": "write", "arg": "/etc/a.cpp", "is_error": False},
        {"file_path": "/etc/a.cpp"},
        iteration=1,
        fallback_ref="e1",
    )

    assert under is not None and elsewhere is not None
    # with the worker's directory the file is named by its path there; without one it stays as it came
    assert under.payload(root=root)["path"] == "src/a.cpp"
    assert under.payload()["path"] == "/work/op/src/a.cpp"
    assert elsewhere.payload(root=root)["path"] == "/etc/a.cpp"


def test_an_edits_old_and_new_text_are_found_whatever_the_runtime_calls_them() -> None:
    opencode = from_hook_call(
        {
            "call_id": "c1",
            "tool": "edit",
            "args": {"filePath": "a.cpp", "oldString": "1", "newString": "2"},
            "exit": None,
        },
        iteration=1,
    )
    kernel = from_tool_call(
        {"tool_use_id": "t1", "name": "edit", "arg": "a.cpp", "is_error": False},
        {"file_path": "a.cpp", "old_str": "3", "new_str": "4"},
        iteration=1,
        fallback_ref="e1",
    )
    plain = from_tool_call(
        {"tool_use_id": "t2", "name": "write", "arg": "b.cpp", "is_error": False},
        {"file_path": "b.cpp", "content": "whole file"},
        iteration=1,
        fallback_ref="e1",
    )

    assert opencode is not None and kernel is not None and plain is not None
    assert (opencode.path, opencode.edit_old, opencode.edit_new) == ("a.cpp", "1", "2")
    assert (kernel.path, kernel.edit_old, kernel.edit_new) == ("a.cpp", "3", "4")
    assert (plain.path, plain.edit_old, plain.edit_new) == ("b.cpp", None, None)
    # the texts never travel to the Runtime as a tool result
    assert plain.payload() == {
        "tool_name": "write",
        "ok": True,
        "call_ref": "m1:t2",
        "path": "b.cpp",
    }


def test_the_end_of_a_command_s_output_is_kept_whether_it_passed_or_failed() -> None:
    body = {
        "call_id": "call_1",
        "tool": "bash",
        "args": {"command": "bash run_tests.sh"},
        "output": "line\n" * 2000 + "All tests passed",
    }

    passed = from_hook_call(dict(body, exit=0), iteration=1)
    failed = from_hook_call(dict(body, exit=3), iteration=1)

    assert passed is not None and failed is not None
    assert passed.output_tail is not None and passed.output_tail.endswith("All tests passed")
    assert len(passed.output_tail) <= OUTPUT_TAIL_CHARS
    assert failed.output_tail == passed.output_tail and failed.error_tail is not None


@pytest.mark.parametrize(
    ("command", "output", "reason"),
    [
        (
            "bash build.sh > build.log 2>&1; tail -5 build.log",
            "foo.cpp:3: error: no match for operator=\nmake: *** Error 2",
            "输出里有编译或链接报错",
        ),
        (
            "python3 -m pytest tests -q 2>&1 | tail -3",
            "FAILED tests/test_a.py::test_x - assert 1 == 2\n1 failed, 40 passed",
            "输出里有测试失败",
        ),
        (
            "timeout 600 python3 run.py; echo done",
            "Traceback (most recent call last):\n  File x\nRuntimeError: bad\nEXIT=0",
            "输出里有异常调用栈",
        ),
        (
            "./bin/op_tests --gtest_filter=Foo.* || true",
            "[  FAILED  ] 2 tests, listed below",
            "输出里有测试失败",
        ),
    ],
)
def test_a_failure_the_exit_status_hid_is_seen_in_the_output(
    command: str, output: str, reason: str
) -> None:
    """退出码是 0，输出里却有明确的失败迹象：算失败。"""
    body = {
        "call_id": "c",
        "tool": "bash",
        "args": {"command": command},
        "exit": 0,
        "output": output,
    }
    seen = observe(body, iteration=1)
    assert (
        seen is not None and not seen.ok and seen.cause == "output" and seen.cause_reason == reason
    )
    assert seen.exit_code == 0 and seen.error_tail == output


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("grep -rn 'error:' src | head", "src/a.cpp:3: error: no match\n"),
        ("cat build.log; echo done", "make: *** Error 2\nfoo.cpp:3: error: x\n"),
        (
            "python3 -c \"import csv; print(open('build.log').read())\"",
            "foo.cpp:3: error: no match\n",
        ),
        (
            "bash build.sh > build.log 2>&1; ec=$?; echo EXIT=$ec; tail -5 build.log",
            "EXIT=0\nfoo.cpp:3: error: no match\n",
        ),
        ("python3 -m pytest tests -q", "40 passed in 1.2s\n"),
    ],
)
def test_output_that_only_repeats_or_has_no_failure_is_not_a_failure(
    command: str, output: str
) -> None:
    body = {
        "call_id": "c",
        "tool": "bash",
        "args": {"command": command},
        "exit": 0,
        "output": output,
    }
    seen = observe(body, iteration=1)
    assert seen is not None and seen.ok and seen.cause_reason is None


@pytest.mark.parametrize(
    ("command", "output", "ok", "cause"),
    [
        # the status was captured and printed on a line of its own, not the last one
        ('bash run.sh > log 2>&1; echo "EXIT=$?"; tail -3 log', "EXIT=1\nok\n", False, "printed"),
        ('bash run.sh | tail -3; echo "RC=${PIPESTATUS[0]}"', "done\nRC=2\n", False, "printed"),
        (
            'bash run.sh > log 2>&1; ec=$?; echo "BUILD_STATUS=$ec"',
            "BUILD_STATUS=1\n",
            False,
            "printed",
        ),
        # every status the command printed is 0: the step passed whatever the log says
        (
            'bash build.sh > log 2>&1; ec=$?; echo "EXIT=$ec"; tail -3 log',
            "EXIT=0\na.cpp: error: x\n",
            True,
            None,
        ),
        # a loop that ends on a passing attempt
        ('for f in *.csv; do check "$f"; echo "rc=$?"; done', "rc=1\nrc=0\n", True, None),
        # a negative-case suite that failed as it was meant to
        (
            "bash run_negatives.sh 2>&1 | tail -3",
            "| 14 | 0 | 14 | 0 | 0.00% (0/14) |\n",
            True,
            "expected",
        ),
        (
            'python3 run.py --cases negative_names.txt > neg.log 2>&1; echo "EXIT=$?"',
            "EXIT=1\n",
            True,
            "expected",
        ),
        # an import written on the spot that found a module missing
        (
            'python3 -c "import torch, torch_npu"',
            "Traceback (most recent call last):\nModuleNotFoundError: No module named 'torch_npu'\n",
            False,
            "output",
        ),
        # asking for usage
        (
            "python3 tool.py --help 2>&1 | head -20",
            "usage: tool.py [-h]\ntool.py: error: unrecognized arguments\n",
            True,
            None,
        ),
        # a read-only command behind an option with a value
        ("git -C . status 2>&1 | head -5", "fatal: not a git repository\n", True, None),
        # a negative case named in the command, in a form like ``l2_neg_rank3``
        (
            'python3 -m ttk geir -i l2.csv -t l2_neg_rank3 > log 2>&1; echo "rc=$?"',
            "rc=1\n[FAILED] l2_neg_rank3\n",
            True,
            "expected",
        ),
        # the exit status 1 of a comparison: nothing found, or a difference — not a failure, whatever the label
        (
            'cmp a.so b.so; echo "cmp_exit=$?"; md5sum a.so b.so',
            "a.so b.so differ: byte 12\ncmp_exit=1\n",
            True,
            None,
        ),
        ('grep -c foo INDEX.md; echo "grep_rc=$?"', "0\ngrep_rc=1\n", True, None),
        (
            'grep -qF "{OP}" a.cpp; echo "placeholder=$?"; echo "rc=$?"',
            "placeholder=1\nrc=0\n",
            True,
            None,
        ),
        ('test -s out.csv; echo "nonempty=$?"', "nonempty=1\n", True, None),
        ('diff -u a.csv b.csv > d.txt; rc=$?; echo "exit=$rc"', "exit=1\n", True, None),
        (
            'find op -print0 | xargs -0 grep -niE "add_example" 2>/dev/null; echo "rc=$?"',
            "rc=123\n",
            True,
            None,
        ),
        # a status line without a name (``[exit: 1]``) after a command that prints its exit status
        ('bash build.sh > /tmp/b.log 2>&1; echo "EXIT=$?"', "[exit: 1]\n", False, "printed"),
        # the same labels for a command that is no comparison, or a comparison's own error
        ('bash build.sh > /tmp/b.log 2>&1; echo "rc=$?"', "rc=1\n", False, "printed"),
        (
            'grep -RniE "add_example" op/; echo "grep_rc=$?"',
            "grep: op/x.so: No such file or directory\ngrep_rc=2\n",
            False,
            "printed",
        ),
        # asking whether a module is there
        (
            'python3 -c "import ttk, sys; print(ttk.__file__)" 2>&1 | tail -3',
            "ModuleNotFoundError: No module named 'ttk'\n",
            True,
            None,
        ),
        # what a viewing program of the same command could not read, while its checks passed
        (
            "set -e; test -d op/op_host && echo SKELETON_OK; grep -R add_example op/ 2>&1 | head -3",
            "SKELETON_OK\ngrep: op/build/op_host/liboptiling.so: No such file or directory\n",
            True,
            None,
        ),
        # a look at the state of the machine and of an old log
        (
            "ps -ef | grep ttk | head -5; tail -3 run.log",
            "  123 tt +test_x\n[  FAILED  ] test_y\n",
            True,
            None,
        ),
        # the same viewing program's complaint is a failure when it was told to change the file
        (
            "sed -i s/a/b/ missing.txt; echo done",
            "sed: can't read missing.txt: No such file or directory\ndone\n",
            False,
            "output",
        ),
    ],
)
def test_a_status_the_command_printed_anywhere_and_the_other_new_rules(
    command: str, output: str, ok: bool, cause: str | None
) -> None:
    """命令存在变量里再打印的退出码，不管在哪一行都算；都是 0 就以它为准；负向用例的预期失败、问用法不算失败。"""
    body = {
        "call_id": "c",
        "tool": "bash",
        "args": {"command": command},
        "exit": 0,
        "output": output,
    }
    seen = observe(body, iteration=1)
    assert seen is not None and seen.ok is ok
    if not ok or cause == "expected":
        assert seen.cause == cause
