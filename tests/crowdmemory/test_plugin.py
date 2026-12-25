"""编排：边界上的冲刷与召回、结局的翻译与封存、子代理、重绑、降级，以及给控制台的两个视图。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import workflow_controller.plugins.crowdmemory.bridge as module_bridge
import workflow_controller.plugins.crowdmemory.plugin as plugin_module
from workflow_controller.config.settings import LoopConfig
from workflow_controller.core.loop import SingleLoopEngine
from workflow_controller.event.type_registry import EventTypeRegistry
from workflow_controller.plugin.registry import PluginRegistry
from workflow_controller.plugins.crowdmemory.bridge import (
    RECALL_LEAD,
    fixed_note,
    node_start_recall,
    recall_feedback,
    reviewer_node_start_recall,
    step_recall,
)
from workflow_controller.plugins.crowdmemory.notes import topic_key
from workflow_controller.plugins.crowdmemory.plugin import (
    HOOK_FILE,
    HOOK_PATH,
    BridgeSettings,
    CrowdMemoryPlugin,
    hook_config_line,
    node_tags,
    parse_notes_by_tag,
)
from workflow_controller.plugins.crowdmemory.router import build_router
from workflow_controller.plugins.crowdmemory.summary import SummaryClient
from workflow_controller.session.events import Event, EventType

from tests.crowdmemory.conftest import (
    HOOK_CALL,
    MASKED_TTK,
    OK,
    TOKEN,
    UNBOUND,
    HookServer,
    Worker,
    _Store,
    boundary,
    make_plugin,
    node_history,
    outcome,
    plugin_context,
    recall,
    run_event_log,
    run_work_dir,
    start_fake_runtime,
    tool_call,
    unload,
    wire_plugin,
    write_endpoint,
)

if TYPE_CHECKING:
    from collections.abc import Callable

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
# a session that may have notes written for it says so when it starts
NOTE_CAPABILITIES = ["note_tool", "local_evidence_facts"]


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
    assert start["capabilities"] == [*CAPABILITIES, *NOTE_CAPABILITIES]
    assert start["workspace_root"] == harness.worker.config.cwd
    assert runtime.sent("tool.result")[0]["payload"] == {
        "session_handle": "ash_1",
        "tool_name": "bash",
        "ok": False,
        "call_ref": "m1:t1",
        "command": "make",
        "error_tail": FAILED_BUILD,
    }
    # every ask of a Runtime session is a new step, whichever iteration it happens in
    assert runtime.sent("step.before")[0]["payload"] == {"session_handle": "ash_1", "step": 1}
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


async def test_a_result_is_dated_when_it_happened_not_when_the_plugin_sends_it(harness) -> None:
    """结果的 occurred_at 取它发生的时刻：内核事件的 timestamp、钩子自己记的时刻。留到轮次结尾才冲刷的结果，
    如果按发出的时刻报，Runtime 会把它算晚几分钟；插件自己引起的事件（要卡、开会话）仍按当前时钟。"""
    runtime: FakeRuntime = harness.runtime
    runtime.answer("step.before", recall())
    happened = datetime(2026, 12, 1, 8, 0, 0, tzinfo=UTC)
    await harness.bus.emit(
        Event(
            id="old",
            session_id=harness.worker.id,
            iteration=1,
            timestamp=happened,  # the kernel stamps its events when they are raised
            event_type=EventType.TOOL_CALL,
            data={
                "tool_use_id": "t1",
                "name": "bash",
                "arg": "make",
                "is_error": True,
                "error": FAILED_BUILD,
            },
        )
    )
    await boundary(harness.bus, harness.worker, 1)
    assert runtime.sent("tool.result")[0]["occurred_at"] == "2026-12-01T08:00:00Z"
    for kind in ("session.start", "step.before"):
        sent = datetime.strptime(
            runtime.sent(kind)[0]["occurred_at"], "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=UTC)
        assert abs(sent - datetime.now(UTC)) < timedelta(minutes=1)
    executor = Worker("exec", role="executor", native="ses_root")
    plugin, _ = wire_plugin(runtime, executor)
    await plugin.after_tool({**HOOK_CALL, "call_id": "c2", "at": happened.timestamp()})
    await plugin.after_tool({**HOOK_CALL, "call_id": "c3"})  # a hook that does not say when
    dated = [item["occurred_at"] for item in runtime.sent("tool.result")[1:]]
    assert dated[0] == "2026-12-01T08:00:00Z"
    sent = datetime.strptime(dated[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert abs(sent - datetime.now(UTC)) < timedelta(minutes=1)
    await unload(plugin)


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


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", ()),
        (None, ()),
        ("/a/events.db\n/b/events.db\n", ("/a/events.db", "/b/events.db")),
        ("/a/events.db, /b/events.db；/a/events.db", ("/a/events.db", "/b/events.db")),
        (["/a/events.db", "/b/events.db"], ("/a/events.db", "/b/events.db")),
        ("/missing\n\n", ("/missing",)),
    ],
)
def test_the_event_logs_of_other_consoles_are_a_list_of_paths(
    value: Any, expected: tuple[str, ...]
) -> None:
    """The settings form sends text; the file may hold a list: one path per line, or separated by commas."""
    settings = BridgeSettings.from_extra({"history_event_logs": value})
    assert tuple(str(path) for path in settings.history_event_logs) == expected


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
    capabilities = runtime.sent("session.start")[0]["payload"]["capabilities"]
    assert "step_injection" not in capabilities
    # the control arm still writes notes: a fix the worker found on its own is worth keeping
    assert NOTE_CAPABILITIES[0] in capabilities


async def test_the_closing_judgement_can_use_the_workers_opencode_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the endpoint, token and headers come from the opencode config: nothing is copied into the plugin settings
    monkeypatch.setenv("CANNBOT_API_KEY", "k3y-from-env")
    # the run directory's hook config comes first in OPENCODE_CONFIG and has no providers
    (tmp_path / "hook.json").write_text('{"mcp": {}}', encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG", f"{tmp_path / 'hook.json'},{tmp_path / 'opencode.json'}")
    (tmp_path / "opencode.json").write_text(
        json.dumps(
            {
                "provider": {
                    "cannbot": {
                        "options": {
                            "baseURL": "{env:CANNBOT_GATEWAY_URL}",
                            "apiKey": "{env:CANNBOT_API_KEY}",
                            "headers": {
                                "x-api-vkey": "v-k3y",
                                "x-harness": "{env:CANNBOT_HARNESS}",
                            },
                        }
                    }
                }
            },
            # the way opencode writes it: indented with tabs
            indent="\t",
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CANNBOT_GATEWAY_URL", "https://gateway.invalid/v1")
    fields = {
        **_typed("https://runtime.invalid"),
        "write_summary": True,
        "summary_model": "small",
        "summary_provider": "cannbot",
    }
    settings = plugin_module.BridgeSettings.from_extra(fields)

    line = _line(await CrowdMemoryPlugin.check_config(fields), "关坑判断")
    assert (line["ok"], line["text"]) == (True, "模型 small")
    assert plugin_module.summary_endpoint(settings) == "https://gateway.invalid/v1"
    assert plugin_module.summary_token(settings) == "k3y-from-env"
    assert plugin_module.summary_headers(settings) == {"x-api-vkey": "v-k3y", "x-harness": ""}
    # the plugin's own settings win over the provider
    own = plugin_module.BridgeSettings.from_extra(
        {**fields, "summary_endpoint": "http://model.invalid/v1"}
    )
    assert plugin_module.summary_endpoint(own) == "http://model.invalid/v1"
    assert plugin_module.summary_headers(own) == {}
    # a provider the config does not have keeps the judgement off, and the check says so
    missing = _line(
        await CrowdMemoryPlugin.check_config({**fields, "summary_provider": "nope"}), "关坑判断"
    )
    assert (missing["ok"], missing["text"]) == (
        False,
        "要用模型判断，但在 opencode 配置里找不到模型服务 nope",
    )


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
        "步级召回",
        "endpoint",
        "连接",
        "身份",
        "卡库同步",
        "待上传",
    ]
    assert _line(result, "连接")["text"] == "记忆服务可达，令牌被接受"
    assert "activated" in _line(result, "卡库同步")["text"]
    assert "对照组" in _line(result, "工作方式")["text"]
    # the line that loads the step-recall hook names the shipped file and leaves the port to the console's
    assert ".opencode/opencode.json" in _line(result, "步级召回")["text"]
    assert HOOK_FILE.name in _line(result, "步级召回")["text"]


async def test_the_check_tells_whether_the_fixed_note_will_be_inserted(
    harness: SimpleNamespace, tmp_path: Path
) -> None:
    endpoint = harness.runtime.endpoint
    good = await CrowdMemoryPlugin.check_config(
        _typed(endpoint, node_start_notes_file=_notes_file(tmp_path))
    )
    line = _line(good, "节点开始固定提示")
    assert (line["ok"], line["text"]) == (
        True,
        f"文件可读（{len(FIXED_TEXT)} 字符），每个节点的第一条工具调用之后插入一次",
    )
    muted = await CrowdMemoryPlugin.check_config(
        _typed(endpoint, inject=False, node_start_notes_file=_notes_file(tmp_path))
    )
    assert _line(muted, "节点开始固定提示")["ok"] is False
    assert _line(muted, "节点开始固定提示")["text"] == "inject 为 false：读得到也不插入"
    missing = await CrowdMemoryPlugin.check_config(
        _typed(endpoint, node_start_notes_file=str(tmp_path / "missing.txt"))
    )
    assert _line(missing, "节点开始固定提示")["ok"] is False


async def test_the_check_names_the_dimensions_the_sessions_will_report(
    harness: SimpleNamespace,
) -> None:
    good = await CrowdMemoryPlugin.check_config(
        _typed(harness.runtime.endpoint, dimension_sources=DIMENSION_SOURCES)
    )
    line = _line(good, "任务维度")
    assert (line["ok"], line["text"]) == (
        True,
        "npu_arch ← npu-arch.json 的 npu_arch 或 arch、operator ← spec/spec.yaml 的 op.name、"
        "paradigm ← spec/spec.yaml 的 op.paradigms",
    )
    bad = await CrowdMemoryPlugin.check_config(
        _typed(harness.runtime.endpoint, dimension_sources="operator: {file: spec.yaml}")
    )
    assert _line(bad, "任务维度")["ok"] is False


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

    routes = web_routes(harness.plugin)
    status_view = await routes["/status"]()
    session_view = await routes["/sessions/{session_id}"]("s1")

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


def web_routes(plugin: CrowdMemoryPlugin) -> dict[str, Any]:
    """The plugin's HTTP handlers by their path under the plugin's prefix."""
    prefix = "/api/v1/plugins/crowdmemory"
    return {
        route.path.removeprefix(prefix): route.endpoint for route in plugin.get_web_router().routes
    }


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


# ---- step recall: the opencode-side hook reports a failure the moment it happens ----

CARD = "【群体记忆】pkg_inc 缺少 tiling_context.h：补齐安装列表"


async def test_a_failure_the_hook_reports_is_forwarded_at_once_and_answered_with_the_card(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("step.before", recall())
    executor = Worker("exec", role="executor", native="ses_root")
    plugin, _ = wire_plugin(runtime, executor)

    answer = await plugin.after_tool(dict(HOOK_CALL))

    # what the hook puts in front of the model is the card inside the plugin's fence
    assert answer == {
        "inject": {
            "text": step_recall(CARD),
            "record_refs": ["problem-1183514018f3a4770ce6c605a1d2ea29"],
        }
    }
    assert runtime.kinds() == ["session.start", "tool.result", "step.before"]
    assert runtime.sent("tool.result")[0]["payload"] == {
        "session_handle": "ash_1",
        "tool_name": "bash",
        "ok": False,
        "call_ref": "h1:call_1",
        "command": "make",
        "exit_code": 2,
        "error_tail": FAILED_BUILD,
    }
    assert runtime.sent("step.before")[0]["payload"] == {"session_handle": "ash_1", "step": 1}
    view = plugin.session_view("exec")
    assert view is not None
    assert [(push["where"], push["step"]) for push in view["pushes"]] == [("step", 1)]
    assert (plugin.totals["hook_calls"], plugin.totals["hook_failures"]) == (1, 1)
    assert (
        plugin.totals["recall_asked"],
        plugin.totals["recall_hit"],
        plugin.totals["recall_miss"],
    ) == (1, 1, 0)


async def test_cards_that_matched_and_were_held_back_are_not_counted_as_a_miss(
    runtime: FakeRuntime,
) -> None:
    """The Runtime's ``recall`` block tells a withheld match from no match; the two are counted apart (Q8)."""
    runtime.answer(
        "step.before",
        (
            200,
            {
                "ok": True,
                "result": {
                    "recall": {
                        "outcome": "withheld",
                        "trigger": "after_failure",
                        "pushed": 0,
                        "withheld": 1,
                    }
                },
            },
        ),
    )
    executor = Worker("exec", role="executor", native="ses_root")
    plugin, _ = wire_plugin(runtime, executor)

    assert await plugin.after_tool(dict(HOOK_CALL)) == {}
    assert (
        plugin.totals["recall_asked"],
        plugin.totals["recall_hit"],
        plugin.totals["recall_withheld"],
        plugin.totals["recall_miss"],
    ) == (1, 0, 1, 0)


