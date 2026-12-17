<!--
  Copyright (c) 2026 Workflow Controller Contributors

  Licensed under the MIT License (the "License");
  you may not use this file except in compliance with the License.
  You may obtain a copy of the License at

      http://opensource.org/licenses/MIT

  Unless required by applicable law or agreed to in writing, software
  distributed under the License is distributed on an "AS IS" BASIS,
  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
  See the License for the specific language governing permissions and
  limitations under the License.
-->

<script setup lang="ts">
// crowdmemory 插件 — 一个会话的召回视图：工具结果的去向、每次召回命中的卡片、错误。
// 仅在插件装载时由父视图挂载。运行中每 3 秒刷新一次，Runtime 侧的会话封存后停止。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { NAlert, NCard, NEmpty, NFlex, NTag, NText } from 'naive-ui'
import { RecallApiError, getRecallSession } from './api'
import type { RecallNote, RecallPush, RecallSessionView, RecallToolResult } from './api'

const POLL_MS = 3000

// Runtime 命中理由的信号名 → 展示文案
const REASON_LABELS: Record<string, string> = {
  error_signature: '错误签名',
  tool_name: '工具名',
  same_project: '同项目',
  environment: '环境',
  recency: '时效',
  trust: '信任',
  lexical: '词面',
  evidence: '证据',
}

const STATUS_LABELS: Record<RecallToolResult['status'], string> = {
  pending: '待投递',
  sent: '已投递',
  skipped: '未投递',
  // 留到会话结束才上报：只读命令的失败、agent 自己打印的退出码，不是坑，也不为它们召回
  held: '会话结束时报',
  dropped: '丢弃',
}

// 笔记里的修法是哪种
const FIX_LABELS: Record<string, string> = {
  diff: '修法：文件改动',
  command: '修法：重跑通过的命令',
  config: '修法：配置文件',
}

const props = defineProps<{ sessionId: string }>()

const view = ref<RecallSessionView | null>(null)
const missing = ref(false)
const error = ref('')
let timer: ReturnType<typeof setInterval> | null = null
let inflight = false
let request = 0

// graph 节点的结论 → 展示文案
const VERDICT_LABELS: Record<string, string> = {
  passed: '节点通过',
  failed: '节点未通过',
  skipped: '节点已跳过',
  stopped: '节点已停止',
}

const bindingText = computed(() => {
  if (!view.value) return ''
  if (view.value.ended) return '已封存'
  if (!view.value.handle) return '未绑定（尚无可投递的内容）'
  // 执行者已经停下，插件在等复核的结论再向 Runtime 封存
  return view.value.verdict === 'pending' ? '已绑定 · 等待节点结论' : '已绑定'
})

// 只列失败与被丢弃的结果：成功的那些对排障没有信息量
const failures = computed(() =>
  (view.value?.recent ?? []).filter(item => !item.ok || item.status === 'dropped').slice(-12).reverse(),
)

function stop(): void {
  if (timer !== null) clearInterval(timer)
  timer = null
}

async function refresh(): Promise<void> {
  if (inflight) return
  inflight = true
  const current = ++request
  try {
    const next = await getRecallSession(props.sessionId)
    if (current !== request) return
    view.value = next
    missing.value = false
    error.value = ''
    if (next.ended) stop()
  } catch (cause) {
    if (current !== request) return
    if (cause instanceof RecallApiError && cause.status === 404) {
      missing.value = true
      view.value = null
      stop()
    } else {
      error.value = cause instanceof Error ? cause.message : '请求失败'
    }
  } finally {
    inflight = false
  }
}

onMounted(() => {
  void refresh()
  timer = setInterval(() => void refresh(), POLL_MS)
})

onBeforeUnmount(stop)

watch(() => props.sessionId, () => {
  view.value = null
  missing.value = false
  error.value = ''
  stop()
  timer = setInterval(() => void refresh(), POLL_MS)
  void refresh()
})

function reasonLabel(signal: string): string {
  return REASON_LABELS[signal] ?? signal
}

function triggerLabel(push: RecallPush): string {
  // 固定提示是机器上的固定信息，不经过记忆服务：它单独来，或者排在节点开始的卡片前面
  if (push.trigger === 'after_failure') return '失败后召回'
  if (push.trigger === 'fixed_note') return '节点开始的固定提示'
  if (push.trigger === 'session_start') {
    return push.fixed_note ? '节点开始召回 + 固定提示' : '节点开始召回'
  }
  return push.trigger
}

function whereLabel(push: RecallPush): string {
  // 节点开始的召回在节点第一条工具调用之后；步级召回在失败之后、模型下一步之前；轮次结尾的召回成为下一轮的 prompt
  if (push.where === 'node_start') return `第 ${push.iteration} 轮 · 节点开始`
  return push.where === 'step'
    ? `第 ${push.iteration} 轮 · 第 ${push.step} 步前`
    : `第 ${push.iteration} 轮后`
}

function verdictLabel(verdict: string): string {
  return VERDICT_LABELS[verdict] ?? verdict
}

function fixLabel(note: RecallNote): string {
  return FIX_LABELS[note.fix_kind] ?? note.fix_kind
}

function scoreText(score: number | null): string {
  return typeof score === 'number' ? score.toFixed(3) : '—'
}

function whatItRan(item: RecallToolResult): string {
  return item.command ?? item.path ?? item.tool
}

function sourceLabel(source: string): string {
  return source === 'main' ? '主会话' : source.replace(/^subagent:/, '子代理 · ')
}
</script>

