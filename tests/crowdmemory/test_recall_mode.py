"""召回方式三选一：normal 按正常的扣留机制处理；all 跳过扣留、全部下发（运行目录里放标记文件）；none 全部不下发（对照组）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from workflow_controller.plugins.crowdmemory.plugin import (
    ALWAYS_PUSH_MARKER,
    CrowdMemoryPlugin,
    _declare_always_push,
)
from workflow_controller.plugins.crowdmemory.plugin import BridgeSettings as Settings

from tests.crowdmemory.conftest import (
    FAILED_BUILD,
    FakeRuntime,
    Worker,
    boundary,
    recall,
    run_work_dir,
    tool_call,
    unload,
    wire_plugin,
)

TYPED: dict[str, Any] = {"endpoint": "", "project": "work", "inject": True, "timeout_seconds": 2.0}


@pytest.mark.parametrize(
    ("value", "mode"),
    [
        ("normal", "normal"),
        ("ALL", "all"),
        (" None ", "none"),
        (None, "normal"),
        ("", "normal"),
        ("everything", "normal"),
    ],
)
def test_the_recall_mode_is_one_of_three_words_in_any_spelling(value: Any, mode: str) -> None:
    assert Settings.from_extra({"recall_mode": value}).recall_mode == mode


def test_the_none_mode_is_the_control_arm_whatever_inject_says() -> None:
    assert Settings.from_extra({"recall_mode": "none"}).inject is False
    assert Settings.from_extra({"recall_mode": "none", "inject": False}).inject is False
    assert Settings.from_extra({"recall_mode": "all"}).inject is True
    assert (
        Settings.from_extra({"recall_mode": "all", "inject": False}).inject is False
    )  # the switch still wins


def test_the_marker_name_is_a_plain_file_name() -> None:
    assert Settings.from_extra({}).always_push_marker == ALWAYS_PUSH_MARKER
    assert (
        Settings.from_extra({"always_push_marker": " .always-push "}).always_push_marker
        == ".always-push"
    )
    for bad in ("", "  ", "runs/.marker", "/tmp/.marker", ".", "..", 3):
        assert (
            Settings.from_extra({"always_push_marker": bad}).always_push_marker
            == ALWAYS_PUSH_MARKER
        )


def test_the_shipped_config_lists_both_settings_with_their_hints() -> None:
    shipped = yaml.safe_load(
        (
            Path(__file__).parents[2] / "src/workflow_controller/plugins/crowdmemory/config.yaml"
        ).read_text(encoding="utf-8")
    )
    hints = CrowdMemoryPlugin.config_hints()
    assert (
        shipped["recall_mode"] == "normal" and shipped["always_push_marker"] == ALWAYS_PUSH_MARKER
    )
    assert "withhold.none_if_file" in hints["always_push_marker"]


def test_the_marker_is_written_once_and_a_missing_directory_is_reported(tmp_path: Path) -> None:
    run = tmp_path / "op-develop-erf-run1_17"
    run.mkdir()
    assert _declare_always_push(run, ALWAYS_PUSH_MARKER) is True
    first = (run / ALWAYS_PUSH_MARKER).stat().st_mtime_ns
    assert _declare_always_push(run, ALWAYS_PUSH_MARKER) is True
    assert (
        run / ALWAYS_PUSH_MARKER
    ).stat().st_mtime_ns == first  # there already: not touched again
    assert _declare_always_push(tmp_path / "missing", ALWAYS_PUSH_MARKER) is False


def _graph_worker(run: Path) -> Worker:
    """A node session of a graph run: it carries the run id and works in the run's directory."""
    run.mkdir(parents=True, exist_ok=True)
    worker = Worker()
    worker.config.run_id = "run-1"
    worker.config.cwd = str(run)
    return worker


async def _fail_once(runtime: FakeRuntime, worker: Worker, **settings: Any) -> Worker:
    """The worker fails a command once; the Runtime session is bound on the way. Returns nothing else."""
    plugin, bus = wire_plugin(runtime, worker, **settings)
    runtime.answer("step.before", recall())
    await tool_call(bus, worker, 1, "t1", "bash", ok=False, command="make", error=FAILED_BUILD)
    await boundary(bus, worker, 1)
    await unload(plugin)