async def test_the_kernels_own_event_of_a_call_the_hook_reported_is_not_reported_again(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("step.before", recall())
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker)
    await plugin.after_tool(dict(HOOK_CALL))
    # a moment later the kernel's event stream tells the same call, flagged by the runtime
    await tool_call(bus, worker, 1, "prt_1", "bash", ok=False, command="make", error=FAILED_BUILD)

    assert [item["payload"]["call_ref"] for item in runtime.sent("tool.result")] == ["h1:call_1"]

    # the failure was the last thing the worker did: the boundary does not ask for the same card twice
    assert await boundary(bus, worker, 1) is None
    assert len(runtime.sent("step.before")) == 1
    await outcome(bus, worker, "completed", "reviewer_complete")
    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "step.before",
        "goal.changed",
        "session.end",
    ]
    view = plugin.session_view("s1")
    assert view is not None
    assert [(item["call_ref"], item["status"]) for item in view["recent"]] == [
        ("h1:call_1", "sent")
    ]
    assert view["counts"]["failed"] == 1


async def test_a_subagent_result_the_hook_reported_is_not_repeated_when_the_subagent_stops(
    runtime: FakeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A subagent's tool results reach the kernel only when the subagent ends — minutes after a failure in it.
    # The hook reported that failure the moment it happened; the late stream must not report it again.
    monkeypatch.setattr(module_bridge, "HOOKED_WINDOW_SECONDS", 0.0)
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker)
    await plugin.after_tool({**HOOK_CALL, "subagent": True, "native_session_id": "ses_child"})

    await bus.emit(
        Event.create(
            "s1",
            1,
            EventType.SUBAGENT_STOP,
            {
                "agent_id": "agent-1",
                "agent_type": "developer",
                "messages": [
                    {
                        "type": "tool_use",
                        "name": "bash",
                        "id": "call_1",
                        "input": {"command": "make"},
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "call_1",
                        "content": FAILED_BUILD,
                        "is_error": True,
                    },
                    {
                        "type": "tool_use",
                        "name": "bash",
                        "id": "call_2",
                        "input": {"command": "make tests"},
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "call_2",
                        "content": FAILED_BUILD,
                        "is_error": True,
                    },
                ],
            },
        )
    )
    await boundary(bus, worker, 1)
    await outcome(bus, worker, "completed", "reviewer_complete")

    # the failure the hook reported went out once; the subagent's other failure went out by the event stream
    # (its round is 0: no main-session tool call has told the plugin which round it is)
    assert [item["payload"]["call_ref"] for item in runtime.sent("tool.result")] == [
        "h1:call_1",
        "s0:agent-1:call_2",
    ]
    assert runtime.sent("tool.result")[0]["payload"]["exit_code"] == 2
    await unload(plugin)


async def test_a_hook_report_from_a_subagent_does_not_swallow_a_later_main_session_call(
    runtime: FakeRuntime,
) -> None:
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker)
    await plugin.after_tool({**HOOK_CALL, "subagent": True, "native_session_id": "ses_child"})

    # the same command, run by the main session a moment later, is another call
    await tool_call(bus, worker, 1, "prt_1", "bash", ok=False, command="make", error=FAILED_BUILD)
    await boundary(bus, worker, 1)
    await outcome(bus, worker, "completed", "reviewer_complete")

    assert [item["payload"]["call_ref"] for item in runtime.sent("tool.result")] == [
        "h1:call_1",
        "m1:prt_1",
    ]
    await unload(plugin)


# ---- node start: the node's opening cards, asked for by the node's tags before anything is reported ----

OPENING_CARD = "【群体记忆】跑 ttk 之前先加 --plat Ascend950PR_957b"
CARD_REF = "problem-1183514018f3a4770ce6c605a1d2ea29"


def _node_executor(name: str) -> Worker:
    """An executor session of a graph node, named the way the graph engine names it."""
    executor = Worker("exec", role="executor", native="ses_root")
    executor.config.name = name
    return executor


@pytest.mark.parametrize(
    ("name", "tags"),
    [
        ("graph:blackbox-run-l2-100pct", ["blackbox-run-l2-100pct"]),
        ("graph:kernel-impl:branch-2-kernel-bringup", ["kernel-impl", "kernel-bringup"]),
        ("graph:design-branches:branch-0", ["design-branches"]),
        # the session that verifies a node is named after it with a "verify:" prefix (graph/driver/engine.py)
        ("graph:verify:kernel-impl:branch-1-run-20pct", ["kernel-impl", "run-20pct"]),
        ("graph:verify:design-branches:branch-0", ["design-branches"]),
        # the one-shot session that only reads a verdict names no node
        ("graph:verdict-fallback", []),
        ("worker", []),
    ],
)
def test_node_tags_name_a_node_s_work_without_its_branch_number(name: str, tags: list[str]) -> None:
    assert node_tags(name) == tags


def _node_verifier(node: str) -> Worker:
    """The session that checks a graph node, named the way the graph engine names it."""
    verifier = Worker("verify", role="verifier", native="ses_root")
    verifier.config.name = f"graph:verify:{node}"
    return verifier


async def test_a_node_s_verifier_opens_with_the_node_cards_and_asks_for_no_more(
    runtime: FakeRuntime,
) -> None:
    # A verifier re-runs the node's commands itself: without the node's environment cards it tests the CANN
    # built-in operator while the executor tested the generated one.
    runtime.answer("step.before", recall(OPENING_CARD))
    verifier = _node_verifier("kernel-impl:branch-1-run-20pct")
    plugin, _ = wire_plugin(runtime, verifier, node_start_push=True)

    first = await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))
    failed_rerun = await plugin.after_tool(dict(HOOK_CALL, call_id="call_2"))
    await unload(plugin)

    assert first == {
        "inject": {"text": reviewer_node_start_recall(OPENING_CARD), "record_refs": [CARD_REF]}
    }
    # the check's own failure is "the node did not pass": it is reported for its signature and recalls nothing
    assert failed_rerun == {}
    assert runtime.kinds() == ["session.start", "step.before", "tool.result"]
    assert runtime.sent("step.before")[0]["payload"]["query_text"] == "`kernel-impl` `run-20pct`"
    assert "note_tool" not in runtime.sent("session.start")[0]["payload"]["capabilities"]
    assert plugin.totals["node_start_pushed_to_verifier"] == 1


