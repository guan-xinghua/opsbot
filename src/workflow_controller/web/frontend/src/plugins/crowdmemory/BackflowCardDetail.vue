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
// 知识回流面板里一张卡点开后的详情：卡上写了什么、这次运行里关于它能说的话、到了哪些节点，
// 以及能判定的会话逐个一行（点会话号进会话页）。
import { computed } from 'vue'
import { NTag } from 'naive-ui'
import { useRouter } from 'vue-router'
import type { BackflowCard, BackflowPair } from './api'

const props = defineProps<{ card: BackflowCard }>()
const router = useRouter()

const KIND_LABELS: Record<string, string> = {
  problem_resolution: '问题与修法',
  diagnostic: '诊断',
  bugfix: '修法',
  advice: '建议',
}
const LEDGER_LABELS: Record<string, string> = {
  trial: '试用中',
  verified: '已转正',
  suspended: '已停推',
}
const STATUS_LABELS: Record<string, string> = {
  passed: '通过',
  failed: '未通过',
  skipped: '跳过',
  stopped: '停止',
  running: '进行中',
}

const kindLabel = computed(() => KIND_LABELS[props.card.kind] ?? props.card.kind)
const ledgerLabel = computed(() => (props.card.ledger ? LEDGER_LABELS[props.card.ledger] ?? props.card.ledger : ''))

// 节点名可能很长：先列前 4 个，其余只报数
const nodesText = computed(() => {
  const nodes = props.card.nodes
  return nodes.length > 4 ? `${nodes.slice(0, 4).join('、')} 等 ${nodes.length} 个` : nodes.join('、')
})

const afterFailureText = computed(() => {
  const pushed = props.card.after_failure.pushed ?? 0
  const withheld = props.card.after_failure.withheld ?? 0
  return pushed || withheld ? `报错后命中 ${pushed + withheld} 次（推了 ${pushed}、扣留 ${withheld}）` : ''
})

function pair(value: BackflowPair): string {
  return `${value[0]}/${value[1]}`
}

function pushes(card: BackflowCard): number {
  return (card.pushed.executor ?? 0) + (card.pushed.verifier ?? 0)
}

function holds(card: BackflowCard): number {
  return (card.withheld.executor ?? 0) + (card.withheld.verifier ?? 0)
}

function judged(value: BackflowPair): boolean {
  return value[1] > 0
}

// null 是无从判定，不是“没有”：两样分开写
function yesNo(value: boolean | null): string {
  return value === null ? '—' : value ? '是' : '否'
}
</script>

<template>
  <div class="bf-detail">
    <div v-if="card.summary" class="bf-detail-summary" :title="card.summary">{{ card.summary }}</div>
    <ul v-if="card.evidence.length" class="bf-detail-evidence">
      <li v-for="(line, index) in card.evidence" :key="index">{{ line }}</li>
    </ul>
    <n-flex :size="6" :wrap="true" class="bf-detail-meta">
      <n-tag v-if="kindLabel" size="tiny" :bordered="false">{{ kindLabel }}</n-tag>
      <n-tag v-if="ledgerLabel" size="tiny" :bordered="false" type="info">{{ ledgerLabel }}</n-tag>
      <n-tag v-if="card.origin" size="tiny" :bordered="false" type="success">
        这次运行写的：{{ card.origin.node }}
      </n-tag>
      <span v-if="card.nodes.length">节点 {{ nodesText }}</span>
      <span>
        推送 {{ pushes(card) }} 次（执行器 {{ card.pushed.executor ?? 0 }} · 复核 {{ card.pushed.verifier ?? 0 }}）·
        扣留 {{ holds(card) }} 次
      </span>
      <span v-if="afterFailureText">{{ afterFailureText }}</span>
      <span v-if="judged(card.pits.pushed) || judged(card.pits.withheld)">
        踩了它讲的坑：推了的 {{ pair(card.pits.pushed) }}，扣留的 {{ pair(card.pits.withheld) }}
      </span>
      <span v-if="judged(card.followed.pushed) || judged(card.followed.withheld)">
        照做了：推了的 {{ pair(card.followed.pushed) }}，扣留的 {{ pair(card.followed.withheld) }}
      </span>
      <span v-if="judged(card.first_try.pushed) || judged(card.first_try.withheld)">
        节点一次就过：推了的 {{ pair(card.first_try.pushed) }}，扣留的 {{ pair(card.first_try.withheld) }}
      </span>
    </n-flex>

    <div v-if="card.history.length" class="bf-detail-history">
      <div class="bf-detail-row bf-detail-row--head">
        <span>会话</span><span>卡</span><span>踩了它讲的坑</span><span>照做了</span><span>节点结论</span>
      </div>
      <div v-for="row in card.history" :key="row.session_id" class="bf-detail-row">
        <span class="bf-detail-session">
          <a class="bf-detail-link" :href="`/session/${row.session_id}`" @click.prevent="router.push(`/session/${row.session_id}`)">
            {{ row.session_id.slice(0, 12) }}
          </a>
          {{ row.node }}{{ row.attempt ? ` 第 ${row.attempt} 次` : '' }}{{ row.verifier ? ' · 复核' : '' }}
        </span>
        <span>{{ row.arm === 'pushed' ? '推了' : '扣留' }}</span>
        <span :class="{ 'bf-text-marked': row.own_pit === true }">{{ yesNo(row.own_pit) }}</span>
        <span :class="{ 'bf-text-marked': row.followed === false }">{{ yesNo(row.followed) }}</span>
        <span>{{ row.status ? STATUS_LABELS[row.status] ?? row.status : '—' }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.bf-detail {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 8px 0 2px;
  font-size: 12px;
  line-height: 1.6;
}
.bf-detail-summary {
  display: -webkit-box;
  -webkit-line-clamp: 6;
  -webkit-box-orient: vertical;
  overflow: hidden;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.bf-detail-evidence {
  margin: 0;
  padding-left: 18px;
}
.bf-detail-meta {
  font-size: 12px;
}
.bf-detail-history {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.bf-detail-row {
  display: grid;
  grid-template-columns: minmax(220px, 2.2fr) 0.5fr 1fr 0.7fr 0.8fr;
  gap: 8px;
  align-items: baseline;
}
.bf-detail-row--head {
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.bf-detail-session {
  word-break: break-all;
}
.bf-detail-link {
  color: var(--workflow-controller-primary, #0969da);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.bf-text-marked {
  color: var(--workflow-controller-text, #3a3a3a);
  font-weight: 600;
}
</style>
