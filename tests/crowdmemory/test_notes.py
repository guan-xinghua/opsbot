"""代写笔记：什么算坑、失败与修复怎么配对、笔记里写什么。"""

from __future__ import annotations

import re

import pytest

from workflow_controller.plugins.crowdmemory.notes import (
    MAX_FIX_COMMANDS,
    NoteTaker,
    error_line,
    is_only_looking,
    is_printed,
    is_probe,
    is_read_only,
    step_key,
    topic_key,
)
from workflow_controller.plugins.crowdmemory.tools import (
    OUTPUT_FAILURE_EXIT,
    TOOL_TIMEOUT_EXIT,
    ToolObservation,
)

MAKE_ERROR = "make: *** [Makefile:120: all] Error 2"
WHERE = "worker，目录 /work/op"
# what opencode's bash tool prints when it kills a command that overran the timeout it was given
KILLED_OUTPUT = (
    "PID=3938189\n\n\n<shell_metadata>\nshell tool terminated command after exceeding timeout 120000 ms. "
    "If this command is expected to take longer and is not waiting for interactive input, retry with a larger "
    "timeout value in milliseconds.\n</shell_metadata>"
)
# the worker's closing sweep: printed labels, inspections, and a search at the end that finds nothing
SWEEP = (
    'cd /work/op && echo "=== symbols ==="; nm -D lib.so | grep -cE " T foo"; '
    'echo "=== diff ==="; diff a.h b.h && echo SAME; echo "=== refs ==="; grep -n "build/x.cpp" CMakeLists.txt'
)


def _bash(call_ref: str, command: str, *, ok: bool, error: str | None = None) -> ToolObservation:
    return ToolObservation(
        call_ref=call_ref,
        tool="bash",
        ok=ok,
        source="main",
        iteration=1,
        command=command,
        error_tail=error if not ok else None,
    )


def _failed(
    call_ref: str, command: str, exit_code: int | None, tail: str = "=== refs ==="
) -> ToolObservation:
    return ToolObservation(
        call_ref=call_ref,
        tool="bash",
        ok=False,
        source="main",
        iteration=1,
        command=command,
        exit_code=exit_code,
        error_tail=tail,
    )


def _edit(call_ref: str, path: str = "src/a.cpp", old: str | None = None, new: str | None = None):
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


@pytest.mark.parametrize(
    "command",
    [
        "ls -la build",
        "grep -rn tilt src | head -20",
        "git status",
        "git -C repo diff --stat",
        "cd /data1/x && ls",
        "wc -l a.cpp",
    ],
    ids=["ls", "grep-pipe", "git-status", "git-dir-option", "cd-ls", "wc"],
)
def test_commands_that_only_look_are_probes(command: str) -> None:
    assert is_probe(command)
    assert is_read_only(command)


def test_a_status_the_agent_prints_itself_is_a_pit_when_something_ran_before() -> None:
    # the worker sends the output to a log and prints the status itself: the failure is the step's
    assert is_printed('cmake --build . > build.log 2>&1; ec=$?; echo "exit=$ec"')
    assert not is_probe('cmake --build . > build.log 2>&1; ec=$?; echo "exit=$ec"', 1)
    # what ran before only looked: still a probe
    assert is_printed("test -f out && echo yes")
    assert is_probe('ls /no/such/dir; ec=$?; echo "exit=$ec"', 2)
    assert not is_printed("make 2>&1 | tail -20")


def test_an_environment_assignment_in_front_does_not_hide_what_runs() -> None:
    assert is_read_only("FOO=bar ls -la")
    assert not is_read_only("FOO=bar make")


@pytest.mark.parametrize(
    "command",
    [
        "make -j8",
        "python3 -m pytest -q",
        "cmake .. && cmake --build .",
        "git commit -m fix",
        "./scripts/build.sh",
        "bash tests/run.sh",
        # the Runtime's rule is deliberately simple: an echo in the middle, or git with a path option,
        # makes a command a real step; the plugin judges exactly as the Runtime will
        "cat a/b.md; echo ---; find . -name '*.cpp'",
        "git -C repo push origin main",
    ],
    ids=[
        "make",
        "pytest",
        "cmake",
        "git-commit",
        "script",
        "bash-script",
        "echo-inside",
        "git-path-option",
    ],
)
def test_commands_that_do_something_are_real_steps(command: str) -> None:
    assert not is_probe(command)


