// Copyright (c) 2026 Workflow Controller Contributors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { describe, it, expect, vi, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import ExperiencePanel from '../plugins/crowdmemory/ExperiencePanel.vue'
import type { BackflowCard, BackflowNote, BackflowView } from '../plugins/crowdmemory/api'

// crowdmemory 经验回流面板：给用 opsbot 的人看两件事——召回了哪些经验卡、每张的效果（正向 / 负面 / 未见差别 /
// 未出现对应故障），这次运行写了哪些笔记。开头一句汇总，卡和笔记点开读全文；被否决的节点尝试不在这一页。

enableAutoUnmount(afterEach)

const NO_BODY = { symptoms: [], causes: [], steps: [] }
const ZERO = [0, 0] as [number, number]

function card(over: Partial<BackflowCard>): BackflowCard {
  return {
    memory_id: over.record_ref?.slice(3) ?? null,
    record_ref: '',
    title: '',
    summary: '',
    body: NO_BODY,
    ledger: 'trial',
    benefit: 'neutral',
    measured: false,
    pushed: { executor: 1 },
    withheld: {},
    after_failure: {},
    pits: { pushed: ZERO, withheld: ZERO },
    cost: { pushed: 0, withheld: 0 },
    followed: { pushed: ZERO, withheld: ZERO },
    evidence: [],
    earlier: null,
    origin: null,
    sent_nodes: [],
    history: [],
    ...over,
  }
}

function note(over: Partial<BackflowNote>): BackflowNote {
  return {
    record_ref: 'lr_1',
    title: '矩阵只有 13 行',
    kind: 'pitfall',
    content: { what: '现象是这样', why: '原因是那样', where: '节点 X', learned: '补全 31 行' },
    node: 'write-tiling-ut',
    at: 1797376560,
    state: 'uploaded',
    uploaded_at: 1797376600,
    memory_id: null,
    in_library: false,
    recalled: 0,
    release: null,
    published_at: null,
    ...over,
  }
}

const GOOD = card({
  record_ref: 'rr_problem-good',
  title: '算子包：build.sh 必须带 --soc',
  benefit: 'positive',
  pushed: { executor: 2 },
  sent_nodes: ['setup-op-package', 'aclnn-impl-smoke'],
  evidence: ['已下发的 2 个会话均按卡片执行'],
  body: {
    symptoms: ['bash build.sh 不带 --soc 时只打印用法并以 1 退出'],
    causes: ['模板里的 build.sh 要求显式指定 SoC 版本'],
    steps: ['构建用 bash build.sh --soc=ascend950。'],
  },
  followed: { pushed: [2, 2], withheld: ZERO },
  history: [
    {
      session_id: 'c7e8615498f8',
      node: 'setup-op-package',
      verifier: false,
      attempt: 1,
      status: 'passed',
      arm: 'pushed',
      after_recall: false,
      at: 1797370000,
      own_pit: null,
      followed: true,
    },
  ],
})
const BAD = card({
  record_ref: 'rr_problem-bad',
  title: '一张添了乱的卡',
  benefit: 'mixed',
  pushed: { executor: 3 },
  sent_nodes: ['gen-golden', 'gen-golden', 'blackbox-gen'],
  evidence: ['送到的 3 个会话里 2 个踩了它讲的坑'],
  pits: { pushed: [2, 3], withheld: ZERO },
})
const QUIET = [
  // its pit came once with the card there: something to compare, short of the bar for 负面
  card({
    record_ref: 'rr_problem-quiet-a',
    title: '看不出效果的一张',
    pushed: { executor: 2 },
    sent_nodes: ['gen-golden'],
    measured: true,
    pits: { pushed: [1, 2], withheld: ZERO },
    evidence: ['已下发的 2 个会话中 1 个出现对应故障'],
  }),
  // its pit never came in this run: there was nothing to judge it by
  card({ record_ref: 'rr_problem-quiet-b', title: '看不出效果的另一张', pushed: { executor: 1 }, sent_nodes: ['gen-golden'] }),
]
const CONTROL = card({
  record_ref: 'rr_problem-control',
  title: '后台启动 xpu-server 时 shell 工具超时',
  pushed: {},
  withheld: { executor: 1 },
  pits: { pushed: ZERO, withheld: [1, 1] },
  evidence: ['未下发的 1 个会话中 1 个出现对应故障，耗时 1 分钟（上限）'],
})
const NOTES = [
  note({ record_ref: 'lr_1', in_library: true, memory_id: 'problem-1', recalled: 1 }),
  note({ record_ref: 'lr_2', title: 'ps/ss 后接复合命令报 syntax error', node: 'setup-xpu-server', state: 'uploading', uploaded_at: null }),
]

