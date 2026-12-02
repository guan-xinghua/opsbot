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
  pushes: [
    {
      iteration: 1,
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
})