@pytest.mark.parametrize(
    ("command", "error", "operation"),
    [
        ("make", FAILED_BUILD, "block"),
        ("ls build/test_tiling_gtest", MISSING_TEST, "complete"),
    ],
    ids=["a_command_that_failed", "a_command_that_only_looks"],
)
async def test_a_node_s_verifier_is_sealed_by_its_own_pits(
    runtime: FakeRuntime, command: str, error: str, operation: str
) -> None:
    # A verifier is a session of its own in the online ledger. Left to the Runtime, it is sealed as interrupted
    # hours after it stopped and every card it was shown reads as a failure; sealed by whether its own commands
    # ran into a pit, it says whether the cards kept it out of trouble.
    runtime.answer("step.before", recall(OPENING_CARD))
    verifier = _node_verifier("kernel-impl:branch-1-run-20pct")
    plugin, bus = wire_plugin(runtime, verifier, node_start_push=True)

    await plugin.after_tool(_hook_success("call_0", tool="bash", args={"command": "ls"}))
    failed = dict(HOOK_CALL, call_id="call_f", args={"command": command}, output=error + "\n")
    assert await plugin.after_tool(failed) == {}
    await outcome(bus, verifier, "completed", "evaluator_complete")
    await unload(plugin)

    pits = int(operation == "block")
    assert runtime.kinds() == [
        "session.start",
        "step.before",
        *(["tool.result"] if pits else []),
        "goal.changed",
        "session.end",
    ]
    assert runtime.sent("goal.changed")[0]["payload"] == {
        "session_handle": "ash_1",
        "operation": operation,
    }
    assert runtime.sent("session.end")[0]["payload"] == {
        "session_handle": "ash_1",
        "reason": f"verifier:pits={pits}",
    }
    assert plugin.totals["verifier_with_pits" if pits else "verifier_without_pits"] == 1
    assert "verify" not in plugin.sessions


async def test_a_node_s_verifier_stopped_for_another_reason_is_sealed_as_it_stopped(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("step.before", recall(OPENING_CARD))
    verifier = _node_verifier("kernel-impl:branch-1-run-20pct")
    plugin, bus = wire_plugin(runtime, verifier, node_start_push=True)

    await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))
    await plugin.after_tool(dict(HOOK_CALL))
    await outcome(bus, verifier, "stopped", "user_pause")
    await unload(plugin)

    assert runtime.kinds() == ["session.start", "step.before", "tool.result", "session.end"]
    assert runtime.sent("session.end")[0]["payload"] == {
        "session_handle": "ash_1",
        "reason": "stopped:user_pause",
    }
    assert "verify" not in plugin.sessions


async def test_a_verifier_is_left_alone_unless_the_node_push_is_on_and_its_session_names_a_node(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("step.before", recall(OPENING_CARD))
    for verifier, settings in (
        (_node_verifier("blackbox-run-l2-100pct"), {}),
        (Worker("review", role="verifier", native="ses_root"), {"node_start_push": True}),
    ):
        plugin, _ = wire_plugin(runtime, verifier, **settings)
        assert (
            await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))
            == {}
        )
        await unload(plugin)
    assert runtime.requests == []


# ---- node start: the fixed note, a text of the machine that every node gets without asking the Runtime ----

FIXED_TEXT = "工作流点名的技能都在 /skills/ops 下：直接读 <技能名>/SKILL.md，不要全盘搜索"


def _notes_file(tmp_path: Path) -> str:
    """A readable fixed-note file and its path, as the setting takes it."""
    path = tmp_path / "node-start-notes.txt"
    path.write_text(FIXED_TEXT, encoding="utf-8")
    return str(path)


async def test_a_graph_node_opens_with_the_fixed_note_without_asking_the_memory_service(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    # where a workflow's skills live is a fact of the machine, not a card on trial: every node gets it
    plugin, _ = wire_plugin(
        runtime,
        _node_executor("graph:blackbox-run-l2-100pct"),
        node_start_notes_file=_notes_file(tmp_path),
    )

    first = await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))
    second = await plugin.after_tool(
        _hook_success("call_2", tool="bash", args={"command": "ls op"})
    )

    assert first == {"inject": {"text": fixed_note(FIXED_TEXT), "record_refs": []}}
    assert second == {}
    assert runtime.requests == []
    view = plugin.session_view("exec")
    assert view is not None
    assert [(push["where"], push["trigger"], push["fixed_note"]) for push in view["pushes"]] == [
        ("node_start", "fixed_note", True)
    ]
    assert plugin.totals["node_start_notes_injected"] == 1
    await unload(plugin)


async def test_the_fixed_note_goes_in_front_of_the_opening_cards_in_the_same_injection(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    runtime.answer("step.before", recall(OPENING_CARD))
    plugin, _ = wire_plugin(
        runtime,
        _node_executor("graph:kernel-impl:branch-1-kernel-bringup"),
        node_start_push=True,
        node_start_notes_file=_notes_file(tmp_path),
    )

    answer = await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))

    assert answer == {
        "inject": {
            "text": fixed_note(FIXED_TEXT) + "\n\n" + node_start_recall(OPENING_CARD),
            "record_refs": [CARD_REF],
        }
    }
    view = plugin.session_view("exec")
    assert view is not None
    assert [push["fixed_note"] for push in view["pushes"]] == [True]
    await unload(plugin)


async def test_a_verifier_gets_the_fixed_note_and_a_session_outside_the_graph_gets_nothing(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    notes = _notes_file(tmp_path)
    plugin, _ = wire_plugin(
        runtime, _node_verifier("blackbox-run-l2-100pct"), node_start_notes_file=notes
    )
    answer = await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))
    assert answer == {"inject": {"text": fixed_note(FIXED_TEXT, reviewer=True), "record_refs": []}}
    await unload(plugin)

    plugin, _ = wire_plugin(
        runtime, Worker("plain", native="ses_root"), node_start_notes_file=notes
    )
    call = _hook_success("call_1", tool="bash", args={"command": "ls"})
    assert await plugin.after_tool(call) == {}
    await unload(plugin)
    assert runtime.requests == []


async def test_a_node_reads_the_fixed_note_listed_for_its_tag_and_other_nodes_the_common_one(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    # the way to run a suite belongs to the nodes that run suites; a node with no entry keeps the common note
    runs = tmp_path / "runs.md"
    runs.write_text("RUN SUITES IN THE BACKGROUND", encoding="utf-8")
    plugin, _ = wire_plugin(
        runtime,
        _node_executor("graph:kernel-impl:branch-2-run-100pct"),
        node_start_notes_file=_notes_file(tmp_path),
        node_start_notes_by_tag={
            "run-100pct": str(runs),
            "blackbox-gen": str(tmp_path / "missing.md"),
        },
    )
    answer = await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))
    assert answer == {
        "inject": {"text": fixed_note("RUN SUITES IN THE BACKGROUND"), "record_refs": []}
    }
    await unload(plugin)

    plugin, _ = wire_plugin(
        runtime,
        _node_executor("graph:write-design-kernel"),
        node_start_notes_file=_notes_file(tmp_path),
        node_start_notes_by_tag={"run-100pct": str(runs)},
    )
    answer = await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))
    assert answer == {"inject": {"text": fixed_note(FIXED_TEXT), "record_refs": []}}
    await unload(plugin)


async def test_the_fixed_note_of_a_tag_is_inserted_with_no_memory_service(
    tmp_path: Path,
) -> None:
    # a fixed note is a fact of the machine: it needs no Runtime, so a console can give it with no endpoint at all
    runs = tmp_path / "runs.md"
    runs.write_text("RUN SUITES IN THE BACKGROUND", encoding="utf-8")
    plugin, _ = wire_plugin(
        SimpleNamespace(endpoint="", requests=[]),
        _node_executor("graph:blackbox-run-l1-100pct"),
        node_start_notes_by_tag={"blackbox-run-l1-100pct": str(runs)},
    )

    call = _hook_success("call_1", tool="bash", args={"command": "ls"})
    answer = await plugin.after_tool(call)
    # and once per node, as with a Runtime
    assert await plugin.after_tool({**call, "call_id": "call_2"}) == {}

    assert answer == {
        "inject": {"text": fixed_note("RUN SUITES IN THE BACKGROUND"), "record_refs": []}
    }
    assert plugin.totals["node_start_notes_injected"] == 1
    await unload(plugin)


async def test_the_notes_by_tag_setting_takes_a_mapping_or_its_text_and_leaves_the_rest_out() -> (
    None
):
    # the settings form holds a mapping; a YAML or JSON text means the same
    expected = {
        "run-100pct": Path("/notes/runs.md").resolve(),
        "geir-run-100pct": Path("/notes/geir.md").resolve(),
    }
    mapping = {"run-100pct": "/notes/runs.md", "geir-run-100pct": "/notes/geir.md"}
    assert parse_notes_by_tag(mapping) == expected
    assert parse_notes_by_tag(yaml.safe_dump(mapping)) == expected
    assert parse_notes_by_tag(json.dumps(mapping)) == expected
    assert parse_notes_by_tag({}) == {}
    assert parse_notes_by_tag("") == {}
    assert parse_notes_by_tag({"run-100pct": "", " ": "/notes/runs.md", 3: None}) == {}
    assert parse_notes_by_tag("a mapping: [that: is broken") == {}
    assert parse_notes_by_tag(["run-100pct"]) == {}


