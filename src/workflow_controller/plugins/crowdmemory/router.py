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

"""The plugin's HTTP surface for the console: the recall status and one session's recall view."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException

if TYPE_CHECKING:
    from collections.abc import Callable

    from .plugin import CrowdMemoryPlugin

PREFIX = "/api/v1/plugins/crowdmemory"


def build_router(resolve: Callable[[], CrowdMemoryPlugin | None]) -> APIRouter:
    """Two read-only endpoints; ``resolve`` yields the plugin instance that is live right now."""

    router = APIRouter(prefix=PREFIX, tags=["crowdmemory"])

    @router.get("/status")
    async def status() -> dict[str, Any]:
        """Settings, counters, whether the Runtime answers, and the sessions the plugin remembers."""
        plugin = _loaded(resolve)
        return {
            **plugin.config_view(),
            "runtime": await plugin.runtime_view(),
            "sessions": plugin.listing(),
        }

    @router.get("/sessions/{session_id}")
    async def session(session_id: str) -> dict[str, Any]:
        """What the plugin saw in one session: tool results, injections, errors."""
        plugin = _loaded(resolve)
        view = plugin.session_view(session_id)
        if view is None:
            raise HTTPException(
                status_code=404, detail="crowdmemory saw no tool activity for this session"
            )
        return view

    return router


def _loaded(resolve: Callable[[], CrowdMemoryPlugin | None]) -> CrowdMemoryPlugin:
    plugin = resolve()
    if plugin is None:
        raise HTTPException(status_code=404, detail="crowdmemory plugin is not loaded")
    return plugin