def test_a_sweep_that_only_looked_is_not_a_pit() -> None:
    # the last search matched nothing (1), or a directory the sweep looked into is not there yet (2)
    assert is_only_looking(SWEEP, 1)
    assert is_probe(SWEEP, 1)
    assert is_probe(
        "cd /work && echo \"--- files ---\"; sed -n '1,5p' design/INDEX.md; ls design", 2
    )
    # a program that is not installed, or a status nobody saw, is not read as a lookup
    assert not is_probe(SWEEP, 127)
    assert not is_probe(SWEEP, None)
    taker = NoteTaker(where=WHERE)
    assert taker.feed(_failed("f1", SWEEP, 1)) is None
    assert not taker.pits


def test_a_lookup_that_ends_with_a_quoted_word_or_negates_a_search_is_not_a_pit() -> None:
    # the parser lost its place after a closing single quote: a sweep or a check chain ending in one was read as
    # a failure (a verifier was sealed as having hit a pit over acceptance checks that all printed OK), and a search
    # behind ``!`` was not recognised as a search
    for command in (
        "ls -la; echo '=== done ==='",
        "test -f 'a b.txt' && echo yes; test -d 'c d'",
        'echo "=== checks ==="; ! grep -qE \'#include[[:space:]]+"[^"]*(tiling_struct|tiling_arch35)[.]h"\' a.cpp && echo OK; '
        "grep -E '^\\[ OK \\' ut.log | grep -c 'NullContext'; grep -c 'ExceptionNullContext' ut.log",
    ):
        assert is_only_looking(command, 1)
        assert is_probe(command, 1)
    # a step that does something is still a real step, negated or not, wherever the quoted word stands
    assert not is_probe("! pytest -q", 1)
    assert not is_probe("echo '=== x ==='; make", 2)
    assert not is_probe("echo 'unbalanced; ls", 2)


def test_a_sweep_written_on_several_lines_is_one_check() -> None:
    assert is_probe("cd /work\nsha256sum run.sh\nnm -D lib.so | grep -c ' T foo'\ndiff a b\n", 1)
    assert is_probe("cd w && sed -n '95,100p' run.log; ls | grep -i cross", 1)


def test_a_sweep_in_a_loop_or_with_awk_and_a_substitution_is_still_only_looking() -> None:
    loop = (
        "for lib in libops_base.so libop_common.so; do "
        'p=$(find /opt/cann -name "$lib" 2>/dev/null | head -1); '
        'if [ -n "$p" ]; then echo "=== $lib ($p) ==="; '
        'nm -D --defined-only "$p" 2>/dev/null | grep -i "Broadcast"; fi; done'
    )
    assert is_probe(loop, 1)
    assert is_probe(
        'cd w && awk \'{printf "%s ", $0}\' names.txt | head -c 300; echo; grep -c "^$" names.txt',
        1,
    )
    assert is_probe('echo "count: $(grep -c x f)"; grep -q y g', 1)
    assert is_probe("cd w; { ls -la; echo ---; tr a-z A-Z < names.txt; }", 2)


def test_a_command_that_ran_something_and_was_killed_for_running_too_long_is_a_pit() -> None:
    # a build, a launch that ends by printing a pid: it took longer than the worker could wait
    launch = 'cd ttk && nohup bash run_l1.sh > run.nohup 2>&1 & echo "PID=$!"'
    assert not is_probe("python3 -m ttk kernel -i cases.csv", OUTPUT_FAILURE_EXIT)
    assert is_probe("find / -name aclnn_xlogy.h", TOOL_TIMEOUT_EXIT)
    for command in ("make -j8", launch):
        assert not is_probe(command, TOOL_TIMEOUT_EXIT)
        taker = NoteTaker(where=WHERE)
        taker.feed(_failed("killed", command, TOOL_TIMEOUT_EXIT, KILLED_OUTPUT))
        assert list(taker.pits) == [command]
    # the notice is the error line; the tags around it are not lines of the output
    assert error_line(KILLED_OUTPUT).startswith(
        "shell tool terminated command after exceeding timeout"
    )
    assert error_line("PID=3938189\n</shell_metadata>") == "PID=3938189"


