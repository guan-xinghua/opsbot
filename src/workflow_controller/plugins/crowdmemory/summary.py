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

"""节点收尾时问模型的公共部分：模型客户端、模型总结出的笔记、哪些坑交给模型。只用标准库，在线插件和离线回放
调用的是同一份。

节点结束时 ``closing.py`` 逐个判断仍然开着的坑后来解决了没有，再按结论写成建议卡（类型 pitfall，不带修法）。
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from .notes import NoteTaker, Pit

ENV_ENDPOINT = "CROWDMEMORY_MODEL_ENDPOINT"
ENV_MODEL = "CROWDMEMORY_MODEL_NAME"
ENV_TOKEN = "CROWDMEMORY_MODEL_TOKEN"
CHAT_COMPLETIONS_PATH = "/chat/completions"
# 中心的 MC1-CAUSAL-001：断定因果的词，没有重放或对照证据就整张否决。带这些词的话不写进卡片
CAUSAL_WORDS = re.compile(r"\b(?:caused|proved|proven|causes)\b|导致|证明|根因是", re.IGNORECASE)


@dataclass(frozen=True)
class SummaryNote:
    """一篇节点收尾时按关坑结论写出的建议卡：笔记 payload、它锚定的失败、它引用的动作。"""

    payload: dict[str, Any]
    title: str
    failure_ref: str
    recovery_refs: tuple[str, ...]


class SummaryClient:
    """OpenAI 兼容的 chat/completions 客户端（urllib，同步）。

    ``endpoint`` 是接口的根地址（如 ``https://host/v1``），也可以直接给 chat/completions 的完整地址。
    给了 ``transport`` 就不发网络请求：它收到请求体，返回模型的输出。
    """

    def __init__(
        self,
        endpoint: str,
        model: str,
        token: str = "",
        *,
        timeout: float = 60.0,
        transport: Callable[[dict], str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.endpoint = endpoint.strip().rstrip("/")
        self.model = model
        self.timeout = timeout
        # 请求头里可能带着凭证：和令牌一样不设公开属性
        self._headers = {str(name): str(value) for name, value in (headers or {}).items()}
        # 令牌不设公开属性：它只该进请求头，不该被连带打印出去
        self._token = token.strip()
        self._transport = transport

    @classmethod
    def from_env(cls) -> SummaryClient:
        """按环境变量 CROWDMEMORY_MODEL_ENDPOINT / CROWDMEMORY_MODEL_NAME / CROWDMEMORY_MODEL_TOKEN 建客户端。

        地址和模型名缺任何一项都抛 ``ValueError``：没有它们，每一次调用都只会失败。
        """
        endpoint = os.environ.get(ENV_ENDPOINT, "").strip()
        model = os.environ.get(ENV_MODEL, "").strip()
        if not endpoint or not model:
            raise ValueError(f"没有设置 {ENV_ENDPOINT} 和 {ENV_MODEL}")
        return cls(endpoint, model, os.environ.get(ENV_TOKEN, ""))

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        timeout: float | None = None,
        temperature: float | None = None,
    ) -> str:
        """模型对 ``messages`` 的回答，最多等 ``timeout`` 秒（不给就是 ``self.timeout``）；``temperature`` 是这次
        回答的随机程度（不给就用服务的默认值）；注入了 ``transport`` 时，是它对请求体的回答。"""
        body = {"model": self.model, "messages": messages}
        if temperature is not None:
            body["temperature"] = temperature
        if self._transport is not None:
            return self._transport(body)
        return self._post(body, timeout or self.timeout)

    def _post(self, body: dict[str, Any], timeout: float) -> str:
        """发一次 chat/completions 请求，返回第一个选项的正文；服务器的回答不是这个形状就抛异常。"""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        headers.update(self._headers)
        url = (
            self.endpoint
            if self.endpoint.endswith(CHAT_COMPLETIONS_PATH)
            else self.endpoint + CHAT_COMPLETIONS_PATH
        )
        request = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer = json.loads(response.read())
        choices = answer.get("choices") if isinstance(answer, dict) else None
        message = choices[0].get("message") if isinstance(choices, list) and choices else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise ValueError("模型回复里没有正文")
        return content


def open_pits(taker: NoteTaker) -> list[Pit]:
    """会话结束时仍然开着的坑里，值得判断解决了没有的：失败之后有过成功的写文件或真实命令。"""
    return [pit for pit in taker.pits.values() if pit.writes or pit.commands]


def cut(text: str | None, limit: int) -> str:
    """``text`` 去掉首尾空白后截到 ``limit`` 个字符以内，截过的地方用省略号标出。"""
    shown = (text or "").strip()
    return shown if len(shown) <= limit else shown[: limit - 1].rstrip() + "…"


def unroot(text: str, root: str) -> str:
    """``text`` 里 worker 目录下的文件改写成相对路径，与 ``relative_path`` 写单个路径的规则一致。"""
    root = root.replace("\\", "/").rstrip("/")
    if not root:
        return text
    # 目录本身和紧随其后的分隔符，写成 / 还是 \\ 都认：Windows 上的运行时两种都写
    under = re.escape(root).replace("/", "[/\\\\]") + "[/\\\\]"
    return re.sub(under, "", text)


__all__ = [
    "CAUSAL_WORDS",
    "SummaryClient",
    "SummaryNote",
    "cut",
    "open_pits",
    "unroot",
]