<template>
  <n-flex vertical :size="12">
    <n-alert v-if="error" type="error" :bordered="false" :show-icon="false">{{ error }}</n-alert>
    <n-empty v-else-if="missing" description="本会话没有可投递的工具活动" size="small" />
    <template v-else-if="view">
      <n-card size="small" title="Runtime 会话">
        <div class="recall-meta">
          <div><span>状态</span><strong>{{ bindingText }}</strong></div>
          <div><span>工具结果</span><strong>{{ view.seen }}（失败 {{ view.failed }}）</strong></div>
          <div><span>已投递</span><strong>{{ view.sent }}</strong></div>
          <div><span>召回</span><strong>{{ view.injected }} 次</strong></div>
          <div><span>经验笔记</span><strong>{{ view.notes }} 条</strong></div>
          <div v-if="view.verifier"><span>会话</span><strong>复核会话（只收节点开始的卡）</strong></div>
          <div v-if="view.verdict"><span>节点结论</span><strong>{{ verdictLabel(view.verdict) }}</strong></div>
        </div>
      </n-card>

      <n-card v-if="view.notes_detail?.length" size="small" title="经验笔记">
        <n-flex vertical :size="8">
          <div v-for="(note, index) in view.notes_detail.slice().reverse()" :key="index" class="recall-note">
            <div class="recall-card-title">{{ note.title }}</div>
            <n-flex :size="4" :wrap="true" style="margin-top:6px">
              <n-tag size="tiny" :bordered="false">第 {{ note.iteration }} 轮</n-tag>
              <n-tag size="tiny" :bordered="false" type="info">{{ fixLabel(note) }}</n-tag>
              <n-tag v-if="note.record_ref" size="tiny" :bordered="false" type="success">
                已成草稿 {{ note.record_ref.slice(0, 19) }}
              </n-tag>
            </n-flex>
          </div>
        </n-flex>
      </n-card>

      <n-card v-if="view.pushes.length" size="small" title="召回记录">
        <n-flex vertical :size="12">
          <div
            v-for="push in view.pushes.slice().reverse()"
            :key="`${push.where}:${push.step}`"
            class="recall-push"
          >
            <n-text depth="3" class="recall-push-head">{{ whereLabel(push) }} · {{ triggerLabel(push) }}</n-text>
            <div v-for="card in push.cards" :key="card.record_ref" class="recall-card">
              <div class="recall-card-title">{{ card.title }}</div>
              <n-flex :size="4" :wrap="true" style="margin-top:6px">
                <n-tag size="tiny" :bordered="false">{{ scoreText(card.score) }}</n-tag>
                <n-tag v-if="card.trust" size="tiny" :bordered="false">{{ card.trust }}</n-tag>
                <n-tag v-for="reason in card.reasons" :key="reason" size="tiny" :bordered="false" type="info">
                  {{ reasonLabel(reason) }}
                </n-tag>
              </n-flex>
            </div>
          </div>
        </n-flex>
      </n-card>

      <n-card v-if="failures.length" size="small" :title="`失败与丢弃（${failures.length}）`">
        <n-flex vertical :size="8">
          <div v-for="item in failures" :key="item.call_ref" class="recall-failure">
            <div class="recall-failure-head">
              <n-tag size="tiny" :bordered="false" :type="item.ok ? 'default' : 'error'">{{ item.tool }}</n-tag>
              <n-text depth="3" class="recall-failure-src">{{ sourceLabel(item.source) }} · 第 {{ item.iteration }} 轮</n-text>
              <n-tag size="tiny" :bordered="false" :type="item.status === 'sent' ? 'success' : 'warning'">
                {{ STATUS_LABELS[item.status] }}
              </n-tag>
            </div>
            <div class="recall-mono recall-clip" :title="whatItRan(item)">{{ whatItRan(item) }}</div>
            <div v-if="item.error_tail" class="recall-mono recall-clip recall-tail" :title="item.error_tail">{{ item.error_tail }}</div>
          </div>
        </n-flex>
      </n-card>

      <n-card v-if="view.errors.length" size="small" title="错误">
        <n-flex vertical :size="6">
          <div v-for="(item, index) in view.errors.slice().reverse()" :key="index" class="recall-error">
            <n-tag size="tiny" :bordered="false" type="error">{{ item.where }}</n-tag>
            <span>{{ item.code }}<template v-if="item.message"> · {{ item.message }}</template></span>
          </div>
        </n-flex>
      </n-card>
    </template>
    <n-empty v-else description="加载中" size="small" />
  </n-flex>
</template>

<style scoped>
.recall-meta {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12px;
}
.recall-meta > div {
  display: flex;
  justify-content: space-between;
  gap: 8px;
}
.recall-meta span {
  color: #94a3b8;
}
.recall-push {
  padding: 8px;
  border-radius: 6px;
  background: rgba(148, 163, 184, 0.08);
}
.recall-push-head {
  font-size: 11px;
}
.recall-card {
  margin-top: 8px;
  padding: 8px;
  border-radius: 6px;
  background: rgba(139, 156, 255, 0.1);
}
.recall-card-title {
  font-size: 12px;
  line-height: 1.5;
}
.recall-note {
  padding: 8px;
  border-radius: 6px;
  background: rgba(100, 200, 150, 0.1);
}
.recall-failure {
  padding: 6px 8px;
  border-radius: 6px;
  background: rgba(148, 163, 184, 0.08);
}
.recall-failure-head {
  display: flex;
  align-items: center;
  gap: 6px;
}
.recall-failure-head :deep(.n-tag:last-child) {
  margin-left: auto;
}
.recall-failure-src {
  font-size: 11px;
}
.recall-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
  line-height: 1.5;
  margin-top: 4px;
  white-space: pre-wrap;
  word-break: break-all;
}
.recall-tail {
  color: #f87171;
}
.recall-clip {
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.recall-error {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  font-size: 12px;
  line-height: 1.5;
}
</style>