const VIEW: BackflowView = {
  run_id: 'run1',
  status: 'running',
  started: 1797369600,
  ended: null,
  refused_attempts: [
    { at: 1797369900, node: 'knowledge-preflight', attempt: 1, minutes: 0, verifier: null, verdict: [] },
  ],
  counters: {
    pushed: { executor: 8, verifier: 2 },
    withheld: { executor: 1 },
    after_failure_pushed: 0,
    after_failure_withheld: 0,
  },
  cards: [QUIET[1]!, QUIET[0]!, CONTROL, BAD, GOOD],
  notes: NOTES,
  timeline: [
    {
      at: 1797370010,
      kind: 'pushed',
      benefit: 'neutral',
      trigger: 'session_start',
      node: 'setup-op-package',
      record_ref: 'rr_problem-good',
      card: GOOD.title!,
    },
    {
      at: 1797370100,
      kind: 'recall',
      benefit: 'positive',
      trigger: 'after_failure',
      node: 'gen-golden',
      record_ref: 'rr_problem-x',
      card: '另一张卡',
      command: 'python3 -c "import csv"',
      recovered_in: 3,
    },
    { at: 1797376560, kind: 'note', benefit: 'neutral', node: 'write-tiling-ut', record_ref: 'lr_1', note: NOTES[0]!.title },
    { at: 1797376660, kind: 'published', benefit: 'positive', node: 'write-tiling-ut', record_ref: 'lr_1', note: NOTES[0]!.title },
  ],
  sources: { release: 'release-1', release_at: 1797376000, history_logs: 1 },
  built_at: 1797377000,
  errors: {},
}

function reply(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

function mountPanel(props: Record<string, unknown> = {}) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
  return mount(ExperiencePanel, { props: { runId: 'run1', terminal: true, ...props }, global: { plugins: [router] } })
}

afterEach(() => {
  vi.useRealTimers()
  globalThis.fetch = vi.fn<typeof fetch>()
})