def test_a_newline_separates_commands_like_a_semicolon() -> None:
    # `cd dir` on a line of its own does not make the real command on the next line read-only
    assert not is_read_only("cd /work/op\npython3 gen.py")
    assert is_read_only("cd /work/op\nls -la")
    assert is_printed('bash build.sh > log 2>&1\necho "exit=$?"')


@pytest.mark.parametrize(
    "command",
    [
        "cd op && bash build.sh 2>&1 | grep -i error",
        "cd op; python3 -c 'import x'; grep -n y CMakeLists.txt",
        "sed -i s/a/b/ f; grep -n b f",
        "cd w\npython3 - <<'PY'\nprint(1)\nPY\ngrep -c x f",
        'echo "$(bash build.sh > log 2>&1; echo done)"; grep -c x log',
        "set -o pipefail; bash build.sh | grep -c ok; diff a b",
        """awk '{ print > "out.txt" }' f; grep -c x out.txt""",
        """awk 'BEGIN { system("make") }'; grep -c x log""",
        "awk -f reshape.awk f; grep -c x out.txt",
        "while sleep 1; do ls; done",
        "echo $((1 / count)); ls",
        """cat list.txt | while read -r name; do echo "$name"; done""",
    ],
    ids=[
        "build-piped-to-grep",
        "script-then-grep",
        "sed-in-place",
        "heredoc",
        "substitution-hiding-a-build",
        "pipefail",
        "awk-writing-a-file",
        "awk-running-a-command",
        "awk-program-in-a-file",
        "while-loop",
        "arithmetic",
        "pipe-into-a-while-loop",
    ],
)
def test_a_search_after_something_that_can_fail_keeps_its_failure(command: str) -> None:
    assert not is_probe(command, 1)
    assert not is_probe(command, 2)


def test_the_same_command_with_another_spacing_is_the_same_step() -> None:
    assert step_key("make  -j8   all") == step_key("make -j8 all")


def test_a_fixed_pit_closes_on_the_passing_rerun_and_makes_a_diff_note() -> None:
    taker = NoteTaker(where=WHERE)
    taker.feed(_bash("f", "make", ok=False, error=f"compiling…\n{MAKE_ERROR}"))
    taker.feed(_edit("e", old="#include <cstdio>", new="#include <cstring>"))

    draft = taker.feed(_bash("r", "make", ok=True))

    assert draft is not None
    assert (draft.failure_ref, draft.rerun_ref, draft.fix_kind) == ("f", "r", "diff")
    payload = draft.payload
    assert payload["title"] == f"{MAKE_ERROR} → 已修复"
    assert (payload["type"], payload["scope"]) == ("bugfix", "project")
    assert payload["fix"] == {
        "kind": "diff",
        "diff": "--- a/src/a.cpp\n+++ b/src/a.cpp\n@@ @@\n-#include <cstdio>\n+#include <cstring>\n",
    }
    assert payload["evidence_refs"] == ["call:f", "call:r", "call:e"]
    assert payload["content"] == {
        "what": f"运行下面的命令失败：\nmake\n报错：{MAKE_ERROR}",
        "why": "同一会话里随后修改了文件，重新运行同一条命令后通过：这是一个已经修好的坑。",
        "where": WHERE,
        "learned": (
            "改动：\n- src/a.cpp：把「#include <cstdio>」改成「#include <cstring>」\n"
            "验证：重新运行同一条命令通过：\n      make"
        ),
    }
    assert re.fullmatch(r"bash/[a-z0-9-]+-[a-z0-9]{10}", payload["topic_key"])
    # the pit is closed: a later run of the same step makes no second note
    assert taker.feed(_bash("r2", "make", ok=True)) is None


def test_a_whole_file_written_names_the_command_that_passed_as_the_fix() -> None:
    taker = NoteTaker(where=WHERE)
    taker.feed(_bash("f", "make", ok=False, error=MAKE_ERROR))
    taker.feed(
        ToolObservation(
            call_ref="w", tool="write", ok=True, source="main", iteration=1, path="CMakeLists.txt"
        )
    )

    draft = taker.feed(_bash("r", "make", ok=True))

    assert draft is not None and draft.fix_kind == "command"
    assert draft.payload["fix"] == {"kind": "command", "command": "make"}
    assert "- CMakeLists.txt：写入文件" in draft.payload["content"]["learned"]


