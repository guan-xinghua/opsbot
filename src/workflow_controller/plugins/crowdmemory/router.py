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

"""The plugin's HTTP surface for the console: the recall status, one session's recall view, a run's backflow and
the cards over every run."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException

if TYPE_CHECKING:
    from collections.abc import Callable

    from .plugin import CrowdMemoryPlugin

PREFIX = "/api/v1/plugins/crowdmemory"


def build_router(resolve: Callable[[], CrowdMemoryPlugin | None]) -> APIRouter:
    """Three read-only endpoints; ``resolve`` yields the plugin instance that is live right now."""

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

    @router.get("/runs/{run_id}/backflow")
    async def run_backflow(run_id: str) -> dict[str, Any]:
        """What the memory did for one run and what the run gave back: highlights, cards, notes, timeline."""
        plugin = _loaded(resolve)
        # it reads two SQLite files and a few hundred JSON files: off the event loop
        view = await asyncio.to_thread(plugin.backflow_view, run_id)
        if view.get("error") == "run not found":
            raise HTTPException(status_code=404, detail=view["error"])
        if "error" in view:
            raise HTTPException(status_code=503, detail=view["error"])
        return view

    @router.get("/backflow/cards")
    async def every_run_cards(refresh: bool = False) -> dict[str, Any]:
        """The cards over every run: what each met, what its own pit cost with and without it, and its verdicts."""
        plugin = _loaded(resolve)
        # it reads every run of the event log: off the event loop
        view = await asyncio.to_thread(plugin.cards_view, refresh=refresh)
        if "error" in view:
            raise HTTPException(status_code=503, detail=view["error"])
        return view

    return router


def _loaded(resolve: Callable[[], CrowdMemoryPlugin | None]) -> CrowdMemoryPlugin:
    plugin = resolve()
    if plugin is None:
        raise HTTPException(status_code=404, detail="crowdmemory plugin is not loaded")
    return plugin
