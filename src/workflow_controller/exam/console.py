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

"""考场线的控制台：进程由运行环境的脚本启停，这里只和它的接口打交道。"""

from __future__ import annotations

import json
import subprocess
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from workflow_controller.exam.spec import ExamSpec, LaneSpec

# 控制台在本机回环地址上监听，请求不经过代理
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# 控制台把一次运行记成这些状态时，这次运行已经结束
FINISHED_RUN_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "canceled", "stopped", "error"}
)


class ConsoleUnavailableError(RuntimeError):
    """控制台没有在运行，或者接口没有应答。"""


class LaneConsole:
    """一条考场线的控制台。"""

    def __init__(self, spec: ExamSpec, lane: LaneSpec) -> None:
        self._spec = spec
        self._lane = lane

    @property
    def base_url(self) -> str:
        """控制台接口的地址。"""
        return f"http://127.0.0.1:{self._lane.web_port}"

    def _script(self, command: tuple[str, ...]) -> list[str]:
        """把命令里的 ``{lanes_root}``、``{lane}`` 换成实际值；占位符可以是某个参数的一部分。"""
        values = {
            "{lanes_root}": str(self._spec.lanes_root),
            "{lane}": self._lane.lane,
        }
        parts = []
        for part in command:
            for name, value in values.items():
                part = part.replace(name, value)
            parts.append(part)
        return parts

    def _run_script(self, command: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self._script(command), cwd=self._spec.lanes_root.parent, capture_output=True, text=True
        )

    def start(self) -> str:
        """用环境给的脚本启动控制台，返回脚本的最后一行输出。"""
        result = self._run_script(self._spec.console.start)
        lines = (result.stdout + result.stderr).strip().splitlines()
        if result.returncode != 0:
            raise ConsoleUnavailableError(
                f"启动控制台失败：{lines[-1] if lines else result.returncode}"
            )
        return lines[-1] if lines else ""

    def stop(self) -> str:
        """用环境给的脚本停止控制台。"""
        result = self._run_script(self._spec.console.stop)
        lines = (result.stdout + result.stderr).strip().splitlines()
        if result.returncode != 0:
            raise ConsoleUnavailableError(
                f"停止控制台失败：{lines[-1] if lines else result.returncode}"
            )
        return lines[-1] if lines else ""

    def script_status(self) -> str:
        """环境脚本报的运行状态。"""
        result = self._run_script(self._spec.console.status)
        lines = (result.stdout + result.stderr).strip().splitlines()
        return lines[-1] if lines else ""

    def healthy(self) -> bool:
        """控制台接口现在能不能应答。"""
        try:
            with _OPENER.open(f"{self.base_url}/api/v1/health", timeout=5) as response:
                return 200 <= response.status < 300
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def wait_ready(self, timeout: float = 90.0) -> bool:
        """等控制台接口开始应答。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.healthy():
                return True
            time.sleep(2)
        return False

    def list_runs(self) -> list[dict[str, Any]]:
        """这条线上控制台记得的所有运行。"""
        answer = self._get("/api/v1/runs")
        if isinstance(answer, dict):
            answer = answer.get("runs") or answer.get("items") or []
        return (
            [item for item in answer if isinstance(item, dict)] if isinstance(answer, list) else []
        )

    def unfinished_runs(self) -> list[dict[str, Any]]:
        """这条线上还没有结束的运行；有这样的运行时，不能重启这条线的控制台。"""
        return [run for run in self.list_runs() if run.get("status") not in FINISHED_RUN_STATUSES]

    def create_run(self, body: dict[str, Any]) -> dict[str, Any]:
        """发起一次运行，返回控制台的应答。"""
        return self._request("POST", "/api/v1/runs", body)

    def recall_view(self, session_id: str) -> dict[str, Any] | None:
        """召回插件记得的一次会话（它推送过什么）；插件不记得这次会话时返回 None。"""
        return self._get(f"/api/v1/plugins/crowdmemory/sessions/{session_id}", optional=True)

    def _get(self, path: str, *, optional: bool = False) -> Any:
        """问控制台要一份 JSON；``optional`` 表示控制台回答“没有这份东西”时返回 None。"""
        try:
            with _OPENER.open(f"{self.base_url}{path}", timeout=20) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            if optional and error.code == 404:
                return None
            raise ConsoleUnavailableError(
                f"控制台接口出错（{self._lane.lane}）：{error.code} {path}"
            ) from error
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise ConsoleUnavailableError(
                f"控制台接口没有应答（{self._lane.lane}）：{error}"
            ) from error

    def _request(self, method: str, path: str, body: dict[str, Any]) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with _OPENER.open(request, timeout=60) as response:
                return json.loads(response.read())
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise ConsoleUnavailableError(
                f"控制台接口没有应答（{self._lane.lane}）：{error}"
            ) from error