async def test_a_fixed_note_that_cannot_be_read_is_complained_about_once_and_nothing_is_inserted(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    plugin, _ = wire_plugin(
        runtime,
        _node_executor("graph:blackbox-run-l2-100pct"),
        node_start_notes_file=str(tmp_path / "missing.txt"),
    )

    for call_id in ("call_1", "call_2"):
        answer = await plugin.after_tool(
            _hook_success(call_id, tool="bash", args={"command": "ls"})
        )
        assert answer == {}

    view = plugin.session_view("exec")
    assert view is not None
    assert [error["code"] for error in view["errors"]] == ["notes_file_unreadable"]
    assert plugin.totals["fixed_note_failed"] == 1
    await unload(plugin)


# ---- task dimensions: values read from the session's work dir and reported when the Runtime session starts ----

DIMENSION_SOURCES = """
operator: {file: spec/spec.yaml, path: op.name}
paradigm: {file: spec/spec.yaml, path: op.paradigms}
npu_arch: {file: npu-arch.json, path: [npu_arch, arch]}
"""


def _with_task_files(tmp_path: Path) -> str:
    """A work dir holding the two files the dimension values are read from."""
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec/spec.yaml").write_text(
        "op:\n  name: xlogy\n  paradigms:\n  - Broadcast\n  - NumericalStable\n", encoding="utf-8"
    )
    (tmp_path / "npu-arch.json").write_text('{"npu_arch": "3510"}', encoding="utf-8")
    return str(tmp_path)


async def test_a_graph_node_reports_the_dimension_values_read_from_its_run_s_work_dir(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    # which operator, which paradigms, which NPU: a card that states its scope is pushed only when they agree.
    # A node session's own cwd is empty; the files live in the run's work dir.
    runtime.answer("step.before", recall(OPENING_CARD))
    work = tmp_path / "run" / "op-develop-xlogy"
    work.mkdir(parents=True)
    log = run_event_log(tmp_path / "events.db")
    run_work_dir(log, "run1", work)

    def node(native: str) -> Worker:
        executor = _node_executor("graph:kernel-impl:branch-1-kernel-bringup")
        executor.config.run_id = "run1"
        executor.config.cwd = ""
        executor.native_session_id = native
        return executor

    def hook(native: str) -> dict[str, Any]:
        # the hook names the session by its agent-runtime session id
        return _hook_success("call_1", tool="bash", args={"command": "ls"}, session_id=native)

    # before the run has produced the platform and spec files nothing is reported, and nothing fails
    plugin, _ = wire_plugin(
        runtime,
        node("ses_first"),
        events_db=log,
        node_start_push=True,
        dimension_sources=DIMENSION_SOURCES,
    )
    await plugin.after_tool(hook("ses_first"))
    assert "dimensions" not in runtime.sent("session.start")[-1]["payload"]
    await unload(plugin)

    (work / "npu-arch.json").write_text('{"npu_arch": "3510"}', encoding="utf-8")
    (work / "spec").mkdir()
    (work / "spec/spec.yaml").write_text(
        "op:\n  name: xlogy\n  paradigms:\n  - Broadcast\n  - NumericalStable\n", encoding="utf-8"
    )
    plugin, _ = wire_plugin(
        runtime,
        node("ses_later"),
        events_db=log,
        node_start_push=True,
        dimension_sources=DIMENSION_SOURCES,
    )
    await plugin.after_tool(hook("ses_later"))

    assert runtime.sent("session.start")[-1]["payload"]["dimensions"] == {
        "operator": "xlogy",
        "paradigm": ["Broadcast", "NumericalStable"],
        "npu_arch": "3510",
    }
    await unload(plugin)


async def test_a_dimension_value_that_cannot_be_read_is_left_out(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    # a file that is unreadable, or a value that is empty: the task simply states fewer dimensions
    (tmp_path / "spec").mkdir()
    (tmp_path / "spec/spec.yaml").write_text(
        "op:\n  name: xlogy\n  paradigms: []\n", encoding="utf-8"
    )
    (tmp_path / "npu-arch.json").write_text("{not json", encoding="utf-8")
    executor = _node_executor("graph:kernel-impl:branch-1-kernel-bringup")
    executor.config.cwd = str(tmp_path)
    plugin, _ = wire_plugin(
        runtime, executor, node_start_push=True, dimension_sources=DIMENSION_SOURCES
    )

    await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))

    assert runtime.sent("session.start")[0]["payload"]["dimensions"] == {"operator": "xlogy"}
    await unload(plugin)


async def test_a_dimension_comes_from_the_first_of_its_field_paths_that_the_file_has(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    # the file is written by a model: the same value has been seen under two names, and as a number
    arch = tmp_path / "npu-arch.json"

    def node(native: str) -> Worker:
        executor = _node_executor("graph:kernel-impl:branch-1-kernel-bringup")
        executor.config.cwd = str(tmp_path)
        executor.native_session_id = native
        return executor

    def hook(native: str) -> dict[str, Any]:
        return _hook_success("call_1", tool="bash", args={"command": "ls"}, session_id=native)

    arch.write_text('{"generation": "3510"}', encoding="utf-8")
    plugin, _ = wire_plugin(
        runtime, node("ses_other_name"), node_start_push=True, dimension_sources=DIMENSION_SOURCES
    )
    await plugin.after_tool(hook("ses_other_name"))
    assert "dimensions" not in runtime.sent("session.start")[0]["payload"]
    await unload(plugin)

    arch.write_text('{"arch": 3510}', encoding="utf-8")
    plugin, _ = wire_plugin(
        runtime, node("ses_second_name"), node_start_push=True, dimension_sources=DIMENSION_SOURCES
    )
    await plugin.after_tool(hook("ses_second_name"))
    assert runtime.sent("session.start")[-1]["payload"]["dimensions"] == {"npu_arch": "3510"}
    await unload(plugin)


async def test_the_first_call_of_a_graph_node_asks_for_the_opening_cards_with_the_node_tags(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("step.before", recall(OPENING_CARD))
    plugin, _ = wire_plugin(
        runtime, _node_executor("graph:kernel-impl:branch-1-run-20pct"), node_start_push=True
    )

    first = await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls"}))
    second = await plugin.after_tool(
        _hook_success("call_2", tool="bash", args={"command": "ls op"})
    )

    assert first == {"inject": {"text": node_start_recall(OPENING_CARD), "record_refs": [CARD_REF]}}
    assert second == {}
    assert runtime.kinds() == ["session.start", "step.before"]
    assert runtime.sent("step.before")[0]["payload"] == {
        "session_handle": "ash_1",
        "step": 1,
        "query_text": "`kernel-impl` `run-20pct`",
    }
    view = plugin.session_view("exec")
    assert view is not None
    assert [(push["where"], push["step"]) for push in view["pushes"]] == [("node_start", 1)]
    assert (plugin.totals["node_start_asked"], plugin.totals["node_start_pushed"]) == (1, 1)
    # an opening card is not a recall after a failure
    assert plugin.totals["recall_asked"] == 0
    await unload(plugin)


async def test_the_opening_cards_are_asked_only_with_the_setting_on_in_a_node_that_can_be_pushed_to(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("step.before", recall(OPENING_CARD))
    for executor, settings in (
        (_node_executor("graph:blackbox-run-l2-100pct"), {}),
        (Worker("plain", native="ses_root"), {"node_start_push": True}),
        (
            _node_executor("graph:blackbox-run-l2-100pct"),
            {"inject": False, "node_start_push": True},
        ),
    ):
        plugin, _ = wire_plugin(runtime, executor, **settings)
        call = _hook_success("call_1", tool="bash", args={"command": "ls"})
        assert await plugin.after_tool(call) == {}
        await unload(plugin)
    assert "step.before" not in runtime.kinds()

    plugin, _ = wire_plugin(
        runtime, _node_executor("graph:blackbox-run-l2-100pct"), node_start_push=True
    )
    call = _hook_success("call_1", tool="bash", args={"command": "ls"})
    assert await plugin.after_tool(call) != {}
    asked = runtime.sent("step.before")[0]["payload"]
    assert asked["query_text"] == "`blackbox-run-l2-100pct`"
    await unload(plugin)


async def test_a_first_call_that_fails_gets_the_opening_cards_and_the_failure_card_together(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("step.before", recall(OPENING_CARD), recall())
    plugin, _ = wire_plugin(
        runtime, _node_executor("graph:kernel-impl:branch-1-kernel-bringup"), node_start_push=True
    )

    answer = await plugin.after_tool(dict(HOOK_CALL))

    assert answer == {
        "inject": {
            "text": node_start_recall(OPENING_CARD) + "\n\n" + step_recall(CARD),
            "record_refs": [CARD_REF, CARD_REF],
        }
    }
    # the opening cards are asked for before the failure is reported: the Runtime pushes at a session's start
    # only while no failure is waiting for it
    assert runtime.kinds() == ["session.start", "step.before", "tool.result", "step.before"]
    assert [sent["payload"]["step"] for sent in runtime.sent("step.before")] == [1, 2]
    view = plugin.session_view("exec")
    assert view is not None
    assert [(push["where"], push["step"]) for push in view["pushes"]] == [
        ("node_start", 1),
        ("step", 2),
    ]
    await unload(plugin)


async def test_the_control_arm_reports_the_hook_failure_but_never_asks_for_a_card(
    runtime: FakeRuntime,
) -> None:
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker, inject=False)

    assert await plugin.after_tool(dict(HOOK_CALL)) == {}

    assert runtime.kinds() == ["session.start", "tool.result"]
    capabilities = runtime.sent("session.start")[0]["payload"]["capabilities"]
    assert "step_injection" not in capabilities
    # the control arm still writes notes: a fix the worker found on its own is worth keeping
    assert NOTE_CAPABILITIES[0] in capabilities
    assert plugin.totals["recall_asked"] == 0


async def test_a_hook_call_that_is_no_failure_or_of_an_unknown_session_changes_nothing(
    runtime: FakeRuntime,
) -> None:
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker)

    # a session of another console, a body that names no call, a call that went fine
    assert await plugin.after_tool({**HOOK_CALL, "session_id": "ses_other"}) == {}
    assert await plugin.after_tool({"tool": "bash"}) == {}
    assert (
        await plugin.after_tool({**HOOK_CALL, "exit": 0, "output": "make: nothing to be done"})
        == {}
    )

    assert runtime.requests == []
    assert plugin.totals["hook_calls"] == 3
    # a callback for a session this plugin does not track is told apart from one that was no failure
    assert (plugin.totals["hook_untracked"], plugin.totals["hook_failures"]) == (2, 0)
    # the session's state exists (it is made on the first callback) but holds no failure
    assert plugin.listing()[0]["failed"] == 0


async def test_a_hook_failure_the_runtime_refused_is_left_to_the_kernels_event(
    runtime: FakeRuntime,
) -> None:
    refused = (500, {"ok": False, "error": {"code": "schema_invalid", "message": "bad"}})
    runtime.answer("tool.result", refused)
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker)
    assert await plugin.after_tool(dict(HOOK_CALL)) == {}
    assert plugin.totals["recall_asked"] == 0

    await tool_call(bus, worker, 1, "prt_1", "bash", ok=False, command="make", error=FAILED_BUILD)
    assert await boundary(bus, worker, 1) is None

    # the hook's try, then the kernel's own event of the call: the runtime took neither
    assert [item["payload"]["call_ref"] for item in runtime.sent("tool.result")] == [
        "h1:call_1",
        "m1:prt_1",
    ]
    view = plugin.session_view("s1")
    assert view is not None
    assert [(item["call_ref"], item["status"]) for item in view["recent"]] == [
        ("m1:prt_1", "dropped")
    ]


async def test_a_hook_failure_the_model_twice_calls_the_answer_is_not_reported(
    runtime: FakeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict[str, Any]] = []
    monkeypatch.setattr(
        CrowdMemoryPlugin,
        "_summary_client",
        _client_answering(
            requests,
            json.dumps(
                {
                    "kind": "answer",
                    "quote": "Usage: bash build.sh [OPTIONS]",
                    "reason": "故意不带参数运行",
                }
            ),
        ),
    )
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker, review_failures=True)
    output = "[ERROR] --soc parameter is required\nUsage: bash build.sh [OPTIONS]\nEXIT=1\n"

    # run without its argument on purpose: the model said twice that this is the answer, so no pit and no card
    assert (
        await plugin.after_tool(
            _hook_failure("bash build.sh > /tmp/b.log 2>&1; echo EXIT=$?", output, exit=0)
        )
        == {}
    )
    assert runtime.sent("tool.result") == [] and plugin.totals["recall_asked"] == 0
    assert plugin.totals["failure_review_answer"] == 1 and plugin.totals["failures_expected"] == 1

    # a lookup that found nothing is not put to the model: it stays a pit, held to the end of the session
    assert (
        await plugin.after_tool(
            _hook_failure(
                "ls missing-dir",
                "ls: cannot access 'missing-dir': No such file or directory",
                "call_2",
            )
        )
        == {}
    )
    assert len(requests) == 2 and plugin.totals["hook_probes"] == 1


