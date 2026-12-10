// Copyright (c) 2026 Workflow Controller Contributors
//
// Licensed under the MIT License (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://opensource.org/licenses/MIT
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { describe, it, expect, vi, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import RecallPanel from '../plugins/crowdmemory/RecallPanel.vue'

// crowdmemory 召回面板：读到会话视图后展示召回命中的卡片与失败；只列失败与被丢弃的
// 工具结果；Runtime 侧封存后停止轮询；插件没见过该会话时给出空态。

enableAutoUnmount(afterEach)

const VIEW = {
  session_id: 's1',
  session_ref: 's1#1',
  handle: 'ash_1',
  iteration: 3,
  ended: false,
  seen: 5,
  failed: 2,
  sent: 4,
  injected: 1,
  notes: 0,
  verdict: null,
  pushes: [
    {
      iteration: 1,
      where: 'boundary',
      step: 2,
      trigger: 'after_failure',
      records: ['rr_problem-1'],
      cards: [
        {
          record_ref: 'rr_problem-1',
          title: 'CANN pkg_inc 缺少 tiling_context.h',
          score: 0.620059,
          trust: 'trial',
          reasons: ['error_signature', 'lexical'],
        },
      ],
    },
  ],
  counts: {},
  recent: [
    {
      call_ref: 'm1:t1',
      tool: 'bash',
      ok: true,
      source: 'main',
      iteration: 1,
      command: 'ls',
      status: 'skipped',
    },
    {
      call_ref: 'm1:t2',
      tool: 'bash',
      ok: false,
      source: 'subagent:developer',
      iteration: 1,
      command: 'make',
      exit_code: 2,
      error_tail: 'make: *** [Makefile:120: all] Error 2',
      status: 'sent',
    },
  ],
  errors: [],
}

function reply(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

afterEach(() => {
  vi.useRealTimers()
})

describe('RecallPanel', () => {
  it('shows the cards the session was injected and the failure that brought them', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(reply(VIEW))
    globalThis.fetch = fetchMock
    const wrapper = mount(RecallPanel, { props: { sessionId: 's1' } })
    await flushPromises()

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/plugins/crowdmemory/sessions/s1',
      expect.anything(),
    )
    const text = wrapper.text()
    expect(text).toContain('CANN pkg_inc 缺少 tiling_context.h')
    expect(text).toContain('0.620')
    expect(text).toContain('错误签名')
    expect(text).toContain('失败后召回')
    expect(text).toContain('子代理 · developer')
    // the successful result that was never forwarded is not worth a line
    expect(wrapper.findAll('.recall-failure')).toHaveLength(1)
  })

  it('keeps polling while the session is open and stops once the Runtime sealed it', async () => {
    // only the poll interval is faked: promise flushing still needs the real timers
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const fetchMock = vi.fn<typeof fetch>()
    fetchMock.mockImplementation(async () => reply({ ...VIEW, ended: fetchMock.mock.calls.length >= 2 }))
    globalThis.fetch = fetchMock
    const wrapper = mount(RecallPanel, { props: { sessionId: 's1' } })
    await flushPromises()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('已绑定')

    await vi.advanceTimersByTimeAsync(3000)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('已封存')

    await vi.advanceTimersByTimeAsync(30000)
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('says so when the plugin saw no tool activity for the session', async () => {
    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValue(reply({ detail: 'crowdmemory saw no tool activity' }, 404))
    const wrapper = mount(RecallPanel, { props: { sessionId: 's9' } })
    await flushPromises()

    expect(wrapper.text()).toContain('本会话没有可投递的工具活动')
  })

  it('tells a card sent right after the failed step from one that became the next prompt', async () => {
    const card = VIEW.pushes[0]
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({
        ...VIEW,
        verdict: 'pending',
        pushes: [
          { ...card, where: 'step', step: 1 },
          { ...card, where: 'boundary', step: 4 },
        ],
      }),
    )
    const wrapper = mount(RecallPanel, { props: { sessionId: 's1' } })
    await flushPromises()

    // newest first
    expect(wrapper.findAll('.recall-push-head').map((item) => item.text())).toEqual([
      '第 1 轮后 · 失败后召回',
      '第 1 轮 · 第 1 步前 · 失败后召回',
    ])
    // the executor stopped, and the plugin holds the session open until the node is judged
    expect(wrapper.text()).toContain('已绑定 · 等待节点结论')
  })

  it('shows the notes written for the pits the worker fixed, and failures held to the end', async () => {
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({
        ...VIEW,
        notes: 2,
        notes_detail: [
          {
            iteration: 1,
            title: "make: *** [Makefile:120: all] Error 2 → 已修复",
            topic_key: 'bash/make-error',
            fix_kind: 'diff',
            failure_ref: 'h1:call_f',
            rerun_ref: 'h1:call_r',
            record_ref: 'problem-0123456789abcdef',
            revision: 1,
          },
          {
            iteration: 1,
            title: 'CMake Error at CMakeLists.txt:3 → 已修复',
            topic_key: 'bash/cmake',
            fix_kind: 'command',
            failure_ref: 'h1:call_g',
            rerun_ref: 'h1:call_s',
            record_ref: null,
            revision: null,
          },
        ],
        recent: [
          {
            call_ref: 'h1:call_p',
            tool: 'bash',
            ok: false,
            source: 'main',
            iteration: 1,
            command: 'ls missing',
            error_tail: "ls: cannot access 'missing'",
            status: 'held',
          },
        ],
      }),
    )
    const wrapper = mount(RecallPanel, { props: { sessionId: 's1' } })
    await flushPromises()

    const text = wrapper.text()
    expect(text).toContain('经验笔记')
    expect(text).toContain('2 条')
    // newest first, each with what kind of fix it carries
    const titles = wrapper.findAll('.recall-note .recall-card-title').map((item) => item.text())
    expect(titles).toEqual([
      'CMake Error at CMakeLists.txt:3 → 已修复',
      'make: *** [Makefile:120: all] Error 2 → 已修复',
    ])
    expect(wrapper.findAll('.recall-note')[1].text()).toContain('修法：文件改动')
    expect(wrapper.findAll('.recall-note')[1].text()).toContain('已成草稿 problem-0123456789')
    expect(wrapper.findAll('.recall-note')[0].text()).toContain('修法：重跑通过的命令')
    // a failure held back to the end of the session says so
    expect(wrapper.text()).toContain('会话结束时报')
  })

  it('shows the verdict of the graph node the session executed', async () => {
    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValue(reply({ ...VIEW, ended: true, verdict: 'failed' }))
    const wrapper = mount(RecallPanel, { props: { sessionId: 's1' } })
    await flushPromises()

    expect(wrapper.text()).toContain('节点未通过')
  })

  it('marks a node verifier, which gets the opening cards and reports nothing', async () => {
    globalThis.fetch = vi
      .fn<typeof fetch>()
      .mockResolvedValue(
        reply({
          ...VIEW,
          verifier: true,
          sent: 0,
          pushes: [{ ...VIEW.pushes[0], where: 'node_start', step: 1, trigger: 'session_start' }],
          recent: [],
        }),
      )
    const wrapper = mount(RecallPanel, { props: { sessionId: 's1' } })
    await flushPromises()

    expect(wrapper.text()).toContain('复核会话（只收节点开始的卡）')
    expect(wrapper.text()).toContain('节点开始')
  })

  it('tells the fixed note of the machine from the cards, alone or in front of them', async () => {
    const withCards = { ...VIEW.pushes[0], where: 'node_start', step: 1, trigger: 'session_start', fixed_note: true }
    globalThis.fetch = vi.fn<typeof fetch>().mockResolvedValue(
      reply({
        ...VIEW,
        pushes: [
          { ...withCards, iteration: 2 },
          { ...withCards, iteration: 1, trigger: 'fixed_note', fixed_note: true, records: [], cards: [] },
        ],
        recent: [],
      }),
    )
    const wrapper = mount(RecallPanel, { props: { sessionId: 's1' } })
    await flushPromises()

    const heads = wrapper.findAll('.recall-push-head').map((head) => head.text())
    expect(heads).toEqual([
      '第 1 轮 · 节点开始 · 节点开始的固定提示',
      '第 2 轮 · 节点开始 · 节点开始召回 + 固定提示',
    ])
  })
})
