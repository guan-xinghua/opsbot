"""找失败的第二步：规则认出的失败交给模型判断是不是需要处理的问题，程序核对模型引用的原文。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from workflow_controller.plugins.crowdmemory.failures import EXPECTED, PRINTED, observe
from workflow_controller.plugins.crowdmemory.review import (
    ANSWER,
    MODEL_ANSWER,
    PROBLEM,
    SILENT,
    UNCONFIRMED,
    UNSURE,
    FailureReviewer,
)
from workflow_controller.plugins.crowdmemory.summary import SummaryClient

COMMAND = "bash build.sh > /tmp/b.log 2>&1; echo EXIT=$?"
OUTPUT = "[ERROR] --soc parameter is required\nUsage: bash build.sh [OPTIONS]\nEXIT=1\n"


def _failing(command: str = COMMAND, output: str = OUTPUT) -> Any:
    body = {
        "call_id": "c",
        "tool": "bash",
        "args": {"command": command},
        "exit": 0,
        "output": output,
    }
    observation = observe(body, iteration=1)
    assert observation is not None and not observation.ok and observation.cause == PRINTED
    return observation


def _reviewer(requests: list[dict[str, Any]], *answers: str) -> FailureReviewer:
    """A reviewer whose model remembers each request and answers with ``answers`` in turn, the last one again."""

    def transport(request: dict[str, Any]) -> str:
        requests.append(request)
        return answers[min(len(requests) - 1, len(answers) - 1)]

    return FailureReviewer(SummaryClient("", "", transport=transport))


def _say(kind: str, quote: str | None = None, reason: str = "说明") -> str:
    return json.dumps({"kind": kind, "quote": quote, "reason": reason})


def test_a_failure_the_model_twice_calls_the_answer_the_command_was_after_is_dropped() -> None:
    requests: list[dict[str, Any]] = []
    reviewer = _reviewer(
        requests,
        _say("answer", "[ERROR] --soc parameter is required"),
        _say("answer", "Usage: bash build.sh [OPTIONS]"),
    )

    reviewed, review = reviewer.review(_failing(), OUTPUT)

    assert review is not None and review.kind == ANSWER and review.reason == "说明"
    # not a failure any more: kept as the expected kind, with what told it was the model
    assert reviewed.ok and reviewed.cause == EXPECTED and reviewed.cause_reason == MODEL_ANSWER
    assert reviewed.error_tail is None
    # asked twice at once, with the command, why the rule said it failed, and the output
    assert len(requests) == 2
    assert all(request["temperature"] == 0 for request in requests)
    asked = requests[0]["messages"][1]["content"]
    assert COMMAND in asked and "EXIT=1" in asked and OUTPUT.strip() in asked
    assert "命令自己打印的退出码或状态里有不是 0 的" in asked


@pytest.mark.parametrize(
    ("answers", "kind"),
    [
        ((_say("problem", reason="本该通过"),) * 2, PROBLEM),
        # said it twice, but what it quoted is not in the output
        ((_say("answer", "not in the output"),) * 2, UNCONFIRMED),
        # one of the two saw a problem: it stays a failure
        ((_say("answer", "[ERROR] --soc parameter is required"), _say("problem")), PROBLEM),
        ((_say("unsure"),) * 2, UNSURE),
    ],
)
def test_unless_the_model_agrees_on_the_answer_with_its_quote_the_failure_stays(
    answers: tuple[str, ...], kind: str
) -> None:
    reviewed, review = _reviewer([], *answers).review(_failing(), OUTPUT)

    assert review is not None and review.kind == kind
    assert not reviewed.ok and reviewed.cause == PRINTED


def test_a_model_that_cannot_be_reached_leaves_the_failure() -> None:
    def transport(request: dict[str, Any]) -> str:
        raise OSError("model down")

    reviewed, review = FailureReviewer(SummaryClient("", "", transport=transport)).review(
        _failing(), OUTPUT
    )

    assert review is not None and review.kind == SILENT
    assert not reviewed.ok


def test_a_command_that_only_looks_and_a_result_that_passed_are_not_put_to_the_model() -> None:
    requests: list[dict[str, Any]] = []
    reviewer = _reviewer(requests, _say("answer", "No such file"))
    lookup = _failing('ls -la out.csv 2>/dev/null; echo "exists=$?"', "exists=2\n")
    passed = observe(
        {"call_id": "c", "tool": "bash", "args": {"command": "make"}, "exit": 0, "output": "ok\n"},
        iteration=1,
    )

    for observation in (lookup, passed):
        assert observation is not None
        reviewed, review = reviewer.review(observation, "")
        assert reviewed is observation and review is None
    assert requests == []