class _Request:
    """What the hook server hands a route: a JSON body, or one that is not JSON."""

    def __init__(self, body: Any) -> None:
        self._body = body

    async def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


async def test_the_hook_route_is_registered_on_the_hook_server_and_answers_through_the_live_plugin(
    runtime: FakeRuntime,
) -> None:
    runtime.answer("step.before", recall())
    server = HookServer()
    plugin, _ = wire_plugin(runtime, Worker("s1", native="ses_root"), hook_server=server)
    assert list(server.routes) == [("POST", HOOK_PATH)]
    route = server.routes[("POST", HOOK_PATH)]

    response = await route(_Request(dict(HOOK_CALL)))
    assert response.status == 200
    assert json.loads(response.text)["inject"]["text"] == step_recall(CARD)
    # a body that is not what the hook sends gets an empty object back, never an error
    empty = await route(_Request(json.JSONDecodeError("no json", "{", 0)))
    assert (empty.status, json.loads(empty.text)) == (200, {})

    # the route stays on the server across a plugin reload: it answers through the instance that is live now
    newer = make_plugin({"endpoint": str(runtime.endpoint)})
    newer.install(plugin_context(Worker("s2", native="ses_2")))
    plugin._ctx.services.find_plugin = lambda name: newer
    await route(_Request({**HOOK_CALL, "session_id": "ses_2"}))
    assert (plugin.totals["hook_calls"], newer.totals["hook_calls"]) == (1, 1)


async def test_a_failure_the_shell_hid_behind_an_echo_is_a_pit_reported_at_once(
    runtime: FakeRuntime,
) -> None:
    # The tool call itself succeeded (the shell exited 0): only the agent's own echo of the status says the step
    # failed. A real step failed all the same: it is a pit, reported when it happened and matched with a card.
    worker = Worker("s1")
    plugin, bus = wire_plugin(runtime, worker)
    runtime.answer("step.before", recall())
    await tool_call(
        bus, worker, 1, "t1", "bash", ok=True, command=MASKED_TTK, output="kernel exit=1\n"
    )

    verdict = await boundary(bus, worker, 1)

    assert verdict is not None and verdict.action == "block"
    assert runtime.kinds() == ["session.start", "tool.result", "step.before"]
    view = plugin.session_view("s1")
    assert view is not None
    assert (view["failed"], view["held"]) == (1, 0)

    await outcome(bus, worker, "completed", "reviewer_complete")

    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "step.before",
        "goal.changed",
        "session.end",
    ]
    assert runtime.sent("tool.result")[0]["payload"] == {
        "session_handle": "ash_1",
        "tool_name": "bash",
        "ok": False,
        "call_ref": "m1:t1",
        "command": MASKED_TTK,
        "exit_code": 1,
        "error_tail": "kernel exit=1",
    }
    await unload(plugin)


async def test_a_command_that_echoes_a_zero_status_is_still_a_success(runtime: FakeRuntime) -> None:
    worker = Worker("s1")
    plugin, bus = wire_plugin(runtime, worker)
    passed = MASKED_TTK.replace("kernel", "info")

    await tool_call(bus, worker, 1, "t1", "bash", ok=True, command=passed, output="info exit=0\n")

    assert await boundary(bus, worker, 1) is None
    assert runtime.requests == []
    await unload(plugin)


async def test_the_status_view_names_the_hook_file_and_the_line_that_loads_it(
    runtime: FakeRuntime,
) -> None:
    plugin, _ = wire_plugin(runtime, Worker("s1"), hook_server=HookServer())
    status = web_routes(plugin)["/status"]

    assert (await status())["step_hook"] == {
        "file": str(HOOK_FILE),
        "url": "http://localhost:18785",
        "config": hook_config_line("http://localhost:18785"),
    }
    # a console started without its hook server has no address for the hook to call
    bare, _ = wire_plugin(runtime, Worker("s2"))
    assert bare.step_hook_view() == {"file": str(HOOK_FILE), "url": None, "config": None}


# ---- the verdict of a graph node ----


def _graph_executor(
    runtime: FakeRuntime, tmp_path: Path, *, session_id: str = "exec"
) -> tuple[Worker, Path, CrowdMemoryPlugin, Any]:
    """An executor session of a graph run, with the run's event log the plugin reads node verdicts from."""
    worker = Worker(session_id, role="executor", native="ses_exec")
    worker.config.run_id = "run1"
    log = run_event_log(tmp_path / "events.db")
    plugin, bus = wire_plugin(runtime, worker, events_db=log)
    return worker, log, plugin, bus


async def _failed_build_of(bus: Any, worker: Worker) -> None:
    await tool_call(bus, worker, 1, "t1", "bash", ok=False, command="make", error=FAILED_BUILD)


async def _sealed(plugin: CrowdMemoryPlugin, session_id: str) -> dict[str, Any]:
    """Wait until the plugin sealed the session's Runtime session; its view then."""
    for _ in range(500):
        view = plugin.session_view(session_id)
        if view is not None and view["ended"]:
            return view
        await asyncio.sleep(0.01)
    raise AssertionError(f"the plugin did not seal {session_id}")


def _poll_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin_module, "VERDICT_FIRST_POLL_SECONDS", 0.01)
    monkeypatch.setattr(plugin_module, "VERDICT_POLL_SECONDS", 0.01)


@pytest.mark.parametrize(
    ("node", "operation"), [("passed", "complete"), ("failed", "block"), ("skipped", None)]
)
async def test_a_graph_node_executor_is_sealed_with_the_nodes_verdict_not_its_own_exit(
    runtime: FakeRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    node: str,
    operation: str | None,
) -> None:
    _poll_quickly(monkeypatch)
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    node_history(log, worker, "running")
    await _failed_build_of(bus, worker)
    await outcome(bus, worker, "completed", "evaluator_complete")

    # the executor stopped "complete", but its node is still being verified: nothing is sealed yet
    assert "session.end" not in runtime.kinds()
    assert plugin.listing()[0]["verdict"] == "pending"

    node_history(log, worker, node)
    view = await _sealed(plugin, "exec")

    goals = runtime.sent("goal.changed")
    assert [item["payload"]["operation"] for item in goals] == ([operation] if operation else [])
    assert runtime.sent("session.end")[0]["payload"]["reason"] == f"node:{node}"
    assert (view["verdict"], plugin.listing()[0]["verdict"]) == (node, node)
    assert plugin.totals[f"verdict_{node}"] == 1


