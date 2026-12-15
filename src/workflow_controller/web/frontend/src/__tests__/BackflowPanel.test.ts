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
import BackflowPanel from '../plugins/crowdmemory/BackflowPanel.vue'
import type { BackflowCard, BackflowView } from '../plugins/crowdmemory/api'

// crowdmemory 知识回流面板：好处和坏处放在最前面，点一条看依据；看不出差别的卡片默认收起、小字；
// 运行中定时刷新，运行结束即停；所在页签不在眼前时不刷新。

enableAutoUnmount(afterEach)

const QUIET = [0, 0] as [number, number]

function card(over: Partial<BackflowCard>): BackflowCard {
  return {
    memory_id: over.record_ref?.slice(3) ?? null,
    record_ref: '',
    title: '',
    summary: '',
    kind: 'problem_resolution',
    ledger: 'trial',
    benefit: 'neutral',
    pushed: { executor: 1 },
    withheld: { executor: 1 },
    after_failure: {},
    pits: { pushed: QUIET, withheld: QUIET },
    cost: { pushed: 0, withheld: 0 },
    followed: { pushed: QUIET, withheld: QUIET },
    first_try: { pushed: QUIET, withheld: QUIET },
    evidence: [],
    origin: null,
    nodes: ['kernel-bringup'],
    history: [],
    ...over,
  }
}

const VIEW: BackflowView = {
  run_id: 'run1',
  status: 'stopped',
  started: 1797219078,
  ended: 1797321683,
  highlights: [
    {
      tone: 'good',
      kind: 'saved',
      title: '没推卡时踩坑的代价',
      value: '28 分钟',
      count: 2,
      events: [
        {
          at: 1797256559,
          node: 'kernel-impl:branch-1-kernel-bringup',
          attempt: 1,
          card: '本机 TTK 命令的两个参数：--plat Ascend950PR_957b 和 --devices 0',
          minutes: 28,
          failed_attempt: true,
          command: 'python3 -m ttk kernel -i cases.csv',
        },
      ],
      detail: '卡被扣留的会话里踩了这张卡讲的坑（报错签名对得上）。这是上限。',
    },
    {
      tone: 'bad',
      kind: 'not_followed',
      title: '卡到了，命令里没照做',
      value: '4 次',
      count: 4,
      events: [{ card: '算子包：build.sh 必须带 --soc', arm: 'withheld' }],
      detail: '有照做核对、而那个会话没照卡上的做法做的次数。',
    },
    {
      tone: 'info',
      kind: 'first_try',
      title: '节点一次就过',
      value: '45/58',
      count: 45,
      total: 58,
      events: [],
      detail: '执行器第一次尝试就通过复核的节点，占已结束节点。',
    },
  ],
  counters: {
    pushed: { executor: 94, verifier: 80 },
    withheld: { executor: 32, verifier: 32 },
    cards_shown: 3,
    after_failure_pushed: 2,
    after_failure_withheld: 10,
    notes: 1,
    notes_in_library: 1,
    pits: 73,
    pit_minutes: 36,
    verifiers: 0,
    verifiers_clean: 0,
    nodes_ended: 58,
    nodes_first_try: 45,
    failed_attempts: 7,
    benefit: { positive: 1, neutral: 2 },
  },
  cards: [
    card({
      record_ref: 'rr_problem-helpful',
      title: '本机 TTK 命令的两个参数',
      benefit: 'positive',
      evidence: ['卡被扣留的 4 个会话里 2 个没照卡上的做法做', '推了的 10 个会话都照做了'],
      history: [
        {
          session_id: 'c7e8615498f8',
          node: 'kernel-impl:branch-1-kernel-bringup',
          verifier: false,
          attempt: 1,
          status: 'failed',
          arm: 'withheld',
          at: 1797256559,
          own_pit: null,
          followed: false,
        },
      ],
    }),
    card({ record_ref: 'rr_problem-quiet-a', title: '看不出差别的一张' }),
    card({ record_ref: 'rr_problem-quiet-b', title: '看不出差别的另一张' }),
  ],
  notes: [
    {
      record_ref: 'lr_note',
      title: '后台启动 xpu_server 时 shell 超过 timeout',
      kind: 'bugfix',
      node: 'setup-xpu-server',
      at: 1797229544,
      state: 'uploaded',
      uploaded_at: 1797230000,
      memory_id: 'problem-helpful',
      in_library: true,
      recalled: 1,
      release: 'release-session-default-20261215T081038Z',
      published_at: 1797322711,
    },
  ],
  timeline: [
    {
      at: 1797256559,
      kind: 'recall',
      benefit: 'positive',
      node: 'kernel-impl:branch-2-run-20pct',
      record_ref: 'rr_problem-x',
      card: 'KeyError',
      trigger: 'after_failure',
      command: 'python3 -c "import csv"',
      recovered_in: 3,
    },
    {
      at: 1797256560,
      kind: 'pushed',
      benefit: 'neutral',
      node: 'kernel-impl:branch-2-run-20pct',
      record_ref: 'rr_problem-x',
      card: 'KeyError',
      trigger: 'session_start',
    },
    { at: 1797256561, kind: 'note', benefit: 'neutral', node: 'gen-golden', record_ref: 'lr_x', note: '写了就进库的笔记' },
    { at: 1797256562, kind: 'published', benefit: 'positive', node: 'gen-golden', record_ref: 'lr_x', note: '写了就进库的笔记' },
  ],
  sources: { release: 'release-session-default-20261215T081038Z', release_at: 1797322711 },
  built_at: 1797323405,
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
  return mount(BackflowPanel, { props: { runId: 'run1', terminal: false, ...props }, global: { plugins: [router] } })
}

