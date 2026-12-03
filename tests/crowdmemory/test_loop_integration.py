"""The plugin inside the real kernel: boot(), the real loop engine, staged_pipeline, a scripted driver.

What is guarded is the chain the plugin depends on: a failure in iteration N reaches the boundary gate, the
plugin's block wins its turn, and the recall text is — character for character — the next user prompt. The
opencode-side hook reaches the plugin through the kernel's own hook server, and a graph node's executor is
sealed with the verdict the graph engine writes into the kernel's event log.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from aiohttp import ClientSession

import workflow_controller.plugins.crowdmemory.plugin as plugin_module
from workflow_controller.api.core_api import boot
from workflow_controller.config.settings import (
    AppConfig,
    HookServerConfig,
    LoopConfig,
    ReviewerConfig,
    SessionConfig,
)
from workflow_controller.driver import factory as driver_factory
from workflow_controller.driver.protocol import Driver
from workflow_controller.plugins.crowdmemory.bridge import recall_feedback, step_recall
from workflow_controller.plugins.crowdmemory.plugin import HOOK_PATH
from workflow_controller.plugins.crowdmemory.plugin import CrowdMemoryPlugin as Plugin
from workflow_controller.session.events import Event, EventType

from tests.crowdmemory.conftest import (
    HOOK_CALL,
    FakeRuntime,
    recall,
    start_fake_runtime,
)

pytestmark = pytest.mark.integration

INITIAL_PROMPT = "开发一个 AscendC 算子"
CARD_TEXT = "【群体记忆】pkg_inc 缺少 tiling_context.h：补齐安装列表"
FAILED_BUILD = "make: *** [Makefile:120: all] Error 2"

# two stages whose artifacts the scripted worker writes as it goes
STAGES = [
    {"name": "build", "artifacts": [{"artifact": "build/out", "gate": "non_placeholder"}]},
    {"name": "report", "artifacts": [{"artifact": "report.md", "gate": "non_placeholder"}]},
]

Script = Callable[[int, str], list[Event]]


class ScriptedDriver(Driver):
    """Stands in for claude / opencode: records every prompt the loop hands it and replays a fixed script."""

    def __init__(
        self,
        prompts: list[str],
        script: Script,
        before_query: Callable[[str], Any] | None = None,
        **_kwargs: Any,
    ) -> None:
        super().__init__()
        self._prompts = prompts
        self._script = script
        self._before_query = before_query
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    async def stop(self) -> None:
        self._running = False

    async def query(
        self, prompt: str, *, iteration: int = 0, session_id: str = "", **_kwargs: Any
    ) -> AsyncIterator[Event]:
        self._prompts.append(prompt)
        self._running = True
        try:
            if self._before_query is not None:
                # a test acts here "while the agent works": the hook reports a tool call, a node starts
                await self._before_query(session_id)
            for event in self._script(iteration, session_id):
                yield event
        finally:
            self._running = False

    async def query_for_evaluation(self, prompt: str, **_kwargs: Any) -> AsyncIterator[Event]:
        """The evaluator's call is not a worker iteration: it is neither recorded nor answered."""
        for event in []:
            yield event


def _assistant(session_id: str, iteration: int, text: str) -> Event:
    return Event.create(
        session_id,
        iteration,
        EventType.ASSISTANT_MESSAGE,
        {"content": [{"type": "text", "text": text}], "model": ""},
    )


def _tool_call(session_id: str, iteration: int, call_id: str, ok: bool) -> list[Event]:
    """The TOOL_USE + TOOL_CALL pair a driver emits, ending in a failed or a passing command."""
    data: dict[str, Any] = {
        "tool_use_id": call_id,
        "name": "bash",
        "arg": "make",
        "is_error": not ok,
    }
    if not ok:
        data["error"] = FAILED_BUILD
    return [
        Event.create(
            session_id,
            iteration,
            EventType.TOOL_USE,
            {"id": call_id, "name": "bash", "input": {"command": "make"}},
        ),
        Event.create(session_id, iteration, EventType.TOOL_CALL, data),
        _assistant(session_id, iteration, "stopped here"),
    ]


def _plain_script(iteration: int, session_id: str) -> list[Event]:
    """Iteration 1 ends on a failed command; the next one runs the fix."""
    return _tool_call(session_id, iteration, f"t{iteration}", ok=iteration > 1)