async def test_a_verdict_the_event_log_already_holds_seals_the_session_at_once(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    await _failed_build_of(bus, worker)
    node_history(log, worker, "running")
    node_history(log, worker, "failed")

    await outcome(bus, worker, "completed", "evaluator_complete")

    assert runtime.kinds() == ["session.start", "tool.result", "goal.changed", "session.end"]
    assert runtime.sent("goal.changed")[0]["payload"]["operation"] == "block"
    assert plugin.listing()[0]["verdict"] == "failed"


async def test_the_latest_verdict_counts_so_a_rejected_first_attempt_is_still_a_failure(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    # the engine records "failed" for the first attempt before it starts a second one with a new session
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    await _failed_build_of(bus, worker)
    node_history(log, worker, "running")
    node_history(log, worker, "failed")

    await outcome(bus, worker, "completed", "evaluator_complete")

    assert [item["payload"]["operation"] for item in runtime.sent("goal.changed")] == ["block"]
    await unload(plugin)


async def test_no_verdict_within_the_wait_seals_the_session_with_its_own_outcome(
    runtime: FakeRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _poll_quickly(monkeypatch)
    monkeypatch.setattr(plugin_module, "VERDICT_WAIT_SECONDS", 0)
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    node_history(log, worker, "running")
    await _failed_build_of(bus, worker)
    await outcome(bus, worker, "completed", "evaluator_complete")

    await _sealed(plugin, "exec")

    assert runtime.sent("goal.changed")[0]["payload"]["operation"] == "complete"
    assert runtime.sent("session.end")[0]["payload"]["reason"] == "completed:evaluator_complete"
    assert plugin.totals["verdict_timeout"] == 1


async def test_a_session_deleted_while_it_waits_for_a_verdict_is_forgotten(
    runtime: FakeRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _poll_quickly(monkeypatch)
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    node_history(log, worker, "running")
    await _failed_build_of(bus, worker)
    await outcome(bus, worker, "completed", "evaluator_complete")
    assert plugin.listing()[0]["verdict"] == "pending"

    await bus.emit(Event.create("exec", 0, "session_delete", {"session_id": "exec"}))
    node_history(log, worker, "failed")
    await asyncio.sleep(0.05)

    assert plugin.sessions == {}
    assert "session.end" not in runtime.kinds()


async def test_a_session_that_stops_again_while_it_waits_keeps_a_single_wait(
    runtime: FakeRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _poll_quickly(monkeypatch)
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    node_history(log, worker, "running")
    await _failed_build_of(bus, worker)
    await outcome(bus, worker, "completed", "evaluator_complete")
    first = plugin.sessions["exec"].verdict_timer
    await outcome(bus, worker, "completed", "evaluator_complete")

    second = plugin.sessions["exec"].verdict_timer
    assert second is not None and second is not first
    # the earlier wait is asked to stop and does so on its next turn
    await asyncio.sleep(0.05)
    assert first.cancelled()

    node_history(log, worker, "passed")
    await _sealed(plugin, "exec")
    assert len(runtime.sent("session.end")) == 1


async def test_an_executor_stopped_by_a_timeout_is_sealed_with_the_nodes_verdict(
    runtime: FakeRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the engine stops a member that overran the node's time budget, then fails the node: that failure is
    # the goal's outcome, not the stop itself
    monkeypatch.setattr(plugin_module, "VERDICT_FIRST_POLL_SECONDS", 0.2)
    monkeypatch.setattr(plugin_module, "VERDICT_POLL_SECONDS", 0.2)
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    node_history(log, worker, "running")
    await _failed_build_of(bus, worker)
    await outcome(bus, worker, "stopped", "user_pause")

    assert plugin.listing()[0]["verdict"] == "pending"
    assert "session.end" not in runtime.kinds()

    node_history(log, worker, "failed")
    view = await _sealed(plugin, "exec")

    assert [item["payload"]["operation"] for item in runtime.sent("goal.changed")] == ["block"]
    assert runtime.sent("session.end")[0]["payload"]["reason"] == "node:failed"
    assert view["verdict"] == "failed"
    await unload(plugin)


@pytest.mark.parametrize("broken", ["no-node", "no-log", "stopped"])
async def test_a_session_the_event_log_holds_no_verdict_for_is_sealed_as_it_stops(
    runtime: FakeRuntime, tmp_path: Path, broken: str
) -> None:
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    await _failed_build_of(bus, worker)
    kind = "stopped" if broken == "stopped" else "completed"
    if broken == "no-log":
        log.unlink()
    await outcome(bus, worker, kind, "user_stop" if kind == "stopped" else "reviewer_complete")

    goals = [item["payload"]["operation"] for item in runtime.sent("goal.changed")]
    assert runtime.kinds()[-1] == "session.end"
    # a run member that is no node's executor, or one nobody can look up, keeps its own outcome
    assert goals == ([] if kind == "stopped" else ["complete"])
    assert plugin.listing()[0]["ended"] is True


async def test_a_graph_executor_that_never_reached_the_runtime_is_sealed_as_it_stops(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    worker, log, plugin, bus = _graph_executor(runtime, tmp_path)
    node_history(log, worker, "running")

    await outcome(bus, worker, "completed", "evaluator_complete")

    assert runtime.requests == []
    assert plugin.listing()[0]["ended"] is True


# ---- notes: the pits the worker fixed itself, written down for the next one ----

MAKE_ERROR = "make: *** [Makefile:120: all] Error 2"


def _hook_failure(
    command: str, error: str, call_id: str = "call_f", **changes: Any
) -> dict[str, Any]:
    """A hook callback for a bash command that failed."""
    return {
        "session_id": "ses_root",
        "native_session_id": "ses_root",
        "subagent": False,
        "call_id": call_id,
        "tool": "bash",
        "args": {"command": command},
        "exit": 2,
        "output": error + "\n",
        "error": None,
        **changes,
    }


def _hook_success(call_id: str, **fields: Any) -> dict[str, Any]:
    """A hook callback for a tool call that went fine."""
    return {
        "session_id": "ses_root",
        "native_session_id": "ses_root",
        "subagent": False,
        "call_id": call_id,
        "exit": 0,
        "output": "",
        "error": None,
        **fields,
    }


async def test_a_pit_the_worker_fixed_becomes_a_note_right_after_the_passing_rerun(
    runtime: FakeRuntime,
) -> None:
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker)
    runtime.answer("step.before", recall())
    runtime.answer(
        "note", (200, {"ok": True, "result": {"record_ref": "problem-abc", "revision": 1}})
    )

    assert await plugin.after_tool(_hook_failure("make", MAKE_ERROR)) != {}
    # the worker edits a file, then runs the same command again and it passes
    await plugin.after_tool(
        _hook_success(
            "call_e",
            tool="edit",
            args={
                "file_path": "src/a.cpp",
                "old_string": "#include <cstdio>",
                "new_string": "#include <cstring>",
            },
        )
    )
    await plugin.after_tool(_hook_success("call_r", tool="bash", args={"command": "make"}))

    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "step.before",
        "tool.result",
        "tool.result",
        "note",
    ]
    note = runtime.sent("note")[0]["payload"]
    assert note["title"] == f"{MAKE_ERROR} → 已修复"
    assert (note["type"], note["scope"]) == ("bugfix", "project")
    assert note["fix"] == {
        "kind": "diff",
        "diff": "--- a/src/a.cpp\n+++ b/src/a.cpp\n@@ @@\n-#include <cstdio>\n+#include <cstring>\n",
    }
    assert note["evidence_refs"] == ["call:h1:call_f", "call:h1:call_r", "call:h1:call_e"]
    assert note["content"]["what"] == f"运行下面的命令失败：\nmake\n报错：{MAKE_ERROR}"
    assert note["content"]["learned"] == (
        "改动：\n- src/a.cpp：把「#include <cstdio>」改成「#include <cstring>」\n"
        "验证：重新运行同一条命令通过：\n      make"
    )
    assert note["content"]["where"] == f"worker，目录 {worker.config.cwd}"
    assert re.fullmatch(r"[a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*", note["topic_key"])
    view = plugin.session_view("s1")
    assert view is not None
    assert [
        (item["title"], item["record_ref"], item["fix_kind"]) for item in view["notes_detail"]
    ] == [(f"{MAKE_ERROR} → 已修复", "problem-abc", "diff")]
    assert (plugin.totals["notes_written"], plugin.totals["notes_failed"]) == (1, 0)


async def test_a_pit_the_worker_fixed_with_a_command_alone_becomes_a_command_note(
    runtime: FakeRuntime,
) -> None:
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker)
    runtime.answer("step.before", recall())
    runtime.answer(
        "note", (200, {"ok": True, "result": {"record_ref": "problem-abc", "revision": 1}})
    )
    error = "ModuleNotFoundError: No module named 'numpy'"

    assert await plugin.after_tool(_hook_failure("python3 -m ttk info", error)) != {}
    # the worker installs what was missing, then runs the same command again and it passes; no file was edited
    await plugin.after_tool(_hook_success("call_l", tool="bash", args={"command": "ls -la venv"}))
    await plugin.after_tool(
        _hook_success("call_i", tool="bash", args={"command": "pip install numpy"})
    )
    await plugin.after_tool(
        _hook_success("call_r", tool="bash", args={"command": "python3 -m ttk info"})
    )

    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "step.before",
        "tool.result",
        "tool.result",
        "tool.result",
        "note",
    ]
    note = runtime.sent("note")[0]["payload"]
    assert note["title"] == f"{error} → 已修复"
    assert note["fix"] == {"kind": "command", "command": "pip install numpy"}
    assert note["evidence_refs"] == ["call:h1:call_f", "call:h1:call_r", "call:h1:call_i"]
    assert note["content"]["learned"] == (
        "失败之后执行的命令：\n- pip install numpy\n验证：重新运行同一条命令通过：\n      python3 -m ttk info"
    )
    view = plugin.session_view("s1")
    assert view is not None
    assert [
        (item["title"], item["record_ref"], item["fix_kind"]) for item in view["notes_detail"]
    ] == [(f"{error} → 已修复", "problem-abc", "command")]
    assert (plugin.totals["notes_written"], plugin.totals["notes_failed"]) == (1, 0)


async def test_a_pit_the_event_stream_alone_tells_of_is_noted_at_the_boundary(
    runtime: FakeRuntime,
) -> None:
    # without the hook every result reaches the plugin through the kernel's events, all at the boundary
    worker = Worker("s1")
    plugin, bus = wire_plugin(runtime, worker)
    await tool_call(bus, worker, 1, "t1", "bash", ok=False, command="make", error=MAKE_ERROR)
    await tool_call(bus, worker, 1, "t2", "write", ok=True, path="CMakeLists.txt")
    await tool_call(bus, worker, 1, "t3", "bash", ok=True, command="make")

    assert await boundary(bus, worker, 1) is None

    # the note follows the result that closed the pit, and the worker recovered, so nothing is recalled
    assert runtime.kinds() == ["session.start", "tool.result", "tool.result", "tool.result", "note"]
    note = runtime.sent("note")[0]["payload"]
    assert note["evidence_refs"] == ["call:m1:t1", "call:m1:t3", "call:m1:t2"]
    # a whole file was written, not an edit: the fix can only name the command that passed
    assert note["fix"] == {"kind": "command", "command": "make"}
    assert "- CMakeLists.txt：写入文件" in note["content"]["learned"]
    await unload(plugin)


@pytest.mark.parametrize(
    ("script", "why"),
    [
        (
            [
                ("fail", "make -j8", MAKE_ERROR),
                ("edit", "src/a.cpp", None),
                ("pass", "make", None),
            ],
            "another command passed, not the one that failed",
        ),
        (
            [("fail", "make", MAKE_ERROR), ("pass", "ls -la", None), ("pass", "make", None)],
            "the worker only looked around before the retry: nothing that could be the fix",
        ),
        (
            [
                ("fail", "ls missing-dir", "ls: cannot access 'missing-dir'"),
                ("edit", "a.cpp", None),
                ("pass", "ls missing-dir", None),
            ],
            "a read-only command failing is no pit",
        ),
        (
            [
                ("fail", "make", MAKE_ERROR),
                ("fail", "pytest -q", "1 failed"),
                ("edit", "tests/t.cpp", None),
                ("pass", "make", None),
            ],
            "another real failure came in between: the note would hang on it",
        ),
    ],
    ids=["other-command", "no-change", "read-only", "later-failure"],
)
async def test_what_does_not_become_a_note(
    runtime: FakeRuntime, script: list[tuple[str, str, str | None]], why: str
) -> None:
    worker = Worker("s1")
    plugin, bus = wire_plugin(runtime, worker)
    for index, (kind, target, error) in enumerate(script):
        if kind == "edit":
            await tool_call(bus, worker, 1, f"t{index}", "edit", ok=True, path=target)
        else:
            await tool_call(
                bus, worker, 1, f"t{index}", "bash", ok=kind == "pass", command=target, error=error
            )
    await outcome(bus, worker, "completed", "reviewer_complete")

    assert "note" not in runtime.kinds(), why
    assert plugin.session_view("s1") is not None and plugin.session_view("s1")["notes_detail"] == []


async def test_a_read_only_failure_is_held_to_the_end_and_never_recalled(
    runtime: FakeRuntime,
) -> None:
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker)
    runtime.answer("step.before", recall())
    ls_error = "ls: cannot access 'missing-dir': No such file or directory"

    # through the hook: not reported now, not asked about
    assert await plugin.after_tool(_hook_failure("ls missing-dir", ls_error)) == {}
    assert runtime.requests == []
    # through the event stream of the same call: not reported either
    await tool_call(
        plugin._ctx.bus,
        worker,
        1,
        "prt_1",
        "bash",
        ok=False,
        command="ls missing-dir",
        error=ls_error,
    )
    assert await boundary(plugin._ctx.bus, worker, 1) is None
    await outcome(plugin._ctx.bus, worker, "completed", "reviewer_complete")

    # it goes out once, when the session ends, before the outcome
    assert runtime.kinds() == ["session.start", "tool.result", "goal.changed", "session.end"]
    assert runtime.sent("tool.result")[0]["payload"]["error_tail"] == ls_error
    view = plugin.session_view("s1")
    assert view is not None
    assert (view["failed"], view["held"], view["recent"][0]["status"]) == (1, 0, "sent")
    assert plugin.totals["hook_probes"] == 1
    await unload(plugin)


async def test_a_fixed_pit_is_noted_when_a_probe_failed_around_it(runtime: FakeRuntime) -> None:
    # probes around the pit never reach the note: they are held until the session has ended
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker)
    ls_error = "ls: cannot access 'x': No such file or directory"
    await plugin.after_tool(_hook_failure("ls x", ls_error, call_id="call_p1"))
    await plugin.after_tool(_hook_failure("make", MAKE_ERROR))
    await plugin.after_tool(
        _hook_success(
            "call_e", tool="edit", args={"file_path": "a.cpp", "old_string": "1", "new_string": "2"}
        )
    )
    await plugin.after_tool(_hook_failure("ls y", ls_error, call_id="call_p2"))
    await plugin.after_tool(_hook_success("call_r", tool="bash", args={"command": "make"}))

    assert [kind for kind in runtime.kinds() if kind in ("tool.result", "note")] == [
        "tool.result",
        "tool.result",
        "tool.result",
        "note",
    ]


async def test_with_notes_off_the_session_declares_no_note_capabilities_and_none_are_written(
    runtime: FakeRuntime,
) -> None:
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker, write_notes=False)
    await plugin.after_tool(_hook_failure("make", MAKE_ERROR))
    await plugin.after_tool(_hook_success("call_e", tool="edit", args={"file_path": "a.cpp"}))
    await plugin.after_tool(_hook_success("call_r", tool="bash", args={"command": "make"}))

    assert "note" not in runtime.kinds()
    capabilities = runtime.sent("session.start")[0]["payload"]["capabilities"]
    assert not set(NOTE_CAPABILITIES) & set(capabilities)
    assert plugin.config_view()["write_notes"] is False


