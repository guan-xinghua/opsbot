# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""考场里的卡：坑就是卡上写的报错，候选卡和库里的卡一视同仁。"""

import json
import re

import pytest

from workflow_controller.exam.cards import (
    CardLibrary,
    CardNotFoundError,
    CardRecord,
    ExamCard,
    file_stem,
    is_error_line,
)

from tests.exam.test_recall import LIBRARY_RECORD, write_card_library

CANDIDATE = """写这个节点的产物时要守住的一条

## 用 SpecLoader 检查 golden.py 时，不要让它扫整个运行目录

- 什么时候用：想确认 golden.py 能被加载的时候。
- 会遇到什么：`UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5`，后面跟着一行
  `ERR99999 UNKNOWN application exception`。这不是 golden.py 的问题。
- 怎么做：把 golden.py 单独拷到一个空目录再检查。
- 怎么确认：检查能过。
- 不适用：golden.py 不是脚本时。
"""


def test_the_errors_on_a_card_are_its_pit_and_numbers_do_not_count() -> None:
    """坑就是卡上反引号里的报错；报错里的数字、空白长短不认。"""
    card = ExamCard.candidate(CANDIDATE, "gen-golden", name="card")

    assert card.errors == (
        "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb5",
        "ERR99999 UNKNOWN application exception",
    )
    assert card.pit is not None and card.pit.name == "card"
    assert card.pit.pattern == (
        r"UnicodeDecodeError:\s+'utf\-\d+'\s+codec\s+can't\s+decode\s+byte\s+0x[0-9a-fA-F]+"
        r"|ERR\d+\s+UNKNOWN\s+application\s+exception"
    )
    # 换了行号、地址、空格多少，还是同一个坑
    assert re.search(
        card.pit.pattern,
        "  File \"x.py\", line 12\nUnicodeDecodeError: 'utf-8' codec can't decode byte 0xff",
    )
    assert not re.search(card.pit.pattern, "ValueError: something else")


def test_a_card_without_a_writable_error_has_no_pit() -> None:
    """像报错、又够长的句子才算；短句、普通句子不算，没有报错的卡没有坑。"""
    assert is_error_line("RuntimeError: Kernel Compilation Error")
    assert is_error_line("ERR99999 UNKNOWN application exception")
    assert not is_error_line("编译失败了")
    assert not is_error_line("检查能过。")

    bare = ExamCard.candidate(
        "## 标题\n\n- 会遇到什么：文件读不进来。\n- 怎么做：换个编码。", "gen-golden", name="bare"
    )

    assert bare.errors == () and bare.pit is None and not bare.examinable


def test_a_candidate_card_is_handed_to_the_service_as_its_published_form() -> None:
    """候选卡：代理收到的就是卡的原文；交给经验服务的是它发布后的样子。"""
    card = ExamCard.candidate(CANDIDATE, "gen-golden")

    assert card.name == card.title == "用 SpecLoader 检查 golden.py 时，不要让它扫整个运行目录"
    assert card.text == CANDIDATE and card.delivered
    assert card.pin["record_ref"] == "exam-card"
    assert card.pin["topic_key"].startswith("exam/用 SpecLoader")
    assert card.pin["note"]["what"].startswith("报错：\nUnicodeDecodeError")
    assert card.pin["note"]["what"].endswith("这不是 golden.py 的问题。")


def test_a_library_card_keeps_its_own_error_as_the_pit(tmp_path) -> None:
    """库里的卡按编号从发布目录读出来：报错取“报错：”那几行和标题箭头前的部分，来源步骤取 where 里的节点。"""
    write_card_library(tmp_path, LIBRARY_RECORD)
    record = CardRecord(
        "problem-def",
        "AttributeError: module has no attribute X → 改成 Y",
        "运行 build.sh 时出错。\nAttributeError: module has no attribute X\n",
        "",
        "graph:gen-golden",
        "改法。",
        "gen-golden",
    )

    library = CardLibrary(tmp_path / "records")
    card = library.get("problem-abc")
    titled = ExamCard.from_record(record)

    assert card.errors == ("RuntimeError: Kernel Compilation Error",)
    assert card.node == "gen-golden" and card.delivered is False and card.text == ""
    assert card.pin["record_ref"] == "rr_problem-abc" and card.pin["project"] == "work"
    assert card.pin["signatures"] == ["sha256:abc"]
    assert titled.errors == ("AttributeError: module has no attribute X",)

    with pytest.raises(CardNotFoundError, match="problem-none"):
        library.get("problem-none")


def test_a_broken_library_record_is_reported_with_its_id(tmp_path) -> None:
    write_card_library(tmp_path, LIBRARY_RECORD)
    (tmp_path / "records/problem-abc/1/metadata.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(CardNotFoundError, match="problem-abc"):
        CardLibrary(tmp_path / "records").get("problem-abc")


def test_the_card_library_reads_the_newest_version_of_a_card(tmp_path) -> None:
    write_card_library(tmp_path, LIBRARY_RECORD)
    newer = tmp_path / "records/problem-abc/3"
    newer.mkdir()
    (newer / "metadata.json").write_text(
        json.dumps({"applicability": {"observed": {"where": "x（节点 `n2`）"}}}), encoding="utf-8"
    )
    (newer / "content.md").write_text(
        "# 新标题 → 结果\n\n## 症状\n\n报错：\nImportError: New Error\n", encoding="utf-8"
    )

    card = CardLibrary(tmp_path / "records").get("problem-abc")

    assert (
        card.title == "新标题" and card.errors == ("ImportError: New Error",) and card.node == "n2"
    )


def test_only_sentences_that_look_like_errors_count_as_the_errors_of_a_card() -> None:
    """“会遇到什么”里的反引号片段不都是报错（还有路径、文件名）：像报错的才单列到“报错：”下面。"""
    card = ExamCard.candidate(
        "## 检查 golden.py 时不要扫整个运行目录\n\n"
        "- 会遇到什么：`UnicodeDecodeError: 'utf-8' codec can't decode byte 0xd5`，后面跟着一行"
        " `ERR99999 UNKNOWN application exception`。原因是 `requirements/tests/ut/ops_test/` 下有"
        " 7 个用 GBK 编码的 `__init__.py`。\n"
        "- 怎么做：换目录。",
        "gen-golden",
    )

    assert card.errors == (
        "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xd5",
        "ERR99999 UNKNOWN application exception",
    )
    assert card.pin["note"]["what"].startswith(
        "报错：\nUnicodeDecodeError: 'utf-8' codec can't decode byte 0xd5\n"
        "ERR99999 UNKNOWN application exception\n"
    )

    plain = ExamCard.candidate(
        "## 标题\n\n- 会遇到什么：运行时报 RuntimeError: Kernel Compilation Error，编译不过。\n- 怎么做：换。",
        "gen-golden",
    )

    assert plain.errors == ("RuntimeError: Kernel Compilation Error",)


def test_the_name_of_a_card_is_made_safe_before_it_is_used_as_a_file_name() -> None:
    """卡名里有路径不能有的字符时换成下划线；太长的截短；空的有个默认名。"""
    assert file_stem("读 a/b:c 时的报错") == "读 a_b_c 时的报错"
    assert len(file_stem("长" * 200)) == 80
    assert file_stem(" /// ") == "card"