async def test_the_all_arm_puts_the_marker_into_the_run_directory_before_the_session_opens(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    run = tmp_path / "runs" / "op-develop-erf-run1_17"
    await _fail_once(runtime, _graph_worker(run), recall_mode="all")

    assert (run / ALWAYS_PUSH_MARKER).is_file()
    # the directory the marker lies in is the one the session reports to the Runtime
    assert runtime.sent("session.start")[0]["payload"]["workspace_root"] == str(run.resolve())
    assert (
        "step_injection" in runtime.sent("session.start")[0]["payload"]["capabilities"]
    )  # cards still flow


async def test_the_all_arm_names_the_marker_the_setting_gives(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    run = tmp_path / "runs" / "op-develop-erf-run1_17"
    await _fail_once(
        runtime, _graph_worker(run), recall_mode="all", always_push_marker=".always-push"
    )

    assert (run / ".always-push").is_file() and not (run / ALWAYS_PUSH_MARKER).exists()


async def test_the_normal_arm_and_a_plain_session_leave_the_directory_alone(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    run = tmp_path / "runs" / "op-develop-erf-run1_17"
    await _fail_once(runtime, _graph_worker(run))
    assert not (run / ALWAYS_PUSH_MARKER).exists()

    plain = tmp_path / "plain-project"
    plain.mkdir()
    session = Worker("s2")
    session.config.cwd = str(plain)
    await _fail_once(runtime, session, recall_mode="all")
    assert not (plain / ALWAYS_PUSH_MARKER).exists()  # only runs of a graph declare the arm


async def test_the_none_mode_reports_but_never_asks_for_a_card(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    run = tmp_path / "runs" / "op-develop-erf-run1_17"
    await _fail_once(runtime, _graph_worker(run), recall_mode="none")

    assert runtime.kinds() == ["session.start", "tool.result"]
    capabilities = runtime.sent("session.start")[0]["payload"]["capabilities"]
    assert "step_injection" not in capabilities
    assert not (run / ALWAYS_PUSH_MARKER).exists()


def _line(result: dict[str, Any], label: str) -> dict[str, Any]:
    return next(line for line in result["lines"] if line["label"] == label)


async def test_the_check_says_how_the_all_arm_declares_itself(harness) -> None:
    armed = await CrowdMemoryPlugin.check_config(
        {"endpoint": str(harness.runtime.endpoint), "recall_mode": "all"}
    )
    line = _line(armed, "全部下发")
    assert (line["ok"], ALWAYS_PUSH_MARKER in line["text"]) == (True, True)
    assert "none_if_file" in line["text"]

    switched_off = await CrowdMemoryPlugin.check_config(
        {"endpoint": str(harness.runtime.endpoint), "recall_mode": "all", "inject": False}
    )
    assert _line(switched_off, "全部下发")["ok"] is False

    for fields in ({"recall_mode": "normal"}, {"recall_mode": "none"}):
        result = await CrowdMemoryPlugin.check_config(
            {"endpoint": str(harness.runtime.endpoint), **fields}
        )
        assert "全部下发" not in [line["label"] for line in result["lines"]]
    plain = await CrowdMemoryPlugin.check_config(
        {"endpoint": str(harness.runtime.endpoint), "recall_mode": "none"}
    )
    assert "对照组" in _line(plain, "工作方式")["text"]


async def test_a_node_session_reports_the_run_directory_even_when_it_works_in_a_workspace(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    run = tmp_path / "runs" / "op-develop-erf-run1_19"
    workspace = (
        run / ".workflow-controller" / "scopes" / "run-1" / "workspaces" / "whitebox-gen-w70"
    )
    workspace.mkdir(parents=True)
    events_db = tmp_path / "events.db"
    run_work_dir(events_db, "run-1", run)
    worker = Worker()
    worker.config.run_id = "run-1"
    worker.config.cwd = str(
        workspace
    )  # with snapshots a node session works in a workspace of its own
    await _fail_once(runtime, worker, events_db=events_db, recall_mode="all")

    # the run's directory is what the Runtime is told, and the marker lies there: one per run, not one per node
    assert runtime.sent("session.start")[0]["payload"]["workspace_root"] == str(run.resolve())
    assert (run / ALWAYS_PUSH_MARKER).is_file()
    assert not (workspace / ALWAYS_PUSH_MARKER).exists()


async def test_without_the_all_arm_the_run_directory_is_reported_and_left_alone(
    runtime: FakeRuntime, tmp_path: Path
) -> None:
    run = tmp_path / "runs" / "op-develop-erf-run1_19"
    run.mkdir(parents=True)
    events_db = tmp_path / "events.db"
    run_work_dir(events_db, "run-1", run)
    await _fail_once(runtime, _graph_worker(run), events_db=events_db)

    assert runtime.sent("session.start")[0]["payload"]["workspace_root"] == str(run.resolve())
    assert list(run.iterdir()) == []
