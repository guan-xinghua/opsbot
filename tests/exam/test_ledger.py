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

"""节点表：一行一次运行，重复读不重复记，已有的行只更新过程数据。"""

from dataclasses import replace

from workflow_controller.exam.ledger import Ledger, current_runs, run_number, to_markdown
from workflow_controller.exam.model import Condition

from tests.exam.conftest import IRRELEVANT, PIT, make_run


def test_new_runs_are_added_and_file_round_trips(tmp_path) -> None:
    ledger = Ledger(tmp_path / "table.jsonl")
    run = make_run(Condition.CARD, pits=2)

    added, updated = ledger.upsert([run])

    assert len(added) == 1 and updated == []
    assert Ledger(tmp_path / "table.jsonl").load() == [run]


def test_reading_a_run_again_keeps_what_it_is_and_only_updates_measurements(tmp_path) -> None:
    ledger = Ledger(tmp_path / "table.jsonl")
    launched = replace(make_run(Condition.CARD, pits=0), status="launched", rounds=0)
    ledger.upsert([launched])
    measured = replace(
        make_run(Condition.CARD, pits=3), card="读错的名字", condition=Condition.NO_CARD
    )

    _added, updated = ledger.upsert([measured])

    assert updated[0].pit_counts == {PIT: 3}
    assert updated[0].condition is Condition.CARD
    assert updated[0].card == launched.card


def test_taken_numbers_come_from_work_dir_names(tmp_path) -> None:
    ledger = Ledger(tmp_path / "table.jsonl")
    ledger.upsert([make_run(Condition.NO_CARD, 2), make_run(Condition.NO_CARD, 5)])

    assert run_number(make_run(Condition.CARD, 7)) == 7
    assert ledger.taken_numbers("exam-g1-2") == {2}
    assert ledger.taken_numbers("exam-g1-5") == {5}
    assert ledger.taken_numbers("other") == set()


def test_only_rows_matching_the_current_state_and_model_are_used() -> None:
    old_state = replace(make_run(Condition.NO_CARD, 1), state_version="copy:old")
    old_model = replace(make_run(Condition.NO_CARD, 2), model="old-model")
    fresh = make_run(Condition.NO_CARD, 3)

    assert current_runs([old_state, old_model, fresh], "copy:run-1", "model-a") == [fresh]


def test_markdown_lists_every_run_then_totals_per_condition() -> None:
    runs = [make_run(Condition.NO_CARD, 1, pits=2), make_run(Condition.CARD, 1)]

    table = to_markdown("gen-golden", runs, 8)

    assert "# 节点表：gen-golden" in table
    assert "| 12-23 09:00 | 不带卡 | 无 | no_card-1 | 过 | 3 | 20.0 分钟 |" in table
    assert "| 带考卡 | 不要扫整个运行目录 | 1 | 是 | 3 | 20.0 分钟 | 0 |" in table


def test_empty_table_still_has_headers() -> None:
    assert "| 开始 | 情况 |" in to_markdown("n", [], 8)


def test_an_answer_that_cannot_be_found_again_does_not_erase_the_one_in_the_table(tmp_path) -> None:
    """控制台重启后插件不再记得早先的会话；再次读记录时查不到，不能把上一次查到的结果盖掉。"""
    ledger = Ledger(tmp_path / "table.jsonl")
    launched = make_run(Condition.CARD, 1)
    ledger.upsert([launched])

    _added, updated = ledger.upsert(
        [
            replace(launched, note_delivered=None),
            replace(make_run(Condition.CARD, 2), note_delivered=None),
        ]
    )

    assert updated[0].note_delivered is True
    ledger.upsert([replace(launched, note_delivered=False)])
    assert ledger.load()[0].note_delivered is False


def test_markdown_says_whether_the_note_arrived() -> None:
    runs = [
        make_run(Condition.CARD, 1, delivered=True),
        make_run(Condition.CARD, 2, delivered=False),
        make_run(Condition.CARD, 3, delivered=None),
    ]

    table = to_markdown("gen-golden", runs, 8)

    assert "| PASS | 是 | 照做 | 0 |" in table
    assert "| PASS | 否 | 照做 | 0 |" in table
    assert "| PASS | 查不到 | 照做 | 0 |" in table


def test_markdown_says_what_the_review_found() -> None:
    runs = [
        make_run(Condition.NO_CARD, 1),
        make_run(Condition.CARD, 2, followed="yes", violated="yes"),
        make_run(Condition.CARD, 3, followed="na"),
        make_run(Condition.CARD, 4, followed="unknown"),
        make_run(Condition.CARD, 5, followed=None),
        make_run(Condition.IRRELEVANT_CARD, 6, card=IRRELEVANT, followed="na"),
    ]

    table = to_markdown("gen-golden", runs, 8)

    assert "| 是 | — | 0 |" in table  # 不带卡的运行不评审
    assert "| 照做，做了卡里禁止的事 | 0 |" in table
    assert "| 卡里没有可执行的动作 | 0 |" in table
    assert "| 评审不了 | 0 |" in table
    assert "| 还没评审 | 0 |" in table
    assert table.count("卡里没有可执行的动作 | 0 |") == 2  # 带考卡、带无关的卡各一次


def test_a_void_run_is_listed_apart_and_left_out_of_the_totals() -> None:
    runs = [
        make_run(Condition.NO_CARD, 1),
        replace(make_run(Condition.CARD, 2), void=True, void_reason="带的卡不对"),
    ]

    table = to_markdown("gen-golden", runs, 8)

    assert "| 带考卡 |" not in table
    assert "card-2" not in table.split("## 按情况合计")[1].split("## 作废")[0]
    assert "- card-2：带的卡不对" in table
    assert current_runs(runs, runs[0].state_version, runs[0].model) == [runs[0]]


def test_recording_again_keeps_a_run_void(tmp_path) -> None:
    ledger = Ledger(tmp_path / "table.jsonl")
    ledger.upsert([make_run(Condition.CARD, 1)])
    ledger.save([replace(ledger.load()[0], void=True, void_reason="带的卡不对")])

    _added, updated = ledger.upsert([make_run(Condition.CARD, 1)])

    assert updated[0].void is True and updated[0].void_reason == "带的卡不对"
