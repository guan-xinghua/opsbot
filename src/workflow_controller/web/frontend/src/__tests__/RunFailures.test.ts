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

import { describe, it, expect, afterEach } from 'vitest'
import { mount, enableAutoUnmount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import RunFailures from '../plugins/crowdmemory/RunFailures.vue'

// 运行页页头关于被否决的节点尝试的一行：几次、停在哪个节点；点开看每次的复核结论摘录。

enableAutoUnmount(afterEach)

const ATTEMPTS = [
  {
    at: 1797376711,
    node: 'implement-tiling',
    attempt: 3,
    minutes: 17,
    verifier: '60d755e4eeb3',
    verdict: ['1. Green baseline fully green — NOT MET.', 'Conclusion: the suite exits 1.'],
  },
  { at: 1797375603, node: 'implement-tiling', attempt: 1, minutes: 124, verifier: 'ef107dae2440', verdict: [] },
]

function mountStrip(props: Record<string, unknown>) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }] })
  return mount(RunFailures, { props: { attempts: ATTEMPTS, failed: false, ...props }, global: { plugins: [router] } })
}

describe('RunFailures', () => {
  it('names the node a failed run stopped on and shows why on a click', async () => {
    const wrapper = mountStrip({ failed: true })
    const head = wrapper.find('.rf-head').text()
    expect(head).toContain('运行失败：implement-tiling 第 3 次尝试未通过')
    expect(head).toContain('（2 次）')
    expect(wrapper.find('.rf-list').exists()).toBe(false)

    await wrapper.find('.n-alert').trigger('click')
    expect(wrapper.find('.rf-list').text()).toContain('implement-tiling 第 1 次尝试 · 耗时 124 分钟')
    expect(wrapper.findAll('.rf-verdict li').map((line) => line.text())).toEqual(ATTEMPTS[0]!.verdict)
    expect(wrapper.findAll('a.rf-link').map((link) => link.attributes('href'))).toEqual([
      '/session/60d755e4eeb3',
      '/session/ef107dae2440',
    ])
  })

  it('is only a warning while the run is still going, and nothing without refused attempts', () => {
    expect(mountStrip({}).find('.rf-head').text()).toContain('存在未通过的节点尝试：implement-tiling')
    expect(mountStrip({ attempts: [] }).find('.n-alert').exists()).toBe(false)
  })
})