def _edit_call(session_id: str, iteration: int, call_id: str) -> list[Event]:
    """The TOOL_USE + TOOL_CALL pair of an edit that replaces one line of a file."""
    return [
        Event.create(
            session_id,
            iteration,
            EventType.TOOL_USE,
            {
                "id": call_id,
                "name": "edit",
                "input": {
                    "file_path": "src/a.cpp",
                    "old_string": "#include <cstdio>",
                    "new_string": "#include <cstring>",
                },
            },
        ),
        Event.create(
            session_id,
            iteration,
            EventType.TOOL_CALL,
            {"tool_use_id": call_id, "name": "edit", "arg": "src/a.cpp", "is_error": False},
        ),
    ]


def _done_script(iteration: int, session_id: str) -> list[Event]:
    """A worker that only talks back: every tool result comes from the hook instead."""
    return [_assistant(session_id, iteration, "nothing to run")]


def _pit_script(iteration: int, session_id: str) -> list[Event]:
    """Iteration 1: a build fails, the worker edits a file, the same build passes."""
    if iteration == 1:
        return [
            *_tool_call(session_id, iteration, "p1", ok=False),
            *_edit_call(session_id, iteration, "p2"),
            *_tool_call(session_id, iteration, "p3", ok=True),
            _assistant(session_id, iteration, "fixed the include"),
        ]
    return [_assistant(session_id, iteration, "all done")]


def _staged_script(project: Any) -> Script:
    """Like the plain script, and each iteration also writes the artifact of its stage."""

    def script(iteration: int, session_id: str) -> list[Event]:
        if iteration == 1:
            (project / "build").mkdir(exist_ok=True)
            # the stage gate takes a file under 32 bytes for a placeholder shell
            (project / "build" / "out").write_text(
                "int tiling_key = 0;\nint block_dim = 128;\n", encoding="utf-8"
            )
            return _tool_call(session_id, iteration, "t1", ok=False)
        if iteration == 2:
            (project / "report.md").write_text(
                "# Report\n\nPrecision verified on every case; performance within budget.\n",
                encoding="utf-8",
            )
            return _tool_call(session_id, iteration, "t2", ok=True)
        return [_assistant(session_id, iteration, "all stages are done")]

    return script


def _enable(settings: Any, plugin: str, body: str) -> None:
    """The user override that turns a plugin on, where the registry looks for it."""
    directory = settings / "plugins" / plugin
    directory.mkdir(parents=True)
    (directory / "config.yaml").write_text(body, encoding="utf-8")


class _DriverPlan:
    """What the scripted driver replays; a test can switch scripts between sessions."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.script: Script = _plain_script
        # awaited inside the driver right before a query starts, with the session's id
        self.before_query: Callable[[str], Any] | None = None


def _free_port() -> int:
    """A TCP port nothing listens on right now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _boot_console(
    monkeypatch: pytest.MonkeyPatch, root: Any, *, staged: bool = False, hook_port: int = 0
) -> tuple[Any, Any, FakeRuntime, Any, _DriverPlan]:
    """Boot the real kernel with the plugin enabled, against the fake Runtime."""
    # boot() keeps the kernel's event store under the working directory it is started in: start it in the test's
    # own directory, so sessions of earlier tests (or of a console run from the repository) stay out of the pool
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(root)
    project = root / "project"
    project.mkdir(parents=True)
    fake, runner = await start_fake_runtime(root / "runtime")
    settings = root / "settings"
    _enable(settings, "crowdmemory", f"enabled: true\nendpoint: {fake.endpoint}\nproject: work\n")
    if staged:
        _enable(settings, "staged_pipeline", "enabled: true\n")
    fake.answer("step.before", recall(text=CARD_TEXT))
    plan = _DriverPlan()
    monkeypatch.setattr(
        driver_factory,
        "create_driver",
        lambda runtime=None, **kwargs: ScriptedDriver(
            plan.prompts, plan.script, plan.before_query, **kwargs
        ),
    )
    config = AppConfig(
        project_dir=str(project),
        hook_server=HookServerConfig(enabled=True),
        reviewer=ReviewerConfig(enabled=False),
    )
    orchestrator, api = await boot(
        config,
        project / "workflow-controller-config.yaml",
        settings_dir=settings,
        hook_port=hook_port,
    )
    return orchestrator, api, fake, runner, plan


def _plugin_of(orchestrator: Any) -> Plugin:
    return next(item for item in orchestrator.plugins if item.config.name == "crowdmemory")


