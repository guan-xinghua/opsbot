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

"""考场的起始状态：每次运行从同一份起点出发。

起始状态是一份快照。``take`` 把起点拍进一个快照仓，``prepare`` 把最新的一张快照取出
来给一次运行用。

起点有两种来法（``Source``）：

- 一个目录（``DirectorySource``）：例如某一次真实运行留下的目录。
- 内核快照仓里的一个检查点（``CheckpointSource``）：完整流程跑到某个节点之前时，内核的
  快照插件留下的那一份文件。用 ``workflow-controller-exam checkpoints`` 能查出哪个检查点
  在哪个节点之前。

拍快照分两步：

1. 按定义里的 ``exclude`` 把要拍的文件挑到快照仓旁边的暂存目录。这一步用 rsync，所以
   ``exclude`` 的写法和 rsync 的 ``--exclude`` 一样（开头的 ``/`` 表示只在最外层）。
   起点是检查点时，先用内核的快照引擎把检查点取出来，再同样用 rsync 挑一遍。
2. 让内核的快照引擎（``SnapshotEngine``）把暂存目录存进快照仓。引擎存的方式是：每个
   检查点是快照仓里的一个提交，每次只存和上一个检查点不同的文件；取出一个检查点就是
   一条 ``git archive`` 命令。

不直接让引擎去拍起点，是因为引擎自带的排除规则不认开头的 ``/``：要只排除最外层的
某个文件、保留里层的同名文件，只能先挑好再交给它。

快照里只有文件：空的目录不进快照，文件的时间是取出的时间，权限只保留“能不能执行”。
"""

from __future__ import annotations

import asyncio
import datetime
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from workflow_controller.plugins.agent_traceback.snapshot_engine import SnapshotEngine

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from workflow_controller.exam.spec import StartingStateSpec

# 快照里一律不含 .git：引擎存不了里面还套着的 git 仓（会被当成一个指向别处的引用，
# 里面的文件全部丢失）。
NEVER_SNAPSHOTTED = (".git",)
# 暂存目录放在快照仓旁边（不能放在快照仓里面：引擎提交时会把它一起存进去），名字
# 由快照仓的名字加上这个后缀得到
STAGING_SUFFIX = ".incoming"
# 起点是检查点时，取出来的文件先放在这个目录里（同样在快照仓旁边），再挑到暂存目录
UNPACKED_SUFFIX = ".unpacked"
# 一次拍快照最多等多少秒。起点里带着参考仓库时有十几万个文件、约 3G，考场不赶时间，
# 给足余量。
SNAPSHOT_TIMEOUT_SECONDS = 1800.0


class NoSnapshotError(RuntimeError):
    """快照仓里还没有快照。"""


class Source(Protocol):
    """考场的起点：把它的文件按 ``exclude`` 挑好，放进 ``staging``。"""

    def fill(self, staging: Path, exclude: Sequence[str]) -> None: ...


@dataclass(frozen=True)
class DirectorySource:
    """起点是一个目录。"""

    path: Path

    def fill(self, staging: Path, exclude: Sequence[str]) -> None:
        if not self.path.is_dir():
            raise FileNotFoundError(f"起始状态的来源目录不存在：{self.path}")
        _rsync(f"{self.path}/", f"{staging}/", exclude)


# git 把“套在目录里的 git 仓”记成一条指向某个提交的引用（模式 160000），不记里面的文件
GITLINK_MODE = "160000"


