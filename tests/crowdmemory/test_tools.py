"""工具观察的归一化：主会话 TOOL_CALL、opencode 原始 part、子代理的归一化消息流。"""

from __future__ import annotations

from workflow_controller.plugins.crowdmemory.tools import (
    ToolObservation,
    from_normalized_messages,
    from_opencode_part,
    from_tool_call,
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


def _part(
    status: str,
    *,
    tool: str = "bash",
    exit_code: int | None = None,
    output: str = "",
    error: str | None = None,
    raw_input: object = None,
) -> dict:
    state: dict = {
        "status": status,
        "input": {"command": "ls x"} if raw_input is None else raw_input,
        "output": output,
    }
    if exit_code is not None:
        state["metadata"] = {"exit": exit_code}
    if error is not None:
        state["error"] = error
    return {"type": "tool", "tool": tool, "callID": "c1", "state": state}


def test_opencode_failure_is_an_error_status_or_a_non_zero_bash_exit() -> None:
    # 真实存档里 bash 失败几乎都是 completed + exit≠0：只看 status 会漏掉绝大部分
    by_exit = from_opencode_part(
        "prt_1",
        _part("completed", exit_code=2, output="ls: cannot access 'x'"),
        source="subagent:tester",
        iteration=3,
    )
    assert by_exit is not None
    assert (by_exit.tool, by_exit.ok, by_exit.exit_code, by_exit.source) == (
        "bash",
        False,
        2,
        "subagent:tester",
    )
    assert by_exit.command == "ls x"
    assert by_exit.error_tail == "ls: cannot access 'x'"
    assert by_exit.payload()["exit_code"] == 2

    by_status = from_opencode_part(
        "prt_2", _part("error", error="user rejected"), source="s", iteration=1
    )
    assert by_status is not None
    assert (by_status.ok, by_status.exit_code, by_status.error_tail) == (
        False,
        None,
        "user rejected",
    )

    passed = from_opencode_part("prt_3", _part("completed", exit_code=0), source="s", iteration=1)
    assert passed is not None
    assert (passed.ok, passed.exit_code, passed.error_tail) == (True, 0, None)


def test_opencode_part_still_running_or_not_a_tool_is_skipped() -> None:
    assert (
        from_opencode_part("prt_1", _part("running", exit_code=None), source="s", iteration=1)
        is None
    )
    assert (
        from_opencode_part("prt_2", {"type": "text", "text": "hi"}, source="s", iteration=1) is None
    )


def test_opencode_part_reads_an_input_stored_as_json_text() -> None:
    part = _part("completed", tool="edit", raw_input='{"filePath": "kernel/tiling.h"}')
    observation = from_opencode_part("prt_1", part, source="s", iteration=1)
    assert observation is not None
    assert (observation.tool, observation.ok, observation.command, observation.path) == (
        "edit",
        True,
        None,
        "kernel/tiling.h",
    )


def test_normalized_stream_pairs_calls_with_results_and_trusts_only_is_error() -> None:
    messages = [
        {"type": "tool_use", "name": "bash", "id": "c1", "input": {"command": "make"}},
        # a non-zero exit is invisible here: the normalized stream only carries is_error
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