async def _sealed(plugin: Plugin, session_id: str) -> dict[str, Any]:
    """Wait until the plugin sealed the session's Runtime session; its view then."""
    for _ in range(500):
        view = plugin.session_view(session_id)
        if view is not None and view["ended"]:
            return view
        await asyncio.sleep(0.01)
    raise AssertionError(f"the plugin did not seal {session_id}")


async def _shutdown_console(orchestrator: Any, runner: Any) -> None:
    await orchestrator.shutdown()
    await runner.cleanup()


async def _run_session(
    orchestrator: Any,
    project: Any,
    *,
    name: str = "worker",
    role: str = "worker",
    max_iterations: int,
    evaluator: str | None = None,
    stages: list[dict[str, Any]] | None = None,
    run_id: str | None = None,
) -> tuple[str | None, list[Event]]:
    """Start one session and wait until it stops running; returns its stop reason and events."""
    stopped = asyncio.Event()

    async def note_outcome(event: Event) -> None:
        if event.data.get("kind") != "paused":
            stopped.set()

    orchestrator.bus.observe_awaited(EventType.SESSION_OUTCOME, note_outcome)
    try:
        session_config = SessionConfig(
            name=name,
            role=role,
            cwd=str(project),
            runtime="scripted",
            initial_prompt=INITIAL_PROMPT,
            loop=LoopConfig(
                max_iterations=max_iterations, question_detect=False, evaluator=evaluator
            ),
            run_id=run_id,
        )
        if stages is not None:
            session_config.stages = stages
        session = await orchestrator.start_session_with_config(session_config)
        # loop_status flips before the outcome is emitted: wait for the outcome itself
        await asyncio.wait_for(stopped.wait(), timeout=30)
        events = await orchestrator.event_router.get_events(session.id)
        return session.stop_reason, events
    finally:
        orchestrator.bus.detach_awaited_observer(EventType.SESSION_OUTCOME, note_outcome)


async def _run_worker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    *,
    script: Script,
    stages: list[dict[str, Any]] | None = None,
    max_iterations: int,
    evaluator: str | None = None,
    role: str = "worker",
) -> tuple[list[str], FakeRuntime, str | None, list[Event]]:
    """Boot the real kernel with the plugin enabled and run one session until it stops running."""
    orchestrator, _api, fake, runner, plan = await _boot_console(
        monkeypatch, tmp_path, staged=stages is not None
    )
    plan.script = script
    try:
        stop_reason, events = await _run_session(
            orchestrator,
            tmp_path / "project",
            max_iterations=max_iterations,
            evaluator=evaluator,
            stages=stages,
            role=role,
        )
        return plan.prompts, fake, stop_reason, events
    finally:
        await _shutdown_console(orchestrator, runner)


async def test_a_failure_makes_the_recall_the_next_user_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    prompts, fake, stop_reason, events = await _run_worker(
        monkeypatch, tmp_path, script=_plain_script, max_iterations=2
    )

    assert prompts == [INITIAL_PROMPT, recall_feedback(CARD_TEXT)]
    assert fake.kinds() == [
        "session.start",
        "tool.result",
        "step.before",
        "tool.result",
        "session.end",
    ]
    # the budget, not the task, ended this loop: no outcome signal goes out
    assert fake.sent("goal.changed") == []
    assert stop_reason == "max_iterations"
    gate = next(event.data for event in events if event.event_type == EventType.LOG_LOOP)
    assert gate["decision"] == "continue"
    assert gate["reason"].startswith("crowdmemory:after_failure:")
    audit = next(
        event.data
        for event in events
        if event.event_type == EventType.LOG_AUTO and "crowdmemory" in str(event.data)
    )
    assert audit["decision"] == "block"


async def test_in_a_staged_session_the_recall_takes_its_turn_after_the_structural_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    prompts, fake, stop_reason, _events = await _run_worker(
        monkeypatch,
        tmp_path,
        script=_staged_script(tmp_path / "project"),
        stages=STAGES,
        max_iterations=4,
    )

    # the first stage passed its gate, so staged_pipeline deferred its review and the recall came next;
    # the deferred review follows one iteration later, then the loop completes
    # (the first prompt carries staged_pipeline's work discipline in front of the task)
    assert prompts[0].endswith(INITIAL_PROMPT)
    assert len(prompts) == 3
    assert prompts[1] == recall_feedback(CARD_TEXT)
    assert stop_reason == "reviewer_complete"
    assert fake.kinds() == [
        "session.start",
        "tool.result",
        "step.before",
        "tool.result",
        "goal.changed",
        "session.end",
    ]
    assert [item["payload"]["operation"] for item in fake.sent("goal.changed")] == ["complete"]


