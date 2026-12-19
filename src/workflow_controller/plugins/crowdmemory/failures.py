"""找失败：一条命令的结果算不算失败（出卡规则的第一步）。

退出码不是 0、工具报错、被超时杀掉，由 ``tools.from_hook_call`` 判定；命令最后自己打印了非 0 的退出码，也由它认出。
这里补上退出码藏住了的失败：命令有实质动作，输出里却有明确的失败迹象——worker 常把输出接给 ``tail``、写进日志再看，
或者让命令永远以 0 退出，这时退出码说明不了什么。命令把退出码存进变量再打印出来（``ec=$?``、``${PIPESTATUS[0]}``），
不管打印在哪一行，也按打印出来的算。

不算的几种：只读或只在打印的命令（``grep``、``cat``、``echo``）里出现报错字样，只是在复述；当场写的分析脚本
（只有 ``python3 -c``、``python3 -`` 的命令）常把日志里的报错原样打印出来，除非缺的模块就是它自己导入的，
只是 ``import`` 试试某个模块在不在的除外；命令里查看类程序读不到某个文件时自己打印的那一行（``grep: …: No such
file``），只要查看类程序在这条命令里确实是查看；整条命令只是了解现状（``ps``、``npu-smi``、看日志）时，输出里的
失败迹象是以前留下的；比对类程序（``grep``、``diff``、``cmp``）的退出码 1 只表示没搜到或有差别；命令自己打印的
退出码都是 0，以它为准；问工具用法（``--help``）时打印的用法说明；负向用例按预期失败。
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from .commands import is_inline_program, program, simple_commands, strip_heredoc
from .notes import _reads_only, is_read_only, only_looks
from .tools import (
    _LAST_STATUS,
    ERROR_TAIL_CHARS,
    ToolObservation,
    _last_line,
    clip,
    from_hook_call,
    is_shell,
    output_text,
)

# 退出码藏住了失败时，失败是凭输出里的迹象认出来的
HIDDEN = "output"
# 命令自己打印了非 0 的退出码
PRINTED = "printed"
# 退出码不是 0，或者工具报错、被超时杀掉
EXIT = "exit"
# 负向用例按预期失败：不算失败
EXPECTED = "expected"

# 编译、链接、构建：程序名，或者脚本的名字里有 build
_BUILDERS = frozenset(
    {
        "make",
        "gmake",
        "cmake",
        "ninja",
        "cc",
        "gcc",
        "c++",
        "g++",
        "clang",
        "ld",
        "bazel",
        "opbuild",
    }
)
_BUILD_SCRIPT = re.compile(r"build[\w.-]*\.(?:sh|py|bat)")
_COMPILES = re.compile(
    r"(?:^|\n)[^\n]*(?:: (?:fatal )?error: |\berror: (?!No such)|: undefined reference to\b)"
    r"|CMake Error|\bcollect2: error\b|\bld returned \d+|: error: ld returned|make(\[\d+\])?: \*\*\* .*\bError \d"
)

_TESTS = re.compile(
    r"\[  FAILED  \]|\| EXEC_FAILURE \||\| +0\.00% \(0/\d+\)|^\s*FAILED\b|\b\d+ (?:tests?|cases?) failed\b"
    r"|\btests? failed\b|\bfailures?: [1-9]|^=== FAIL\b|\bPassRate ?: 0\.00%"
    r"|\b(?:TEST|RUN|BUILD) FAILED\b|short test summary info"
)

_CRASHES = re.compile(
    r"Segmentation fault|core dumped|\bAborted\b|double free or corruption|munmap_chunk\(\)|terminate called"
    r"|\bwhat\(\):|FATAL ERROR|Killed by signal|\[SIGABRT\]"
)

_MISSING = re.compile(
    r"No module named|^\w*ImportError:|Import `[\w.]+' failed|Failed to load [\w./-]+\.so"
    r"|Shared library validation failed|undefined symbol:|cannot open shared object file"
)

_SYSTEM = re.compile(
    r"command not found|: Permission denied\b|: No such file or directory\b|\bErrno \d+\b|: not found\s*$"
    r"|Address already in use|Connection refused|No space left on device"
)

_TOOL_ERRORS = re.compile(r"^(?:ERROR|error|fatal|FATAL|CRITICAL): ", re.MULTILINE)

_TRACEBACK = re.compile(r"^Traceback \(most recent call last\):", re.MULTILINE)

# 负向用例：命令里的字样
_NEGATIVE = re.compile(
    r"negative_names|_neg(?:ates|atives)?(?![A-Za-z])|NEG=|\$N(?:EG)?\d?\b|--neg|\bnegative\b",
    re.IGNORECASE,
)
# 比对类程序的退出码 1：没搜到、有差别、条件不成立，不是失败；``xargs`` 把它汇总成 123
_COMPARISONS = frozenset({"grep", "egrep", "fgrep", "diff", "cmp", "test", "[", "[["})
# 打印状态那一句开头可能带的 shell 字样
_LEADING_WORDS = frozenset({"!", "then", "do", "else", "{"})
# 只了解现状的程序
_STATE_PROGRAMS = frozenset({"ps", "npu-smi", "top", "free", "uptime", "lsmod"})
# ``-c`` 后面引号里的代码
_INLINE_CODE = re.compile(r"-c\s*(?:'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\")", re.DOTALL)
# 一条语句只是导入，或只是打印导入进来的东西
_IMPORT_PROBE = re.compile(
    r"(?:import|from\s+[\w.]+\s+import)\b[\w., *]*|print\([\w., ()'\"\[\]]*\)"
)
_NO_MODULE = re.compile(r"No module named ['\"]([\w.]+)['\"]")
# ``import a, b as c``、``from a.b import c``：导入的模块名
_IMPORTS = re.compile(r"\b(?:import|from)\s+([\w.]+(?:\s*,\s*[\w.]+)*)")

# ``X=$?``、``RC=${PIPESTATUS[0]}``：命令把退出码存进这些名字，再打印出来
_CAPTURED = re.compile(r"\b([A-Za-z_]\w*)\s*=\s*\$(?:\?|\{PIPESTATUS\[\d+\]\})")
# 单独成一句的 ``rc=$?``
_CAPTURED_ALONE = re.compile(
    r"(^|[;\n]|&&|\|\||\bthen\s+|\bdo\s+)\s*([A-Za-z_]\w*)\s*=\s*\$\?", re.MULTILINE
)
# 打印语句里的 ``LABEL=$name``、``LABEL=$?``
_LABELLED = re.compile(r"([A-Za-z_][\w.\-]*)[ \t]*[:=][ \t]*\$\{?([A-Za-z_?]\w*)")
# 输出里一行自己打印的状态：``EXIT=1``、``rc: 0``、``build status=3``
_STATUS_LINE = re.compile(
    r"^\s*[\(\[]?(?P<label>[A-Za-z_][\w.\-\[\]]{0,60}?)[ \t]*[:=][ \t]*(?P<code>-?\d{1,4})[\)\]]?\s*$",
    re.MULTILINE,
)
_SHELL_WORDS = frozenset(
    {"then", "do", "else", "fi", "done", "if", "for", "while", "until", "in", "{", "}", "!"}
)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=.*")
# ``2>/dev/null``、``> out.txt``：重定向不是要运行的程序
_REDIRECTION = re.compile(r"^\d*[<>].*")
_PRINTS = frozenset({"echo", "printf", ":"})
_SUBSTITUTION = re.compile(r"\$\([^()]*\)|`[^`]*`")


def observe(body: dict[str, Any], *, iteration: int) -> ToolObservation | None:
    """A finished tool call as the hook reports it: with the failures the exit status hid marked as failures too,
    and the failure a negative-case suite was meant to produce dropped."""
    observation = from_hook_call(body, iteration=iteration)
    if observation is None:
        return None
    command, text = observation.command or "", output_text(body.get("output"))
    seen = (
        observation
        if not is_shell(observation.tool)
        else _hidden_failure(observation, command, text)
    )
    seen = _without_a_comparison_s_1(seen, command, text)
    if not seen.ok and expected_failure(command, text, by_status=seen.cause in (EXIT, PRINTED)):
        # a negative-case suite that failed as it was meant to: nothing to record
        return replace(seen, ok=True, cause=EXPECTED, cause_reason=None, error_tail=None)
    return seen


def _without_a_comparison_s_1(
    observation: ToolObservation, command: str, text: str
) -> ToolObservation:
    """``observation`` of a command that printed a status saying it failed, made a pass when the only status that was
    not 0 is a comparison's (``grep -q x f; echo "found=$?"``): 1 there means nothing found or a difference."""
    if observation.ok or observation.cause != PRINTED:
        return observation
    statuses = printed_statuses(command, text)
    if not statuses:
        match = _LAST_STATUS.match(_last_line(text) or "")
        statuses = {
            ((match.group("label") or "") if match else "").strip() or "exit": observation.exit_code
        }
    failing = {
        name: code for name, code in statuses.items() if (name, code) not in comparisons(command)
    }
    if failed_status(failing) is not None:
        return observation
    return replace(
        observation, ok=True, exit_code=None, error_tail=None, cause="exit", cause_reason=None
    )


