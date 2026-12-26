# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""节点开始的固定提示有没有送到代理手里。

考场里的卡是放在固定提示里、在节点开始时送给代理的。提示不会存进会话记录，所以要从两处看：

1. 召回插件对这次会话的记录（向控制台的接口问）。它记下了每次推送放在哪里、带没带固定提示，
   最准；但只存在控制台的内存里，控制台重启后就没了。
2. 控制台的访问日志。助手每调完一次工具就向控制台报到一次，不带提示的应答只有一百多字节，
   带了提示的有几千字节。一条考场线一次只跑一个运行，所以运行期间这条线上出现过的带提示的
   应答，就是送给这次运行的。
"""

from __future__ import annotations

import datetime
import re
from datetime import timedelta
from typing import Any

# 召回插件把“节点开始时插入的固定提示”记在 ``where`` 一栏的值
NODE_START_PUSH = "node_start"
# 召回插件把“一步失败以后紧跟着插入的卡”记在 ``where`` 一栏的值
STEP_PUSH = "step"
# 不带提示的应答约 160 字节，带提示的几千字节；超过这个大小就认为是带了提示
NOTE_RESPONSE_MIN_BYTES = 1000
# 访问日志里助手向召回插件报到的那一行：时间、状态码、应答大小
_HOOK_REQUEST = re.compile(
    r'\[(?P<time>[^\]]+)\]\s+"POST /plugins/crowdmemory/after-tool[^\"]*"\s+'
    r"(?P<status>\d{3})\s+(?P<size>\d+)"
)


def delivered_in_view(view: dict[str, Any]) -> bool | None:
    """从召回插件对一次会话的记录里看：节点开始时插入的内容里有没有固定提示。"""
    pushes = view.get("pushes")
    if not isinstance(pushes, list):
        return None
    return any(
        isinstance(item, dict)
        and item.get("where") == NODE_START_PUSH
        and bool(item.get("fixed_note"))
        for item in pushes
    )


def recalled_in_view(view: dict[str, Any]) -> bool | None:
    """从召回插件对一次会话的记录里看：报错以后有没有卡被插进来（节点开始时的固定提示不算）。"""
    pushes = view.get("pushes")
    if not isinstance(pushes, list):
        return None
    return any(
        isinstance(item, dict)
        and item.get("where") == STEP_PUSH
        and (bool(item.get("records")) or bool(item.get("cards")))
        for item in pushes
    )


def delivered_in_log(log: str, started: str, finished: str | None) -> bool | None:
    """从控制台的访问日志里看：``started`` 到 ``finished`` 这段时间里有没有带提示的应答。

    两个时间都是控制台记下的时刻（ISO 格式）。这段时间里一条报到都没有时返回 None。
    """
    window = _window(started, finished)
    if window is None:
        return None
    seen = False
    for match in _HOOK_REQUEST.finditer(log):
        at = _logged_time(match.group("time"))
        if at is None or not (window[0] <= at <= window[1]):
            continue
        seen = True
        if int(match.group("status")) < 400 and int(match.group("size")) >= NOTE_RESPONSE_MIN_BYTES:
            return True
    return False if seen else None


def _window(
    started: str, finished: str | None
) -> tuple[datetime.datetime, datetime.datetime] | None:
    """一次运行的起止时刻，各取到整秒：日志按秒记，运行开始那一秒里的报到也算这次运行的。"""
    try:
        start = datetime.datetime.fromisoformat(started)
        end = datetime.datetime.fromisoformat(finished or started)
    except ValueError:
        return None
    if end < start:
        return None
    whole = timedelta(seconds=1)
    return start.replace(microsecond=0), (end + whole).replace(microsecond=0)


def _logged_time(text: str) -> datetime.datetime | None:
    """访问日志里的时刻，写成 ``23/Dec/2026:05:29:53 +0000``。"""
    try:
        return datetime.datetime.strptime(text, "%d/%b/%Y:%H:%M:%S %z")
    except ValueError:
        return None
