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

"""节点开始的固定提示送到了没有：看插件的记录，或者看控制台的访问日志。"""

from workflow_controller.exam.delivery import delivered_in_log, delivered_in_view

STARTED = "2026-12-23T05:29:50+00:00"
FINISHED = "2026-12-23T05:31:00+00:00"


def line(second: int, size: int) -> str:
    """访问日志里一次报到的记录。"""
    return (
        f'127.0.0.1 [23/Dec/2026:05:29:{second:02d} +0000] "POST /plugins/crowdmemory/after-tool'
        f' HTTP/1.1" 200 {size} "-" "opencode/1.19.5"\n'
    )


def test_the_plugin_view_tells_whether_the_node_start_push_carried_the_note() -> None:
    carried = {
        "pushes": [
            {"where": "step", "fixed_note": False},
            {"where": "node_start", "fixed_note": True},
        ]
    }
    only_cards = {"pushes": [{"where": "node_start", "fixed_note": False}]}

    assert delivered_in_view(carried) is True
    assert delivered_in_view(only_cards) is False
    assert delivered_in_view({}) is None


def test_the_console_log_tells_from_the_size_of_the_answer() -> None:
    log = line(52, 160) + line(53, 6944) + line(54, 160) + line(59, 4244)

    assert delivered_in_log(log, STARTED, FINISHED) is True
    # 只看这次运行期间的那一段：前后的运行带没带提示不算
    assert delivered_in_log(log, "2026-12-23T05:29:54+00:00", "2026-12-23T05:29:56+00:00") is False
    assert delivered_in_log(line(53, 160), STARTED, FINISHED) is False
    # 这段时间里助手一次都没有报到
    assert delivered_in_log(line(10, 6944), STARTED, FINISHED) is None
