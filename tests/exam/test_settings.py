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

"""机器设置读不出来、写得不完整时，说清楚是哪一份、缺什么。"""

import pytest
import yaml
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
from workflow_controller.exam.model import Condition
from workflow_controller.exam.settings import SettingsError, load_settings
from workflow_controller.exam.steps import open_exam


@pytest.fixture
def definition(settings_file):
    """一份能用的机器设置，按栏目拆开，方便改坏其中一处。"""
    return settings_file, yaml.safe_load(settings_file.read_text(encoding="utf-8"))


def _broken(settings_file, raw):
    """把改坏的设置写回文件，返回文件路径。"""
    settings_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return settings_file


def test_missing_sections_are_listed_by_name(definition) -> None:
    settings_file, raw = definition
    del raw["workflow"], raw["console"]

    with pytest.raises(SettingsError) as caught:
        load_settings(_broken(settings_file, raw))

    message = str(caught.value)
    assert settings_file.name in message
    assert "workflow" in message and "console" in message
    assert "ledger_root" not in message


def test_empty_section_counts_as_missing(definition) -> None:
    settings_file, raw = definition
    raw["console"] = None

    with pytest.raises(SettingsError, match="console"):
        load_settings(_broken(settings_file, raw))


def test_unreadable_yaml_names_the_file(settings_file) -> None:
    settings_file.write_text("lanes: [a, b\nbroken: : :\n", encoding="utf-8")

    with pytest.raises(SettingsError) as caught:
        load_settings(settings_file)

    assert settings_file.name in str(caught.value)
    assert "YAML" in str(caught.value)


def test_content_that_is_not_a_mapping_is_explained(settings_file) -> None:
    settings_file.write_text("- node: gen-golden\n", encoding="utf-8")

    with pytest.raises(SettingsError, match=settings_file.name):
        load_settings(settings_file)


def test_a_key_missing_deeper_down_names_the_key(definition) -> None:
    settings_file, raw = definition
    del raw["run"]["model"]

    with pytest.raises(SettingsError) as caught:
        load_settings(_broken(settings_file, raw))

    assert settings_file.name in str(caught.value)
    assert "model" in str(caught.value)


def test_a_section_of_the_wrong_shape_is_explained(definition) -> None:
    settings_file, raw = definition
    raw["lanes"] = ["exam-a", "exam-b"]

    with pytest.raises(SettingsError, match="lanes 要写成"):
        load_settings(_broken(settings_file, raw))


def test_a_lane_of_the_wrong_condition_is_explained(definition) -> None:
    settings_file, raw = definition
    raw["lanes"]["gen-golden"]["maybe_card"] = raw["lanes"]["gen-golden"].pop("card")

    with pytest.raises(ValueError, match="maybe_card"):
        open_exam(load_settings(_broken(settings_file, raw)), "gen-golden")


def test_a_broken_settings_file_stops_the_command_with_a_message(definition) -> None:
    """命令行上看到的是一句话，不是一大段程序错误。"""
    settings_file, raw = definition
    del raw["workflow"]
    _broken(settings_file, raw)

    result = CliRunner().invoke(
        cli.exam, ["--settings", str(settings_file), "status", "--node", "gen-golden"]
    )

    assert result.exit_code == 2
    assert "读不了机器设置" in result.output
    assert settings_file.name in result.output
    assert "workflow" in result.output
    assert "Traceback" not in result.output


def test_relative_paths_are_taken_from_the_settings_file_folder(settings_file) -> None:
    """设置里写相对路径时，按设置文件所在的目录展开。"""
    settings = load_settings(settings_file)

    assert settings.lanes_root == settings_file.parent / "lanes"
    assert settings.console_log == str(settings_file.parent / "lanes/{lane}/logs/web.log")
    assert settings.starting_state.snapshot_root == settings_file.parent / "snapshots"
    assert settings.lanes["gen-golden"][Condition.NO_CARD.value].lane == "exam-a"
