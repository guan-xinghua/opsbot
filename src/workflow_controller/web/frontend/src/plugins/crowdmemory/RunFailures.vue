<!--
  Copyright (c) 2026 Workflow Controller Contributors

  Licensed under the Apache License, Version 2.0 (the "License");
  you may not use this file except in compliance with the License.
  You may obtain a copy of the License at

      http://www.apache.org/licenses/LICENSE-2.0

  Unless required by applicable law or agreed to in writing, software
  distributed under the License is distributed on an "AS IS" BASIS,
  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
  See the License for the specific language governing permissions and
  limitations under the License.
-->

<script setup lang="ts">
// 运行页页头上关于被否决的节点尝试的一行：几次、停在哪个节点；点开看每次的复核结论摘录，链到复核会话。
// 数据来自 crowdmemory 插件的经验回流视图（运行页在页签外面也读一次，就是为了这一行）。
import { computed, ref } from 'vue'
import { NAlert } from 'naive-ui'
import type { BackflowRefusedAttempt } from './api'
import { clockShort, minutesText } from './backflowText'

const props = defineProps<{ attempts: BackflowRefusedAttempt[]; failed: boolean }>()
const open = ref(false)

// 最新的一次在前：停在哪个节点以它为准
const latest = computed(() => props.attempts[0] ?? null)
const nodes = computed(() => [
  ...new Set(props.attempts.map((item) => item.node).filter((node): node is string => Boolean(node))),
])
</script>

<template>
  <n-alert
    v-if="attempts.length"
    :type="failed ? 'error' : 'warning'"
    :bordered="false"
    class="run-failures"
    @click="open = !open"
  >
    <div class="rf-head">
      <strong>{{ failed ? '运行失败' : '存在未通过的节点尝试' }}</strong>
      <template v-if="failed && latest">：{{ latest.node }} 第 {{ latest.attempt }} 次尝试未通过</template>
      <template v-else>：{{ nodes.join('、') }}</template>
      <span class="rf-count">（{{ attempts.length }} 次）</span>
      <span class="rf-toggle">{{ open ? '收起' : '查看原因' }}</span>
    </div>
    <div v-if="open" class="rf-list">
      <div v-for="(item, index) in attempts" :key="index" class="rf-item">
        <div class="rf-line">
          {{ clockShort(item.at) }} · {{ item.node }} 第 {{ item.attempt }} 次尝试 · 耗时 {{ minutesText(item.minutes ?? 0) }}
        </div>
        <ul v-if="item.verdict?.length" class="rf-verdict">
          <li v-for="(line, lineIndex) in item.verdict" :key="lineIndex">{{ line }}</li>
        </ul>
        <a
          v-if="item.verifier"
          class="rf-link"
          :href="`/session/${item.verifier}`"
          @click.prevent.stop="$router.push(`/session/${item.verifier}`)"
        >
          查看复核结论
        </a>
      </div>
    </div>
  </n-alert>
</template>

<style scoped>
.run-failures {
  cursor: pointer;
  font-size: 13px;
}
.rf-head .rf-count {
  margin-left: 8px;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.rf-head .rf-toggle {
  margin-left: 10px;
  color: var(--workflow-controller-primary, #0969da);
}
.rf-list {
  margin-top: 8px;
  cursor: default;
}
.rf-item {
  margin-bottom: 8px;
  font-size: 12px;
}
.rf-line {
  font-weight: 600;
}
.rf-verdict {
  margin: 2px 0;
  padding-left: 18px;
}
.rf-link {
  color: var(--workflow-controller-primary, #0969da);
}
</style>
