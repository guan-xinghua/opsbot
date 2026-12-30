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

"""考场线：怎么建一条、提示怎么写、插件配置怎么指、工作流和运行目录怎么准备。"""

from __future__ import annotations

import json
import re
import shutil
import socket
import stat
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import yaml

from workflow_controller.exam.model import Condition
from workflow_controller.exam.spec import LaneSpec

if TYPE_CHECKING:
    from pathlib import Path

    from workflow_controller.exam.settings import ExamSettings
    from workflow_controller.exam.spec import ExamSpec

# 固定提示里放在卡片前面的那句说明
CARD_INTRO = "写这个节点的产物时要守住的一条（和任务说明冲突时以任务说明为准）"


# 一条线的目录里要有这些子目录
LANE_PARTS = ("console", "logs", "tmp", "runs", "cache", "xdg", "settings/plugins/crowdmemory")

# 这条线的召回插件的配置：不接经验服务，只给节点开始的固定提示
PLUGIN_CONFIG = {
    "enabled": True,
    "endpoint": "",
    "project": "work",
    "inject": True,
    "timeout_seconds": 2.0,
    "write_notes": False,
    "node_start_push": False,
}


class LaneNotBuiltError(FileNotFoundError):
    """这条线还没有建好，也没法建。"""


def read_ports(home: Path) -> tuple[int, int] | None:
    """一条线的目录里 ``ports`` 文件记的两个端口（控制台端口、钩子端口）；没有这个文件时为 None。"""
    ports_file = home / "ports"
    if not ports_file.is_file():
        return None
    parts = ports_file.read_text(encoding="utf-8").split()
    if len(parts) < 2 or not all(part.isdigit() for part in parts[:2]):
        raise ValueError(f"{ports_file} 里不是两个数字（控制台端口、钩子端口）")
    return int(parts[0]), int(parts[1])


def free_port(first: int, taken: set[int]) -> int:
    """从 ``first`` 起，找一个没人记下、本机也绑得住的端口。"""
    port = first
    while port in taken or not _bindable(port):
        port += 1
    return port


def _bindable(port: int) -> bool:
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def taken_ports(lanes_root: Path) -> set[int]:
    """``lanes_root`` 下各条线的 ``ports`` 文件里已经记下的端口。"""
    taken: set[int] = set()
    if not lanes_root.is_dir():
        return taken
    for ports_file in lanes_root.glob("*/ports"):
        recorded = read_ports(ports_file.parent)
        if recorded:
            taken.update(recorded)
    return taken


def create_lane(settings: ExamSettings, lane: str) -> LaneSpec:
    """建一条新的考场线：目录、端口、控制台设置、模型供应商设置和插件配置。

    控制台设置和模型供应商的设置从 ``settings.lane_template`` 那条线抄（只把项目目录换成这条线自己的）；
    插件不接经验服务，只给节点开始的固定提示。端口从 ``settings`` 写的起始端口往后找没用过的。
    """
    template = settings.lane_template
    if template is None or not (template / "console/workflow-controller-config.yaml").is_file():
        raise LaneNotBuiltError(
            f"考场线 {lane} 还没有建好，机器设置里的 lane_template（{template}）也不是一条建好的线，建不了"
        )
    taken = taken_ports(settings.lanes_root)
    web_port, hook_port = (
        free_port(settings.first_web_port, taken),
        free_port(settings.first_hook_port, taken),
    )
    home = settings.lanes_root / lane
    for part in LANE_PARTS:
        (home / part).mkdir(parents=True, exist_ok=True)
    (home / "ports").write_text(f"{web_port} {hook_port}\n", encoding="utf-8")
    config = (template / "console/workflow-controller-config.yaml").read_text(encoding="utf-8")
    (home / "console/workflow-controller-config.yaml").write_text(
        re.sub(r"^project_dir:.*$", f"project_dir: {home / 'runs'}", config, flags=re.M),
        encoding="utf-8",
    )
    # 模型供应商的设置带着密钥：只给本用户读写
    for name in ("settings.conf", "auth_state.json"):
        source = template / "settings" / name
        if source.is_file():
            shutil.copy2(source, home / "settings" / name)
            (home / "settings" / name).chmod(stat.S_IRUSR | stat.S_IWUSR)
    plugin = {**PLUGIN_CONFIG, "node_start_notes_file": str(settings.common_note)}
    config_text = yaml.safe_dump(plugin, allow_unicode=True, sort_keys=False)
    (home / "settings/plugins/crowdmemory/config.yaml").write_text(
        f"# 考场线：不接经验服务（endpoint 留空），只给节点开始的固定提示\n{config_text}",
        encoding="utf-8",
    )
    return LaneSpec(lane, web_port, hook_port)