@dataclass(frozen=True)
class CheckpointSource:
    """起点是内核快照仓里的一个检查点：一次真实运行在某个时刻的全部文件。

    运行目录里套着的 git 仓（参考仓库、测试工具等）在检查点里只记着一个提交编号，文件本身不在里面。
    ``gitlinks_from`` 是这些仓所在的地方（通常就是这次运行的目录）：按记下的提交编号，从那里把文件
    取出来。不写时认为是快照仓往上两层的目录，也就是运行目录本身。
    """

    repo: Path
    git_ref: str
    gitlinks_from: Path | None = None

    def fill(self, staging: Path, exclude: Sequence[str]) -> None:
        if not _has_commit(self.repo, self.git_ref):
            raise FileNotFoundError(f"快照仓里没有这个检查点：{self.repo} {self.git_ref}")
        unpacked = staging.parent / (staging.name + UNPACKED_SUFFIX)
        remove_tree(unpacked)
        try:
            engine = SnapshotEngine(
                project_dir=staging,
                snapshot_dir=self.repo,
                enabled=True,
                snapshot_git_state=False,
            )
            result = engine.restore(self.git_ref, unpacked)
            if not result.ok:
                raise RuntimeError(f"检查点没有取出来：{self.repo} {self.git_ref}")
            self._take_gitlinks(unpacked)
            _rsync(f"{unpacked}/", f"{staging}/", exclude)
        finally:
            remove_tree(unpacked)

    def _take_gitlinks(self, unpacked: Path) -> None:
        """把检查点里记成引用的那些 git 仓，按记下的提交编号从 ``gitlinks_from`` 取出文件。"""
        donor_root = self.gitlinks_from or self.repo.parent.parent
        for name, commit in _gitlinks(self.repo, self.git_ref):
            donor = donor_root / name
            if subprocess.run(
                ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
                cwd=donor,
                check=False,
                capture_output=True,
            ).returncode:
                raise FileNotFoundError(
                    f"检查点里记着 {name} 的提交 {commit[:12]}，但在 {donor} 里找不到这个提交；"
                    "请让 gitlinks_from 指向这次运行的目录"
                )
            target = unpacked / name
            target.mkdir(parents=True, exist_ok=True)
            _checkout_files(donor, commit, target)


def _gitlinks(repo: Path, git_ref: str) -> list[tuple[str, str]]:
    """检查点里记成引用的 git 仓：相对运行目录的位置和它的提交编号。"""
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "-z", f"{git_ref}:working"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    found = []
    for entry in listed.split("\0"):
        if not entry:
            continue
        head, name = entry.split("\t", 1)
        mode, _kind, commit = head.split()
        if mode == GITLINK_MODE:
            found.append((name, commit))
    return found


def _checkout_files(donor: Path, commit: str, target: Path) -> None:
    """把 ``donor`` 这个 git 仓在 ``commit`` 时的文件取到 ``target``：不带走 .git，文件按原样（经过检出时的转换）。"""
    subprocess.run(
        ["git", "worktree", "add", "--detach", "--force", str(target), commit],
        cwd=donor,
        check=True,
        capture_output=True,
        text=True,
    )
    dot_git = target / ".git"
    if dot_git.is_file():
        dot_git.unlink()
    elif dot_git.is_dir():
        shutil.rmtree(dot_git)
    subprocess.run(["git", "worktree", "prune"], cwd=donor, check=False, capture_output=True)


@dataclass(frozen=True)
class SnapshotInfo:
    """一张快照：版本、文件数、总字节数。"""

    version: str
    file_count: int
    byte_size: int


class StartingState(Protocol):
    """给一次运行准备起始状态的接口。"""

    @property
    def has_snapshot(self) -> bool: ...

    @property
    def version(self) -> str: ...

    def prepare(self, target: Path) -> None: ...


