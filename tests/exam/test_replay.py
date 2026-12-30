"""考场问经验服务“现在给不给卡”时，怎么读它的回答。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from workflow_controller.exam import replay
from workflow_controller.exam.cards import CANDIDATE_RECORD_REF as RECORD_REF
from workflow_controller.exam.replay import Answer, ReplayHost


class FakeClient:
    """按事件种类给固定回答的经验服务。"""

    def __init__(self, step_before: dict[str, Any]) -> None:
        self.step_before = step_before
        self.closed = False

    def envelope(self, kind: str, payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        return {"kind": kind, **payload}

    async def send(self, event: dict[str, Any]) -> SimpleNamespace:
        result = {"session_handle": "s1"} if event["kind"] == "session.start" else None
        if event["kind"] == "step.before":
            result = self.step_before
        return SimpleNamespace(ok=True, code=200, message="", result=result)

    async def close(self) -> None:
        self.closed = True


def host_with(*refs: str) -> ReplayHost:
    """一个只带着这些记录的重放服务（不真的起）。"""
    host = ReplayHost(Path("/nonexistent/python"), Path("/nonexistent/scratch"))
    host._refs = refs
    return host


def ask(ref: str, step_before: dict[str, Any]) -> Answer:
    """带一条记录，问一次。"""
    host = host_with(ref)
    client = FakeClient(step_before)
    call = SimpleNamespace(payload=lambda: {"tool": "bash", "output": "x"}, call_ref="c1", at=None)
    return asyncio.run(host._ask_one(client, 0, call))


def answer(refs: Any, outcome: str, withheld: Any = 0) -> dict[str, Any]:
    return {
        "inject": {"record_refs": refs, "text": "卡"},
        "recall": {"outcome": outcome, "withheld": withheld},
    }


def test_the_exam_card_is_pushed_when_the_service_lists_it() -> None:
    got = ask(RECORD_REF, answer([RECORD_REF], "pushed"))
    assert got.pushed and not got.withheld and got.said == "经验服务把这张卡送了出来"


def test_a_published_library_card_is_pushed_under_its_own_record_ref() -> None:
    ref = "rr_problem-8d405ce246bbef52bec78b2651eb74b7"
    got = ask(ref, answer([ref], "pushed"))
    assert got.pushed and not got.withheld


def test_a_single_record_ref_in_the_answer_counts_as_pushed() -> None:
    got = ask("rr_problem-a", answer("rr_problem-a", "pushed"))
    assert got.pushed


def test_another_card_being_pushed_does_not_count_for_this_one() -> None:
    got = ask("rr_problem-a", answer(["rr_problem-b"], "pushed", withheld=0))
    assert not got.pushed and not got.withheld


def test_a_withheld_count_for_the_only_record_means_this_card_was_held_back() -> None:
    got = ask("rr_problem-a", answer([], "withheld", withheld=3))
    assert got.withheld and not got.pushed
    assert got.said == "经验服务选出了这张卡，但把它扣留了，没有送出"


def test_a_withheld_count_cannot_be_blamed_on_either_of_two_records() -> None:
    assert replay._withheld(1, host_with("rr_problem-a", "rr_problem-b")._refs) is False


def test_withheld_entries_name_the_card_that_was_held_back() -> None:
    assert replay._withheld([{"record_ref": "rr_problem-a"}], ("rr_problem-a",)) is True
    assert replay._withheld([{"record_ref": "rr_problem-b"}], ("rr_problem-a",)) is False
    assert replay._withheld({"record_ref": "rr_problem-a"}, ("rr_problem-a",)) is True
    assert replay._withheld(None, ("rr_problem-a",)) is False


def test_the_pushed_record_refs_may_come_in_any_shape() -> None:
    assert replay._record_refs([{"record_ref": "rr_problem-a"}, "rr_problem-b"]) == (
        "rr_problem-a",
        "rr_problem-b",
    )
    assert replay._record_refs(3) == () and replay._record_refs(None) == ()