async def test_a_graph_node_gets_the_recall_only_when_the_run_allows_another_iteration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # A graph node is an executor session of one iteration with an always-complete evaluator.
    prompts, fake, stop_reason, _events = await _run_worker(
        monkeypatch,
        tmp_path / "single",
        script=_plain_script,
        max_iterations=1,
        evaluator="always_complete",
        role="executor",
    )
    assert prompts == [INITIAL_PROMPT]
    assert stop_reason == "evaluator_complete"
    # the failure is still reported; no recall is asked for, since the worker could never read it
    assert fake.kinds() == ["session.start", "tool.result", "goal.changed", "session.end"]

    # the same node when the run allows one more iteration: the recall is the second prompt
    prompts, fake, stop_reason, _events = await _run_worker(
        monkeypatch,
        tmp_path / "second",
        script=_plain_script,
        max_iterations=2,
        evaluator="always_complete",
        role="executor",
    )
    assert prompts == [INITIAL_PROMPT, recall_feedback(CARD_TEXT)]
    assert stop_reason == "evaluator_complete"
    assert "step.before" in fake.kinds()


async def test_a_verification_node_is_not_brought_to_the_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # What fails inside a verification is the check doing its job; it is not a pitfall to remember,
    # and a recall there would sway the verdict.
    prompts, fake, stop_reason, _events = await _run_worker(
        monkeypatch,
        tmp_path,
        script=_plain_script,
        max_iterations=3,
        evaluator="always_complete",
        role="verifier",
    )
    assert prompts == [INITIAL_PROMPT]
    assert stop_reason == "evaluator_complete"
    assert fake.requests == []


async def test_saving_the_plugin_settings_in_the_console_takes_effect_without_a_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    orchestrator, api, fake, runner, plan = await _boot_console(monkeypatch, tmp_path)
    try:
        project = tmp_path / "project"
        await _run_session(
            project=project,
            orchestrator=orchestrator,
            name="before",
            max_iterations=2,
            evaluator="always_complete",
        )
        assert plan.prompts == [INITIAL_PROMPT, recall_feedback(CARD_TEXT)]

        # what the console's settings page does: write the override file, sync it into the loaded plugin
        saved = api.plugin.write_config("crowdmemory", {"inject": False}, None)
        assert saved is not None and saved["ok"] is True

        plan.prompts.clear()
        asked = len(fake.sent("step.before"))
        await _run_session(
            project=project,
            orchestrator=orchestrator,
            name="after",
            max_iterations=2,
            evaluator="always_complete",
        )
        assert plan.prompts == [INITIAL_PROMPT]
        assert len(fake.sent("step.before")) == asked
        plugin = next(item for item in orchestrator.plugins if item.config.name == "crowdmemory")
        assert plugin.config_view()["inject"] is False
    finally:
        await _shutdown_console(orchestrator, runner)


# ---- step recall through the kernel's hook server ----


async def test_the_hook_reaches_the_plugin_through_the_kernels_hook_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # The opencode-side hook posts a finished tool call to the kernel's own hook server. The route there
    # must reach the live plugin, find the session by the agent runtime's session id, and answer with the card.
    orchestrator, _api, fake, runner, plan = await _boot_console(
        monkeypatch, tmp_path, hook_port=_free_port()
    )
    plugin = _plugin_of(orchestrator)
    posted: dict[str, Any] = {}

    async def hook_reports(session_id: str) -> None:
        orchestrator.pool.get(session_id).native_session_id = "ses_root"
        async with ClientSession() as client:
            response = await client.post(
                plugin.step_hook_view()["url"] + HOOK_PATH,
                json={**HOOK_CALL, "output": FAILED_BUILD},
            )
            posted.update(status=response.status, body=await response.json())

    plan.before_query = hook_reports
    try:
        stop_reason, _events = await _run_session(
            orchestrator,
            tmp_path / "project",
            role="executor",
            max_iterations=2,
            evaluator="always_complete",
        )

        assert posted == {
            "status": 200,
            "body": {
                "inject": {
                    "text": step_recall(CARD_TEXT),
                    "record_refs": ["problem-1183514018f3a4770ce6c605a1d2ea29"],
                }
            },
        }
        assert stop_reason == "evaluator_complete"
        # the kernel's own event for the same call followed the hook's report: the failure went out once
        assert fake.kinds() == [
            "session.start",
            "tool.result",
            "step.before",
            "goal.changed",
            "session.end",
        ]
        assert [item["payload"]["call_ref"] for item in fake.sent("tool.result")] == ["h1:call_1"]
        assert [item["payload"]["exit_code"] for item in fake.sent("tool.result")] == [2]
        # the card was already asked for at the failed step: the boundary does not block for it again
        assert plan.prompts == [INITIAL_PROMPT]
        assert (plugin.totals["hook_calls"], plugin.totals["recall_hit"]) == (1, 1)
    finally:
        await _shutdown_console(orchestrator, runner)