describe('ExperiencePanel', () => {
  it('says in one sentence what was recalled and how it went, then lists the cards with their effect', async () => {
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    const wrapper = mountPanel()
    await flushPromises()

    expect(globalThis.fetch).toHaveBeenCalledWith(
      '/api/v1/plugins/crowdmemory/runs/run1/backflow',
      expect.anything(),
    )
    const summary = wrapper.find('.ex-summary').text()
    // a card with evidence both ways counts under 负面, and the sentence says so; the cards that show nothing either
    // way are counted apart: compared and found no difference, or their fault never came
    expect(summary).toContain('召回经验卡 4 张：正向 1、负面 1、未见差别 1、未出现对应故障 1（无从判断）')
    expect(summary).toContain('负面中 1 张正负兼有')
    expect(summary).toContain('对照组 1 张')
    expect(summary).toContain('1 张出现对应故障')
    expect(summary).toContain('产出笔记 2 条：已入库 1、后续节点召回 1 条')
    expect(summary).not.toContain('此前运行的对照')
    // positive first, negative next, the ones that show nothing after them, in the reader's words
    expect(wrapper.findAll('.ex-card:not(.ex-card--note) .ex-effect').map((item) => item.text())).toEqual([
      '正向',
      '正负都有',
      '未见差别',
      '未出现对应故障',
    ])
    expect(wrapper.findAll('.ex-card:not(.ex-card--note) .ex-title').map((item) => item.text())).toEqual([
      GOOD.title,
      BAD.title,
      QUIET[0]!.title,
      QUIET[1]!.title,
    ])
    // the reading tiles, the failure count and the internal words are gone from the page
    expect(wrapper.find('.bf-tile').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('未通过的节点尝试')
    expect(wrapper.text()).not.toContain('扣留')
    // the timeline is there, folded away at the bottom
    expect(wrapper.findAll('.ex-fold')[1]!.text()).toContain('时间线')
  })

  it('shows what a card says and what it did in this run when its effect is opened', async () => {
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    const wrapper = mountPanel()
    await flushPromises()
    expect(wrapper.find('.ex-detail').exists()).toBe(false)

    const row = wrapper.findAll('.ex-card:not(.ex-card--note)')[0]!
    expect(row.find('.ex-line').text()).toBe('下发至 2 个节点；已下发的 2 个会话均按卡片执行')
    await row.trigger('click')
    const detail = row.find('.ex-detail').text()
    expect(detail).toContain('现象')
    expect(detail).toContain('bash build.sh 不带 --soc 时只打印用法并以 1 退出')
    expect(detail).toContain('原因')
    expect(detail).toContain('模板里的 build.sh 要求显式指定 SoC 版本')
    expect(detail).toContain('做法')
    expect(detail).toContain('构建用 bash build.sh --soc=ascend950。')
    expect(detail).toContain('setup-op-package 第 1 次')
    expect(detail).toContain('setup-op-package 第 1 次是')  // delivered, judged, passed
    expect(detail).toContain('试用中')
    expect(row.find('a.ex-link').attributes('href')).toBe('/session/c7e8615498f8')
    // a card with nothing to judge by says so instead of showing an empty box
    await row.trigger('click')
    const quiet = wrapper.findAll('.ex-card:not(.ex-card--note)')[3]!
    expect(quiet.find('.ex-line').text()).toBe('下发至 1 个节点')
    await quiet.trigger('click')
    expect(quiet.find('.ex-detail').text()).toContain('该卡片暂无正文')
    expect(quiet.find('.ex-detail').text()).toContain('该卡片的执行方式无法从命令中识别')
  })

  it('says when a card reached a session only after a failure, and counts a control card on this run alone', async () => {
    // held back when the session began, the pit came, the recall brought it in: the row says so
    const RECALLED = card({
      record_ref: 'rr_problem-recalled',
      title: 'setsid 后台启动命令超时 124',
      benefit: 'positive',
      pushed: {},
      withheld: { executor: 1 },
      after_failure: { pushed: 1 },
      sent_nodes: ['setup-xpu-server'],
      pits: { pushed: ZERO, withheld: [1, 1] },
      // the session did get the card: the pit it met before that is not told as a session left without the card
      evidence: [
        '已下发的 1 个会话在拿到卡之前已出现对应故障',
        '此前 14 次运行：未下发 25 个会话中 4 个出现对应故障；已下发 1 个会话中 0 个出现',
      ],
      earlier: { runs: 14, with: [0, 1], without: [4, 25] },
      history: [
        {
          session_id: 'b579027b177c',
          node: 'setup-xpu-server',
          verifier: false,
          attempt: 1,
          status: 'passed',
          arm: 'pushed',
          after_recall: true,
          at: 1797399791,
          own_pit: true,
          followed: null,
        },
      ],
    })
    // its pit showed in earlier runs only: nothing this run can be credited with
    const HISTORY_ONLY = card({
      record_ref: 'rr_problem-history-only',
      title: '只在此前运行里出过故障',
      pushed: {},
      withheld: { executor: 1 },
      evidence: ['此前 9 次运行：未下发 9 个会话中 1 个出现对应故障'],
      earlier: { runs: 9, with: [0, 0], without: [1, 9] },
    })
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({ ...VIEW, cards: [HISTORY_ONLY, RECALLED, ...VIEW.cards] }),
    )
    const wrapper = mountPanel()
    await flushPromises()

    const summary = wrapper.find('.ex-summary').text()
    expect(summary).toContain('召回经验卡 5 张：正向 2、负面 1、未见差别 1、未出现对应故障 1（无从判断）')
    expect(summary).toContain('对照组 2 张（1 张出现对应故障）')
    // what earlier runs show is said on its own line, for reference: it does not change the cards' readings
    expect(summary).toContain(
      '此前运行的对照（1 个控制台的记录）：1 张卡在未下发它的会话里出现过对应故障；只作参考，不计入正向',
    )
    expect(summary).not.toContain('其中')
    const row = wrapper.findAll('.ex-card:not(.ex-card--note)')[1]!
    expect(row.find('.ex-effect').text()).toBe('正向')
    expect(row.find('.ex-line').text()).toBe(
      '下发至 1 个节点，失败后召回 1 次；已下发的 1 个会话在拿到卡之前已出现对应故障',
    )
    await row.trigger('click')
    const detail = row.find('.ex-detail').text()
    expect(detail).toContain('已下发的 1 个会话在拿到卡之前已出现对应故障')
    // the session was not left without the card: no line says it was among those that were
    expect(detail).not.toContain('未下发的 1 个会话中')
    expect(detail).toContain('此前 14 次运行：未下发 25 个会话中 4 个出现对应故障；已下发 1 个会话中 0 个出现')
    expect(detail).toContain('命中后未下发 1 次（对照组）')
    const cells = row.findAll('.ex-tr:not(.ex-tr--head) span').map((cell) => cell.text())
    expect(cells.slice(0, 3)).toEqual(['setup-xpu-server 第 1 次', '失败后', '是'])
  })

  it('lists a card that only reached its session by recall among the recalled ones, its pit told as met before the card came', async () => {
    // the shape of run 210 in the second e2e round: the pit came, the recall brought the card in, the command
    // recovered. The session got the card, so it is not one of the sessions left without it.
    const RECALLED_ONLY = card({
      record_ref: 'rr_problem-recalled-only',
      title: 'ValueError: unsupported format character',
      benefit: 'positive',
      pushed: {},
      withheld: {},
      after_failure: { pushed: 1 },
      sent_nodes: ['gen-post'],
      pits: { pushed: ZERO, withheld: [1, 1] },
      cost: { pushed: 0, withheld: 1 },
      evidence: ['已下发的 1 个会话在拿到卡之前已出现对应故障'],
      history: [
        {
          session_id: 'b579027b177c',
          node: 'gen-post',
          verifier: false,
          attempt: 1,
          status: 'passed',
          arm: 'pushed',
          after_recall: true,
          at: 1797399791,
          own_pit: true,
          followed: null,
        },
      ],
    })
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({ ...VIEW, cards: [RECALLED_ONLY], notes: [] }),
    )
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('.ex-summary').text()).toBe('召回经验卡 1 张：正向 1、负面 0、未见差别 0、未出现对应故障 0（无从判断） 尚未产出笔记')
    // it was sent, so it is not a control card: no fold of cards left unsent (the only fold is the timeline)
    expect(wrapper.findAll('.ex-fold').map((fold) => fold.text())).toEqual(['时间线'])
    const row = wrapper.find('.ex-card:not(.ex-card--note)')
    expect(row.find('.ex-effect').text()).toBe('正向')
    expect(row.find('.ex-line').text()).toBe(
      '下发至 1 个节点，失败后召回 1 次；已下发的 1 个会话在拿到卡之前已出现对应故障',
    )
    expect(wrapper.text()).not.toContain('未下发的 1 个会话中')
  })

  it('lists a card whose pit came in a session it was never offered to, and does not call the run empty', async () => {
    // neither pushed nor withheld anywhere in the run: the session fell into its pit with no card at all
    const UNOFFERED = card({
      record_ref: 'rr_problem-unoffered',
      title: 'ValueError: unsupported format character',
      pushed: {},
      benefit: 'positive',
      pits: { pushed: ZERO, withheld: [1, 1] },
      cost: { pushed: 0, withheld: 1 },
      evidence: ['未下发的 1 个会话中 1 个出现对应故障，耗时 1 分钟（上限）'],
      history: [
        {
          session_id: 'f5667dac16fd',
          node: 'gen-post',
          verifier: false,
          attempt: 1,
          status: 'passed',
          arm: 'withheld',
          after_recall: false,
          at: null,
          own_pit: true,
          followed: null,
        },
      ],
    })
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({ ...VIEW, cards: [UNOFFERED], notes: [], counters: { pushed: {}, withheld: {}, after_failure_pushed: 0, after_failure_withheld: 0 } }),
    )
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('.ex-summary').text()).toBe('尚未召回经验卡 · 对照组 1 张（1 张出现对应故障）尚未产出笔记')
    expect(wrapper.find('.ex-fold').text()).toContain('未下发的 1 张（对照组）')
    await wrapper.get('.n-collapse-item__header-main').trigger('click') // open the fold
    await flushPromises()
    const row = wrapper.find('.ex-fold .ex-card')
    expect(row.find('.ex-line').text()).toBe('未下发的 1 个会话中 1 个出现对应故障，耗时 1 分钟（上限）')
    await row.trigger('click')
    expect(row.find('.ex-detail').text()).toContain('未下发的 1 个会话中 1 个出现对应故障，耗时 1 分钟（上限）')
  })

  it('counts the withheld receipts at the foot in words that cannot be read as the cards never sent', async () => {
    // a run where the card's pit came but the Runtime never offered the card: no withheld receipt at all
    const UNOFFERED = card({
      record_ref: 'rr_problem-unoffered',
      title: 'ValueError: unsupported format character',
      pushed: {},
      withheld: {},
      after_failure: { pushed: 0, withheld: 0 },
      benefit: 'positive',
      pits: { pushed: ZERO, withheld: [1, 1] },
      cost: { pushed: 0, withheld: 1 },
      evidence: ['未下发的 1 个会话中 1 个出现对应故障，耗时 1 分钟（上限）'],
      history: [],
    })
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({ ...VIEW, cards: [UNOFFERED], notes: [], counters: { pushed: {}, withheld: {}, after_failure_pushed: 0, after_failure_withheld: 0 } }),
    )
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.find('.ex-summary').text()).toContain('对照组 1 张（1 张出现对应故障）')
    // the fold counts cards never sent; the foot counts receipts: with none withheld it does not open with "未下发 0 次"
    expect(wrapper.find('.ex-fold').text()).toContain('未下发的 1 张（对照组）')
    expect(wrapper.find('.ex-foot').text().startsWith('下发 0 次、命中后未下发 0 次（对照组） · ')).toBe(true)
    // a card sent to some sessions and withheld from others: the same words on the foot and on its line
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({
        ...VIEW,
        cards: [{ ...GOOD, withheld: { executor: 2 }, after_failure: { pushed: 0, withheld: 0 } }],
        counters: { pushed: { executor: 2 }, withheld: { executor: 2 }, after_failure_pushed: 0, after_failure_withheld: 0 },
      }),
    )
    await wrapper.setProps({ runId: 'run2' })
    await flushPromises()
    expect(wrapper.find('.ex-foot').text()).toContain('下发 2 次、命中后未下发 2 次（对照组）')
    await wrapper.find('.ex-card:not(.ex-card--note)').trigger('click')
    expect(wrapper.find('.ex-card:not(.ex-card--note) .ex-meta').text()).toContain('命中后未下发 2 次（对照组）')
  })

  it('keeps the cards that were held back as the control in a fold, and filters the list by effect', async () => {
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    const wrapper = mountPanel()
    await flushPromises()
    expect(wrapper.find('.ex-fold').text()).toContain('未下发的 1 张（对照组）')

    const chip = (label: string) => wrapper.findAll('button').find((button) => button.text().includes(label))!
    await chip('正向').trigger('click')
    expect(wrapper.findAll('.ex-card:not(.ex-card--note) .ex-title').map((item) => item.text())).toEqual([GOOD.title])
    // a card with evidence both ways counts under 负面
    await chip('负面').trigger('click')
    expect(wrapper.findAll('.ex-card:not(.ex-card--note) .ex-title').map((item) => item.text())).toEqual([BAD.title])
    // the two readings that show nothing are filtered apart
    await chip('未见差别').trigger('click')
    expect(wrapper.findAll('.ex-card:not(.ex-card--note) .ex-title').map((item) => item.text())).toEqual([QUIET[0]!.title])
    await chip('未出现对应故障').trigger('click')
    expect(wrapper.findAll('.ex-card:not(.ex-card--note) .ex-title').map((item) => item.text())).toEqual([QUIET[1]!.title])
    await chip('全部').trigger('click')
    expect(wrapper.findAll('.ex-card:not(.ex-card--note)')).toHaveLength(4)
  })

  it('tells what earlier runs show on its own line, and how many consoles it read', async () => {
    // its pit came in earlier runs without the card, and did not come in this run with it: worth knowing, not a
    // reading of this run
    const KEPT = card({
      record_ref: 'rr_problem-kept',
      title: '此前出过故障、这次下发后未出现',
      pushed: { executor: 2 },
      sent_nodes: ['gen-golden'],
      measured: true,
      pits: { pushed: [0, 2], withheld: ZERO },
      evidence: ['此前 9 次运行：未下发 9 个会话中 1 个出现对应故障'],
      earlier: { runs: 9, with: [0, 0], without: [1, 9] },
    })
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({ ...VIEW, cards: [KEPT, ...VIEW.cards], sources: { ...VIEW.sources, history_logs: 4 } }),
    )
    const wrapper = mountPanel()
    await flushPromises()
    const summary = wrapper.find('.ex-summary').text()
    expect(summary).toContain('此前运行的对照（4 个控制台的记录）：1 张卡在未下发它的会话里出现过对应故障，其中 1 张本次运行下发后未出现')
  })

  it('lists the notes this run wrote and lets each be read in full', async () => {
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    const wrapper = mountPanel()
    await flushPromises()
    const rows = wrapper.findAll('.ex-card--note')
    expect(rows.map((row) => row.find('.ex-title').text())).toEqual(['矩阵只有 13 行', 'ps/ss 后接复合命令报 syntax error'])
    expect(rows[0]!.text()).toContain('已入库')
    expect(rows[0]!.find('.ex-line').text()).toContain('write-tiling-ut')
    expect(rows[0]!.find('.ex-line').text()).toContain('后续节点召回 1 次')
    expect(rows[1]!.text()).toContain('上传中')
    expect(wrapper.find('.ex-card--note .ex-body').exists()).toBe(false)

    await rows[0]!.trigger('click')
    const body = rows[0]!.find('.ex-body').text()
    for (const expected of ['现象现象是这样', '原因原因是那样', '适用范围节点 X', '解决方法补全 31 行']) {
      expect(body).toContain(expected)
    }
  })

  it('hands the view to the run page and reads it once even when its tab is not the one shown', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    const wrapper = mountPanel({ terminal: false, active: false })
    await flushPromises()
    // the run page shows refused attempts in its header, so the first read does not wait for the tab
    expect(globalThis.fetch).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('loaded')?.[0]?.[0]).toMatchObject({ run_id: 'run1' })

    await vi.advanceTimersByTimeAsync(90_000)
    expect(globalThis.fetch).toHaveBeenCalledTimes(1)
    await wrapper.setProps({ active: true })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(30_000)
    expect(globalThis.fetch).toHaveBeenCalledTimes(3)
  })
})