def _hidden_failure(observation: ToolObservation, command: str, text: str) -> ToolObservation:
    """``observation`` for a shell command, failed too when it printed a non-zero status itself or its output
    shows a failure the exit status hid."""
    if not observation.ok:
        return observation
    # a comparison's 1 is not a failure; when the command printed statuses and none of the others failed, it passed
    compared = comparisons(command)
    statuses = {
        name: code
        for name, code in printed_statuses(command, text).items()
        if (name, code) not in compared
    }
    code = failed_status(statuses)
    if code is not None:
        return replace(
            observation,
            ok=False,
            exit_code=code,
            error_tail=clip(text, ERROR_TAIL_CHARS, tail=True),
            cause=PRINTED,
        )
    reason = hidden_failure(command, text, statuses)
    if reason is None:
        return observation
    return replace(
        observation,
        ok=False,
        error_tail=observation.output_tail or clip(text, ERROR_TAIL_CHARS, tail=True),
        cause=HIDDEN,
        cause_reason=reason,
    )


def hidden_failure(command: str, output: Any, statuses: dict[str, int] | None = None) -> str | None:
    """Why ``command`` failed although its exit status says it passed; None when it did not.

    ``statuses`` are the exit statuses the command printed itself (``printed_statuses``): when it printed one and
    every one of them is 0, the step passed whatever else the output says.
    """
    text = output_text(output)
    if not text.strip() or not acts(command) or (statuses and failed_status(statuses) is None):
        return None
    acting = [
        words for words in simple_commands(_without_substitutions(command)) if _is_action(words)
    ]
    if all(is_inline_program(" ".join(words)) for words in acting) and _probes_imports(command):
        # ``python3 -c "import ttk"``: whether the module is there is what the command asked
        return None
    if all(program(words) in _STATE_PROGRAMS for words in acting):
        # ``ps``, ``npu-smi``, the tail of a log: what the output shows of failures happened earlier
        return None
    looking = {
        program(words)
        for words in simple_commands(command)
        if only_looks(words) or _reads_only(words)
    }
    if all(is_inline_program(" ".join(words)) for words in acting):
        # a script written on the spot may only be repeating what a log says — unless a module it imports itself
        # is missing: then the script is the one that failed
        return "输出里有缺模块的报错" if _imports_missing(command, text) else None
    if all(_asks_help(words) for words in acting):
        # ``python3 tool.py --help``: the usage text often quotes the tool's error messages
        return None
    builders = any(program(words) in _BUILDERS for words in acting) or bool(
        _BUILD_SCRIPT.search(command)
    )
    for reason, pattern, needs_build in (
        ("输出里有编译或链接报错", _COMPILES, True),
        ("输出里有测试失败", _TESTS, False),
        ("输出里有程序崩溃", _CRASHES, False),
        ("输出里有缺模块或缺动态库的报错", _MISSING, False),
        ("输出里有命令或系统报错", _SYSTEM, False),
        ("输出里有工具报出的错误", _TOOL_ERRORS, False),
        ("输出里有异常调用栈", _TRACEBACK, False),
    ):
        if (not needs_build or builders) and _shown(pattern, text, looking):
            return reason
    return None