async def test_a_hook_failure_the_runtime_did_not_take_is_carried_by_the_kernels_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    orchestrator, _api, fake, runner, plan = await _boot_console(
        monkeypatch, tmp_path, hook_port=_free_port()
    )
    plugin = _plugin_of(orchestrator)
    refused = (500, {"ok": False, "error": {"code": "schema_invalid", "message": "x"}})
    fake.answer("tool.result", refused)
    answered: list[dict[str, Any]] = []

    async def hook_reports(session_id: str) -> None:
        orchestrator.pool.get(session_id).native_session_id = "ses_root"
        async with ClientSession() as client:
            response = await client.post(
                plugin.step_hook_view()["url"] + HOOK_PATH,
                json={**HOOK_CALL, "output": FAILED_BUILD},
            )
            answered.append(await response.json())

    plan.before_query = hook_reports
    try:
        await _run_session(
            orchestrator,
            tmp_path / "project",
            role="executor",
            max_iterations=1,
            evaluator="always_complete",
        )

        # the hook's try was refused, so no card was asked for; the kernel's own event of the same call
        # still carries the failure to the boundary, where it is tried once more
        assert answered == [{}]
        assert [item["payload"]["call_ref"] for item in fake.sent("tool.result")] == [
            "h1:call_1",
            "m1:t1",
        ]
        assert plugin.totals["recall_asked"] == 0
    finally:
        await _shutdown_console(orchestrator, runner)


# ---- the verdict of a graph node ----


async def test_a_graph_node_executor_is_sealed_with_the_verdict_in_the_kernels_event_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    for name in ("VERDICT_FIRST_POLL_SECONDS", "VERDICT_POLL_SECONDS"):
        monkeypatch.setattr(plugin_module, name, 0.01)
    orchestrator, _api, fake, runner, plan = await _boot_console(monkeypatch, tmp_path)
    store = orchestrator.event_router.default_store
    node: dict[str, Any] = {}

    async def node_starts(session_id: str) -> None:
        # what the graph engine does when the node starts executing: the executor joins the run, and
        # the run's event log gets the node's first state
        orchestrator.pool.get(session_id).config.run_id = "run1"
        node["executor"] = session_id
        await store.store_run_event(
            "run1",
            "node_history",
            {
                "graph_id": "g",
                "node_id": "build",
                "status": "running",
                "workflow_controller_session_id": session_id,
            },
        )

    plan.before_query = node_starts
    try:
        stop_reason, _events = await _run_session(
            orchestrator,
            tmp_path / "project",
            role="executor",
            max_iterations=1,
            evaluator="always_complete",
        )
        plugin = _plugin_of(orchestrator)

        # the executor stopped "complete", but its node has not been judged yet: nothing is sealed
        assert stop_reason == "evaluator_complete"
        assert "session.end" not in fake.kinds()
        assert plugin.listing()[0]["verdict"] == "pending"

        await store.store_run_event(
            "run1",
            "node_history",
            {
                "graph_id": "g",
                "node_id": "build",
                "status": "failed",
                "workflow_controller_session_id": node["executor"],
                "verify_reason": "exit 1",
            },
        )
        view = await _sealed(plugin, node["executor"])

        # the verifier's verdict, not the executor's own exit, is what the Runtime learns
        assert [item["payload"]["operation"] for item in fake.sent("goal.changed")] == ["block"]
        assert fake.sent("session.end")[0]["payload"]["reason"] == "node:failed"
        assert view["verdict"] == "failed"
    finally:
        await _shutdown_console(orchestrator, runner)


# ---- notes: the pits the worker fixed itself ----

