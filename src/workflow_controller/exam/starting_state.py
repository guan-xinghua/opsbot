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

起始状态是一份快照。``take`` 把来源目录拍进一个快照仓，``prepare`` 把最新的一张
快照取出来给一次运行用。

拍快照分两步：

1. 按定义里的 ``exclude`` 把要拍的文件从来源目录挑到快照仓旁边的暂存目录。这一步用
   rsync，所以 ``exclude`` 的写法和 rsync 的 ``--exclude`` 一样（开头的 ``/`` 表示只在
   最外层）。
2. 让内核的快照引擎（``SnapshotEngine``）把暂存目录存进快照仓。引擎存的方式是：每个
   检查点是快照仓里的一个提交，每次只存和上一个检查点不同的文件；取出一个检查点就是
   一条 ``git archive`` 命令。

不直接让引擎去拍来源目录，是因为引擎自带的排除规则不认开头的 ``/``：要只排除最外层的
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
    from pathlib import Path

    from workflow_controller.exam.spec import StartingStateSpec

# 快照里一律不含 .git：引擎存不了里面还套着的 git 仓（会被当成一个指向别处的引用，
# 里面的文件全部丢失）。
NEVER_SNAPSHOTTED = (".git",)
# 暂存目录放在快照仓旁边（不能放在快照仓里面：引擎提交时会把它一起存进去），名字
# 由快照仓的名字加上这个后缀得到
STAGING_SUFFIX = ".incoming"
# 一次拍快照最多等多少秒。起点里带着参考仓库时有十几万个文件、约 3G，考场不赶时间，
# 给足余量。
SNAPSHOT_TIMEOUT_SECONDS = 1800.0


class NoSnapshotError(RuntimeError):
    """快照仓里还没有快照。"""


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
        self._staging = spec.snapshot_dir.parent / (spec.snapshot_dir.name + STAGING_SUFFIX)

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
        """把来源目录拍成一张新的快照。"""
        source = self._spec.source
        if not source.is_dir():
            raise FileNotFoundError(f"起始状态的来源目录不存在：{source}")
        self._clear_staging()
        self._staging.mkdir(parents=True)
        try:
            command = ["nice", "-n", "19", "rsync", "-a", "--chmod=u+w"]
            for item in self._spec.exclude:
                command.extend(["--exclude", item])
            subprocess.run(
                [*command, f"{source}/", f"{self._staging}/"],
                check=True,
                capture_output=True,
                text=True,
            )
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
        """删掉上一次留下的暂存目录。"""
        if self._staging.exists():
            subprocess.run(
                ["chmod", "-R", "u+w", str(self._staging)], check=False, capture_output=True
            )
            shutil.rmtree(self._staging)


def build_starting_state(spec: StartingStateSpec) -> StartingState:
    """按定义造出起始状态的提供者。"""
    return SnapshotState(spec)