def _shown(pattern: re.Pattern[str], text: str, looking: set[str]) -> bool:
    """Whether a line of ``text`` shows ``pattern``, not counting what a viewing program of the same command printed
    about a file it could not read (``grep: …: No such file or directory``)."""
    if not looking:
        return bool(pattern.search(text))
    printed_by_looking = re.compile(r"^(?:" + "|".join(re.escape(name) for name in looking) + r"):")
    return any(
        pattern.search(line) for line in text.splitlines() if not printed_by_looking.search(line)
    )


def _probes_imports(command: str) -> bool:
    """Whether every inline program of ``command`` does nothing but import modules and print what it imported."""
    codes = [single or double for single, double in _INLINE_CODE.findall(strip_heredoc(command))]
    if not codes:
        return False
    for code in codes:
        statements = [part.strip() for part in re.split(r"[\n;]+", code) if part.strip()]
        if not statements or not all(
            _IMPORT_PROBE.fullmatch(statement) for statement in statements
        ):
            return False
    return True


def acts(command: str) -> bool:
    """Whether ``command`` runs something: one of its commands is neither read-only nor a mere print."""
    return any(_is_action(words) for words in simple_commands(command))


def _is_action(words: list[str]) -> bool:
    """One simple command that runs something: not a print, not the shell's own words of a loop or condition, not
    a redirection on its own, and not a program that only looks (``sed`` without its in-place option, ``nm``,
    ``md5sum``, …)."""
    words = [word for word in words if not _REDIRECTION.match(word)]
    if not words:
        return False
    name = program(words)
    if name in _PRINTS or name in _SHELL_WORDS or _ASSIGNMENT.fullmatch(words[0]):
        return False
    return not is_read_only(" ".join(words)) and not only_looks(words)


