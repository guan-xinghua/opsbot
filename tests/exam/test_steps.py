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

"""给出步骤名，考场自己推出它的起点、三条线、节点表放在哪。"""

import shutil

import pytest
import yaml

from workflow_controller.exam.model import Condition
from workflow_controller.exam.settings import load_settings
from workflow_controller.exam.starting_state import DirectorySource
from workflow_controller.exam.steps import (
    NoStartingPointError,
    StepError,
    lanes_of,
    open_step,
    starting_state_of,
)


def _with_template(settings_file, name: str = "template") -> None:
    """把一条建好的线写成建新线用的模板。"""
    lanes = settings_file.parent / "lanes"
    shutil.copytree(lanes / "exam-a", lanes / name)
    (lanes / name / "console").mkdir()
    (lanes / name / "console/workflow-controller-config.yaml").write_text(
        "project_dir: /old/lanes/template/runs\nport: 18660\n", encoding="utf-8"
    )
    (lanes / name / "settings/settings.conf").write_text("provider = vendor\n", encoding="utf-8")
    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    raw["lane_template"] = f"lanes/{name}"
    settings_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")


def test_a_step_without_given_lanes_gets_three_lanes_built_from_the_template(settings_file) -> None:
    """设置里没写的节点：三条线按 exam-<节点>-<情况> 起名，还没有的照模板建出来。"""
    _with_template(settings_file)

    step = open_step(load_settings(settings_file), "gen-golden", create=False)  # 设置里给过：不建
    assert [lane.lane for lane in step.lanes.values()] == ["exam-a", "exam-b", "exam-c"]

    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    del raw["lanes"]
    settings_file.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    settings = load_settings(settings_file)

    built = lanes_of(settings, "gen-golden")

    assert [lane.lane for lane in built.values()] == [
        "exam-gen-golden-no_card",
        "exam-gen-golden-card",
        "exam-gen-golden-irrelevant_card",
    ]
    home = settings.lanes_root / "exam-gen-golden-no_card"
    assert (home / "ports").read_text(
        encoding="utf-8"
    ) == f"{built[Condition.NO_CARD].web_port} {built[Condition.NO_CARD].hook_port}\n"
    assert (home / "console/workflow-controller-config.yaml").read_text(encoding="utf-8") == (
        f"project_dir: {home / 'runs'}\nport: 18660\n"
    )
    plugin = yaml.safe_load(
        (home / "settings/plugins/crowdmemory/config.yaml").read_text(encoding="utf-8")
    )
    assert plugin["endpoint"] == "" and plugin["node_start_notes_file"] == str(settings.common_note)
    assert (home / "settings/settings.conf").stat().st_mode & 0o077 == 0  # 带着密钥：只给本用户读写
    # 三个端口互不相同，也不和已有的线撞
    ports = {port for lane in built.values() for port in (lane.web_port, lane.hook_port)}
    assert len(ports) == 6

    # 再开一次：线已经在了，沿用记下的端口
    again = lanes_of(load_settings(settings_file), "gen-golden")
    assert again == built


def test_a_lane_that_cannot_be_built_says_what_is_missing(settings_file) -> None:
    """没有模板，线也没建过：说清楚要在机器设置里写 lane_template。"""
    with pytest.raises(StepError, match="lane_template"):
        open_step(load_settings(settings_file), "prepare")


def test_the_starting_point_comes_from_the_given_folder_or_the_checkpoint_index(
    settings_file,
) -> None:
    settings = load_settings(settings_file)
    state = starting_state_of(settings, "gen-golden")

    assert isinstance(state.source, DirectorySource)
    assert state.source.path == settings_file.parent / "source/run-1"
    assert state.snapshot_dir == settings.starting_state.snapshot_root / "gen-golden"

    with pytest.raises(NoStartingPointError, match="没有给节点 prepare 指定起点目录"):
        starting_state_of(settings, "prepare")

    raw = yaml.safe_load(settings_file.read_text(encoding="utf-8"))
    del raw["starting_state"]["directories"]
    raw["starting_state"]["checkpoints"] = {
        "events_db": "lanes/full/console/.workflow-controller/events.db",
        "run_id": "r1",
    }
    settings_file.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(NoStartingPointError, match=r"读不到检查点索引.*prepare"):
        starting_state_of(load_settings(settings_file), "prepare")


def test_the_step_puts_the_ledger_and_generated_files_under_their_roots(settings_file) -> None:
    settings = load_settings(settings_file)
    step = open_step(settings, "gen-golden", create=False)

    assert step.ledger == settings.ledger_root / "gen-golden.jsonl"
    assert step.generated_dir == settings.generated_root / "gen-golden"