afterEach(() => {
  vi.useRealTimers()
  globalThis.fetch = vi.fn<typeof fetch>()
})

describe('BackflowPanel', () => {
  it('puts the benefits and the harms first, their evidence behind a click', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    globalThis.fetch = fetchMock
    const wrapper = mountPanel({ terminal: true })
    await flushPromises()

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/plugins/crowdmemory/runs/run1/backflow',
      expect.anything(),
    )
    const tiles = wrapper.findAll('.bf-tile')
    expect(tiles.map((tile) => tile.find('.bf-tile-value').text())).toEqual(['28 分钟', '4 次'])
    expect(tiles[0].classes()).toContain('bf-tile--good')
    expect(tiles[1].classes()).toContain('bf-tile--bad')
    // the evidence is not on the page until the reading is picked
    expect(wrapper.find('.bf-evidence-box').exists()).toBe(false)
    await tiles[0].trigger('click')
    const evidence = wrapper.find('.bf-evidence-box').text()
    expect(evidence).toContain('kernel-impl:branch-1-kernel-bringup')
    expect(evidence).toContain('这次尝试因此失败，花了 28 分钟')
    expect(evidence).toContain('python3 -m ttk kernel -i cases.csv')
    await tiles[0].trigger('click')
    expect(wrapper.find('.bf-evidence-box').exists()).toBe(false)
    // the run's own readings are small print, not tiles
    expect(wrapper.find('.bf-readings').text()).toContain('节点一次就过 45/58')
  })

  it('shows the cards that say something and keeps the rest behind one small fold', async () => {
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    const wrapper = mountPanel({ terminal: true })
    await flushPromises()

    expect(wrapper.findAll('.bf-card')).toHaveLength(1)
    expect(wrapper.find('.bf-card').text()).toContain('有效果')
    expect(wrapper.find('.bf-card-note').text()).toBe('卡被扣留的 4 个会话里 2 个没照卡上的做法做')
    expect(wrapper.text()).toContain('1 张有说得上的事，其余 2 张看不出差别')
    expect(wrapper.find('.bf-quiet-title').exists()).toBe(false)

    await wrapper.find('.bf-card-head').trigger('click')
    const detail = wrapper.find('.bf-detail').text()
    expect(detail).toContain('推了的 10 个会话都照做了')
    expect(detail).toContain('kernel-impl:branch-1-kernel-bringup 第 1 次')
    // the withheld session did not do as the card says: shown as a plain no, in the row of its session
    expect(detail).toContain('c7e8615498f8 kernel-impl:branch-1-kernel-bringup 第 1 次扣留—否未通过')

    await wrapper.find('.bf-quiet .n-collapse-item__header-main').trigger('click')
    const quiet = wrapper.findAll('.bf-quiet-title')
    expect(quiet.map((row) => row.text())).toEqual(['看不出差别的一张', '看不出差别的另一张'])
  })

  it('lists what is evidence and the notes by default, every push and withholding on request', async () => {
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    const wrapper = mountPanel({ terminal: true })
    await flushPromises()

    const rows = wrapper.findAll('.bf-event')
    expect(rows).toHaveLength(3)
    expect(rows[0].text()).toContain('失败后命中《KeyError》并推送，3 秒后命令恢复')
    expect(rows[2].classes()).toContain('bf-event--positive')
    expect(wrapper.findAll('.bf-heading')[1].find('.bf-muted').text()).toBe('1 次推送和扣留没列出')

    await wrapper.find('.bf-heading .n-checkbox').trigger('click')
    expect(wrapper.findAll('.bf-event')).toHaveLength(4)
    // the notes are behind a fold
    expect(wrapper.find('.bf-note').exists()).toBe(false)
    const notesFold = wrapper
      .findAll('.n-collapse-item__header-main')
      .find((header) => header.text().includes('这次运行写的笔记 1 篇'))
    await notesFold!.trigger('click')
    expect(wrapper.find('.bf-note').text()).toContain('进卡库，当次又被推送 1 次')
  })

  it('names the node attempts the verifier refused with what it concluded, and opens on them when the run failed', async () => {
    const refused = {
      tone: 'bad',
      kind: 'failed_attempts',
      title: '这次运行失败，停在这些节点尝试上',
      value: '3 次',
      count: 3,
      events: [
        {
          at: 1797233880,
          node: 'implement-tiling',
          attempt: 3,
          minutes: 17,
          verifier: '435baedb2d5e',
          verdict: [
            'Root cause (read-only pinned oracle vs. design): EXPECT_EQ(exp.split.ubSplitIdx, 0) fails because the test\'s own oracle computes 3',
            '1. Green baseline fully green — NOT MET.',
          ],
        },
        { at: 1797228480, node: 'write-tiling-ut', attempt: 1, minutes: 13, verifier: '17e3cadb6e25', verdict: [] },
      ],
      detail: '被复核否决的节点尝试，新的在前。',
    }
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(reply({ ...VIEW, status: 'failed', highlights: [refused] }))
    const wrapper = mountPanel({ terminal: true })
    await flushPromises()

    // a failed run opens on its reason without a click
    const box = wrapper.find('.bf-evidence-box')
    expect(box.text()).toContain('implement-tiling · 第 3 次尝试 · 花了 17 分钟')
    expect(box.findAll('.bf-verdict li').map((line) => line.text())).toEqual(refused.events[0]!.verdict)
    expect(box.text()).toContain('write-tiling-ut · 第 1 次尝试')
    expect(wrapper.findAll('a.bf-link').map((link) => link.attributes('href'))).toEqual([
      '/session/435baedb2d5e',
      '/session/17e3cadb6e25',
    ])
    expect(wrapper.find('.bf-tile--bad .bf-tile-value').text()).toBe('3 次')
  })

  it('keeps polling while the run is open and stops once it ended', async () => {
    // only the poll interval is faked: promise flushing still needs the real timers
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const fetchMock = vi.fn<typeof fetch>()
    fetchMock.mockImplementation(async () =>
      reply({ ...VIEW, status: fetchMock.mock.calls.length >= 2 ? 'completed' : 'running' }),
    )
    globalThis.fetch = fetchMock
    const wrapper = mountPanel()
    await flushPromises()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    await vi.advanceTimersByTimeAsync(30_000)
    expect(fetchMock).toHaveBeenCalledTimes(2)

    await wrapper.setProps({ terminal: true })
    await flushPromises()
    expect(fetchMock).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(120_000)
    expect(fetchMock).toHaveBeenCalledTimes(3)
  })

  it('does not refresh while its tab is not the one shown', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    globalThis.fetch = fetchMock
    const wrapper = mountPanel({ active: false })
    await flushPromises()
    await vi.advanceTimersByTimeAsync(90_000)
    expect(fetchMock).not.toHaveBeenCalled()

    await wrapper.setProps({ active: true })
    await flushPromises()
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('says so when the plugin has nothing for the run, and what it could not read', async () => {
    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValue(reply({ detail: 'run not found' }, 404))
    const wrapper = mountPanel({ terminal: true })
    await flushPromises()
    expect(wrapper.text()).toContain('插件没有读到这次运行的知识回流')

    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValue(reply({ ...VIEW, errors: { store: 'Runtime store unreadable' } }))
    const other = mountPanel({ runId: 'run2', terminal: true })
    await flushPromises()
    expect(other.text()).toContain('没读到：store：Runtime store unreadable')
  })
})