def test_a_pit_fixed_by_commands_alone_names_those_commands_as_the_fix() -> None:
    taker = NoteTaker(where=WHERE)
    error = "ModuleNotFoundError: No module named 'numpy'"
    taker.feed(_bash("f", "python3 -m ttk info", ok=False, error=f"Traceback …\n{error}"))
    # looking around is not a fix, so it is not listed
    taker.feed(_bash("l", "ls -la venv", ok=True))
    taker.feed(_bash("i", 'pip install "numpy>=1.19,<2.0"', ok=True))
    taker.feed(_bash("c", 'python3 -c "import numpy; print(numpy.__version__)"', ok=True))

    draft = taker.feed(_bash("r", "python3 -m ttk info", ok=True))

    assert draft is not None and draft.fix_kind == "command"
    payload = draft.payload
    assert payload["title"] == f"{error} → 已修复"
    # one command per line, in the order they ran
    assert payload["fix"] == {
        "kind": "command",
        "command": (
            'pip install "numpy>=1.19,<2.0"\npython3 -c "import numpy; print(numpy.__version__)"'
        ),
    }
    assert payload["evidence_refs"] == ["call:f", "call:r", "call:i", "call:c"]
    assert payload["content"] == {
        "what": f"运行下面的命令失败：\npython3 -m ttk info\n报错：{error}",
        "why": "同一会话里没有改文件，只执行了别的命令，重新运行同一条命令就通过了：多半是这些命令修好的。",
        "where": WHERE,
        "learned": (
            "失败之后执行的命令：\n"
            '- pip install "numpy>=1.19,<2.0"\n'
            '- python3 -c "import numpy; print(numpy.__version__)"\n'
            "验证：重新运行同一条命令通过：\n      python3 -m ttk info"
        ),
    }


def test_with_an_edit_the_diff_is_the_fix_and_the_commands_are_listed_too() -> None:
    taker = NoteTaker(where=WHERE)
    taker.feed(_bash("f", "make", ok=False, error=MAKE_ERROR))
    taker.feed(_bash("i", "apt-get install -y libssl-dev", ok=True))
    taker.feed(_edit("e", old="#include <cstdio>", new="#include <cstring>"))

    draft = taker.feed(_bash("r", "make", ok=True))

    assert draft is not None and draft.fix_kind == "diff"
    payload = draft.payload
    assert payload["evidence_refs"] == ["call:f", "call:r", "call:e", "call:i"]
    assert payload["content"]["why"] == (
        "同一会话里随后修改了文件，也执行了别的命令，重新运行同一条命令后通过：这是一个已经修好的坑。"
    )
    assert payload["content"]["learned"] == (
        "改动：\n- src/a.cpp：把「#include <cstdio>」改成「#include <cstring>」\n"
        "失败之后执行的命令：\n- apt-get install -y libssl-dev\n"
        "验证：重新运行同一条命令通过：\n      make"
    )


def test_only_the_first_commands_after_a_failure_are_listed_and_the_rest_are_counted() -> None:
    taker = NoteTaker(where=WHERE)
    taker.feed(_bash("f", "make", ok=False, error=MAKE_ERROR))
    for index in range(MAX_FIX_COMMANDS + 2):
        taker.feed(_bash(f"c{index}", f"step-{index}", ok=True))

    draft = taker.feed(_bash("r", "make", ok=True))

    assert draft is not None
    assert draft.payload["fix"]["command"].splitlines() == [
        f"step-{index}" for index in range(MAX_FIX_COMMANDS)
    ]
    assert draft.payload["content"]["learned"].splitlines()[-3:] == [
        "- 另有 2 条，没有列出",
        "验证：重新运行同一条命令通过：",
        "      make",
    ]