async def test_a_success_before_the_first_failure_is_not_sent_and_not_kept(
    runtime: FakeRuntime,
) -> None:
    worker = Worker("s1", native="ses_root")
    plugin, _ = wire_plugin(runtime, worker)
    await plugin.after_tool(_hook_success("call_1", tool="bash", args={"command": "ls -la"}))
    await plugin.after_tool(_hook_success("call_2", tool="bash", args={"command": "make"}))
    await plugin.after_tool(_hook_failure("make", MAKE_ERROR, call_id="call_3"))
    # the kernel's events for the same calls arrive afterwards: none is forwarded a second time
    bus = plugin._ctx.bus
    for index in (1, 2):
        await tool_call(
            bus,
            worker,
            1,
            f"prt_{index}",
            "bash",
            ok=True,
            command="ls -la" if index == 1 else "make",
        )
    await outcome(bus, worker, "completed", "reviewer_complete")

    # only the failure went out (and was asked about): the successes before it never do
    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "step.before",
        "goal.changed",
        "session.end",
    ]
    assert plugin.totals["sent"] == 1
    await unload(plugin)


# ---- node closing: whether each pit still open was got round, judged by a model and checked against the record ----

# the closing judgement only: the review of failures at the hook (``review.py``) has its own tests
SUMMARY_SETTINGS = {
    "write_notes": True,
    "write_summary": True,
    "review_failures": False,
    "summary_endpoint": "http://model.invalid/v1/chat/completions",
    "summary_model": "small",
}
MISSING_MODULE = "ModuleNotFoundError: No module named 'x'"
SETUP_OUTPUT = "numpy 1.26.4 installed"


def _model(requests: list[dict[str, Any]], *answers: str) -> Callable[[dict[str, Any]], str]:
    """A stand-in for the model: it remembers each request and answers with ``answers`` in turn, the last one again."""

    def transport(request: dict[str, Any]) -> str:
        requests.append(request)
        return answers[min(len(requests) - 1, len(answers) - 1)]

    return transport


SOLVED_WITH_EVIDENCE = json.dumps(
    {
        "solved": "yes",
        "where": "+1",
        "evidence_quote": "numpy 1.26.4 installed",
        "how": "先跑 setup_env.sh 装好 numpy",
    }
)
UNSOLVED = json.dumps({"solved": "no", "where": None, "evidence_quote": None, "how": None})


def _client_answering(
    requests: list[dict[str, Any]], *answers: str
) -> Callable[[Any], SummaryClient]:
    """A plug-in method standing in for ``_summary_client``: the model answers with ``answers`` and logs its requests."""
    return lambda self: SummaryClient("", "", transport=_model(requests, *answers))


