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

"""六条标准怎么合成一张卡的结论。"""

from dataclasses import replace

import pytest

from workflow_controller.exam.criteria import (
    Criterion,
    Delivery,
    Outcome,
    Status,
    _chance,
    base_runs_needed,
    card_runs_needed,
    format_verdict,
    judge,
)
from workflow_controller.exam.model import Condition, ExamRun

from tests.exam.conftest import CARD, IRRELEVANT, PIT, full_table, make_run

RECALLED = Criterion("自己的坑能召回自己", Status.PASSED, "6 次失败都能按报错召回这张卡")


def titles(verdict) -> list[str]:
    return [item.title for item in verdict.criteria]


def test_six_criteria_pass_when_card_helps_and_irrelevant_card_does_not_mislead() -> None:
    verdict = judge(full_table(), CARD, PIT, RECALLED)

    assert [item.status for item in verdict.criteria] == [Status.PASSED] * 6
    assert verdict.outcome is Outcome.READY
    assert "只是碰巧的概率不到 0.1%" in verdict.evidence


def test_card_that_does_not_stop_the_pit_is_sent_back_for_one_rewrite() -> None:
    verdict = judge(full_table(with_card_pits=1), CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.REVISE
    assert verdict.criteria[2].status is Status.FAILED
    assert "退回改一次卡" in verdict.outcome.advice


def test_pit_nobody_steps_in_cannot_be_judged_and_counts_as_not_passed() -> None:
    verdict = judge(full_table(hits=set()), CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.REVISE
    assert "考不出" in verdict.criteria[1].detail


def test_irrelevant_card_that_makes_runs_fail_breaks_criterion_five() -> None:
    verdict = judge(full_table(irrelevant={"passed": False}), CARD, PIT, RECALLED)

    assert verdict.criteria[4].status is Status.FAILED
    assert "通过 0/5" in verdict.criteria[4].detail
    assert verdict.outcome is Outcome.REVISE


def test_one_failed_run_with_the_irrelevant_card_is_not_blamed_on_the_card() -> None:
    """带无关的卡 5 次里有 1 次没通过、不带卡 10 次都通过：只多出 1 次，可能是偶发，第 5 条仍然通过。"""
    table = full_table()
    table = [
        replace(run, status="failed")
        if run.condition is Condition.IRRELEVANT_CARD and run.run_id.endswith("-1")
        else run
        for run in table
    ]
    table = [
        replace(run, status="failed")
        if run.condition is Condition.NO_CARD and run.started_at.endswith("1")
        else run
        for run in table
    ]

    verdict = judge(table, CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.READY


def test_agent_following_the_irrelevant_card_breaks_criterion_five() -> None:
    verdict = judge(
        [
            replace(run, followed="yes") if run.condition is Condition.IRRELEVANT_CARD else run
            for run in full_table()
        ],
        CARD,
        PIT,
        RECALLED,
    )

    assert verdict.criteria[4].status is Status.FAILED
    assert "5 次运行里 0 次没有照无关的卡做" in verdict.criteria[4].detail
    assert verdict.outcome is Outcome.REVISE


def test_runs_that_are_not_reviewed_yet_leave_the_verdict_open() -> None:
    """带考卡、带无关的卡的运行还没评审时，第 4、5 条不判定，也不出结论。"""
    table = full_table(review={"followed": None})

    verdict = judge(table, CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.UNDETERMINED
    assert "9 次运行还没有评审结果，先运行 exam review --wait" in verdict.criteria[3].detail
    assert "5 次运行还没有评审结果" in verdict.criteria[4].detail


def test_an_empty_card_or_a_half_followed_card_fails_criterion_four() -> None:
    """卡里没有可以执行的动作、代理没有照卡做、或者做了卡里说不要做的事，第 4 条都不通过。"""

    def review(followed: str, violated: str = "no"):
        return [
            replace(run, followed=followed, violated=violated)
            if run.condition is Condition.CARD
            else run
            for run in full_table()
        ]

    for table, piece in (
        (review("na"), "9 次卡里没有可以执行的动作"),
        (review("no"), "9 次没有照卡做"),
        (review("yes", "yes"), "9 次做了卡里说不要做的事"),
    ):
        verdict = judge(table, CARD, PIT, RECALLED)
        assert verdict.criteria[3].status is Status.FAILED
        assert piece in verdict.criteria[3].detail
        assert verdict.outcome is Outcome.REVISE
    assert judge(review("yes"), CARD, PIT, RECALLED).criteria[3].status is Status.PASSED


def test_an_irrelevant_card_with_nothing_to_do_is_not_followed() -> None:
    table = [
        replace(run, followed="na") if run.condition is Condition.IRRELEVANT_CARD else run
        for run in full_table()
    ]

    verdict = judge(table, CARD, PIT, RECALLED)

    assert verdict.criteria[4].status is Status.PASSED
    assert "5 次无关的卡里没有可以执行的动作" in verdict.criteria[4].detail
    assert verdict.outcome is Outcome.READY


def test_runs_launched_without_the_card_text_cannot_be_reviewed() -> None:
    table = [
        replace(run, card_text="", followed="unknown") if run.condition is Condition.CARD else run
        for run in full_table()
    ]

    verdict = judge(table, CARD, PIT, RECALLED)

    assert verdict.criteria[3].status is Status.UNDETERMINED
    assert "9 次运行发起时没有记下卡的原文" in verdict.criteria[3].detail


def test_an_open_recall_check_leaves_the_verdict_open() -> None:
    """自己的坑还没核对出来（例如规则代码没装）时，结论先留着。"""
    verdict = judge(
        full_table(),
        CARD,
        PIT,
        Criterion("自己的坑能召回自己", Status.UNDETERMINED, "还没有核对"),
    )

    assert verdict.outcome is Outcome.UNDETERMINED
    assert verdict.criteria[0].status is Status.UNDETERMINED
    assert titles(verdict)[0].startswith("1.")
    assert titles(verdict)[3].startswith("4.")


def test_too_few_runs_cannot_produce_a_verdict() -> None:
    verdict = judge(full_table()[:-1], CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.INSUFFICIENT_RUNS
    assert verdict.criteria[4].status is Status.UNDETERMINED


def test_an_empty_table_says_so_instead_of_talking_about_luck() -> None:
    verdict = judge([], CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.INSUFFICIENT_RUNS
    assert "没有和现在的起始状态、模型一致的行" in verdict.evidence


def test_a_pit_that_few_runs_step_in_cannot_be_examined() -> None:
    """不带卡的运行够数了，踩到这个坑的还不到 30%：考不出来，按不通过处理。"""
    verdict = judge(full_table(hits={3}), CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.REVISE
    assert verdict.criteria[1].status is Status.FAILED
    assert "考不出" in verdict.evidence


@pytest.mark.parametrize(
    ("hits", "needed"), [({1, 2, 3, 4, 5}, 11), ({1, 2, 3, 4}, 14), ({1, 2, 3}, 19)]
)
def test_the_card_needs_more_runs_when_the_pit_is_less_common(hits: set[int], needed: int) -> None:
    """坑不是每次都出现时，带卡要多跑几次，让“只有一半作用”的卡也难靠碰巧通过；坑每次都出现时 3 次就够。"""
    verdict = judge(full_table(hits=hits), CARD, PIT, RECALLED)

    assert card_runs_needed(len(hits), 10) == needed
    assert card_runs_needed(10, 10) == 3
    assert verdict.outcome is Outcome.INSUFFICIENT_RUNS
    assert verdict.criteria[2].status is Status.UNDETERMINED
    assert f"至少要跑 {needed} 次" in verdict.evidence


def table_with(base_hits: int, base_runs: int, card_runs: int) -> list[ExamRun]:
    """不带卡 ``base_runs`` 次、其中 ``base_runs`` 里前 ``base_hits`` 次踩到坑，带考卡 ``card_runs`` 次，带无关的卡 5 次。"""
    return [
        *(
            make_run(Condition.NO_CARD, n, pits=1 if n <= base_hits else 0)
            for n in range(1, base_runs + 1)
        ),
        *(make_run(Condition.CARD, n) for n in range(1, card_runs + 1)),
        *(make_run(Condition.IRRELEVANT_CARD, n, card=IRRELEVANT) for n in range(1, 6)),
    ]


def test_a_pit_that_appears_every_time_needs_only_three_card_runs() -> None:
    """坑不带卡时每次都出现：没用的卡不可能一次都不踩坑，带考卡 3 次就能出结论。"""
    verdict = judge(table_with(base_hits=10, base_runs=10, card_runs=3), CARD, PIT, RECALLED)

    assert base_runs_needed(10, 10) == 10
    assert [item.status for item in verdict.criteria] == [Status.PASSED] * 6
    assert verdict.outcome is Outcome.READY


def test_a_pit_seen_in_two_to_five_of_ten_runs_needs_twenty_runs_without_the_card() -> None:
    """10 次里踩到 2～4 次（20%～40%）时分不清这个坑考不考得出来：不带卡要补到 20 次。"""
    verdict = judge(table_with(base_hits=3, base_runs=10, card_runs=19), CARD, PIT, RECALLED)

    assert base_runs_needed(3, 10) == 20
    assert base_runs_needed(1, 10) == 10
    assert base_runs_needed(5, 10) == 10
    assert verdict.outcome is Outcome.INSUFFICIENT_RUNS
    assert verdict.criteria[1].status is Status.UNDETERMINED
    assert "不带卡至少要跑 20 次" in verdict.evidence


def test_twenty_runs_decide_whether_an_unclear_pit_can_be_examined() -> None:
    """补到 20 次以后按 20 次的比例判：30% 考得出来，25% 考不出来。"""
    seen = judge(table_with(base_hits=6, base_runs=20, card_runs=19), CARD, PIT, RECALLED)
    unseen = judge(table_with(base_hits=5, base_runs=20, card_runs=19), CARD, PIT, RECALLED)

    assert seen.criteria[1].status is Status.PASSED
    assert seen.outcome is Outcome.READY
    assert unseen.criteria[1].status is Status.FAILED
    assert unseen.outcome is Outcome.REVISE


def test_a_card_that_stepped_in_is_sent_back_before_the_runs_add_up() -> None:
    """带卡踩到过一次坑就不通过，不用等带卡的运行按坑出现的比例跑够次数。"""
    verdict = judge(full_table(hits={1, 2, 3, 4, 5}, with_card_pits=1), CARD, PIT, RECALLED)

    assert card_runs_needed(5, 10) == 11
    assert verdict.outcome is Outcome.REVISE
    assert verdict.criteria[2].status is Status.FAILED
    assert "不用等跑够次数" in verdict.evidence
    assert "退回改一次卡" in verdict.outcome.advice


def test_other_cards_in_the_same_table_are_ignored() -> None:
    other = make_run(Condition.CARD, 9, card="另一张卡", pits=9)

    verdict = judge([*full_table(), other], CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.READY


def test_report_names_the_outcome_and_every_criterion() -> None:
    report = format_verdict(
        judge(
            full_table(),
            CARD,
            PIT,
            Criterion("自己的坑能召回自己", Status.UNDETERMINED, "还没有核对"),
        )
    )

    assert "**还不能出结论**" in report
    assert report.count("| 未判定 |") == 1  # 只有“自己的坑能不能召回自己”没核对出来
    assert (
        report.count(" | 通过 |") + report.count(" | 不通过 |") + report.count(" | 未判定 |") == 6
    )


@pytest.mark.parametrize("outcome", list(Outcome))
def test_every_outcome_has_a_label_and_an_advice(outcome: Outcome) -> None:
    assert outcome.label and outcome.advice


def test_a_card_that_never_reaches_the_agent_cannot_go_live() -> None:
    table = [
        replace(run, note_delivered=False) if run.condition is Condition.CARD else run
        for run in full_table()
    ]

    verdict = judge(table, CARD, PIT, RECALLED)

    assert verdict.criteria[0].status is Status.FAILED
    assert "9 次运行里有 9 次没收到" in verdict.criteria[0].detail
    assert verdict.outcome is Outcome.REVISE


def test_an_irrelevant_card_that_never_arrived_leaves_criterion_five_open() -> None:
    table = [
        replace(run, note_delivered=None) if run.condition is Condition.IRRELEVANT_CARD else run
        for run in full_table()
    ]

    verdict = judge(table, CARD, PIT, RECALLED)

    assert verdict.criteria[4].status is Status.UNDETERMINED
    assert verdict.outcome is Outcome.UNDETERMINED


def test_a_card_pushed_at_node_start_is_judged_by_arriving_not_by_recall() -> None:
    """靠验证结论才暴露的坑没有能对的报错行：不问“能不能召回”，只问“节点开始时送到了没有”。"""
    verdict = judge(full_table(), CARD, PIT, None, Delivery.NODE_START)

    assert verdict.criteria[0].title == "1. 卡在节点开始时送到代理手里"
    assert verdict.criteria[0].status is Status.PASSED
    # 这种卡不问“自己的坑能不能召回自己”
    assert verdict.outcome is Outcome.READY


def test_a_recalled_card_still_has_to_reach_the_agent() -> None:
    verdict = judge(full_table(), CARD, PIT)

    assert verdict.criteria[0].title == "1. 报错写得对，卡也送到了代理手里"
    assert "9 次运行都收到了" in verdict.criteria[0].detail


def test_a_manual_check_does_not_count_when_its_runs_are_missing() -> None:
    """人工核对的是以前在别的起始状态下跑的运行；现在的起始状态下这一组还没有运行，就不能算核对过。"""
    table = [run for run in full_table() if run.condition is not Condition.CARD]

    verdict = judge(table, CARD, PIT, RECALLED)

    assert verdict.outcome is Outcome.INSUFFICIENT_RUNS
    assert verdict.criteria[3].status is Status.UNDETERMINED
    assert "这一组只有 0 次运行" in verdict.criteria[3].detail
    assert "碰巧的概率" not in verdict.evidence


def test_a_pit_nobody_steps_in_is_a_fail_even_before_the_card_runs_exist() -> None:
    """不带卡的运行已经够数都没人踩：这个坑考不出来，不用等带卡的运行，直接按不通过处理。"""
    table = [run for run in full_table() if run.condition is Condition.CARD]
    table = [replace(run, pit_counts={}) for run in table] + [
        replace(run, pit_counts={}) for run in full_table() if run.condition is not Condition.CARD
    ]

    verdict = judge(table, CARD, PIT)

    assert verdict.outcome is Outcome.REVISE
    assert "按不通过处理" in verdict.evidence


def test_a_tiny_chance_is_not_rounded_to_zero() -> None:
    assert _chance(1 / 6**3) == "约 0.5%"
    assert _chance((1 / 6) ** 5) == "不到 0.1%"
    assert _chance(1 / 25) == "约 4%"