def write_single_node_workflow(source: Path, node: str, target: Path) -> Path:
    """从完整工作流里抄出一个节点，去掉它对别的节点的依赖，写成只含它的工作流。"""
    program: dict[str, Any] = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(program, dict) or not isinstance(program.get("nodes"), list):
        raise ValueError(f"工作流文件里没有 nodes：{source}")
    matches = [
        item for item in program["nodes"] if isinstance(item, dict) and item.get("id") == node
    ]
    if len(matches) != 1:
        raise ValueError(
            f"工作流文件里叫 {node} 的节点应当正好有一个，现在有 {len(matches)} 个：{source}"
        )
    exam = {key: value for key, value in program.items() if key != "nodes"}
    exam["workflow"] = f"exam-{node}"
    exam["nodes"] = [{key: value for key, value in matches[0].items() if key != "depends_on"}]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        yaml.safe_dump(exam, allow_unicode=True, sort_keys=False, width=1000), encoding="utf-8"
    )
    return target


def compose_note(common: str, card: str | None) -> str:
    """一条线的固定提示：共用的说明，后面按情况接一张卡或不接。"""
    if card is None:
        return common.strip()
    return f"{common.strip()}\n\n\n{CARD_INTRO}\n\n{card.strip()}\n"


class NoteNotRegisteredError(RuntimeError):
    """这条线的插件配置里没有登记“这个节点读哪个提示文件”。"""


