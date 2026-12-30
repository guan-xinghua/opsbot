# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.opensource.org/licenses/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""“报错以后才送卡”用的经验服务：一个只带着这一张卡的服务，考场线的插件接着它。

考场里另外三种情况的卡都放在节点开始的固定提示里。“报错以后才送卡”不一样：节点开始时代理只拿到共用的
说明，卡由经验服务在代理踩到坑、报错以后送出来，和正式运行里一样。所以要有一套和正式运行相通的流程，
只是经验服务里只有这一张卡。

做法是四步， ``start`` 一次做完：

1. 用机器设置里 ``replay.python`` 指的 Python 起一个经验服务，只带这一张卡（``serve-dev``，走本机套接字）；
2. 把这条考场线的插件改接到这个服务上（改插件配置里的 ``endpoint``），原来的接法记下来；
3. 重启这条线的控制台（插件只在启动时读配置）；
4. 把服务的进程号、目录和原来的接法记进 ``state.json``。

``stop`` 按记下来的反着做一遍：停服务、把插件改回原来的接法、重启控制台、删掉服务的目录。
服务不跟着某一条命令的进程走：一批运行要跑几个小时，发起的命令早就退出了，服务要一直在。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from workflow_controller.exam.console import ConsoleUnavailableError, LaneConsole
from workflow_controller.exam.lanes import Lane
from workflow_controller.exam.model import Condition
from workflow_controller.exam.replay import START_TIMEOUT_SECONDS, spawn_service

if TYPE_CHECKING:
    from workflow_controller.exam.spec import ExamSpec

# 服务在自己的名字里用的标识；和重放用的服务（``exam-replay``）分开
SERVICE_ID = "exam-card-service"
# 停服务时等它自己退出这么久，还不退再强杀
STOP_TIMEOUT_SECONDS = 10.0


class CardServiceError(RuntimeError):
    """服务起不来、停不掉，或者这条线上还有运行在跑、控制台不能重启。"""


@dataclass(frozen=True)
class ServiceState:
    """``state.json`` 里记的内容。"""

    # 服务的进程号
    pid: int
    # 服务的目录（``endpoint.json``、日志都在里面）
    root: str
    # 插件要接的地址文件
    endpoint: str
    # 接到服务上的那条考场线
    lane: str
    # 服务里带着的是哪张卡
    card: str
    # 改接以前这条线的插件接着哪里（空串是没有接）
    previous_endpoint: str

    def to_dict(self) -> dict[str, Any]:
        return dict(asdict(self))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ServiceState:
        return cls(
            pid=int(data["pid"]),
            root=str(data["root"]),
            endpoint=str(data["endpoint"]),
            lane=str(data["lane"]),
            card=str(data["card"]),
            previous_endpoint=str(data.get("previous_endpoint", "")),
        )


def select_pin(pin_file: Path, card: str) -> dict[str, Any]:
    """从记录文件里取出 ``card`` 这张卡的记录。

    文件里只有一条记录时就是它；有几条时按 ``record_ref`` 找，名字前面的“库卡_”可以不带（节点表里库卡
    的名字带着这个前缀，记录号不带）。
    """
    try:
        data = json.loads(pin_file.read_text(encoding="utf-8"))
    except ValueError as error:
        raise CardServiceError(f"记录文件 {pin_file} 不是 JSON：{error}") from error
    pins = data if isinstance(data, list) else [data]
    if not pins or not all(isinstance(item, dict) for item in pins):
        raise CardServiceError(f"记录文件 {pin_file} 里没有记录（要一条记录，或者一个记录的列表）")
    if len(pins) == 1:
        return pins[0]
    bare = card.removeprefix("库卡_")
    for item in pins:
        if str(item.get("record_ref") or "") in (card, bare):
            return item
    raise CardServiceError(
        f"记录文件 {pin_file} 里没有 {card} 这张卡（里面是 "
        + "、".join(str(item.get("record_ref") or "（没有编号）")[:32] for item in pins[:8])
        + "）"
    )


def state_path(spec: ExamSpec) -> Path:
    """记着服务情况的文件。"""
    return service_dir(spec) / "state.json"


def service_dir(spec: ExamSpec) -> Path:
    """服务的目录：状态文件和服务自己的目录都在这里。"""
    return spec.scratch_dir / "card-service"


def load(spec: ExamSpec) -> ServiceState | None:
    """读出记下的服务情况；没有记过时返回空。"""
    path = state_path(spec)
    if not path.is_file():
        return None
    try:
        return ServiceState.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise CardServiceError(f"服务的情况记在 {path}，但读不出来：{error}") from error


