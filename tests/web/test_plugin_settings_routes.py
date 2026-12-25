"""插件配置项的说明与检查（``config_hints``、``check_config``）：控制台自有路由，插件类取自组合根交进来的发现函数。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from workflow_controller.plugin.base import Plugin
from workflow_controller.web.plugin_settings import build_router

from tests.crowdmemory.conftest import make_plugin

FIELDS = {"endpoint": "", "inject": True, "timeout_seconds": 2.0}


class _Described:
    """A stand-in plugin class that explains its settings and can check them."""

    @classmethod
    def config_hints(cls) -> dict[str, object]:
        return {
            "endpoint": "去哪儿找服务",
            "inject": "要不要注入",
            "": "空白键不显示",
            3: "数字键也转成文字",
        }

    @classmethod
    async def check_config(cls, fields: dict[str, object]) -> dict[str, object]:
        return {
            "ok": fields.get("inject") is True,
            "lines": [
                {"label": "服务", "ok": True, "text": f"连上了 {fields.get('endpoint')}"},
                {"label": "注入", "ok": fields.get("inject") is True, "text": 7},
                "不是一行",
            ],
        }


class _Plain(Plugin):
    """A stand-in plugin class with neither hints nor a check."""

    def uninstall(self) -> None:
        return None


class _Broken:
    """Stand-in plugin classes whose hints or check fail."""

    @classmethod
    def config_hints(cls) -> dict[str, str]:
        raise RuntimeError("boom")

    @classmethod
    async def check_config(cls, fields: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("boom")


class _SyncCheck:
    """A stand-in plugin class whose check is a plain function."""

    @staticmethod
    def check_config(fields: dict[str, object]) -> dict[str, object]:
        return {"ok": True, "lines": [{"label": "服务", "ok": True, "text": "同步检查也行"}]}


class _Garbage:
    """A stand-in plugin class whose check returns nothing usable."""

    @classmethod
    async def check_config(cls, fields: dict[str, object]) -> object:
        return "all good"


FIELDS_OF = FIELDS


def _client(classes: dict[str, type], *, with_discovery: bool = True) -> TestClient:
    """A console app whose plugin discovery returns one entry per ``(name, class)``.

    The kernel's config route is stood in for: it answers with the fields only (the kernel
    knows nothing of hints or checks), so that the tests see the two faces apart.
    """
    app = FastAPI()
    if with_discovery:
        discover = lambda: [  # noqa: E731 - test stand-in
            (SimpleNamespace(name=name), None, plugin_cls) for name, plugin_cls in classes.items()
        ]
    else:
        discover = None
    app.include_router(build_router(discover), prefix="/api/v1")

    @app.get("/api/v1/plugins/{name}/config")
    async def config(name: str) -> dict:
        return {"name": name, "fields": dict(FIELDS_OF)}

    return TestClient(app)


def test_hints_are_given_as_text_under_their_keys() -> None:
    response = _client({"described": _Described}).get("/api/v1/plugins/described/settings")

    assert response.status_code == 200
    # only the explanations and the check flag: the values themselves are the kernel's face
    assert response.json() == {
        "name": "described",
        "hints": {
            "endpoint": "去哪儿找服务",
            "inject": "要不要注入",
            "3": "数字键也转成文字",
        },
        "checkable": True,
    }


def test_a_plugin_without_hints_an_unknown_one_or_an_app_without_discovery_gets_an_empty_table() -> (
    None
):
    for classes, with_discovery, name, checkable in (
        ({"plain": _Plain}, True, "plain", False),
        ({"described": _Described}, False, "described", False),
        ({"broken": _Broken}, True, "broken", True),
        ({"described": _Described}, True, "never-heard-of", False),
    ):
        body = _client(classes, with_discovery=with_discovery).get(
            f"/api/v1/plugins/{name}/settings"
        )
        assert body.status_code == 200
        assert body.json() == {"name": name, "hints": {}, "checkable": checkable}


def test_a_discovery_that_raises_is_an_empty_table_not_a_500(caplog) -> None:
    def broken() -> list:
        raise RuntimeError("discovery fell over")

    app = FastAPI()
    app.include_router(build_router(broken), prefix="/api/v1")
    with caplog.at_level("WARNING"):
        response = TestClient(app).get("/api/v1/plugins/described/settings")

    assert response.status_code == 200
    assert response.json() == {"name": "described", "hints": {}, "checkable": False}
    assert "plugin discovery raised" in caplog.text


def test_checkable_is_false_for_a_plugin_that_cannot_be_checked() -> None:
    assert (
        _client({"plain": _Plain}).get("/api/v1/plugins/plain/settings").json()["checkable"]
        is False
    )


def test_the_check_returns_the_plugin_s_verdict_with_every_line_normalized() -> None:
    response = _client({"described": _Described}).post(
        "/api/v1/plugins/described/check",
        json={"fields": {"endpoint": "/tmp/e.json", "inject": True}},
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "lines": [
            {"label": "服务", "ok": True, "text": "连上了 /tmp/e.json"},
            {"label": "注入", "ok": True, "text": "7"},
        ],
    }


def test_the_check_runs_with_the_fields_as_typed_without_saving_them() -> None:
    client = _client({"described": _Described, "sync": _SyncCheck})
    injected_false = client.post(
        "/api/v1/plugins/described/check", json={"fields": {"inject": False}}
    ).json()
    assert injected_false["ok"] is False
    assert injected_false["lines"][1]["ok"] is False
    # nothing was written: the kernel's write_config is not even wired into this app
    assert client.get("/api/v1/plugins/described/config").json()["fields"] == FIELDS
    assert client.post("/api/v1/plugins/sync/check", json={}).json() == {
        "ok": True,
        "lines": [{"label": "服务", "ok": True, "text": "同步检查也行"}],
    }


def test_a_check_that_fails_or_returns_nothing_usable_still_gets_a_shown_conclusion() -> None:
    broken = _client({"broken": _Broken}).post("/api/v1/plugins/broken/check", json={"fields": {}})
    assert broken.status_code == 200
    assert broken.json() == {
        "ok": False,
        "lines": [{"label": "检查", "ok": False, "text": "检查没有完成：boom"}],
    }

    garbage = _client({"garbage": _Garbage}).post(
        "/api/v1/plugins/garbage/check", json={"fields": {}}
    )
    assert garbage.json() == {
        "ok": False,
        "lines": [{"label": "检查", "ok": False, "text": "插件没有返回检查结果"}],
    }


def test_a_plugin_without_a_check_or_an_app_without_discovery_is_a_404() -> None:
    assert (
        _client({"plain": _Plain}).post("/api/v1/plugins/plain/check", json={}).status_code == 404
    )
    no_discovery = _client({"described": _Described}, with_discovery=False)
    assert no_discovery.post("/api/v1/plugins/described/check", json={}).status_code == 404


def test_the_crowdmemory_plugin_explains_and_checks_its_own_settings() -> None:
    plugin = make_plugin({})
    assert plugin.config_hints() == {
        "endpoint": "记忆服务（Runtime）的 endpoint.json 路径，也可以填它所在的目录；留空则不接入，插件空转。",
        "project": "会话归属的项目，要与卡片适用范围里的 project 一致；卡片按项目隔离。",
        "inject": "命中经验卡时是否注入给 worker。false 是对照组：只上报失败与结局，不推送卡片。",
        "recall_mode": (
            "召回方式，三选一。normal：按正常的扣留机制处理（试推的卡掷硬币）。all：跳过扣留、全部下发——"
            "graph 运行的会话开始时，在它的目录里放一个标记文件（always_push_marker），记忆服务据此对这次运行"
            "的会话不扣留；记忆服务本机配置的 withhold.none_if_file 要写同一个文件名。每次推送几张、多少字符"
            "仍由记忆服务的配置定。none：跳过扣留、全部不下发，就是对照组（只上报失败与结局，不推送卡片），"
            "与 inject 为 false 相同。改了只对此后新开的会话生效。"
        ),
        "always_push_marker": (
            "召回方式为 all 时放在运行目录里的标记文件名（不带目录）；要和记忆服务本机配置 "
            "withhold.none_if_file 写的一致。"
        ),
        "timeout_seconds": "单次调用记忆服务的超时（秒）；超时按这次没有召回处理，不影响会话。",
        "write_notes": (
            "会话里出现“真实的命令失败 → 改了文件或执行了别的命令 → 同一条命令重跑通过”时，是否代写一条经验笔记"
            "（卡片草稿）交给记忆服务。只读命令的失败、agent 自己打印的退出码不算坑；只看不动手的命令也不算修法。"
            "改动只对此后新开的会话生效。"
        ),
        "node_start_push": (
            "graph 工作流的执行节点一开始，就按节点名向记忆服务要适用于这个节点的经验卡（环境配方、工具约束、"
            "规范），在第一条工具调用之后送到模型面前，每个节点只问一次。复核这个节点的会话也收同一批卡"
            "（它独立重跑时用同一个环境），其余仍不进记忆。卡片要在适用范围里用反引号列出适用节点。"
            "记忆服务那边要把 session_start 推送策略配成“必须命中符号”（否则每个节点都会被推前三张）；"
            "inject 为 false 时不推。"
        ),
        "node_start_notes_file": (
            "节点开始的固定提示：一个文本文件的路径。graph 工作流每个节点（执行者和复核）的第一条工具调用之后，"
            "把文件里的文字固定插入一次，不经过记忆服务、不会被试验扣留、不占卡片名额。"
            "用来放这台机器上的固定信息，例如工作流点名的技能在哪些目录。留空则不插入；inject 为 false 时也不插入。"
        ),
        "node_start_notes_by_tag": (
            "按节点给的固定提示：写成“节点标签: 文件路径”，YAML 或 JSON。节点的标签是子图名和去掉分支号的节点名"
            "（kernel-impl:branch-1-run-20pct 的标签是 kernel-impl 和 run-20pct）。节点的标签在这里出现时，"
            "读对应的文件，代替上面的 node_start_notes_file；没出现的节点仍读 node_start_notes_file。"
            "适合把一类节点的做法只发给这类节点。"
        ),
        "dimension_sources": (
            "任务维度：从运行目录（graph 运行的工作目录）的文件里读出这次任务的维度值（哪个算子、哪些范式、"
            "哪代 NPU），在会话开始时报给记忆服务；写了适用范围的卡只在维度值对得上时才推。填 YAML，每项"
            "“维度名: {file: 相对运行目录的路径, path: 文件里的字段路径}”：标量给字符串，列表给字符串数组；"
            "文件是模型写的、字段名不固定时，path 可以列几个候选，按顺序取第一个读得到的。"
            "记忆服务的 profile 必须声明这些维度，否则会话开始会被拒。留空则不报。"
        ),
        "write_summary": "节点收尾时判断仍然开着的坑（换了做法绕过去、没有原样重跑通过）后来解决了没有：规则先找候选，模型判断，程序核对模型引用的证据。按结论写成建议卡（类型 pitfall，不带修法），每个节点最多 3 条。只对干活的会话生效，write_notes 为 false 时不做。",
        "review_failures": "默认关闭。打开后，找失败时把模型判断打开：规则认出的每一条失败都问模型是不是需要助手处理的问题（例如命令运行就是为了看它会不会报错，报错正是它要的答案）。模型两次都说不需要处理、并且引用的输出原文核对无误，才不算失败；模型没有回答或说法不一的仍算失败。每条失败问两次，worker 要等模型回答（最多 45 秒）。只查看的命令（例如 ls、grep）报的错不问模型，照旧算坑。模型的地址、名字、令牌与关坑判断共用。在四个算子的 348 条记录上试过：去掉了 38 条误判中的 12 条，同时也去掉了 231 条真失败中的 5 条，每条失败多等 4 秒左右。",
        "summary_endpoint": "模型判断用的模型地址（OpenAI 兼容的 chat/completions）。留空则用 summary_provider 指定的模型服务的地址；都没有则不做模型判断。",
        "summary_model": "模型判断用的模型名。",
        "summary_token_file": "关坑判断用的模型令牌文件（绝对路径，只属于本用户、权限 0600，一行令牌）。留空则用 summary_provider 指定的模型服务的令牌；都没有则不带令牌。令牌不进设置、不进日志。",
        "summary_provider": "关坑判断直接沿用 worker 用的 opencode 模型服务：填 opencode 配置里 provider 的名字（如 cannbot）。地址、令牌和请求头都从那里读，不用再填 summary_endpoint 和 summary_token_file。",
        "history_event_logs": (
            "运行页“经验回流”里“此前 N 次运行”的对照，默认只读这个控制台自己以前的运行。几个控制台并行跑、"
            "共用同一个记忆服务时，把它们的事件库路径写在这里（console/.workflow-controller/events.db，"
            "每行一个，或用逗号隔开），对照会把它们都算上；几个控制台共用一份设置时把它们全列上即可，"
            "自己的那份会自动跳过。只读，不写那些文件；读不了的会在页面上说明。"
        ),
    }
    # the same lookups the routes perform, on the real plugin class through real discovery
    client = _client({"crowdmemory": type(plugin)})
    settings = client.get("/api/v1/plugins/crowdmemory/settings").json()
    assert settings["checkable"] is True
    assert settings["hints"] == plugin.config_hints()
    checked = client.post("/api/v1/plugins/crowdmemory/check", json={"fields": {}}).json()
    assert checked["ok"] is False
    assert checked["lines"][0]["label"] == "project"
    assert checked["lines"][-1]["text"] == "未填写：插件不会接入记忆服务"
    assert asyncio.iscoroutinefunction(type(plugin).check_config)
