"""编排：边界上的冲刷与召回、结局的翻译与封存、子代理、重绑、降级，以及给控制台的两个视图。"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workflow_controller.config.settings import LoopConfig
from workflow_controller.core.loop import SingleLoopEngine
from workflow_controller.event.type_registry import EventTypeRegistry
from workflow_controller.plugin.registry import PluginRegistry
from workflow_controller.plugins.crowdmemory.bridge import RECALL_LEAD, recall_feedback
from workflow_controller.plugins.crowdmemory.plugin import BridgeSettings, CrowdMemoryPlugin
from workflow_controller.plugins.crowdmemory.router import build_router
from workflow_controller.session.events import Event, EventType

from tests.crowdmemory.conftest import (
    OK,
    TOKEN,
    UNBOUND,
    Worker,
    _Store,
    boundary,
    make_plugin,
    outcome,
    plugin_context,
    recall,
    start_fake_runtime,
    tool_call,
    unload,
    wire_plugin,
    write_endpoint,
)

if TYPE_CHECKING:
    from pathlib import Path

    from tests.crowdmemory.conftest import FakeRuntime

FAILED_BUILD = "make: *** [Makefile:120: all] Error 2"
MISSING_TEST = "ls: cannot access 'build/test_tiling_gtest'"
CAPABILITIES = [
    "session_binding",
    "tool_capture",
    "subagent_capture",
    "goal_events",
    "step_injection",
]


async def _failed_build(harness: SimpleNamespace, iteration: int = 1, call_id: str = "t1") -> None:
    await tool_call(
        harness.bus,
        harness.worker,
        iteration,
        call_id,
        "bash",
        ok=False,
        command="make",
        error=FAILED_BUILD,
    )


# ---- the boundary ----


async def test_a_failure_left_for_last_is_reported_and_matched_with_a_card(
    harness: SimpleNamespace,
) -> None:
    runtime: FakeRuntime = harness.runtime
    runtime.answer("step.before", recall(text="【群体记忆】tiling_context.h 缺失：补齐安装列表"))

    await _failed_build(harness)
    verdict = await boundary(harness.bus, harness.worker, 1)

    assert runtime.kinds() == ["session.start", "tool.result", "step.before"]
    start = runtime.sent("session.start")[0]["payload"]
    assert start["project"] == "work"
    assert start["capabilities"] == CAPABILITIES
    assert start["workspace_root"] == harness.worker.config.cwd
    assert runtime.sent("tool.result")[0]["payload"] == {
        "session_handle": "ash_1",
        "tool_name": "bash",
        "ok": False,
        "call_ref": "m1:t1",
        "command": "make",
        "error_tail": FAILED_BUILD,
    }
    assert runtime.sent("step.before")[0]["payload"] == {"session_handle": "ash_1", "step": 2}
    assert {request["body"]["session_ref"] for request in runtime.requests} == {"s1#1"}
    assert {request["token"] for request in runtime.requests} == {TOKEN}

    assert verdict is not None
    assert (verdict.action, verdict.source) == ("block", "crowdmemory")
    assert verdict.feedback.startswith(RECALL_LEAD)
    assert "tiling_context.h 缺失：补齐安装列表" in verdict.feedback
    assert verdict.reason.startswith(
        "crowdmemory:after_failure:problem-1183514018f3a4770ce6c605a1d2ea29"
    )
    # the binding is kept where the next plugin instance finds it
    assert harness.worker.plugin_metadata["crowdmemory"]["handle"] == "ash_1"


async def test_the_recall_reaches_the_worker_verbatim_through_the_loops_template(
    harness: SimpleNamespace,
) -> None:
    # The loop's default template HTML-escapes a plain-string feedback: the ``&&``, the redirect and the
    # quotes of a card's commands would reach the worker rewritten.
    text = '【群体记忆】修复：cmake -DFLAG="-O2" .. 2>&1 && diff a<b'
    harness.runtime.answer("step.before", recall(text=text))

    await _failed_build(harness)
    verdict = await boundary(harness.bus, harness.worker, 1)
    assert verdict is not None

    engine = SingleLoopEngine(_Store(), EventTypeRegistry())
    rendered = engine._render_prompt("task", 2, verdict.feedback, LoopConfig().prompt_template)
    assert rendered == recall_feedback(text)
    assert "&amp;" not in rendered
    assert 'cmake -DFLAG="-O2" .. 2>&1 && diff a<b' in rendered


async def test_saving_the_settings_in_the_console_takes_effect_at_once(
    harness: SimpleNamespace,
) -> None:
    runtime: FakeRuntime = harness.runtime
    plugin = harness.plugin
    runtime.answer("step.before", recall())

    # The kernel updates the loaded plugin's config and calls apply_config(): that is a console save.
    plugin.config.extra = {**plugin.config.extra, "inject": False}
    plugin.apply_config()
    await _failed_build(harness)
    verdict = await boundary(harness.bus, harness.worker, 1)

    assert verdict is None
    assert "step.before" not in runtime.kinds()
    assert plugin.config_view()["inject"] is False

    # the client follows a changed endpoint or timeout; the settings form sends numbers as text
    before = plugin.client
    plugin.config.extra = {**plugin.config.extra, "timeout_seconds": "5"}
    plugin.apply_config()
    assert plugin.client is not before
    assert plugin.settings.timeout == 5.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [(2, 2.0), (0.5, 0.5), ("5", 5.0), ("abc", 2.0), (0, 2.0), (-1, 2.0), (True, 2.0), (None, 2.0)],
)
def test_the_timeout_is_a_positive_number_or_the_default(value: Any, expected: float) -> None:
    assert BridgeSettings.from_extra({"timeout_seconds": value}).timeout == expected


async def test_a_session_that_cannot_run_another_iteration_is_not_asked_for_a_card(
    harness: SimpleNamespace,
) -> None:
    runtime: FakeRuntime = harness.runtime
    runtime.answer("step.before", recall())
    # The loop turns down a boundary block on a session's last iteration, so a recall there would never
    # reach the worker — and the Runtime must not record a push that did not happen. Graph nodes run one.
    harness.worker.config.loop = SimpleNamespace(max_iterations=1)

    await _failed_build(harness)
    verdict = await boundary(harness.bus, harness.worker, 1)

    assert verdict is None
    assert runtime.kinds() == ["session.start", "tool.result"]
    view = harness.plugin.session_view("s1")
    assert view is not None
    assert [(error["where"], error["code"]) for error in view["errors"]] == [
        ("recall", "no_next_iteration")
    ]


async def test_a_failure_the_worker_recovered_from_brings_no_card(harness: SimpleNamespace) -> None:
    runtime: FakeRuntime = harness.runtime
    runtime.answer("step.before", recall())

    await _failed_build(harness, call_id="t1")
    await tool_call(
        harness.bus,
        harness.worker,
        1,
        "t2",
        "bash",
        ok=True,
        command="pip install -r requirements.txt",
    )
    verdict = await boundary(harness.bus, harness.worker, 1)

    assert verdict is None
    assert runtime.kinds() == ["session.start", "tool.result", "tool.result"]
    assert [item["payload"]["ok"] for item in runtime.sent("tool.result")] == [False, True]


async def test_the_control_arm_reports_but_never_asks_for_a_card(runtime: FakeRuntime) -> None:
    worker = Worker()
    plugin, bus = wire_plugin(runtime, worker, inject=False)
    runtime.answer("step.before", recall())

    await tool_call(bus, worker, 1, "t1", "bash", ok=False, command="make", error=FAILED_BUILD)
    verdict = await boundary(bus, worker, 1)
    await unload(plugin)

    assert verdict is None
    assert runtime.kinds() == ["session.start", "tool.result"]
    assert "step_injection" not in runtime.sent("session.start")[0]["payload"]["capabilities"]


def test_every_setting_the_page_shows_has_a_hint(tmp_path: Path) -> None:
    # the keys the settings page lists are what plugin discovery reports for the plugin
    discovered = PluginRegistry(plugins_dir=tmp_path / "plugins", user_config_dir=tmp_path / "user")
    shown = {
        cfg.name: set(cfg.extra or {})
        for cfg, _cfg_path, _plugin_cls in discovered.discover()
        if cfg.name == "crowdmemory"
    }
    hints = CrowdMemoryPlugin.config_hints()
    assert shown == {"crowdmemory": set(hints)}
    assert all(text.strip() for text in hints.values())


@pytest.mark.parametrize(
    ("value", "injects"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("false", False),
        ("on", True),
        ("off", False),
        ("OFF", False),
        ("yes", True),
        ("0", False),
        (None, True),
        ("", True),
        ("nonsense", True),
    ],
)
def test_the_inject_setting_is_a_flag_in_every_spelling(value: Any, injects: bool) -> None:
    # YAML reads a bare on/off/yes/no as a boolean, the settings form sends text: both must agree
    assert BridgeSettings.from_extra({"inject": value}).inject is injects


async def test_a_worker_that_never_failed_leaves_no_trace_in_the_runtime(
    harness: SimpleNamespace,
) -> None:
    bus, worker = harness.bus, harness.worker
    await tool_call(bus, worker, 1, "t1", "Read", ok=True, path="docs/spec.yaml")
    await tool_call(bus, worker, 1, "t2", "bash", ok=True, command="ls")

    assert await boundary(bus, worker, 1) is None
    await outcome(bus, worker, "completed", "reviewer_complete")

    assert harness.runtime.requests == []


async def test_results_before_the_first_failure_are_skipped_and_later_ones_all_go(
    harness: SimpleNamespace,
) -> None:
    bus, worker, runtime = harness.bus, harness.worker, harness.runtime
    await tool_call(bus, worker, 1, "t1", "bash", ok=True, command="ls")
    await _failed_build(harness, call_id="t2")
    await tool_call(bus, worker, 1, "t3", "Edit", ok=True, path="CMakeLists.txt")
    await tool_call(bus, worker, 1, "t4", "Read", ok=True, path="x.h")
    await boundary(bus, worker, 1)
    # the next iteration has no failure, but its successes now count (applied receipts)
    await tool_call(bus, worker, 2, "t5", "bash", ok=True, command="cmake ..")
    await boundary(bus, worker, 2)

    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "tool.result",
        "tool.result",
    ]
    assert [item["payload"]["call_ref"] for item in runtime.sent("tool.result")] == [
        "m1:t2",
        "m1:t3",
        "m2:t5",
    ]


# ---- the outcome ----


async def test_a_finished_task_seals_its_runtime_session_with_its_outcome(
    harness: SimpleNamespace,
) -> None:
    bus, worker, runtime = harness.bus, harness.worker, harness.runtime
    await _failed_build(harness, call_id="t1")
    await tool_call(bus, worker, 1, "t2", "bash", ok=True, command="make")
    await boundary(bus, worker, 1)

    await outcome(bus, worker, "completed", "reviewer_complete")

    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "tool.result",
        "goal.changed",
        "session.end",
    ]
    assert runtime.sent("goal.changed")[0]["payload"] == {
        "session_handle": "ash_1",
        "operation": "complete",
    }
    assert runtime.sent("session.end")[0]["payload"] == {
        "session_handle": "ash_1",
        "reason": "completed:reviewer_complete",
    }
    assert "crowdmemory" not in worker.plugin_metadata
    assert harness.plugin.session_view("s1") is not None
    assert harness.plugin.session_view("s1")["ended"] is True


async def test_a_failed_task_blocks_its_goal(harness: SimpleNamespace) -> None:
    bus, worker, runtime = harness.bus, harness.worker, harness.runtime

    await _failed_build(harness)
    await outcome(bus, worker, "failed", "error")

    # the outcome flushed what no boundary had flushed
    assert runtime.kinds() == ["session.start", "tool.result", "goal.changed", "session.end"]
    assert runtime.sent("goal.changed")[0]["payload"]["operation"] == "block"
    assert runtime.sent("session.end")[0]["payload"]["reason"] == "failed:error"


@pytest.mark.parametrize(
    ("kind", "stop_reason"),
    [("completed", "max_iterations"), ("failed", "auth_error"), ("stopped", "user_pause")],
)
async def test_an_unclear_or_man_made_end_seals_the_session_without_an_outcome_signal(
    harness: SimpleNamespace, kind: str, stop_reason: str
) -> None:
    bus, worker, runtime = harness.bus, harness.worker, harness.runtime
    runtime.answer("step.before", recall())

    await _failed_build(harness)
    await boundary(bus, worker, 1)
    await outcome(bus, worker, kind, stop_reason)

    assert runtime.kinds() == ["session.start", "tool.result", "step.before", "session.end"]
    assert runtime.sent("session.end")[0]["payload"]["reason"] == f"{kind}:{stop_reason}"


async def test_pausing_leaves_the_runtime_session_open(harness: SimpleNamespace) -> None:
    bus, worker, runtime = harness.bus, harness.worker, harness.runtime

    await _failed_build(harness)
    await boundary(bus, worker, 1)
    await outcome(bus, worker, "paused", "user_pause")

    assert runtime.kinds() == ["session.start", "tool.result", "step.before"]
    assert worker.plugin_metadata["crowdmemory"]["handle"] == "ash_1"


async def test_a_worker_that_runs_again_after_an_outcome_gets_a_new_runtime_session(
    harness: SimpleNamespace,
) -> None:
    bus, worker, runtime = harness.bus, harness.worker, harness.runtime

    await _failed_build(harness, call_id="t1")
    await outcome(bus, worker, "stopped", "user_pause")
    await tool_call(bus, worker, 1, "t2", "bash", ok=False, command="pytest", error="1 failed")
    await boundary(bus, worker, 1)

    # the Runtime pushed nothing for the second failure: the boundary still asked it
    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "session.end",
        "session.start",
        "tool.result",
        "step.before",
    ]
    assert [request["body"]["session_ref"] for request in runtime.requests] == [
        "s1#1",
        "s1#1",
        "s1#1",
        "s1#2",
        "s1#2",
        "s1#2",
    ]
    assert runtime.sent("tool.result")[1]["payload"]["session_handle"] == "ash_2"


async def test_a_reloaded_plugin_reattaches_the_runtime_session_saved_on_the_worker(
    runtime: FakeRuntime,
) -> None:
    worker = Worker()
    first, bus = wire_plugin(runtime, worker)
    await tool_call(bus, worker, 1, "t1", "bash", ok=False, command="make", error=FAILED_BUILD)
    await boundary(bus, worker, 1)
    await unload(first)

    second, bus = wire_plugin(runtime, worker)
    await tool_call(bus, worker, 2, "t2", "bash", ok=False, command="make", error=FAILED_BUILD)
    await boundary(bus, worker, 2)
    await unload(second)

    assert runtime.kinds().count("session.start") == 1
    assert runtime.sent("tool.result")[1]["payload"]["session_handle"] == "ash_1"
    assert second.totals["reattached"] == 1


# ---- subagents: their tool results arrive normalized in the stop event ----


def _normalized_subagent_stream(
    command: str, content: str, *, is_error: bool
) -> list[dict[str, Any]]:
    return [
        {"type": "tool_use", "name": "bash", "id": "c1", "input": {"command": command}},
        {"type": "tool_result", "tool_use_id": "c1", "content": content, "is_error": is_error},
    ]


async def _subagent_stopped(bus: Any, messages: list[dict[str, Any]]) -> None:
    await bus.emit(
        Event.create(
            "s1",
            0,
            EventType.SUBAGENT_STOP,
            {"agent_id": "ses_child", "agent_type": "tester", "messages": messages},
        )
    )


async def test_a_subagent_failure_the_event_stream_marks_is_reported_and_recalled(
    runtime: FakeRuntime,
) -> None:
    worker = Worker()
    plugin, bus = wire_plugin(runtime, worker)
    runtime.answer("step.before", recall())

    await _subagent_stopped(
        bus, _normalized_subagent_stream("pytest", "ImportError: no tiling", is_error=True)
    )
    verdict = await boundary(bus, worker, 1)
    await unload(plugin)

    assert runtime.kinds() == ["session.start", "tool.result", "step.before"]
    payload = runtime.sent("tool.result")[0]["payload"]
    assert (payload["tool_name"], payload["ok"], payload["error_tail"]) == (
        "bash",
        False,
        "ImportError: no tiling",
    )
    assert "exit_code" not in payload  # the event stream carries no exit code
    assert verdict is not None
    assert verdict.action == "block"


async def test_a_subagent_command_that_only_failed_by_its_exit_code_is_invisible_in_the_event_stream(
    runtime: FakeRuntime,
) -> None:
    # opencode reports most failing commands as completed with a non-zero exit, and the kernel's
    # normalized stream keeps neither the exit code nor a failure flag for them: such a command is
    # not reported, so it cannot be recalled. Closing that belongs in the kernel's event stream.
    worker = Worker()
    plugin, bus = wire_plugin(runtime, worker)
    runtime.answer("step.before", recall())

    await _subagent_stopped(bus, _normalized_subagent_stream("pytest", "1 failed", is_error=False))
    verdict = await boundary(bus, worker, 1)
    await unload(plugin)

    assert verdict is None
    assert runtime.requests == []


async def test_a_subagent_failure_the_worker_fixed_afterwards_is_digested(
    runtime: FakeRuntime,
) -> None:
    worker = Worker()
    plugin, bus = wire_plugin(runtime, worker)
    runtime.answer("step.before", recall())

    await _subagent_stopped(bus, _normalized_subagent_stream("pytest", "1 failed", is_error=True))
    await tool_call(bus, worker, 1, "t9", "Edit", ok=True, path="tests/test_tiling.cpp")
    verdict = await boundary(bus, worker, 1)
    await unload(plugin)

    assert verdict is None
    assert runtime.kinds() == ["session.start", "tool.result", "tool.result"]


# ---- the connection check offered on the settings page ----

TYPED: dict[str, Any] = {"endpoint": "", "project": "work", "inject": True, "timeout_seconds": 2.0}


def _typed(endpoint: Any, **changes: Any) -> dict[str, Any]:
    """What the settings form holds for this plugin, with the given values."""
    return {**TYPED, "endpoint": str(endpoint), **changes}


def _line(result: dict[str, Any], label: str) -> dict[str, Any]:
    return next(line for line in result["lines"] if line["label"] == label)


async def test_the_check_reports_a_reachable_runtime_and_its_synced_library(
    harness: SimpleNamespace,
) -> None:
    result = await CrowdMemoryPlugin.check_config(_typed(harness.runtime.endpoint, inject=False))

    assert result["ok"] is True
    assert [line["label"] for line in result["lines"]] == [
        "project",
        "工作方式",
        "endpoint",
        "连接",
        "身份",
        "卡库同步",
        "待上传",
    ]
    assert _line(result, "连接")["text"] == "记忆服务可达，令牌被接受"
    assert "activated" in _line(result, "卡库同步")["text"]
    assert "对照组" in _line(result, "工作方式")["text"]


async def test_the_check_says_what_is_wrong_before_anything_is_sent(
    harness: SimpleNamespace, tmp_path: Path
) -> None:
    empty = await CrowdMemoryPlugin.check_config(_typed("", project=""))
    assert empty["ok"] is False
    assert _line(empty, "project")["text"] == "不能为空"
    assert _line(empty, "endpoint")["text"] == "未填写：插件不会接入记忆服务"

    missing = await CrowdMemoryPlugin.check_config(_typed(tmp_path / "missing.json"))
    assert missing["ok"] is False
    assert "找不到或读不了地址文件" in _line(missing, "endpoint")["text"]

    # a token other users could read is refused before the Runtime is contacted
    (harness.runtime.endpoint.parent / "adapter-token").chmod(0o644)
    wide = await CrowdMemoryPlugin.check_config(_typed(harness.runtime.endpoint))
    assert wide["ok"] is False
    assert "令牌文件不可信" in _line(wide, "endpoint")["text"]
    assert all(line["label"] not in ("连接", "卡库同步") for line in wide["lines"])


async def test_the_check_tells_a_down_runtime_a_refused_token_and_a_slow_one_apart(
    tmp_path: Path,
) -> None:
    down = await CrowdMemoryPlugin.check_config(
        _typed(write_endpoint(tmp_path / "gone", "nobody.sock"))
    )
    assert _line(down, "endpoint")["ok"] is True
    assert _line(down, "连接")["ok"] is False
    assert "连不上记忆服务" in _line(down, "连接")["text"]

    fake, runner = await start_fake_runtime(tmp_path / "refusing")
    try:
        fake.expected_token = TOKEN
        (fake.endpoint.parent / "adapter-token").write_text("e" * 64 + "\n", encoding="utf-8")
        refused = await CrowdMemoryPlugin.check_config(_typed(fake.endpoint))
        assert "令牌不被接受" in _line(refused, "连接")["text"]

        (fake.endpoint.parent / "adapter-token").write_text(TOKEN + "\n", encoding="utf-8")
        fake.status_delay = 0.5
        slow = await CrowdMemoryPlugin.check_config(_typed(fake.endpoint, timeout_seconds=0.1))
        assert "在 0.1 秒内没有应答" in _line(slow, "连接")["text"]
    finally:
        await runner.cleanup()


# ---- resilience ----


async def test_a_refused_binding_opens_another_runtime_session_and_retries_the_event(
    harness: SimpleNamespace,
) -> None:
    runtime: FakeRuntime = harness.runtime
    runtime.answer("tool.result", UNBOUND, OK)

    await _failed_build(harness)
    verdict = await boundary(harness.bus, harness.worker, 1)

    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "session.start",
        "tool.result",
        "step.before",
    ]
    assert [request["body"]["session_ref"] for request in runtime.requests] == [
        "s1#1",
        "s1#1",
        "s1#2",
        "s1#2",
        "s1#2",
    ]
    assert runtime.sent("tool.result")[1]["payload"]["session_handle"] == "ash_2"
    assert verdict is None


async def test_a_runtime_that_does_not_answer_never_holds_the_worker_up(
    harness: SimpleNamespace,
) -> None:
    bus, worker = harness.bus, harness.worker
    harness.runtime.endpoint.unlink()  # the Runtime removes endpoint.json when it exits

    for index in range(30):
        await tool_call(
            bus, worker, 1, f"t{index}", "bash", ok=False, command="make", error=FAILED_BUILD
        )
    started = time.monotonic()
    verdict = await boundary(bus, worker, 1)
    elapsed = time.monotonic() - started

    assert verdict is None
    assert elapsed < 1.0
    # one round trip told the breaker enough: the other 29 results were dropped without asking
    assert harness.plugin.totals["dropped"] == 30
    view = harness.plugin.session_view("s1")
    assert view is not None
    assert [error["code"] for error in view["errors"]] == ["endpoint_unavailable"]


async def test_a_graph_node_is_tracked_while_its_verifier_and_the_reviewer_are_left_alone(
    runtime: FakeRuntime,
) -> None:
    # A graph workflow runs each node as sessions: the executor does the work, a verifier checks it.
    executor = Worker("exec", role="executor")
    verifier = Worker("verify", role="verifier")
    reviewer = Worker("review", role="reviewer")
    plugin, bus = wire_plugin(runtime, executor, verifier, reviewer)
    runtime.answer("step.before", recall())

    for session in (verifier, reviewer):
        await tool_call(
            bus,
            session,
            1,
            "v1",
            "bash",
            ok=False,
            command="test -d requirements",
            error="not there",
        )
        assert await boundary(bus, session, 1) is None
    assert runtime.requests == []

    await tool_call(bus, executor, 1, "e1", "bash", ok=False, command="make", error=FAILED_BUILD)
    verdict = await boundary(bus, executor, 1)
    tracked = list(plugin.sessions)
    await unload(plugin)

    assert verdict is not None
    assert verdict.action == "block"
    assert runtime.kinds() == ["session.start", "tool.result", "step.before"]
    assert tracked == ["exec"]


async def test_only_workers_are_reported(runtime: FakeRuntime) -> None:
    worker, reviewer = Worker("s1"), Worker("s2", role="reviewer")
    plugin, bus = wire_plugin(runtime, worker, reviewer)

    await tool_call(bus, reviewer, 1, "t1", "bash", ok=False, command="make", error=FAILED_BUILD)
    verdict = await boundary(bus, reviewer, 1)
    await unload(plugin)

    assert verdict is None
    assert runtime.requests == []
    assert plugin.sessions == {}


async def test_a_plugin_without_an_endpoint_is_inert() -> None:
    worker = Worker()
    plugin = make_plugin({})
    context = plugin_context(worker)
    plugin.install(context)

    await tool_call(
        context.bus, worker, 1, "t1", "bash", ok=False, command="make", error=FAILED_BUILD
    )
    verdict = await boundary(context.bus, worker, 1)
    await unload(plugin)

    assert verdict is None
    assert plugin.sessions == {}


# ---- the console views ----


async def test_the_status_view_shows_the_runtime_and_the_sessions(harness: SimpleNamespace) -> None:
    harness.runtime.answer("step.before", recall())
    await _failed_build(harness)
    await boundary(harness.bus, harness.worker, 1)

    status, session = (route.endpoint for route in harness.plugin.get_web_router().routes)
    status_view = await status()
    session_view = await session("s1")

    assert (status_view["inject"], status_view["project"], status_view["runtime_down"]) == (
        True,
        "work",
        False,
    )
    assert status_view["runtime"]["reachable"] is True
    assert status_view["runtime"]["release"] == {
        "session-default": {"status": "activated", "release_commit": "rel-1"}
    }
    assert status_view["runtime"]["sessions"] == {"active": 2}
    assert status_view["totals"]["sent"] == 1
    assert status_view["sessions"][0]["injected"] == 1
    assert session_view is not None
    assert session_view["handle"] == "ash_1"
    assert [push["cards"][0]["title"] for push in session_view["pushes"]] == [
        "CANN pkg_inc 缺少 tiling_context.h"
    ]
    assert [item["status"] for item in session_view["recent"]] == ["sent"]


def test_the_views_refuse_what_they_cannot_show() -> None:
    def client_for(plugin: CrowdMemoryPlugin | None) -> TestClient:
        app = FastAPI()
        app.include_router(build_router(lambda: plugin))
        return TestClient(app)

    prefix = "/api/v1/plugins/crowdmemory"
    unloaded = client_for(None)
    assert unloaded.get(f"{prefix}/status").status_code == 404
    assert unloaded.get(f"{prefix}/sessions/s1").status_code == 404
    # the plugin is loaded but never saw this session
    assert client_for(make_plugin({})).get(f"{prefix}/sessions/nobody").status_code == 404
