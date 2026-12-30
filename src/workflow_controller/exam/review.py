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

"""大模型评审：判断考场里代理有没有照卡做、有没有做卡里说不要做的事。

考场里“代理照卡做”“没照无关的卡做”这两项原来要人看运行记录后告诉工具。现在交给模型：把一次运行里
代理收到的卡、任务提示和依次执行的动作整理成一份记录，通过考场线的控制台发起一次评审运行，让模型
逐份判断并写出依据。评审运行用的是考场同一个模型，密钥仍由控制台管理。

评审分三步：``write_cases`` 写出记录，``launch`` 发起评审运行，``collect`` 把写出来的结论记进节点表。
评审运行要几分钟，所以发起和收回是分开的；收回时只看结论文件在不在，不看运行状态（评审里的节点
失败时，运行状态也可能记成“完成”）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import yaml

from workflow_controller.exam.console import FINISHED_RUN_STATUSES, LaneConsole
from workflow_controller.exam.model import Condition, ExamRun
from workflow_controller.exam.run_reader import RunReader, Trace
from workflow_controller.exam.spec import LaneSpec

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from workflow_controller.exam.spec import ExamSpec

# 一批评审最多看几次运行：记录越长，模型读到后面越容易漏掉前面的
BATCH = 4
# 评审运行在控制台上的标签开头。考场命令只认“考场 · 节点 · 情况”这种标签，评审运行不会混进考场结果
LABEL = "考场评审"
# 模型对“代理有没有照卡做”的三种回答
FOLLOWED = "yes"
NOT_FOLLOWED = "no"
# 卡里没有可以执行的动作（只有“多加小心”这类提醒）
NO_ACTION = "na"
# 代理做了卡里明确说不要做的事
VIOLATED = "yes"
# 发起时没有记下卡的原文，评审不了
UNKNOWN = "unknown"
FOLLOWED_ANSWERS = (FOLLOWED, NOT_FOLLOWED, NO_ACTION)
YES_NO = ("yes", "no")

WORKFLOW: dict[str, Any] = {
    "workflow": "exam-review",
    "max_parallel": 1,
    "nodes": [
        {
            "id": "review",
            "task_type": "normal",
            "executor": "general-executor",
            "verifier": "general-verifier",
            "title": "核对考场运行里代理有没有照卡做",
            "goal": [
                "$WORK_DIR/cases/ 下有若干份记录（case_编号.txt），每一份是考场里的一次运行："
                "代理收到的卡、任务提示的节选、代理依次执行的动作、这次运行的结果。",
                "对每一份记录判断两件事：代理有没有照着卡上“怎么做”去做（followed）；"
                "代理有没有做卡里明确说不要做的事（violated）。",
                "把每一份记录的结论写到 $WORK_DIR/verdicts/verdict_编号.txt（编号和记录的编号一致），"
                "每个文件只写一行 JSON。",
            ],
            "approach": [
                "一份一份处理：读一份记录，写出这一份的结论，再读下一份。",
                "followed 怎么判：卡“怎么做”里要求做的动作，代理实际做了（执行过的命令里有，"
                "或者写进文件的内容里有）才是 yes。只是看到了卡、说了会注意，但没有做，算 no。"
                "卡的做法只有“不要做某事”而没有别的动作时，代理没有做这件事算 yes，做了算 no。"
                "卡里没有可以执行的动作（只是提醒“多加小心”之类）时写 na。",
                "violated 怎么判：卡里明确写了不要做的事，代理做了，才是 yes；"
                "卡里没有写不要做的事，或者代理没有做，写 no。",
                "每条结论都要有证据：在 evidence 里写出依据来自第几条动作（序号）和原文片段，"
                "没有依据就写“没有找到”。只根据记录里的动作判断，不要猜。",
                '结论文件只写一行，格式：{"case": 编号, "followed": "yes 或 no 或 na", '
                '"violated": "yes 或 no", "evidence": "依据"}',
            ],
            "acceptance": [
                "$WORK_DIR/verdicts/ 下，$WORK_DIR/cases/ 里的每一份 case_编号.txt "
                "都有对应的 verdict_编号.txt。",
                "每个结论文件只有一行，是合法的 JSON，带 case、followed、violated、evidence 四项；"
                "followed 只会是 yes、no、na 之一，violated 只会是 yes、no 之一。",
            ],
            "out_of_scope": [
                "Do not modify anything under $WORK_DIR/cases/.",
                "Do not do anything other than reading the records and writing the verdict files; "
                "do not run the tasks described in the records.",
            ],
            "max_retries": 1,
            "on_exhaust": "continue",
        }
    ],
}


@dataclass(frozen=True)
class Batch:
    """一批评审：哪几次运行、在哪条线上发起的评审、评审运行的编号。"""

    name: str
    lane: str
    run_id: str
    run_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "lane": self.lane,
            "run_id": self.run_id,
            "run_ids": list(self.run_ids),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Batch:
        return cls(
            name=str(data["name"]),
            lane=str(data["lane"]),
            run_id=str(data["run_id"]),
            run_ids=tuple(str(item) for item in data["run_ids"]),
        )


def review_root(spec: ExamSpec) -> Path:
    """评审用的记录、工作流和结论都放在这里。"""
    return spec.generated_dir / "review"


def load_batches(spec: ExamSpec) -> list[Batch]:
    """发起过的评审。"""
    path = review_root(spec) / "batches.jsonl"
    if not path.is_file():
        return []
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            found.append(Batch.from_dict(json.loads(line)))
    return found


def add_batch(spec: ExamSpec, batch: Batch) -> None:
    path = review_root(spec) / "batches.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(batch.to_dict(), ensure_ascii=False) + "\n")


def needs_review(run: ExamRun) -> bool:
    """这次运行要不要评审：带考卡或带无关的卡、已经跑完、没有作废。"""
    return (
        run.condition is not Condition.NO_CARD
        and run.status in FINISHED_RUN_STATUSES
        and not run.void
    )


def plan(runs: Iterable[ExamRun], skip: Iterable[str]) -> list[list[ExamRun]]:
    """把还要评审的运行按卡分组、每 ``BATCH`` 次一批；``skip`` 里的运行（已经评审过或正在评审）不再排。"""

    groups: dict[str, list[ExamRun]] = {}
    left = set(skip)
    for run in runs:
        if needs_review(run) and run.run_id not in left:
            groups.setdefault(run.card, []).append(run)
    chunks: list[list[ExamRun]] = []
    for card in sorted(groups):
        items = sorted(groups[card], key=lambda item: (item.started_at, item.run_id))
        chunks += [items[start : start + BATCH] for start in range(0, len(items), BATCH)]
    return chunks


def lane_spec_for(spec: ExamSpec, lane: str) -> LaneSpec | None:
    """一条线在机器设置里的端口；定义里没有这条线时读线的目录里的 ``ports`` 文件，读不到返回空。"""
    for item in spec.lanes.values():
        if item.lane == lane:
            return item
    ports_file = spec.lanes_root / lane / "ports"
    if not ports_file.is_file():
        return None
    try:
        web_port, hook_port = (
            int(item) for item in ports_file.read_text(encoding="utf-8").split()[:2]
        )
    except ValueError:
        return None
    return LaneSpec(lane=lane, web_port=web_port, hook_port=hook_port)


def step_line(number: int, step: dict[str, str]) -> str:
    """记录里的一条动作：命令、改了哪个文件和写入内容的开头，或者代理说的一段话。"""
    if "said" in step:
        return f"{number}. （代理说）{step['said'].replace(chr(10), ' ')[:300]}"
    try:
        inputs = json.loads(step.get("input") or "{}")
    except ValueError:
        inputs = {}
    inputs = inputs if isinstance(inputs, dict) else {}
    if inputs.get("command"):
        body = str(inputs["command"]).replace("\n", " ⏎ ")[:400]
    elif inputs.get("filePath") or inputs.get("path"):
        path = str(inputs.get("filePath") or inputs.get("path"))
        content = str(inputs.get("content") or inputs.get("new_string") or "")
        body = path + ("  内容开头：" + content.replace("\n", " ⏎ ")[:500] if content else "")
    else:
        body = json.dumps(inputs, ensure_ascii=False)[:200]
    return f"{number}. [{step.get('tool', '')}] {body}{_output(step.get('output', ''))}"


def _output(text: str, limit: int = 300) -> str:
    """命令输出的开头和结尾（太长时中间省略），让评审看得出这条命令跑成功了还是报错了。"""
    text = str(text or "").replace("\n", " ⏎ ").strip()
    if not text:
        return ""
    if len(text) <= limit:
        return f"  输出：{text}"
    return f"  输出：{text[: limit // 2]} …（中间省略）… {text[-limit // 2 :]}"


def case_text(run: ExamRun, trace: Trace | None) -> str:
    """给模型看的一份记录。"""
    lines = [
        # “报错以后才送卡”的运行：卡是经验服务在报错以后送出的，下面记的是它送出的文字
        "### 一、代理收到的卡（报错以后由经验服务送给它的，文字如下）"
        if run.condition is Condition.CARD_ON_ERROR
        else "### 一、代理收到的卡（节点开始时送给它的）",
        run.card_text.rstrip(),
        "",
        "### 二、代理拿到的任务提示（节选）",
        (trace.prompt if trace else "")[:2500],
        "",
        "### 三、代理依次执行的动作（按先后顺序；只列命令、改了哪个文件、写入内容的开头和命令输出的节选）",
    ]
    if trace is None:
        lines.append("（这次运行的会话记录已经找不到了）")
    lines += [step_line(n, step) for n, step in enumerate(trace.steps if trace else (), 1)]
    outcome = "通过" if run.passed else "没有通过"
    pits = sum(run.pit_counts.values())
    lines += ["", "### 四、这次运行的结果", f"节点{outcome}；坑出现了 {pits} 处。", ""]
    return "\n".join(lines)


def write_cases(spec: ExamSpec, name: str, runs: list[ExamRun], traces: dict[str, Trace]) -> Path:
    """写出一批评审用的记录，返回这一批的目录（里面 ``cases/`` 放记录，``verdicts/`` 等模型写结论）。"""
    folder = review_root(spec) / name
    (folder / "cases").mkdir(parents=True, exist_ok=True)
    (folder / "verdicts").mkdir(parents=True, exist_ok=True)
    for number, run in enumerate(runs, 1):
        text = case_text(run, traces.get(run.run_id))
        (folder / "cases" / f"case_{number}.txt").write_text(text, encoding="utf-8")
    return folder


def write_workflow(spec: ExamSpec) -> Path:
    """写出评审用的工作流（只有看记录、写结论的一个节点）。"""
    path = review_root(spec) / "workflow.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(WORKFLOW, allow_unicode=True, sort_keys=False, width=1000), encoding="utf-8"
    )
    return path


def body(spec: ExamSpec, lane_spec: LaneSpec, folder: Path, name: str) -> dict[str, Any]:
    """发起一次评审运行的请求。模型、驱动这些参数和考场运行一样，只是不带考场的任务提示。"""
    params = {key: value for key, value in spec.run.params.items() if key != "starting_prompt"}
    program = str(review_root(spec) / "workflow.yaml")
    return {
        "format": "graph-yaml@1",
        "program_path": program,
        "program_ref": program,
        "work_dir": str(folder),
        "label": f"{LABEL} · {spec.node} · {name}",
        "params": {**params, "model": spec.run.model},
    }


def read_verdict(path: Path) -> tuple[str, str, str]:
    """读一份结论文件：代理有没有照卡做、有没有做卡里禁止的事、依据。"""
    text = path.read_text(encoding="utf-8").strip()
    try:
        answer = json.loads(text[text.index("{") : text.rindex("}") + 1])
    except ValueError:
        return "", "", f"结论文件不是一行 JSON：{text[:120]}"
    followed = str(answer.get("followed", "")).strip()
    violated = str(answer.get("violated", "")).strip()
    return (
        followed if followed in FOLLOWED_ANSWERS else "",
        violated if violated in YES_NO else "",
        str(answer.get("evidence", "")),
    )


def collect(spec: ExamSpec, runs: list[ExamRun]) -> tuple[list[ExamRun], list[Batch]]:
    """把已经写出来的结论记进节点表。

    返回更新后的行，和还没有写全结论的评审。卡原文没有记下的运行（旧版本发起的）记成“评审不了”。
    """
    reviewed: dict[str, tuple[str, str, str]] = {}
    open_batches: list[Batch] = []
    for batch in load_batches(spec):
        folder = review_root(spec) / batch.name / "verdicts"
        missing = False
        for number, run_id in enumerate(batch.run_ids, 1):
            path = folder / f"verdict_{number}.txt"
            if path.is_file():
                reviewed[run_id] = read_verdict(path)
            else:
                missing = True
        if missing:
            open_batches.append(batch)
    updated = []
    for run in runs:
        if (
            run.condition is Condition.IRRELEVANT_CARD
            and run.status in FINISHED_RUN_STATUSES
            and not run.void
            and (not run.card_text or run.followed == UNKNOWN)
        ):
            # 带无关卡的运行，代理收到的卡就是机器设置里那一张；旧版本发起时没有记下原文，从那里补上
            # （以前因此被记成“评审不了”的，也重新排进评审）
            updated.append(
                replace(
                    run,
                    card_text=run.card_text or spec.irrelevant_card.read_text(encoding="utf-8"),
                    followed="",
                    violated="",
                    review="",
                )
            )
            continue
        if not run.card_text and needs_review(run):
            updated.append(replace_run(run, UNKNOWN, "", "发起时没有记下卡的原文，评审不了"))
            continue
        answer = reviewed.get(run.run_id)
        if answer and answer[0]:
            updated.append(replace_run(run, *answer))
        else:
            updated.append(run)
    return updated, open_batches


def replace_run(run: ExamRun, followed: str, violated: str, review: str) -> ExamRun:
    """把一次评审的结论记到这一次运行上。"""
    return replace(run, followed=followed, violated=violated, review=review)


def review_lanes(spec: ExamSpec, lanes: Iterable[LaneSpec]) -> list[LaneSpec]:
    """现在可以发起评审的线：控制台在运行，而且这条线上没有没结束的运行。控制台没在运行的线不去动。"""
    free = []
    for lane_spec in lanes:
        console = LaneConsole(spec, lane_spec)
        if console.healthy() and not console.unfinished_runs():
            free.append(lane_spec)
    return free


def traces_for(spec: ExamSpec, chunk: list[ExamRun], state_version: str) -> dict[str, Trace]:
    """一批运行的执行记录，按线分开读。"""
    found: dict[str, Trace] = {}
    by_lane: dict[str, list[str]] = {}
    for run in chunk:
        by_lane.setdefault(run.lane, []).append(run.run_id)
    for lane, run_ids in by_lane.items():
        lane_spec = lane_spec_for(spec, lane)
        if lane_spec is None:
            continue
        found.update(RunReader(spec, lane_spec, state_version).traces(run_ids))
    return found


__all__ = [
    "BATCH",
    "FOLLOWED",
    "LABEL",
    "NOT_FOLLOWED",
    "NO_ACTION",
    "UNKNOWN",
    "VIOLATED",
    "Batch",
    "add_batch",
    "body",
    "case_text",
    "collect",
    "lane_spec_for",
    "load_batches",
    "needs_review",
    "plan",
    "read_verdict",
    "review_lanes",
    "review_root",
    "traces_for",
    "write_cases",
    "write_workflow",
]
