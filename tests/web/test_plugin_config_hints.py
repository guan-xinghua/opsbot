"""插件配置接口：把插件类提供的配置项说明（``config_hints``）随配置一起给设置页。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from workflow_controller.plugin.base import Plugin
from workflow_controller.web.routes.plugins_routes import router

from tests.crowdmemory.conftest import make_plugin


class _Described:
    """A stand-in plugin class that explains its settings."""

    @classmethod
    def config_hints(cls) -> dict[str, str]:
        return {
            "endpoint": "去哪儿找服务",
            "inject": "要不要注入",
            "": "空白说明不显示",
            3: "数字键也转成文字",
        }


class _Plain(Plugin):
    """A stand-in plugin class without hints."""

    def uninstall(self) -> None:
        return None


class _Broken:
    """A stand-in plugin class whose hints raise."""

    @classmethod
    def config_hints(cls) -> dict[str, str]:
        raise RuntimeError("boom")


def _client(classes: dict[str, type], *, with_orchestrator: bool = True) -> TestClient:
    """A console app whose plugin discovery returns one entry per ``(name, class)``."""
    app = FastAPI()
    fields = {"endpoint": "", "inject": True, "timeout_seconds": 2.0}
    app.state.api = SimpleNamespace(
        plugin=SimpleNamespace(read_config=lambda name: {"name": name, "fields": dict(fields)})
    )
    if with_orchestrator:
        app.state.orchestrator = SimpleNamespace(
            discover_plugins=lambda: [
                (SimpleNamespace(name=name), None, plugin_cls)
                for name, plugin_cls in classes.items()
            ]
        )
    app.include_router(router, prefix="/api/v1")
    return TestClient(app)


def test_hints_travel_with_the_config_as_text_under_their_keys() -> None:
    response = _client({"described": _Described}).get("/api/v1/plugins/described/config")

    assert response.status_code == 200
    body = response.json()
    assert body["fields"] == {"endpoint": "", "inject": True, "timeout_seconds": 2.0}
    assert body["hints"] == {
        "endpoint": "去哪儿找服务",
        "inject": "要不要注入",
        "3": "数字键也转成文字",
    }


def test_a_plugin_without_hints_an_unknown_one_or_an_app_without_an_orchestrator_gets_an_empty_table() -> (
    None
):
    for classes, with_orchestrator in (
        ({"plain": _Plain}, True),
        ({"described": _Described}, False),
        ({"broken": _Broken}, True),
    ):
        body = (
            _client(classes, with_orchestrator=with_orchestrator)
            .get(f"/api/v1/plugins/{next(iter(classes))}/config")
            .json()
        )
        assert body["hints"] == {}


def test_the_crowdmemory_plugin_explains_every_one_of_its_settings() -> None:
    plugin = make_plugin({})
    assert plugin.config_hints() == {
        "endpoint": "记忆服务（Runtime）的 endpoint.json 路径，也可以填它所在的目录；留空则不接入，插件空转。",
        "project": "会话归属的项目，要与卡片适用范围里的 project 一致；卡片按项目隔离。",
        "inject": "命中经验卡时是否注入给 worker。false 是对照组：只上报失败与结局，不推送卡片。",
        "timeout_seconds": "单次调用记忆服务的超时（秒）；超时按这次没有召回处理，不影响会话。",
    }
