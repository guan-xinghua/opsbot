# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://opensource.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""插件配置的说明与检查：设置页上每个配置项下面的一句话说明和“测试连接”。

内核的插件配置接口只读写键值；这两项是控制台的增量面，由插件类提供
（``config_hints``、``check_config``）。插件类按发现面取：发现函数由组合根在装配时
交进来，路由模块不碰 ``app.state``。
"""

from __future__ import annotations

import inspect
import logging
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)


def build_router(discover: Callable[[], list[tuple[Any, Any, type]]] | None) -> APIRouter:
    """说明与检查两条路由；``discover`` 是内核的插件发现（``(配置, 路径, 插件类)`` 列表）。

    没有发现函数（内核还没装配、或只装了部分）时，说明一律为空、检查一律 404。
    """
    router = APIRouter()

    def plugin_class(name: str) -> Any:
        """发现面里该名字的插件类；没发现该插件时为 None。"""
        if not callable(discover):
            return None
        try:
            found = discover()
        except Exception:
            log.warning(
                "plugin discovery raised; showing no settings for '%s'", name, exc_info=True
            )
            return None
        for cfg, _cfg_path, plugin_cls in found:
            if getattr(cfg, "name", None) == name:
                return plugin_cls
        return None

    def config_hints(name: str) -> dict[str, str]:
        """插件类为它的配置项提供的说明，给设置页显示；没有则给空表。"""
        hints = getattr(plugin_class(name), "config_hints", None)
        if not callable(hints):
            return {}
        try:
            value = hints()
        except Exception:
            log.warning("plugin '%s' config_hints() raised; showing no hints", name, exc_info=True)
            return {}
        if not isinstance(value, dict):
            return {}
        return {
            str(key): str(text)
            for key, text in value.items()
            if str(key).strip() and str(text).strip()
        }

    def has_check(name: str) -> bool:
        """插件类是否提供配置检查，设置页据此显示“测试连接”。"""
        return callable(getattr(plugin_class(name), "check_config", None))

    @router.get("/plugins/{name}/settings")
    async def get_plugin_settings(name: str) -> dict[str, Any]:
        return {"name": name, "hints": config_hints(name), "checkable": has_check(name)}

    @router.post("/plugins/{name}/check")
    async def check_plugin_config(name: str, body: dict[str, Any]) -> dict[str, Any]:
        """用设置页里当前的值检查插件配置（不保存）：调插件类的 ``check_config``，回逐项结果。"""
        check = getattr(plugin_class(name), "check_config", None)
        if not callable(check):
            raise HTTPException(status_code=404, detail="该插件没有配置检查")
        try:
            result = check(body.get("fields") or {})
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            # 检查本身出错也要给设置页一个能显示的结论，而不是 500
            log.warning("plugin '%s' check_config() raised", name, exc_info=True)
            result = {
                "ok": False,
                "lines": [{"label": "检查", "ok": False, "text": f"检查没有完成：{exc}"}],
            }
        lines = result.get("lines") if isinstance(result, dict) else None
        if not isinstance(lines, list):
            result = {
                "ok": False,
                "lines": [{"label": "检查", "ok": False, "text": "插件没有返回检查结果"}],
            }
            lines = result["lines"]
        return {
            "ok": bool(result.get("ok")),
            "lines": [
                {
                    "label": str(line.get("label", "")),
                    "ok": bool(line.get("ok")),
                    "text": str(line.get("text", "")),
                }
                for line in lines
                if isinstance(line, dict)
            ],
        }

    return router
