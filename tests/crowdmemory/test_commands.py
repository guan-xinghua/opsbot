"""Reading a command line: which commands run, what each acts with, what counts as doing something."""

from __future__ import annotations

import pytest

from workflow_controller.plugins.crowdmemory.commands import (
    action_keys,
    runs_something,
    simple_commands,
    strip_heredoc,
)


@pytest.mark.parametrize(
    ("command", "keys"),
    [
        ("cd /work && bash build.sh > /tmp/build.log 2>&1", {("bash", "build.sh")}),
        ("python3 -m ttk geir -i a.csv 2>&1 | tail -12", {("python3", "-m ttk geir a.csv")}),
        (
            'cd /w && python3 -c "import torch, torch_npu; print(1)"',
            {("python3", "import:torch,torch_npu")},
        ),
        (
            "env -u PYTHONPATH /usr/bin/python3 -c 'import numpy as np'",
            {("python3", "import:numpy")},
        ),
        ("timeout 600 python3 run.py --out x.json", {("python3", "run.py x.json")}),
        (
            "for p in /a /b; do echo $p; if [ -x $p ]; then $p/bin/python tool.py; fi; done",
            {("python", "tool.py")},
        ),
        ("ls -la /work; grep -rn foo src | head; echo done", set()),
        ("rm -rf build && mkdir -p build && cp a.so build/", set()),
        ("cd /work && git add -A", set()),
    ],
)
def test_action_keys_name_program_and_object(command: str, keys: set[tuple[str, str]]) -> None:
    assert set(action_keys(command)) == keys


def test_heredoc_body_is_not_read_as_commands() -> None:
    command = (
        "cd /w && python3 - <<'PY'\nimport os\nprint('not a command: rm -rf /')\nPY\necho EXIT=$?"
    )

    assert "rm -rf" not in strip_heredoc(command)
    assert [words[0] for words in simple_commands(command)] == ["python3", "echo"]


@pytest.mark.parametrize(
    ("command", "runs"),
    [
        ("python3 - <<'EOF'\nprint(1)\nEOF", True),
        ("bash op/tests/run_l2.sh 2>&1 | tail -12; echo 'EXIT='$?", True),
        ("cat a.log; tail -20 b.log", False),
        ("for f in *.c; do ls $f; done", False),
        ("cd /w && source set_env.sh && export PATH=/x:$PATH", False),
        ("", False),
        (None, False),
    ],
)
def test_runs_something_separates_doing_from_looking(command: str | None, runs: bool) -> None:
    assert runs_something(command) is runs