@pytest.mark.parametrize(
    ("after", "why"),
    [
        ([_bash("x", "make -j8", ok=True)], "another command passing does not close the pit"),
        ([_bash("r", "make", ok=True)], "nothing happened before the rerun passed"),
        (
            [_bash("l", "ls -la", ok=True), _bash("r", "make", ok=True)],
            "the worker only looked around: nothing that could be the fix",
        ),
        (
            [
                _edit("e"),
                _bash("f2", "make", ok=False, error=MAKE_ERROR),
                _bash("r", "make", ok=True),
            ],
            "the step failed again after the change: that change was not the fix",
        ),
    ],
    ids=["other-command", "no-change", "looked-around", "failed-again"],
)
def test_what_does_not_close_a_pit(after: list[ToolObservation], why: str) -> None:
    taker = NoteTaker(where=WHERE)
    taker.feed(_bash("f", "make", ok=False, error=MAKE_ERROR))

    assert [taker.feed(item) for item in after] == [None] * len(after), why


def test_a_failure_that_is_no_pit_never_opens_one() -> None:
    taker = NoteTaker(where=WHERE)

    taker.feed(_bash("f", "ls missing", ok=False, error="ls: cannot access 'missing'"))
    taker.feed(_edit("e"))

    assert taker.pits == {}
    assert taker.feed(_bash("r", "ls missing", ok=True)) is None


def test_a_failure_without_any_error_text_never_opens_one() -> None:
    taker = NoteTaker(where=WHERE)
    taker.feed(_bash("f", "make", ok=False))

    assert taker.pits == {}


def test_the_same_error_line_always_gets_the_same_topic_and_another_one_another() -> None:
    assert topic_key(MAKE_ERROR) == topic_key(MAKE_ERROR)
    assert topic_key(MAKE_ERROR) != topic_key("make: *** [Makefile:121: all] Error 2")
    assert re.fullmatch(
        r"[a-z0-9][a-z0-9_.-]{0,63}/[a-z0-9][a-z0-9_.-]{0,127}", topic_key(MAKE_ERROR)
    )
    assert re.fullmatch(
        r"[a-z0-9][a-z0-9_.-]{0,63}/[a-z0-9][a-z0-9_.-]{0,127}", topic_key("错误：未知")
    )


def test_a_long_edit_is_cut_to_what_a_note_may_hold() -> None:
    taker = NoteTaker(where=WHERE)
    taker.feed(_bash("f", "make", ok=False, error=MAKE_ERROR))
    taker.feed(_edit("e1", old="x" * 90000, new="y" * 90000))
    taker.feed(_edit("e2", path="src/b.cpp", old="1", new="2"))

    draft = taker.feed(_bash("r", "make", ok=True))

    assert draft is not None
    diff = draft.payload["fix"]["diff"]
    # within the Runtime's limit for a diff fix, and the second file is not crowded out by the first
    assert len(diff) <= 60000 < 65536
    assert "+++ b/src/b.cpp" in diff
    assert all(len(value) <= 2000 for value in draft.payload["content"].values())
    assert len(draft.payload["title"]) <= 160
    assert len(draft.payload["topic_key"]) <= 128


def test_without_a_location_the_note_still_says_where_it_comes_from() -> None:
    taker = NoteTaker()
    taker.feed(_bash("f", "make", ok=False, error=MAKE_ERROR))
    taker.feed(_edit("e"))

    draft = taker.feed(_bash("r", "make", ok=True))

    assert draft is not None
    assert draft.payload["content"]["where"].strip()


def test_a_file_under_the_workers_directory_is_named_relative_to_it() -> None:
    root = "/work/op"
    taker = NoteTaker(where=WHERE, root=root)
    taker.feed(_bash("f", "make", ok=False, error=MAKE_ERROR))
    taker.feed(_edit("e", path=f"{root}/src/a.cpp", old="1", new="2"))
    taker.feed(_edit("e2", path="/etc/config.ini", old="3", new="4"))

    draft = taker.feed(_bash("r", "make", ok=True))

    assert draft is not None
    diff = draft.payload["fix"]["diff"]
    assert diff.startswith("--- a/src/a.cpp\n+++ b/src/a.cpp\n")
    # a file elsewhere keeps its full path
    assert "--- a/etc/config.ini\n" in diff
    assert "- src/a.cpp：把「1」改成「2」" in draft.payload["content"]["learned"]
    assert "- /etc/config.ini：把「3」改成「4」" in draft.payload["content"]["learned"]
