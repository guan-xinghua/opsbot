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

"""考场的起始状态：每次运行从同一份起点出发。"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from pathlib import Path

    from workflow_controller.exam.spec import StartingStateSpec


class StartingState(Protocol):
    """给一次运行准备起始状态的接口。"""

    @property
    def version(self) -> str: ...

    def prepare(self, target: Path) -> None: ...


class CopyFromRunState:
    """从一个已经跑完的运行目录复制出起始状态，去掉其中列出的东西。"""

    def __init__(self, spec: StartingStateSpec) -> None:
        self._spec = spec

    @property
    def version(self) -> str:
        """起始状态的版本：来源目录换了，版本就变了。"""
        return f"copy:{self._spec.source}"

    def prepare(self, target: Path) -> None:
        """把来源目录复制到 ``target``；``target`` 必须还不存在。"""
        if not self._spec.source.is_dir():
            raise FileNotFoundError(f"起始状态的来源目录不存在：{self._spec.source}")
        if target.exists():
            raise FileExistsError(f"起始状态已经存在，不重复建：{target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        command = ["nice", "-n", "19", "rsync", "-a"]
        for item in self._spec.exclude:
            command.extend(["--exclude", item])
        subprocess.run(
            [*command, f"{self._spec.source}/", f"{target}/"],
            check=True,
            capture_output=True,
            text=True,
        )


def build_starting_state(spec: StartingStateSpec) -> StartingState:
    """按定义造出起始状态的提供者。"""
    return CopyFromRunState(spec)
