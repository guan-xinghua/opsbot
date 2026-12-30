# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License ("License");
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

"""向经验服务重放一次失败，问它这时候会不会把这张卡送出来。

考场自己不判断一张卡能不能被召回。判断是经验服务（CrowdMemory）的事，所以考场把经验服务本身请来回答：
临时起一个只带这一张卡的经验服务（CrowdMemory 的重放功能 ``serve-dev --seed-records``，不上传、不连任何
卡库，机器设置里 ``replay.python`` 指定的 Python 里装着它），把坑出现时每一次失败的工具调用按插件上报
时的样子发给它，再像插件那样问它要卡，看它的回答里有没有这张卡。

做法和插件处理一次失败一样（``plugins/crowdmemory/plugin.py``）：开一个会话，上报一次 ``tool.result``，
发一次 ``step.before`` 要卡，结束会话。每次失败各开一个会话，互不影响。发给经验服务的内容和信封都
用插件自己的客户端代码（``client.IngressClient``）生成，和正式运行时一字不差。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    from workflow_controller.plugins.crowdmemory.tools import ToolObservation

from workflow_controller.exam.cards import CANDIDATE_PROJECT as PROJECT
from workflow_controller.plugins.crowdmemory.client import IngressClient

HOST_ID = "exam-replay"
# 插件开会话时声明的能力，再加上“在一步之前推送”（考场问卡用的就是这一步）
CAPABILITIES = (
    "session_binding",
    "tool_capture",
    "subagent_capture",
    "goal_events",
    "step_injection",
)
START_TIMEOUT_SECONDS = 90.0
ASK_TIMEOUT_SECONDS = 30.0

# 经验服务对“要卡”的几种回答
OUTCOME = {
    "pushed": "经验服务把这张卡送了出来",
    "withheld": "经验服务选出了这张卡，但把它扣留了，没有送出",
    "over_chars": "经验服务选出了这张卡，但要送的文字超出了上限，没有送出",
    "below_floor": "经验服务给这张卡的分数不到推送的门槛，没有送出",
    "no_match": "经验服务没有把这张卡列为候选",
}


def spawn_service(
    python: Path,
    root: Path,
    pins: Sequence[dict[str, Any]],
    host_id: str,
    *,
    stdout: Any,
) -> subprocess.Popen[bytes]:
    """在 ``root`` 里起一个只带着 ``pins`` 这几条记录的经验服务，日志写到 ``serve-dev.log``。

    ``root`` 里会留下 ``pins.json``（交给服务的记录）、``runtime.sock``（它监听的本机套接字）、
    ``endpoint.json``（起来以后才有，插件和考场靠它找到服务）和日志。服务起来要一点时间，等它的是调用的人。
    """
    pins_file = root / "pins.json"
    pins_file.write_text(json.dumps(list(pins), ensure_ascii=False), encoding="utf-8")
    return subprocess.Popen(
        [
            str(python),
            "-m",
            "crowdmemory_runtime.cli",
            "serve-dev",
            "--state-root",
            str(root),
            "--socket",
            str(root / "runtime.sock"),
            "--host-id",
            host_id,
            "--seed-records",
            str(pins_file),
        ],
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=subprocess.STDOUT,
    )


class ReplayUnavailableError(RuntimeError):
    """重放服务起不来，或者机器设置里没有说用哪个 Python 起它。"""


def _record_refs(value: Any) -> tuple[str, ...]:
    """经验服务回答里送出的记录号：可能是一个字符串，也可能是一列。"""
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(
            str(item.get("record_ref") if isinstance(item, dict) else item) for item in value
        )
    return ()


def _withheld(value: Any, refs: tuple[str, ...]) -> bool:
    """经验服务有没有扣留这些记录中的一条。

    回答里的 ``withheld`` 有两种写法：一列带 ``record_ref`` 的条目，或者只是一个数字。
    是数字时只有在服务只带一条记录的情况下才能确定扣留的就是它；带了好几条记录时分不清是哪一条，不算。
    """
    if isinstance(value, (list, tuple)):
        return any(
            str(item.get("record_ref") if isinstance(item, dict) else item) in refs
            for item in value
        )
    if isinstance(value, dict):
        return str(value.get("record_ref")) in refs
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value > 0 and len(refs) == 1
    return False


@dataclass(frozen=True)
class Answer:
    """经验服务对一次失败的回答。``account`` 是它自己的说法（``recall`` 那一部分），原样留着。"""

    outcome: str
    # 这张卡的记录号在不在送出的记录里
    pushed: bool
    withheld: bool
    account: dict[str, Any]
    # 这次没问成时说明了原因
    failed: str = ""
    # 经验服务送出卡时给代理的文字（送出了才有）
    text: str = ""

    @property
    def said(self) -> str:
        """一句话：经验服务这次做了什么。"""
        if self.failed:
            return f"没能问到经验服务：{self.failed}"
        if self.pushed:
            return OUTCOME["pushed"]
        return OUTCOME.get(self.outcome, f"经验服务没有送出这张卡（{self.outcome or '没有说明'}）")


class ReplayHost:
    """一个只带着给定记录的临时经验服务：起来了再问，问完就停。"""

    def __init__(self, python: Path, scratch_dir: Path) -> None:
        self._python = python
        self._scratch_dir = scratch_dir
        # 这个服务带着的记录的记录号：判断“送出了没有”“扣留了没有”都拿它对
        self._refs: tuple[str, ...] = ()
        self._root: Path | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._log: Path | None = None

    def start(self, pins: Sequence[dict[str, Any]]) -> None:
        """起服务，等到它能回答为止；起不来时说明原因（带上服务日志的末尾）。"""
        self._refs = tuple(str(pin.get("record_ref") or "") for pin in pins)
        if not self._python.is_file():
            raise ReplayUnavailableError(
                f"机器设置里 replay.python 指的 Python 不存在：{self._python}"
            )
        self._scratch_dir.mkdir(parents=True, exist_ok=True)
        self._root = Path(tempfile.mkdtemp(prefix="exam-replay-", dir=self._scratch_dir))
        self._log = self._root / "serve-dev.log"
        with self._log.open("wb") as log:
            self._process = spawn_service(self._python, self._root, pins, HOST_ID, stdout=log)
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while not (self._root / "endpoint.json").is_file():
            if self._process.poll() is not None:
                tail = self._log_tail()
                self.stop()
                raise ReplayUnavailableError("经验服务（重放用的）启动后就退出了：" + tail)
            if time.monotonic() > deadline:
                self.stop()
                raise ReplayUnavailableError(
                    f"经验服务（重放用的）{START_TIMEOUT_SECONDS:.0f} 秒内没有起来："
                    + self._log_tail()
                )
            time.sleep(0.2)

    def ask(self, calls: Sequence[ToolObservation]) -> list[Answer]:
        """把这些失败逐个发给经验服务，各问一次“现在给不给卡”。"""
        if self._root is None:
            raise ReplayUnavailableError("经验服务（重放用的）还没有起来")
        return asyncio.run(self._ask_all(self._root / "endpoint.json", calls))

    def stop(self) -> None:
        """停掉服务，删掉它的状态目录。"""
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        if self._root is not None:
            shutil.rmtree(self._root, ignore_errors=True)
            self._root = None

    def __enter__(self) -> ReplayHost:
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    async def _ask_all(self, endpoint: Path, calls: Sequence[ToolObservation]) -> list[Answer]:
        client = IngressClient(endpoint, HOST_ID, timeout=ASK_TIMEOUT_SECONDS)
        try:
            return [await self._ask_one(client, index, call) for index, call in enumerate(calls)]
        finally:
            await client.close()

    async def _ask_one(self, client: IngressClient, index: int, call: ToolObservation) -> Answer:
        session_ref = f"{HOST_ID}-{index}"
        started = await client.send(
            client.envelope(
                "session.start",
                {
                    "project": PROJECT,
                    "capabilities": list(CAPABILITIES),
                    "adapter_version": "exam/1",
                },
                session_ref=session_ref,
                native_key="session.start",
            )
        )
        handle = started.result.get("session_handle") if started.ok else None
        if not handle:
            return self._failed(started.code, started.message)
        try:
            reported = await client.send(
                client.envelope(
                    "tool.result",
                    dict(call.payload(), session_handle=handle),
                    session_ref=session_ref,
                    native_key=f"tool:{call.call_ref}",
                    occurred_at=call.at,
                )
            )
            if not reported.ok:
                return self._failed(reported.code, reported.message)
            asked = await client.send(
                client.envelope(
                    "step.before",
                    {"session_handle": handle, "step": 1},
                    session_ref=session_ref,
                    native_key="step:1",
                )
            )
            if not asked.ok:
                return self._failed(asked.code, asked.message)
            result = asked.result or {}
            inject = result.get("inject") or {}
            pushed_refs = _record_refs(inject.get("record_refs"))
            account = result.get("recall") or {}
            account = account if isinstance(account, dict) else {}
            return Answer(
                outcome=str(account.get("outcome") or ""),
                # 回答里没列记录号时，只带一条记录的服务说“送出了”就是在说这条记录
                pushed=any(ref in pushed_refs for ref in self._refs)
                or (
                    not pushed_refs and account.get("outcome") == "pushed" and len(self._refs) == 1
                ),
                withheld=_withheld(account.get("withheld"), self._refs),
                account=account,
                text=str(inject.get("text") or ""),
            )
        finally:
            await client.send(
                client.envelope(
                    "session.end",
                    {"session_handle": handle, "reason": "replayed"},
                    session_ref=session_ref,
                    native_key="session.end",
                )
            )

    @staticmethod
    def _failed(code: object, message: object) -> Answer:
        return Answer(
            outcome="", pushed=False, withheld=False, account={}, failed=f"{code} {message}".strip()
        )

    def _log_tail(self) -> str:
        if self._log is None or not self._log.is_file():
            return "（没有留下日志）"
        return " ".join(self._log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:])[
            -600:
        ]
