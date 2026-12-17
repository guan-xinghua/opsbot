"""节点收尾问模型的公共部分：模型客户端、哪些开着的坑交给它判断。"""

from __future__ import annotations

import json
import urllib.request

import pytest

from workflow_controller.plugins.crowdmemory.notes import NoteTaker
from workflow_controller.plugins.crowdmemory.summary import SummaryClient, cut, open_pits, unroot
from workflow_controller.plugins.crowdmemory.tools import ToolObservation

ROOT = "/work/op"
WHERE = "worker op-develop，节点 aclnn-impl"
MISSING_MODULE = "ModuleNotFoundError: No module named 'numpy'"
INSTALL = 'pip install "numpy>=1.19,<2.0"'


def _bash(call_ref: str, command: str, *, ok: bool, error: str | None = None) -> ToolObservation:
    return ToolObservation(
        call_ref=call_ref,
        tool="bash",
        ok=ok,
        source="main",
        iteration=1,
        command=command,
        error_tail=error if not ok else None,
    )


def _edit(
    call_ref: str,
    path: str = "/work/op/setup.sh",
    *,
    old: str | None = None,
    new: str | None = None,
):
    return ToolObservation(
        call_ref=call_ref,
        tool="edit",
        ok=True,
        source="main",
        iteration=1,
        path=path,
        edit_old=old,
        edit_new=new,
    )


def _bypassed() -> NoteTaker:
    """真实命令失败，之后执行了别的命令、改了文件：失败的那一步没有再原样重跑。"""
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(_bash("f", "python3 -m ttk info", ok=False, error=f"Traceback …\n{MISSING_MODULE}"))
    taker.feed(_bash("i", INSTALL, ok=True))
    taker.feed(_edit("e", old="#include <cstdio>", new="#include <cstring>"))
    return taker


def test_a_pit_walked_around_without_a_rerun_is_open_to_be_judged() -> None:
    (pit,) = open_pits(_bypassed())

    assert pit.failure.call_ref == "f"
    assert [item.call_ref for item in pit.after] == ["i", "e"]
    assert [item.call_ref for item in pit.commands] == ["i"]
    assert pit.command_count == 1


def test_a_pit_closed_by_a_passing_rerun_is_not_judged_again() -> None:
    taker = _bypassed()
    taker.feed(_bash("r", "python3 -m ttk info", ok=True))

    assert open_pits(taker) == []


def test_a_read_only_failure_followed_by_a_change_opens_nothing_to_be_judged() -> None:
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(_bash("f", "ls missing", ok=False, error="ls: cannot access 'missing'"))
    taker.feed(_edit("e"))

    assert open_pits(taker) == []


def test_a_failure_the_worker_did_nothing_about_is_not_worth_judging() -> None:
    taker = NoteTaker(where=WHERE, root=ROOT)
    taker.feed(_bash("f", "python3 -m ttk info", ok=False, error=MISSING_MODULE))
    # 光看不算绕过去
    taker.feed(_bash("l", "ls -la", ok=True))

    assert len(taker.pits) == 1
    assert open_pits(taker) == []


def test_a_command_that_failed_again_is_part_of_what_the_worker_tried() -> None:
    taker = _bypassed()
    taker.feed(_bash("f2", "python3 other.py", ok=False, error="ValueError: bad"))

    (first, second) = taker.pits.values()

    assert [item.call_ref for item in first.after] == ["i", "e", "f2"]
    assert second.after == []


def test_cut_and_unroot_write_the_worker_s_text_for_a_card() -> None:
    assert cut("  abc  ", 10) == "abc"
    assert cut("abcdef", 4) == "abc…"
    assert cut(None, 4) == ""
    assert unroot("cd /work/op/src && make", "/work/op/") == "cd src && make"
    # Windows 的盘符留在前面：只有目录部分被去掉
    assert unroot("cd C:\\work\\op\\src", "/work/op") == "cd C:src"


class _Response:
    """客户端读到的一份 chat/completions 回答。"""

    def __init__(self) -> None:
        self._raw = json.dumps({"choices": [{"message": {"content": "好的"}}]}).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _capture_requests(monkeypatch: pytest.MonkeyPatch) -> list[urllib.request.Request]:
    """每个请求都用同一份回答应付：请求留下来，不发出去。"""
    requests: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, *, timeout: float) -> _Response:
        requests.append(request)
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return requests


def test_the_client_posts_the_messages_as_a_chat_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = _capture_requests(monkeypatch)
    messages = [{"role": "user", "content": "在吗"}]

    with_token = SummaryClient(
        "https://model.invalid/v1", "summary-model", "t0k3n", timeout=5
    ).complete(messages)
    without_token = SummaryClient("https://model.invalid/v1", "summary-model").complete(messages)

    assert (with_token, without_token) == ("好的", "好的")
    first, second = requests
    assert first.full_url == "https://model.invalid/v1/chat/completions"
    assert first.get_method() == "POST"
    assert first.get_header("Authorization") == "Bearer t0k3n"
    assert json.loads(first.data) == {"model": "summary-model", "messages": messages}
    assert second.get_header("Authorization") is None


def test_the_client_sends_the_extra_headers_the_gateway_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = _capture_requests(monkeypatch)
    messages = [{"role": "user", "content": "在吗"}]

    SummaryClient(
        "https://model.invalid/v1", "summary-model", "t0k3n", headers={"x-api-vkey": "v-k3y"}
    ).complete(messages)

    request = requests[0]
    assert request.get_header("Authorization") == "Bearer t0k3n"
    assert request.get_header("X-api-vkey") == "v-k3y"


def test_the_client_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CROWDMEMORY_MODEL_ENDPOINT", "http://model.invalid/v1/chat/completions")
    monkeypatch.setenv("CROWDMEMORY_MODEL_NAME", "summary-model")
    monkeypatch.setenv("CROWDMEMORY_MODEL_TOKEN", " t0k3n ")
    requests = _capture_requests(monkeypatch)

    SummaryClient.from_env().complete([{"role": "user", "content": "在吗"}])

    (request,) = requests
    # 已经写到路由的地址原样使用
    assert request.full_url == "http://model.invalid/v1/chat/completions"
    assert request.get_header("Authorization") == "Bearer t0k3n"
    assert json.loads(request.data)["model"] == "summary-model"
    monkeypatch.delenv("CROWDMEMORY_MODEL_NAME")
    with pytest.raises(ValueError):
        SummaryClient.from_env()
