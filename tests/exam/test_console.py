"""考场线的控制台：启停命令怎么拼、控制台没起来时怎么报。"""

import subprocess

import pytest

from workflow_controller.exam.console import ConsoleUnavailableError, LaneConsole
from workflow_controller.exam.model import Condition
from workflow_controller.exam.settings import load_settings
from workflow_controller.exam.steps import open_exam


def test_console_scripts_get_the_real_paths_inside_each_argument(
    settings_file, monkeypatch
) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")
    console = LaneConsole(spec, spec.lanes[Condition.NO_CARD])
    commands = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: (
            commands.append(command) or subprocess.CompletedProcess(command, 0, "started\nok\n", "")
        ),
    )

    assert console.start() == "ok"
    console.stop()
    console.script_status()

    root = spec.lanes_root
    assert commands == [
        ["bash", f"{root}/../bin/wc.sh", "exam-a", "start"],
        ["bash", "wc.sh", "exam-a", "stop"],
        ["bash", "wc.sh", "exam-a", "status"],
    ]
    assert all("{lanes_root}" not in " ".join(command) for command in commands)


def test_a_failed_start_reports_the_last_line_of_the_script(settings_file, monkeypatch) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")
    console = LaneConsole(spec, spec.lanes[Condition.NO_CARD])
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 1, "", "bash: no such file\n"
        ),
    )

    with pytest.raises(ConsoleUnavailableError, match="no such file"):
        console.start()


def test_an_unanswered_console_is_not_healthy(settings_file) -> None:
    spec = open_exam(load_settings(settings_file), "gen-golden")
    console = LaneConsole(spec, spec.lanes[Condition.NO_CARD])

    assert console.healthy() is False