def _asks_help(words: list[str]) -> bool:
    """Whether a command asks a tool for its usage (``--help``, ``-h``)."""
    return any(word in ("--help", "-h") for word in words[1:])


def _without_substitutions(command: str) -> str:
    """``command`` with what runs inside ``$(…)`` and backticks left out: those only prepare a word of it."""
    return _SUBSTITUTION.sub(" ", command)


def printed_statuses(command: str, output: str) -> dict[str, int]:
    """The exit statuses ``command`` captured into names (``ec=$?``, ``${PIPESTATUS[0]}``) and printed, by name.

    The last status printed for a name is the one that counts: a loop that prints ``rc=$?`` for every attempt and
    ends on a passing one did not fail.
    """
    stripped = strip_heredoc(command)
    captured = set(_CAPTURED.findall(stripped))
    # ``ec=$?; echo "EXIT=$ec"``: the name printed need not be the name captured
    names = captured | {label for label, name in _LABELLED.findall(stripped) if name in captured}
    last: dict[str, int] = {}
    if names:
        for match in _STATUS_LINE.finditer(output):
            if match.group("label") in names:
                last[match.group("label")] = int(match.group("code"))
    return last


def comparisons(command: str) -> set[tuple[str, int]]:
    """The printed statuses (label, code) that report the exit status of a comparison: ``found`` in
    ``grep -q x f; echo "found=$?"``, ``exit`` in ``diff a b; rc=$?; echo "exit=$rc"``. The label need not say
    which program ran: the command printed right after does."""
    captured: dict[str, list[str]] = {}
    result: set[tuple[str, int]] = set()
    previous: list[str] = []
    # a capture on its own (``diff a b; rc=$?; echo "exit=$rc"``) would be read as the front of the next command
    command = _CAPTURED_ALONE.sub(
        lambda match: f'{match.group(1)}echo "{match.group(2)}=$?"', command
    )
    for words in simple_commands(command):
        words = [word for word in words if not _REDIRECTION.match(word)]
        while words and words[0] in _LEADING_WORDS:
            words = words[1:]
        if not words:
            continue
        if program(words) in _PRINTS or _ASSIGNMENT.fullmatch(words[0]):
            text = " ".join(words)
            for label, source in _LABELLED.findall(text):
                ran = previous if source == "?" else captured.get(source)
                if source == "?":
                    captured[label] = previous
                if ran and _runs_comparison(ran):
                    # the code is grep's 1, or 123 when ``xargs`` reports it
                    result |= {(label, 1), (label, 123)}
            for name in _CAPTURED.findall(text):
                captured[name] = previous
        else:
            previous = words
    return result


def _runs_comparison(words: list[str]) -> bool:
    """Whether ``words`` is a comparison (``grep -q x f``, ``test -s f``, ``find … | xargs grep …``)."""
    return program(words) in _COMPARISONS


def failed_status(statuses: dict[str, int]) -> int | None:
    """The first non-zero status among ``statuses``, if any."""
    return next((code for code in statuses.values() if code != 0), None)


def expected_failure(command: str, output: Any, by_status: bool = False) -> bool:
    """A negative-case suite that failed as it was meant to: the command says it runs negative cases, the output
    shows test failures (or ``by_status``: the exit status alone says it failed) and nothing worse (no crash, no
    missing module, no build error)."""
    text = output_text(output)
    return bool(
        _NEGATIVE.search(strip_heredoc(command))
        and (by_status or _TESTS.search(text))
        and not _CRASHES.search(text)
        and not _MISSING.search(text)
        and not _COMPILES.search(text)
    )


def _imports_missing(command: str, text: str) -> bool:
    """Whether the output names a missing Python module and the command's own script imports it."""
    imported = {
        name.strip()
        for line in _IMPORTS.findall(strip_heredoc(command))
        for name in line.split(",")
        if name.strip()
    }
    return any(
        module in imported or module.split(".")[0] in imported
        for module in _NO_MODULE.findall(text)
    )
