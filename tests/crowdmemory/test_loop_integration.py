"""The plugin inside the real kernel: boot(), the real loop engine, staged_pipeline, a scripted driver.

What is guarded is the chain the plugin depends on: a failure in iteration N reaches the boundary gate, the
plugin's block wins its turn, and the recall text is — character for character — the next user prompt.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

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
from workflow_controller.plugins.crowdmemory.bridge import recall_feedback
from workflow_controller.session.events import Event, EventType

from tests.crowdmemory.conftest import FakeRuntime, recall, start_fake_runtime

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

    def __init__(self, prompts: list[str], script: Script, **_kwargs: Any) -> None:
        super().__init__()
        self._prompts = prompts
        self._script = script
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


async def _boot_console(
    monkeypatch: pytest.MonkeyPatch, root: Any, *, staged: bool = False
) -> tuple[Any, Any, FakeRuntime, Any, _DriverPlan]:
    """Boot the real kernel with the plugin enabled, against the fake Runtime."""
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
        lambda runtime=None, **kwargs: ScriptedDriver(plan.prompts, plan.script, **kwargs),
    )
    config = AppConfig(
        project_dir=str(project),
        hook_server=HookServerConfig(enabled=True),
        reviewer=ReviewerConfig(enabled=False),
    )
    orchestrator, api = await boot(
        config, project / "workflow-controller-config.yaml", settings_dir=settings, hook_port=0
    )
    return orchestrator, api, fake, runner, plan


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