class Lane:
    """一条考场线：一个情况对应一条线，线里有自己的控制台和插件配置。"""

    def __init__(self, spec: ExamSpec, lane_spec: LaneSpec) -> None:
        self.spec = spec
        self.lane_spec = lane_spec

    @property
    def name(self) -> str:
        """线目录的名字。"""
        return self.lane_spec.lane

    @property
    def home(self) -> Path:
        """线目录。"""
        return self.spec.lanes_root / self.lane_spec.lane

    @property
    def plugin_config(self) -> Path:
        """这条线的召回插件配置。"""
        return self.home / "settings/plugins/crowdmemory/config.yaml"

    @property
    def note_path(self) -> Path:
        """这条线的固定提示文件。"""
        return (
            self.spec.generated_dir
            / "notes"
            / self.lane_spec.lane
            / "by-tag"
            / f"{self.spec.node}.md"
        )

    @property
    def work_root(self) -> Path:
        """这条线上各次运行的起始状态所在的目录。"""
        return self.home / "runs"

    def work_dir(self, number: int) -> Path:
        """第 ``number`` 次运行的目录。"""
        return self.work_root / f"exam-{self.spec.node}-{self.lane_spec.lane}_{number}"

    def free_run_number(self, taken: set[int]) -> int:
        """从 1 起最小的、既没记进节点表、目录也不存在的运行序号。"""
        number = 1
        while number in taken or self.work_dir(number).exists():
            number += 1
        return number

    def write_note(self, card: Card | None) -> Path:
        """写出这条线的固定提示（有卡就接上卡）。

        插件每次要用提示时才读这个文件，所以发起运行时只换文件里的内容。文件的位置要事先登记好（见
        ``register_note``），没有登记就发起，代理会收不到提示或者收到别的文件。
        """
        _, config = self._read_plugin_config()
        if config.get("node_start_notes_by_tag", {}).get(self.spec.node) != str(self.note_path):
            raise NoteNotRegisteredError(
                f"这条考场线还没有登记 {self.spec.node} 的提示文件（{self.note_path}）："
                "先运行 prepare，再发起运行"
            )
        common = self.spec.common_note.read_text(encoding="utf-8")
        text = compose_note(common, card.text if card else None).rstrip("\n") + "\n"
        self.note_path.parent.mkdir(parents=True, exist_ok=True)
        self.note_path.write_text(text, encoding="utf-8")
        return self.note_path

    def note_is_registered(self) -> bool:
        """这条线的插件配置里登记的是不是“这个节点读这条线的提示文件”。只看，不改。"""
        _, config = self._read_plugin_config()
        return config.get("node_start_notes_by_tag") == {self.spec.node: str(self.note_path)}

    def register_note(self) -> bool:
        """把“这个节点读这条线的提示文件”登记到这条线的插件配置里；登记变了才写文件，返回有没有改。

        插件只在控制台启动时读这份登记，之后改了配置文件它也不知道。所以登记要在控制台启动前做好，
        这是 prepare 的事；控制台已经在运行时，登记改了就要重启它。
        """
        comments, config = self._read_plugin_config()
        wanted = {self.spec.node: str(self.note_path)}
        if config.get("node_start_notes_by_tag") == wanted:
            return False
        config["node_start_notes_by_tag"] = wanted
        body = yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
        self.plugin_config.write_text("\n".join([*comments, body]), encoding="utf-8")
        return True

    def endpoint(self) -> str:
        """这条线的插件现在接着哪个经验服务：``endpoint`` 一栏的值，空串是没有接。只看，不改。"""
        _, config = self._read_plugin_config()
        return str(config.get("endpoint") or "").strip()

    def set_endpoint(self, value: str) -> str:
        """把这条线的插件改接到 ``value``（``endpoint.json`` 的路径；空串是断开），返回原来接的是哪个。

        插件只在控制台启动时（或者在控制台的设置页保存时）读这一栏，所以改完要重启这条线的控制台
        才生效，这是调用它的人的事。
        """
        comments, config = self._read_plugin_config()
        previous = self.endpoint()
        if value:
            config["endpoint"] = value
        else:
            config.pop("endpoint", None)
        body = yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
        self.plugin_config.write_text("\n".join([*comments, body]), encoding="utf-8")
        return previous

    def _read_plugin_config(self) -> tuple[list[str], dict[str, Any]]:
        """这条线的插件配置：注释行，和去掉注释以后的设置。"""
        if not self.plugin_config.is_file():
            raise LaneNotBuiltError(
                f"这条考场线还没有建好，找不到插件配置：{self.plugin_config}"
                "（机器设置里写上 lane_template，考场会自己建线）"
            )
        text = self.plugin_config.read_text(encoding="utf-8")
        comments = [line for line in text.splitlines() if line.startswith("#")]
        config: dict[str, Any] = (
            yaml.safe_load(
                "\n".join(line for line in text.splitlines() if not line.startswith("#"))
            )
            or {}
        )
        return comments, config

    def write_hook_config(self, work: Path) -> Path:
        """在运行目录里写下助手的配置：向这条线的控制台报到，以及模型供应商的设置。"""
        if self.spec.run.hook_plugin is None:
            raise ValueError("机器设置里 run.hook_plugin 没有填，助手不知道向哪条线的控制台报到")
        config: dict[str, Any] = {
            "$schema": "https://opencode.ai/config.json",
            "plugin": [
                [
                    str(self.spec.run.hook_plugin),
                    {"url": f"http://localhost:{self.lane_spec.hook_port}"},
                ]
            ],
        }
        if self.spec.run.opencode_provider:
            config["provider"] = self.spec.run.opencode_provider
        target = work / ".opencode/opencode.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        return target


@dataclass(frozen=True)
class Card:
    """固定提示里放进的一张卡：名字记进节点表，内容写进提示。"""

    name: str
    text: str


def card_for(condition: Condition, card: Card | None, irrelevant: Card) -> Card | None:
    """一种情况下固定提示里放的卡；“不带卡”和“报错以后才送卡”时没有（后者的卡由经验服务送）。"""
    if condition in (Condition.NO_CARD, Condition.CARD_ON_ERROR):
        return None
    if condition is Condition.CARD:
        if card is None:
            raise ValueError("带考卡的运行需要提供考卡")
        return card
    return irrelevant


def irrelevant_card(spec: ExamSpec) -> Card:
    """机器设置里那张无关的卡。"""
    return Card(
        f"无关卡:{spec.irrelevant_card.stem}", spec.irrelevant_card.read_text(encoding="utf-8")
    )
