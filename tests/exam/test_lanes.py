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

"""考场线：提示怎么拼、插件配置怎么指、工作流怎么抄、起始状态怎么备。"""

import json
import subprocess

import pytest
import yaml

from workflow_controller.exam.lanes import (
    CARD_INTRO,
    Card,
    Lane,
    card_for,
    compose_note,
    irrelevant_card,
    write_single_node_workflow,
)
from workflow_controller.exam.model import Condition
from workflow_controller.exam.spec import StartingStateSpec, load_spec
from workflow_controller.exam.starting_state import CopyFromRunState


def test_note_without_card_is_the_common_note_and_with_card_appends_the_card() -> None:
    assert compose_note("  共用的说明  \n", None) == "共用的说明"
    assert (
        compose_note("共用的说明", " 不要扫整个运行目录 ")
        == f"共用的说明\n\n\n{CARD_INTRO}\n\n不要扫整个运行目录\n"
    )


def test_each_condition_gets_its_own_card() -> None:
    card = Card("考卡", "内容")
    other = Card("无关卡:x", "别的内容")

    assert card_for(Condition.NO_CARD, card, other) is None
    assert card_for(Condition.CARD, card, other) is card
    assert card_for(Condition.IRRELEVANT_CARD, card, other) is other
    with pytest.raises(ValueError, match="考卡"):
        card_for(Condition.CARD, None, other)


def test_exam_workflow_keeps_the_node_and_drops_its_dependencies(spec_file) -> None:
    target = write_single_node_workflow(
        spec_file.parent / "full.yaml", "gen-golden", spec_file.parent / "w.yaml"
    )
    program = yaml.safe_load(target.read_text(encoding="utf-8"))

    assert program["workflow"] == "exam-gen-golden"
    assert program["defaults"] == {"model": "x"}
    assert program["nodes"] == [{"id": "gen-golden", "prompt": "b"}]


def test_exam_workflow_needs_exactly_one_node_with_that_name(spec_file) -> None:
    with pytest.raises(ValueError, match="现在有 0 个"):
        write_single_node_workflow(
            spec_file.parent / "full.yaml", "missing", spec_file.parent / "w.yaml"
        )


def test_lane_note_points_the_plugin_at_the_note_and_leaves_other_settings(spec_file) -> None:
    spec = load_spec(spec_file)
    lane = Lane(spec, spec.lanes[Condition.CARD])
    lane.plugin_config.write_text(
        "# 这条线的插件配置\nenabled: true\nendpoint: http://x\n", encoding="utf-8"
    )

    note = lane.write_note(Card("考卡", "不要扫整个运行目录"))

    assert note.name == "gen-golden.md"
    assert note.read_text(encoding="utf-8").startswith("共用的说明")
    assert note.read_text(encoding="utf-8").endswith("不要扫整个运行目录\n")
    text = lane.plugin_config.read_text(encoding="utf-8")
    assert text.startswith("# 这条线的插件配置\n")
    saved = yaml.safe_load(text)
    assert saved["enabled"] is True
    assert saved["endpoint"] == "http://x"
    assert saved["node_start_notes_by_tag"] == {"gen-golden": str(note)}


def test_lane_refuses_to_write_a_note_before_the_environment_has_built_it(spec_file) -> None:
    spec = load_spec(spec_file)
    lane = Lane(spec, spec.lanes[Condition.IRRELEVANT_CARD])
    lane.plugin_config.unlink()

    with pytest.raises(FileNotFoundError, match="考场线还没有建好"):
        lane.write_note(None)


def test_irrelevant_card_is_named_after_its_file(spec_file) -> None:
    assert irrelevant_card(load_spec(spec_file)) == Card("无关卡:irrelevant", "要用相对导入")


def test_work_dir_number_skips_what_is_recorded_or_left_on_disk(spec_file) -> None:
    lane = Lane(load_spec(spec_file), load_spec(spec_file).lanes[Condition.NO_CARD])
    lane.work_dir(2).mkdir(parents=True)

    assert lane.work_dir(3).name == "exam-gen-golden-exam-a_3"
    assert lane.free_run_number({1}) == 3


def test_hook_config_sends_the_agent_to_this_lane_and_keeps_provider_options(
    spec_file, tmp_path
) -> None:
    spec = load_spec(spec_file)
    lane = Lane(spec, spec.lanes[Condition.NO_CARD])
    work = tmp_path / "work"
    work.mkdir()

    config = json.loads(lane.write_hook_config(work).read_text(encoding="utf-8"))

    assert config["plugin"] == [[str(spec.run.hook_plugin), {"url": "http://localhost:18860"}]]
    assert config["provider"] == {
        "vendor": {"models": {"model-a": {"options": {"thinking": "off"}}}}
    }


def test_starting_state_is_copied_without_the_excluded_parts(tmp_path) -> None:
    source = tmp_path / "run-1"
    (source / "op/tests").mkdir(parents=True)
    (source / ".opencode").mkdir()
    (source / "golden.py").write_text("x = 1\n")
    (source / ".opencode/state.json").write_text("{}")
    (source / "op/tests/test_x.py").write_text("assert 1\n")
    state = CopyFromRunState(StartingStateSpec(source, (".opencode", "/golden.py")))

    state.prepare(tmp_path / "work")

    assert (tmp_path / "work/op/tests/test_x.py").read_text() == "assert 1\n"
    assert sorted(path.name for path in (tmp_path / "work").iterdir()) == ["op"]
    assert state.version == f"copy:{source}"
    with pytest.raises(FileExistsError):
        state.prepare(tmp_path / "work")


def test_starting_state_is_copied_at_low_priority(tmp_path, monkeypatch) -> None:
    commands = []
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: commands.append(command))
    (tmp_path / "run-1").mkdir()

    CopyFromRunState(StartingStateSpec(tmp_path / "run-1", (".opencode",))).prepare(
        tmp_path / "work"
    )

    assert commands == [
        [
            "nice",
            "-n",
            "19",
            "rsync",
            "-a",
            "--exclude",
            ".opencode",
            f"{tmp_path}/run-1/",
            f"{tmp_path}/work/",
        ]
    ]
