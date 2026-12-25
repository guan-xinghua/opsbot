# Copyright (c) 2026 Workflow Controller Contributors
#
# Licensed under the MIT License ("the License");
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

"""考场定义读不出来时，要说清楚是哪一份、哪里有问题。"""

import pytest
import yaml
from click.testing import CliRunner

import workflow_controller.exam.cli as cli
from workflow_controller.exam.spec import SpecError, load_spec


@pytest.fixture
def definition(spec_file):
    """一份能用的考场定义，按栏目拆开，方便改坏其中一处。"""
    return spec_file, yaml.safe_load(spec_file.read_text(encoding="utf-8"))


def _broken(spec_file, raw) -> object:
    spec_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return spec_file


def test_missing_sections_are_listed_by_name(definition) -> None:
    spec_file, raw = definition
    del raw["lanes"], raw["console"]

    with pytest.raises(SpecError) as caught:
        load_spec(_broken(spec_file, raw))

    message = str(caught.value)
    assert spec_file.name in message
    assert "lanes" in message
    assert "console" in message
    assert "ledger" not in message


def test_empty_section_counts_as_missing(definition) -> None:
    spec_file, raw = definition
    raw["lanes"] = None

    with pytest.raises(SpecError) as caught:
        load_spec(_broken(spec_file, raw))

    assert "lanes" in str(caught.value)


def test_unreadable_yaml_names_the_file(spec_file) -> None:
    spec_file.write_text("lanes: [a, b\nbroken: : :\n", encoding="utf-8")

    with pytest.raises(SpecError) as caught:
        load_spec(spec_file)

    assert spec_file.name in str(caught.value)
    assert "YAML" in str(caught.value)


def test_content_that_is_not_a_mapping_is_explained(spec_file) -> None:
    spec_file.write_text("- node: gen-golden\n", encoding="utf-8")

    with pytest.raises(SpecError, match=spec_file.name):
        load_spec(spec_file)


def test_a_key_missing_deeper_down_names_the_key(definition) -> None:
    spec_file, raw = definition
    del raw["run"]["model"]

    with pytest.raises(SpecError) as caught:
        load_spec(_broken(spec_file, raw))

    assert spec_file.name in str(caught.value)
    assert "model" in str(caught.value)


def test_lanes_of_the_wrong_shape_is_explained(definition) -> None:
    spec_file, raw = definition
    raw["lanes"] = ["exam-a", "exam-b", "exam-c"]

    with pytest.raises(SpecError, match="三种情况"):
        load_spec(_broken(spec_file, raw))


def test_a_broken_definition_stops_the_command_with_a_message(definition) -> None:
    """命令行上看到的是一句话，不是一大段程序错误。"""
    spec_file, raw = definition
    del raw["lanes"]
    _broken(spec_file, raw)

    result = CliRunner().invoke(cli.exam, ["--spec", str(spec_file), "status"])

    assert result.exit_code == 2
    assert "读不了考场定义" in result.output
    assert spec_file.name in result.output
    assert "lanes" in result.output
    assert "Traceback" not in result.output