async def test_at_the_node_s_end_a_pit_the_worker_got_around_becomes_a_card_with_its_proof(
    runtime: FakeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the failing command was never run again: no fix note. The model finds the step that did the job, the code
    # checks what it quoted, and the card carries the worker's action and that step
    requests: list[dict[str, Any]] = []
    monkeypatch.setattr(
        CrowdMemoryPlugin, "_summary_client", _client_answering(requests, SOLVED_WITH_EVIDENCE)
    )
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker, **SUMMARY_SETTINGS)
    runtime.answer("step.before", recall())
    runtime.answer(
        "note", (200, {"ok": True, "result": {"record_ref": "problem-advice", "revision": 1}})
    )

    assert await plugin.after_tool(_hook_failure("python3 -m x", MISSING_MODULE)) != {}
    await plugin.after_tool(
        _hook_success(
            "call_c", tool="bash", args={"command": "bash setup_env.sh"}, output=SETUP_OUTPUT
        )
    )
    await plugin.after_tool(
        _hook_failure("ls /no/such/dir", "ls: cannot access '/no/such/dir'", "call_p")
    )
    assert "note" not in runtime.kinds()
    await outcome(bus, worker, "completed", "evaluator_complete")

    # the closing note comes before the failure that was held back until the end
    assert runtime.kinds() == [
        "session.start",
        "tool.result",
        "step.before",
        "tool.result",
        "note",
        "tool.result",
        "goal.changed",
        "session.end",
    ]
    note = runtime.sent("note")[0]["payload"]
    assert (note["type"], note["scope"], note["title"]) == (
        "pitfall",
        "project",
        "ModuleNotFoundError: No module named 'x' → 先跑 setup_env.sh 装好 numpy",
    )
    assert "fix" not in note
    assert note["evidence_refs"] == ["call:h1:call_f", "call:h1:call_c"]
    assert note["topic_key"] == topic_key(MISSING_MODULE)
    assert note["content"]["where"] == f"worker，目录 {worker.config.cwd}"
    assert (
        "bash setup_env.sh" in note["content"]["learned"]
        and SETUP_OUTPUT in note["content"]["learned"]
    )
    assert (
        "python3 -m x" in requests[0]["messages"][1]["content"]
        and SETUP_OUTPUT in requests[0]["messages"][1]["content"]
    )
    view = plugin.session_view("s1")
    assert view is not None
    assert [(item["title"], item["fix_kind"]) for item in view["notes_detail"]] == [
        ("ModuleNotFoundError: No module named 'x' → 先跑 setup_env.sh 装好 numpy", "summary")
    ]
    assert (plugin.totals["summary_asked"], plugin.totals["summary_notes"]) == (1, 1)
    assert plugin.totals["pits_solved"] == 1
    await unload(plugin)


async def test_a_pit_the_model_twice_leaves_unsolved_is_written_as_not_confirmed_solved(
    runtime: FakeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[dict[str, Any]] = []
    monkeypatch.setattr(CrowdMemoryPlugin, "_summary_client", _client_answering(requests, UNSOLVED))
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker, **SUMMARY_SETTINGS)
    runtime.answer("step.before", recall())
    runtime.answer(
        "note", (200, {"ok": True, "result": {"record_ref": "problem-advice", "revision": 1}})
    )

    await plugin.after_tool(_hook_failure("python3 -m x", MISSING_MODULE))
    await plugin.after_tool(
        _hook_success(
            "call_c", tool="bash", args={"command": "bash setup_env.sh"}, output=SETUP_OUTPUT
        )
    )
    await outcome(bus, worker, "completed", "evaluator_complete")

    note = runtime.sent("note")[0]["payload"]
    assert len(requests) == 2
    assert note["title"] == "ModuleNotFoundError: No module named 'x' → 未确认解决"
    assert (
        "没有确认解决" in note["content"]["learned"] and "验证：" not in note["content"]["learned"]
    )
    assert plugin.totals["pits_unsolved"] == 1
    await unload(plugin)


async def test_the_model_is_not_asked_when_the_pit_was_fixed_by_a_rerun(
    runtime: FakeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a pit the worker fixed and verified by rerunning is a fix note's job: nothing is left to judge
    requests: list[dict[str, Any]] = []
    monkeypatch.setattr(
        CrowdMemoryPlugin, "_summary_client", _client_answering(requests, SOLVED_WITH_EVIDENCE)
    )
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker, **SUMMARY_SETTINGS)
    runtime.answer("step.before", recall())
    runtime.answer(
        "note", (200, {"ok": True, "result": {"record_ref": "problem-n", "revision": 1}})
    )

    await plugin.after_tool(_hook_failure("python3 -m x", MISSING_MODULE))
    await plugin.after_tool(
        _hook_success("call_e", tool="edit", args={"file_path": "requirements.txt"})
    )
    await plugin.after_tool(_hook_success("call_r", tool="bash", args={"command": "python3 -m x"}))
    await outcome(bus, worker, "completed", "evaluator_complete")

    assert [note["payload"]["type"] for note in runtime.sent("note")] == ["bugfix"]
    assert requests == []
    await unload(plugin)


async def test_the_model_is_not_asked_when_closing_judgements_are_off(runtime: FakeRuntime) -> None:
    # nothing stands in for the model here: with the judgement off the plugin must never look for one
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker, **{**SUMMARY_SETTINGS, "write_summary": False})
    runtime.answer("step.before", recall())

    await plugin.after_tool(_hook_failure("python3 -m x", MISSING_MODULE))
    await plugin.after_tool(
        _hook_success(
            "call_c", tool="bash", args={"command": "bash setup_env.sh"}, output=SETUP_OUTPUT
        )
    )
    await outcome(bus, worker, "completed", "evaluator_complete")

    assert "note" not in runtime.kinds()
    assert plugin.totals["summary_asked"] == 0
    await unload(plugin)


async def test_a_model_that_cannot_be_reached_leaves_the_session_sealed_and_its_pit_marked_unconfirmed(
    runtime: FakeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    # nothing proves the pit was got round, so it is written as not confirmed solved, never as solved
    def transport(request: dict[str, Any]) -> str:
        raise OSError("model down")

    monkeypatch.setattr(
        CrowdMemoryPlugin,
        "_summary_client",
        lambda self: SummaryClient("", "", transport=transport),
    )
    worker = Worker("s1", native="ses_root")
    plugin, bus = wire_plugin(runtime, worker, **SUMMARY_SETTINGS)
    runtime.answer("step.before", recall())
    runtime.answer(
        "note", (200, {"ok": True, "result": {"record_ref": "problem-advice", "revision": 1}})
    )

    await plugin.after_tool(_hook_failure("python3 -m x", MISSING_MODULE))
    await plugin.after_tool(
        _hook_success(
            "call_c", tool="bash", args={"command": "bash setup_env.sh"}, output=SETUP_OUTPUT
        )
    )
    await outcome(bus, worker, "completed", "evaluator_complete")

    assert runtime.kinds()[-3:] == ["note", "goal.changed", "session.end"]
    assert (
        runtime.sent("note")[0]["payload"]["title"]
        == "ModuleNotFoundError: No module named 'x' → 未确认解决"
    )
    assert (
        plugin.totals["summary_asked"],
        plugin.totals["summary_failed"],
        plugin.totals["summary_notes"],
        plugin.totals["pits_unconfirmed"],
    ) == (1, 0, 1, 1)
    await unload(plugin)


async def test_a_note_names_its_graph_node_in_backticks_so_its_card_can_be_pushed_at_that_node(
    runtime: FakeRuntime,
) -> None:
    # the memory service reads backticked names as the card's symbols, which the node-start push matches on
    executor = _node_executor("graph:kernel-impl:branch-1-run-20pct")
    plugin, _ = wire_plugin(runtime, executor)
    runtime.answer("step.before", recall())
    runtime.answer(
        "note", (200, {"ok": True, "result": {"record_ref": "problem-abc", "revision": 1}})
    )

    await plugin.after_tool(_hook_failure("make", MAKE_ERROR))
    await plugin.after_tool(
        _hook_success(
            "call_e",
            tool="edit",
            args={"file_path": "src/a.cpp", "old_string": "a", "new_string": "b"},
        )
    )
    await plugin.after_tool(_hook_success("call_r", tool="bash", args={"command": "make"}))

    assert runtime.sent("note")[0]["payload"]["content"]["where"] == (
        f"graph:kernel-impl:branch-1-run-20pct（节点 `kernel-impl` `run-20pct`），目录 {executor.config.cwd}"
    )
    await unload(plugin)


async def test_the_check_says_when_node_summaries_cannot_run(
    harness: SimpleNamespace, tmp_path: Path
) -> None:
    off = await CrowdMemoryPlugin.check_config(_typed(harness.runtime.endpoint))
    assert not any(line["label"] == "关坑判断" for line in off["lines"])
    on = await CrowdMemoryPlugin.check_config(
        {**_typed(harness.runtime.endpoint), "write_summary": True}
    )
    line = _line(on, "关坑判断")
    assert (line["ok"], line["text"]) == (
        False,
        "要用模型判断，但没填 summary_endpoint 和 summary_model",
    )
    token = tmp_path / "model.token"
    token.write_text("secret-token\n", encoding="utf-8")
    ready = await CrowdMemoryPlugin.check_config(
        {
            **_typed(harness.runtime.endpoint),
            "write_summary": True,
            "summary_endpoint": "http://model.invalid/v1/chat/completions",
            "summary_model": "small",
            "summary_token_file": str(token),
        }
    )
    line = _line(ready, "关坑判断")
    assert (line["ok"], line["text"]) == (True, "模型 small")