class SnapshotState:
    """把来源目录拍成快照，每次运行从最新的快照里取出一份。"""

    def __init__(self, spec: StartingStateSpec) -> None:
        self._spec = spec
        self._repo = spec.snapshot_dir
        parent, name = spec.snapshot_dir.parent, spec.snapshot_dir.name
        self._staging = parent / (name + STAGING_SUFFIX)
        self._unpacked = self._staging.with_name(self._staging.name + UNPACKED_SUFFIX)

    @property
    def has_snapshot(self) -> bool:
        """快照仓里有没有快照。"""
        return self._tree() is not None

    @property
    def version(self) -> str:
        """起始状态的版本：最新一张快照里文件内容的指纹。内容不变，版本就不变。"""
        tree = self._tree()
        if tree is None:
            raise NoSnapshotError(f"快照仓里还没有快照：{self._repo}")
        return f"snapshot:{tree}"

    def take(self) -> SnapshotInfo:
        """把起点拍成一张新的快照。"""
        self._clear_staging()
        self._staging.mkdir(parents=True)
        try:
            self._spec.source.fill(self._staging, self._spec.exclude)
            engine = self._engine()
            taken = asyncio.run(
                engine.snapshot(
                    session_id="exam-starting-state",
                    checkpoint_id=datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ"),
                    agent_id="exam",
                    agent_type="exam-starting-state",
                    iteration=0,
                    trigger="exam",
                )
            )
        finally:
            self._clear_staging()
        if taken.status != "ok" or not taken.git_ref:
            raise RuntimeError(f"快照没有拍成：{taken.status} {taken.error or ''}".strip())
        return SnapshotInfo(self.version, taken.file_count, taken.byte_size)

    def prepare(self, target: Path) -> None:
        """把最新的快照取到 ``target``；``target`` 必须还不存在。"""
        if not self.has_snapshot:
            raise NoSnapshotError(f"快照仓里还没有快照：{self._repo}，先拍一张")
        if target.exists():
            raise FileExistsError(f"起始状态已经存在，不重复建：{target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        result = self._engine().restore("HEAD", target)
        if not result.ok:
            raise RuntimeError(f"快照没有取出来：{self._repo} → {target}")

    def _engine(self) -> SnapshotEngine:
        self._detach_content_filters()
        return SnapshotEngine(
            project_dir=self._staging,
            snapshot_dir=self._repo,
            ignore_patterns=list(NEVER_SNAPSHOTTED),
            snapshot_timeout_seconds=SNAPSHOT_TIMEOUT_SECONDS,
            enabled=True,
            snapshot_git_state=False,
        )

    def _detach_content_filters(self) -> None:
        """让快照仓不经过任何“内容转换过滤器”（例如 git LFS）。

        过滤器来自这台机器的全局 git 设置。快照仓是独立的仓，里面的文件应该和来源目录里的一模一样：
        否则有的文件会被换成指针，取出来时 git 还会去网上下载大文件，下载不到，整次取出都失败。
        这里只改快照仓自己的设置，不动全局设置。快照仓还没有建时先建好。
        """
        if not (self._repo / ".git").is_dir():
            self._repo.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q"], cwd=self._repo, check=True, capture_output=True)
        listed = subprocess.run(
            ["git", "config", "--get-regexp", r"^filter\."],
            cwd=self._repo,
            check=False,
            capture_output=True,
            text=True,
        )
        names = sorted(
            {
                match.group(1)
                for line in listed.stdout.splitlines()
                if (match := re.match(r"filter\.([^..\s]+)\.", line))
            }
        )
        for name in names:
            for key, value in (
                ("clean", "cat"),
                ("smudge", "cat"),
                ("process", ""),
                ("required", "false"),
            ):
                subprocess.run(
                    ["git", "config", "--local", f"filter.{name}.{key}", value],
                    cwd=self._repo,
                    check=True,
                    capture_output=True,
                )

    def _tree(self) -> str | None:
        """最新一张快照里文件内容的指纹；快照仓里没有快照时返回 None。"""
        if not (self._repo / ".git").is_dir():
            return None
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD:working"],
            cwd=self._repo,
            check=False,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip() if result.returncode == 0 else None

    def _clear_staging(self) -> None:
        """删掉上一次留下的暂存目录和取出的检查点。"""
        remove_tree(self._staging)
        remove_tree(self._unpacked)


def _has_commit(repo: Path, git_ref: str) -> bool:
    """快照仓里有没有这个检查点。"""
    return (
        subprocess.run(
            ["git", "cat-file", "-e", f"{git_ref}^{{commit}}"],
            cwd=repo,
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )


def remove_tree(path: Path) -> None:
    """删掉一个目录；里面的文件可能带着只读权限，先改成可写。"""
    if path.exists():
        subprocess.run(["chmod", "-R", "u+w", str(path)], check=False, capture_output=True)
        shutil.rmtree(path)


def _rsync(source: str, target: str, exclude: Sequence[str]) -> None:
    """把 ``source`` 复制到 ``target``，去掉 ``exclude`` 列出的部分，并让副本可写。"""
    command = ["nice", "-n", "19", "rsync", "-a", "--chmod=u+w"]
    for item in exclude:
        command.extend(["--exclude", item])
    subprocess.run([*command, source, target], check=True, capture_output=True, text=True)


def build_starting_state(spec: StartingStateSpec) -> StartingState:
    """按定义造出起始状态的提供者。"""
    return SnapshotState(spec)