def alive(state: ServiceState) -> bool:
    """记下的那个进程还在不在，是不是我们起的那个经验服务。

    只认进程号不够：进程号会被别的进程再用。所以同时看它的命令行里有没有 ``serve-dev`` 和这个服务的目录。
    """
    try:
        cmdline = Path(f"/proc/{state.pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    words = [word.decode("utf-8", "replace") for word in cmdline]
    return (
        any("crowdmemory_runtime" in word for word in words)
        and "serve-dev" in words
        and state.root in words
    )


def _requires_lane(spec: ExamSpec) -> tuple[Lane, LaneConsole]:
    if Condition.CARD_ON_ERROR not in spec.lanes:
        raise CardServiceError(
            "机器设置里这个节点的 lanes 中没有 card_on_error（报错以后才送卡）那一条线，起不了服务"
        )
    if spec.replay is None:
        raise CardServiceError("机器设置里没有写 replay.python，不知道用哪个 Python 起经验服务")
    lane_spec = spec.lanes[Condition.CARD_ON_ERROR]
    return Lane(spec, lane_spec), LaneConsole(spec, lane_spec)


def _restart(console: LaneConsole, lane: Lane) -> None:
    """重启这条线的控制台；线上还有运行没结束时不动。"""
    if console.healthy() and console.unfinished_runs():
        raise CardServiceError(
            f"{lane.name} 上还有运行没结束，控制台不能重启。等它们结束（exam wait）再来"
        )
    try:
        if console.healthy():
            console.stop()
        console.start()
        ready = console.wait_ready()
    except ConsoleUnavailableError as error:
        raise CardServiceError(
            f"重启 {lane.name} 的控制台失败：{error}；服务已经停掉，插件没有改"
        ) from error
    if not ready:
        raise CardServiceError(f"{lane.name} 的控制台重启后没有就绪；服务已经停掉，插件没有改")


def start(spec: ExamSpec, pin: dict[str, Any], card: str) -> ServiceState:
    """起一个只带 ``pin`` 这张卡的经验服务，把“报错以后才送卡”那条线的插件接到它上面。"""
    lane, console = _requires_lane(spec)
    current = load(spec)
    if current is not None and alive(current):
        raise CardServiceError(
            f"已经有一个服务在运行（带着 {current.card}，进程 {current.pid}）。先用 stop 停掉它"
        )
    if console.healthy() and console.unfinished_runs():
        raise CardServiceError(
            f"{lane.name} 上还有运行没结束，控制台不能重启。等它们结束（exam wait）再来"
        )
    root = service_dir(spec) / "runtime"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    with (root / "serve-dev.log").open("wb") as log:
        process = spawn_service(spec.replay.python, root, [pin], SERVICE_ID, stdout=log)
    try:
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        endpoint = root / "endpoint.json"
        while not endpoint.is_file():
            if process.poll() is not None:
                raise CardServiceError(
                    "经验服务（只带这一张卡的）启动后就退出了：" + _log_tail(root)
                )
            if time.monotonic() > deadline:
                raise CardServiceError(
                    f"经验服务（只带这一张卡的）{START_TIMEOUT_SECONDS:.0f} 秒内没有起来："
                    + _log_tail(root)
                )
            time.sleep(0.2)
    except CardServiceError:
        _terminate(process)
        shutil.rmtree(root, ignore_errors=True)
        raise
    state = ServiceState(
        pid=process.pid,
        root=str(root),
        endpoint=str(endpoint),
        lane=lane.name,
        card=card,
        previous_endpoint=lane.endpoint(),
    )
    state_path(spec).parent.mkdir(parents=True, exist_ok=True)
    # 先把情况记下来再改插件：改了以后出任何错，stop 都知道要改回哪里
    _save(spec, state)
    try:
        lane.set_endpoint(state.endpoint)
        _restart(console, lane)
    except CardServiceError as error:
        # 接到一半失败了：服务停掉，插件改回去，控制台尽量再重启一次
        _terminate(process)
        lane.set_endpoint(state.previous_endpoint)
        said = f"{error}；服务已经停掉，插件配置已经改回原来的接法"
        try:
            _restart(console, lane)
        except CardServiceError:
            said += f"，但 {lane.name} 的控制台没能重启：再运行一次 stop，或者运行一次 prepare"
        raise CardServiceError(said) from error
    return state


def stop(spec: ExamSpec) -> str:
    """停掉服务，把插件改回原来的接法，重启控制台，删掉服务的目录。返回一句话的说明。"""
    state = load(spec)
    if state is None:
        return "没有记着正在运行的服务，不用停"
    lane, console = _requires_lane(spec)
    said = ""
    if alive(state):
        try:
            os.kill(state.pid, signal.SIGTERM)
        except OSError as error:
            raise CardServiceError(f"停不掉服务（进程 {state.pid}）：{error}") from error
        deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
        while alive(state) and time.monotonic() < deadline:
            time.sleep(0.2)
        if alive(state):
            try:
                os.kill(state.pid, signal.SIGKILL)
            except OSError as error:
                raise CardServiceError(f"服务（进程 {state.pid}）停不掉：{error}") from error
        said = f"服务（进程 {state.pid}，带着 {state.card}）已停"
    else:
        said = f"记着的服务（进程 {state.pid}）已经不在了"
    if lane.endpoint() == state.endpoint:
        lane.set_endpoint(state.previous_endpoint)
        said += "；插件已经改回原来的接法"
    try:
        _restart(console, lane)
        said += f"；{lane.name} 的控制台已重启"
    except CardServiceError as error:
        state_path(spec).unlink(missing_ok=True)
        raise CardServiceError(
            f"{error}。服务的记录已经清掉，这条线要重启控制台才回到原来的接法"
        ) from error
    shutil.rmtree(service_dir(spec), ignore_errors=True)
    return said


def _save(spec: ExamSpec, state: ServiceState) -> None:
    state_path(spec).write_text(
        json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=STOP_TIMEOUT_SECONDS)


def _log_tail(root: Path) -> str:
    log = root / "serve-dev.log"
    if not log.is_file():
        return "（没有留下日志）"
    return " ".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:])[-600:]
