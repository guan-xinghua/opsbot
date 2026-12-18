# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Reading a shell command line: which real commands it runs, and what each of them acts on.

The closing judgement (``closing.py``) looks for the command that later did what a failed command meant to
do. Two commands count as the same step when they run the same program on the same object, so a command
line is read into its simple commands — split outside quotes, heredoc bodies left out — and each one is
named by its program and its object. Standard library only: the online plugin and the offline replay
read commands the same way.
"""

from __future__ import annotations

import re

# ``<<WORD`` opens a heredoc; its body runs nothing, only the word that closes it matters
_HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")
# a variable assignment in front of a command (``PYTHONPATH=/x python3 …``)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=.*")
# a redirection (``> log``, ``2>&1``, ``2>``) names a file or a stream, never the object of the command
_REDIRECTION = re.compile(r"^\d*[<>]&?\d*$")
# options of ``env`` that take the next word as their value (``env -u PYTHONPATH …``)
_WITH_VALUE = frozenset({"-u", "-C", "--unset", "--chdir", "--split-string"})
# a loop or condition header of the shell (``for f in *.c; do``): it runs nothing, the words in it are not a program
_HEADER = frozenset({"for", "while", "until", "if", "elif"})
# the duration of ``timeout`` (``timeout 60 …``): a number with an optional unit
_DURATION = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")
# the modules a Python one-liner imports: ``import a.b as x, c`` and ``from a.b import c``
_IMPORT = re.compile(r"\bimport\s+([\w.,\s]+?)\s*(?:;|$)|\bfrom\s+([\w.]+)")

# programs that only look, print, or move files around: none of them can have done what a failed build,
# test or run meant to do
INSPECTORS = frozenset(
    {
        "cat",
        "less",
        "more",
        "head",
        "tail",
        "ls",
        "ll",
        "dir",
        "find",
        "fd",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "ack",
        "stat",
        "file",
        "wc",
        "tree",
        "pwd",
        "which",
        "whereis",
        "type",
        "du",
        "df",
        "realpath",
        "readlink",
        "nl",
        "od",
        "hexdump",
        "xxd",
        "strings",
        "sort",
        "uniq",
        "cut",
        "tr",
        "diff",
        "cmp",
        "test",
        "[",
        "[[",
        "true",
        "false",
        "env",
        "printenv",
        "id",
        "whoami",
        "uname",
        "date",
        "sleep",
        "ps",
        "pgrep",
        "jobs",
        "nm",
        "objdump",
        "readelf",
        "expr",
        "seq",
        "md5sum",
        "sha1sum",
        "sha256sum",
        "cksum",
        "awk",
        "sed",
        "echo",
        "printf",
    }
)
# programs that change files without doing the task: their success says a file was made or moved, not
# that the thing a failed command meant to do got done
FILE_OPS = frozenset(
    {
        "rm",
        "cp",
        "mv",
        "chmod",
        "chown",
        "mkdir",
        "touch",
        "ln",
        "tee",
        "tar",
        "unzip",
        "zip",
        "git",
        "wget",
        "curl",
    }
)
# words of the shell itself that stand where a program would
_SHELL_WORDS = frozenset(
    {
        "for",
        "do",
        "done",
        "if",
        "then",
        "fi",
        "while",
        "elif",
        "else",
        "case",
        "esac",
        "until",
        "in",
        "function",
        "cd",
        "pushd",
        "popd",
        "source",
        ".",
        "set",
        "export",
        "unset",
        "shift",
        "local",
        "return",
        "exit",
        "trap",
        "declare",
        "readonly",
        "alias",
        "umask",
        "wait",
        "eval",
        "command",
        "{",
        "}",
        "!",
        "[[",
    }
)
# shell words that take a directory or a file as their argument (``cd dir``, ``source env.sh``): the argument goes with them
_TAKES_DIRECTORY = frozenset({"cd", "pushd", "popd", "source", "."})
# punctuation of the shell around a word (``{ foo; }``, ``( cd x && ls )``), stripped to see the program behind it
_SHELL_PUNCTUATION = ")();,{"
# programs that run another program (``timeout 60 pytest``): the one behind them is the step
_WRAPPERS = frozenset(
    {
        "timeout",
        "nohup",
        "env",
        "nice",
        "ionice",
        "sudo",
        "time",
        "exec",
        "stdbuf",
        "command",
        "xargs",
    }
)
# what separates one simple command from the next
_SEPARATORS = frozenset({";", "\n", "&&", "||", "|", "|&", "&"})


def strip_heredoc(command: str) -> str:
    """``command`` without the bodies of its heredocs: a body is data the shell feeds to a program, not commands.

    A ``;`` is left where each body was, so the commands on either side of it stay apart.
    """
    out: list[str] = []
    start = 0
    for opening in _HEREDOC.finditer(command):
        closing = re.search(
            r"\n[ \t]*" + re.escape(opening.group(1)) + r"[ \t]*(?=\n|$)", command[opening.end() :]
        )
        end = opening.end() + (closing.end() if closing else len(command) - opening.end())
        out.append(command[start : opening.end()])
        out.append(" ; ")
        start = end
    out.append(command[start:])
    return "".join(out)


def _tokens(text: str) -> list[str] | None:
    """The words of one simple command, quotes removed. None when a quote is left open (the line cannot be read)."""
    words: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and quote != "'":
            if index + 1 < len(text):
                # inside double quotes a backslash only escapes ``$ ` " \`` and a newline; keeping the next
                # character as it is reads the same to the patterns here
                current.append(text[index + 1] if quote else text[index : index + 2])
            index += 2
            continue
        if quote:
            if char == quote:
                quote = ""
            else:
                current.append(char)
        elif char in "\"'":
            quote = char
        elif char.isspace():
            if current:
                words.append("".join(current))
                current = []
        else:
            current.append(char)
        index += 1
    if quote:
        return None
    if current:
        words.append("".join(current))
    return words


def _unwrapped(words: list[str]) -> list[str]:
    """A simple command without what stands in front of its program: assignments, the shell's clause words
    (``then``, ``do``, the closing ``;`` of a loop header), wrapper programs with their options and durations."""
    while words:
        first = words[0]
        bare = first.strip(_SHELL_PUNCTUATION)
        if not bare or _ASSIGNMENT.fullmatch(first):
            words = words[1:]
        elif bare in _TAKES_DIRECTORY:
            words = words[2:]
        elif bare in _SHELL_WORDS:
            words = words[1:]
        elif first in _WRAPPERS:
            words = words[1:]
            while words and (
                words[0].startswith("-")
                or _ASSIGNMENT.fullmatch(words[0])
                or _DURATION.fullmatch(words[0])
            ):
                takes_value = words[0] in _WITH_VALUE
                words = words[1:]
                if takes_value and words and not words[0].startswith("-"):
                    words = words[1:]
        else:
            break
    return words


def simple_commands(command: str) -> list[list[str]]:
    """Each simple command of ``command``: its words with quotes removed, in the order the shell runs them.

    The line is split outside quotes on ``;``, a newline, ``&&``, ``||``, ``|``, ``|&`` and ``&``; the bodies of
    heredocs are left out. A command substitution (``$(…)``) is read as part of the word it is in. A line
    whose quotes do not close is read as it stands, best effort.
    """
    stripped = strip_heredoc(command)
    commands: list[list[str]] = [[]]
    quote = ""
    index = 0
    while index < len(stripped):
        char = stripped[index]
        if char == "\\" and quote != "'":
            commands[-1].append(stripped[index : index + 2])
            index += 2
            continue
        if quote:
            # the quotes themselves are left out here and in ``_tokens``: what matters is that they hide separators
            if char != quote:
                commands[-1].append(char)
            else:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "&" and (index == 0 or stripped[index - 1] in "<>"):
            # ``2>&1`` redirects a stream; the ``&`` is part of that word, not the start of another command
            commands[-1].append(char)
        elif char == ";" or char == "\n" or char == "&" or char == "|":
            if stripped[index : index + 2] in {"&&", "||", "|&"}:
                index += 1
            commands.append([])
        else:
            commands[-1].append(char)
        index += 1
    out: list[list[str]] = []
    for raw in commands:
        words = _tokens("".join(raw))
        if words is None:
            words = "".join(raw).split()
        if words and words[0] in _HEADER:
            continue
        words = _unwrapped(words)
        if words:
            out.append(words)
    return out


def program(words: list[str]) -> str:
    """The name of the program a simple command runs, without its directory."""
    return words[0].rsplit("/", 1)[-1].lower()


def _object(words: list[str], start: int) -> str:
    """What a command acts on: its arguments that are neither options nor redirections, by file name."""
    names: list[str] = []
    skip_next = False
    for word in words[start:]:
        if skip_next:
            skip_next = False
        elif word in {">", "<", ">>", "<<", ">&", "<&"}:
            skip_next = True
        elif (
            not word.startswith(("-", "$", "<", ">"))
            and "=" not in word
            and not _REDIRECTION.match(word)
        ):
            names.append(word.rsplit("/", 1)[-1])
    return " ".join(names[:6])


def _key(words: list[str]) -> tuple[str, str] | None:
    """The identity of one real command: ``(program, object)``. None for a command that is not a step towards
    a task — looking, printing, moving files — and for an inline program whose subject cannot be named."""
    name = program(words)
    if name in FILE_OPS or name in INSPECTORS:
        return None
    if name.startswith("python"):
        arguments = words[1:]
        if "-c" in arguments:
            at = arguments.index("-c") + 1
            modules = sorted(
                {
                    name.split(".")[0]
                    for found in _IMPORT.findall(" ".join(arguments[at:]))
                    for item in (found[0].split(",") if found[0] else [found[1]])
                    # ``import a as b``: the module is what stands before ``as``
                    for name in (item.strip().split(" as ")[0],)
                }
            )
            return (name, "import:" + ",".join(modules)) if modules else None
        if "-m" in arguments:
            target = _object(arguments, arguments.index("-m") + 1)
            return (name, "-m " + target) if target else None
        if arguments[:1] == ["-"] or any(word.startswith("<") for word in arguments):
            return None
        target = _object(arguments, 0)
        return (name, target) if target else None
    target = _object(words, 1)
    return (name, target) if target else None


def action_keys(command: str | None) -> frozenset[tuple[str, str]]:
    """The identities of the real commands in ``command``; empty when it only looks, prints or moves files."""
    if not command:
        return frozenset()
    return frozenset(key for words in simple_commands(command) if (key := _key(words)) is not None)


def runs_something(command: str | None) -> bool:
    """Whether ``command`` runs a program that does more than look, print or move files: a build, a test, a
    script, an inline program."""
    if not command:
        return False
    return any(program(words) not in INSPECTORS | FILE_OPS for words in simple_commands(command))


def is_inline_program(command: str | None) -> bool:
    """Whether ``command`` runs a program written on the spot: ``python3 -c "…"``, ``python3 - <<EOF``, ``bash -c "…"``.
    Such a step only shows what it printed: it may read a file and repeat what is in it."""
    if not command:
        return False
    for words in simple_commands(command):
        name = program(words)
        if name.startswith("python") and (
            words[1:2] in (["-c"], ["-"]) or any(w.startswith("<") for w in words[1:2])
        ):
            return True
        if name == "bash" and words[1:2] in (["-c"], ["-lc"]):
            return True
    return False


__all__ = [
    "action_keys",
    "is_inline_program",
    "program",
    "runs_something",
    "simple_commands",
    "strip_heredoc",
]