NOTE_TAKEN = (200, {"ok": True, "result": {"record_ref": "problem-note1", "revision": 1}})


async def test_a_pit_the_worker_fixed_is_written_down_as_a_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # The worker has no memory_note tool: the plugin writes the note in its place, from the tools' own
    # results, right after the result that closed the pit.
    orchestrator, _api, fake, runner, plan = await _boot_console(monkeypatch, tmp_path)
    plan.script = _pit_script
    fake.answer("note", NOTE_TAKEN)
    try:
        stop_reason, _events = await _run_session(
            orchestrator,
            tmp_path / "project",
            role="executor",
            max_iterations=2,
            evaluator="always_complete",
        )

        assert stop_reason == "evaluator_complete"
        assert fake.kinds() == [
            "session.start",
            "tool.result",
            "tool.result",
            "tool.result",
            "note",
            "goal.changed",
            "session.end",
        ]
        note = fake.sent("note")[0]["payload"]
        assert note["title"] == f"{FAILED_BUILD} → 已修复"
        assert note["fix"] == {
            "kind": "diff",
            "diff": "--- a/src/a.cpp\n+++ b/src/a.cpp\n@@ @@\n-#include <cstdio>\n+#include <cstring>\n",
        }
        assert note["evidence_refs"] == ["call:m1:p1", "call:m1:p3", "call:m1:p2"]
        assert note["content"]["where"] == f"worker，目录 {tmp_path / 'project'}"
        plugin = _plugin_of(orchestrator)
        assert [
            item["record_ref"] for item in plugin.session_view(_executor_id(plugin))["notes_detail"]
        ] == ["problem-note1"]
        assert (plugin.totals["notes_written"], plugin.totals["recall_asked"]) == (1, 0)
    finally:
        await _shutdown_console(orchestrator, runner)


def _executor_id(plugin: Plugin) -> str:
    return next(key for key, state in plugin.sessions.items() if state.counts["seen"])


async def test_the_hook_hands_over_every_result_so_the_runtimes_record_keeps_the_tools_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # A success held back until the boundary would reach the Runtime after failures that happened later, and
    # the note for a fixed pit would be hung on the wrong failure. So the hook reports successes too.
    orchestrator, _api, fake, runner, plan = await _boot_console(
        monkeypatch, tmp_path, hook_port=_free_port()
    )
    plugin = _plugin_of(orchestrator)
    fake.answer("note", NOTE_TAKEN)
    posted: list[dict[str, Any]] = []

    async def hook_reports(session_id: str) -> None:
        orchestrator.pool.get(session_id).native_session_id = "ses_root"
        async with ClientSession() as client:

            async def report(body: dict[str, Any]) -> None:
                response = await client.post(plugin.step_hook_view()["url"] + HOOK_PATH, json=body)
                posted.append(await response.json())

            await report({**HOOK_CALL, "output": FAILED_BUILD})
            await report(
                {
                    **HOOK_CALL,
                    "subagent": True,
                    "native_session_id": "ses_child",
                    "call_id": "call_e",
                    "tool": "edit",
                    "args": {"file_path": "src/a.cpp", "old_string": "1", "new_string": "2"},
                    "exit": None,
                    "output": "ok",
                }
            )
            await report(
                {
                    **HOOK_CALL,
                    "subagent": True,
                    "native_session_id": "ses_child",
                    "call_id": "call_r",
                    "args": {"command": "make"},
                    "exit": 0,
                    "output": "make: Nothing to be done",
                }
            )

    plan.before_query = hook_reports
    plan.script = _done_script
    try:
        await _run_session(
            orchestrator,
            tmp_path / "project",
            role="executor",
            max_iterations=1,
            evaluator="always_complete",
        )

        assert [item["payload"]["call_ref"] for item in fake.sent("tool.result")] == [
            "h1:call_1",
            "h1:call_e",
            "h1:call_r",
        ]
        # the note follows the rerun it closes on, and names the edit as the fix; the failure was asked about
        assert fake.kinds() == [
            "session.start",
            "tool.result",
            "step.before",
            "tool.result",
            "tool.result",
            "note",
            "goal.changed",
            "session.end",
        ]
        assert fake.sent("note")[0]["payload"]["fix"]["kind"] == "diff"
        assert [(item.get("inject", {}) and "card") or "no card" for item in posted] == [
            "card",
            "no card",
            "no card",
        ]
    finally:
        await _shutdown_console(orchestrator, runner)
