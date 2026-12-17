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
// crowdmemory 插件 — 一次运行的“经验回流”，给用 opsbot 的人看两件事：召回了哪些经验卡、每张的效果；这次运行
// 自己写了哪些笔记。读数收成开头的一句话；看不出差别的卡排在后面，其中讲的故障这次运行没出现的排在最后；
// 每张卡、每条笔记点开能读全文。
// 节点尝试为什么失败不在这里，在运行页的页头。数据来自插件的只读接口（控制台事件库、Runtime 的库与 outbox、
// 当前 Release）；运行中每 30 秒刷新一次，运行结束即停。页头要用失败的原因，所以所在页签不在眼前时也读第一次。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { NAlert, NButton, NCheckbox, NCollapse, NCollapseItem, NEmpty, NFlex, NSpin, NTag } from 'naive-ui'
import { RecallApiError, getRunBackflow } from './api'
import type {
  BackflowCard,
  BackflowCardBody,
  BackflowEvent,
  BackflowHistoryRow,
  BackflowNote,
  BackflowView,
} from './api'
import {
  EFFECT_LABELS,
  EFFECT_ORDER,
  NOTE_STATE_LABELS,
  clock,
  clockShort,
  eventText,
  plain,
  readingOf,
} from './backflowText'
import type { EffectFilter, EffectReading } from './backflowText'

const POLL_MS = 30_000

// active：所在页签是不是正在看的那个；不看时不定时刷新
const props = withDefaults(defineProps<{ runId: string; terminal: boolean; active?: boolean }>(), {
  active: true,
})
const emit = defineEmits<{ loaded: [view: BackflowView | null] }>()

const LEDGER_LABELS: Record<string, string> = {
  trial: '试用中（按 50% 概率下发，其余为对照组）',
  verified: '已验证',
  suspended: '已停用',
}
const STATUS_LABELS: Record<string, string> = {
  passed: '通过',
  failed: '未通过',
  skipped: '跳过',
  stopped: '停止',
  running: '进行中',
}
const BODY_SECTIONS: Array<[keyof BackflowCardBody, string]> = [
  ['symptoms', '现象'],
  ['causes', '原因'],
  ['steps', '做法'],
]
const NOTE_SECTIONS: Array<[keyof BackflowNote['content'], string]> = [
  ['what', '现象'],
  ['why', '原因'],
  ['where', '适用范围'],
  ['learned', '解决方法'],
]

const view = ref<BackflowView | null>(null)
const missing = ref(false)
const error = ref('')
const filter = ref<EffectFilter>('all')
// 点开看效果的那张卡、点开读全文的那条笔记
const openCards = ref(new Set<string>())
const openNotes = ref(new Set<string>())
// 时间线默认只列有证据的事和笔记的几步；勾上才列每一次送到和没送
const showExposures = ref(false)
let timer: ReturnType<typeof setInterval> | null = null
let inflight = false
let request = 0

function sentSessions(card: BackflowCard): number {
  return (
    (card.pushed.executor ?? 0) + (card.pushed.verifier ?? 0) + (card.after_failure.pushed ?? 0)
  )
}

function withheldSessions(card: BackflowCard): number {
  return (
    (card.withheld.executor ?? 0) +
    (card.withheld.verifier ?? 0) +
    (card.after_failure.withheld ?? 0)
  )
}

// 正向在前、负面其次、正负都有的再次、未见差别的在后、未出现对应故障的最后；同一档里送得多的在前
function byEffect(a: BackflowCard, b: BackflowCard): number {
  return (
    EFFECT_ORDER[readingOf(a)] - EFFECT_ORDER[readingOf(b)] ||
    sentSessions(b) - sentSessions(a) ||
    a.title.localeCompare(b.title)
  )
}

// 召回 = 记忆服务为这次运行匹配到了卡；送到 = 卡真的给了 agent
const sentCards = computed(() =>
  (view.value?.cards ?? []).filter((card) => sentSessions(card) > 0).sort(byEffect),
)
// 没送到 agent 的卡：对它扣留的，和这次运行里从没拿出过的（它的坑出现了，卡却不在场——同样算没卡的一侧）
const controlCards = computed(() =>
  (view.value?.cards ?? []).filter((card) => sentSessions(card) === 0).sort(byEffect),
)
const notes = computed(() => view.value?.notes ?? [])
const shownCards = computed(() => {
  if (filter.value === 'all') return sentCards.value
  // “负面”一档里正负都有的也算
  const wanted: EffectReading[] = filter.value === 'negative' ? ['negative', 'mixed'] : [filter.value]
  return sentCards.value.filter((card) => wanted.includes(readingOf(card)))
})
const summary = computed(() => {
  const tally = (reading: EffectReading) =>
    sentCards.value.filter((card) => readingOf(card) === reading).length
  const mixed = tally('mixed')
  // 此前运行的对照，只作参考、不改这次运行的说法：没拿到这张卡的会话里出过它讲的故障的卡有几张，
  // 其中这次运行下发以后没有出现的又有几张
  const seenEarlier = sentCards.value.filter((card) => (card.earlier?.without[0] ?? 0) > 0)
  return {
    sent: sentCards.value.length,
    positive: tally('positive'),
    // 正负都有的算负面：对用它的人来说，添了乱就得知道
    negative: tally('negative') + mixed,
    mixed,
    compared: tally('compared'),
    unseen: tally('unseen'),
    earlierSeen: seenEarlier.length,
    earlierKept: seenEarlier.filter((card) => card.pits.pushed[0] === 0 && card.pits.pushed[1] > 0)
      .length,
    historyLogs: view.value?.sources.history_logs ?? 0,
    notes: notes.value.length,
    notesInLibrary: notes.value.filter((note) => note.in_library).length,
    notesRecalled: notes.value.filter((note) => note.recalled > 0).length,
    control: controlCards.value.length,
    // 没送、可没送的那些会话踩了它讲的坑：这张卡用得上的证据（只看这次运行，此前运行的对照不算）
    controlUseful: controlCards.value.filter((card) =>
      card.evidence.some((line) => line.startsWith('未下发的') && line.includes('出现对应故障')),
    ).length,
  }
})
const empty = computed(
  () => !sentCards.value.length && !controlCards.value.length && !notes.value.length,
)
// 时间线默认不列单纯的送到和没送：它们是经过，不是效果
const timelineShown = computed(() => {
  const all = view.value?.timeline ?? []
  return showExposures.value
    ? all
    : all.filter((event) => event.benefit !== 'neutral' || (event.kind !== 'pushed' && event.kind !== 'withheld'))
})
const exposureCount = computed(
  () =>
    (view.value?.timeline ?? []).filter(
      (event) => event.benefit === 'neutral' && (event.kind === 'pushed' || event.kind === 'withheld'),
    ).length,
)
const footText = computed(() => {
  const current = view.value
  if (!current) return ''
  const counters = current.counters
  return [
    // 底部数的是运行时写下的回执：扣留是命中之后按抽签没有下发。上方折叠区「未下发的 N 张」数的是卡片，还包括只踩了坑、
    // 运行时从没拿出来过的——两个数不是一回事，这里不说「未下发」
    `下发 ${sum(counters.pushed)} 次、命中后未下发 ${sum(counters.withheld)} 次（对照组）`,
    `失败后召回命中 ${counters.after_failure_pushed + counters.after_failure_withheld} 次`,
    `更新于 ${clock(current.built_at)}`,
  ].join(' · ')
})
const errorText = computed(() =>
  Object.entries(view.value?.errors ?? {})
    .map(([source, reason]) => `${source}：${reason}`)
    .join('；'),
)

function sum(counts: Record<string, number | undefined>): number {
  return Object.values(counts).reduce<number>((total, value) => total + (value ?? 0), 0)
}

function stop(): void {
  if (timer !== null) clearInterval(timer)
  timer = null
}

async function refresh(first = false): Promise<void> {
  if (inflight || (!props.active && !first)) return
  inflight = true
  const current = ++request
  try {
    const next = await getRunBackflow(props.runId)
    if (current !== request) return
    view.value = next
    emit('loaded', next)
    missing.value = false
    error.value = ''
    if (props.terminal) stop()
  } catch (cause) {
    if (current !== request) return
    if (cause instanceof RecallApiError && cause.status === 404) {
      missing.value = true
      view.value = null
      emit('loaded', null)
      stop()
    } else {
      error.value = cause instanceof Error ? cause.message : '请求失败'
    }
  } finally {
    inflight = false
  }
}

onMounted(() => {
  void refresh(true)
  if (!props.terminal) timer = setInterval(() => void refresh(), POLL_MS)
})

onBeforeUnmount(stop)

watch(
  () => props.terminal,
  (done) => {
    if (!done) return
    stop()
    void refresh(true)
  },
)

watch(
  () => props.active,
  (on) => {
    if (on) void refresh()
  },
)

watch(
  () => props.runId,
  () => {
    // 换了一次运行：旧数据、筛选、点开的状态都清掉
    view.value = null
    missing.value = false
    error.value = ''
    filter.value = 'all'
    openCards.value = new Set()
    openNotes.value = new Set()
    showExposures.value = false
    stop()
    if (!props.terminal) timer = setInterval(() => void refresh(), POLL_MS)
    void refresh(true)
  },
)

function toggle(set: Set<string>, key: string): void {
  if (set.has(key)) set.delete(key)
  else set.add(key)
}

// 一张卡在这次运行里的一句话：送到了几个节点，效果怎么样
function cardLine(card: BackflowCard): string {
  const parts: string[] = []
  if (card.sent_nodes.length) parts.push(`下发至 ${card.sent_nodes.length} 个节点`)
  const hits = card.after_failure.pushed ?? 0
  if (hits) parts.push(`失败后召回 ${hits} 次`)
  // 未下发的会话本来就都按卡片执行：不是这张卡的作用，不上这一行
  const evidence = card.evidence.find(
    (line) =>
      !line.startsWith('本次运行产出') &&
      !(line.startsWith('未下发') && line.includes('均按卡片执行')),
  )
  const lead = parts.join('，')
  if (evidence) return lead ? `${lead}；${evidence}` : evidence
  return lead || '未下发至 agent'
}

function hasBody(card: BackflowCard): boolean {
  return BODY_SECTIONS.some(([key]) => card.body[key].length > 0)
}

// 判不成正向也判不成负面时，告诉人为什么
function noEvidenceText(card: BackflowCard): string {
  if (!card.history.length) {
    return '该卡片的执行方式无法从命令中识别，且未声明报错签名，只能确认下发范围，无法判定效果。'
  }
  if (!card.measured) {
    return '本次运行未出现该卡片对应的故障，也无从核对是否按卡片执行，暂无法判定效果。'
  }
  return '已下发的会话中未出现与该卡片相关的事件，且样本量不足以与未下发的会话对比，暂无法判定效果。'
}

function noteState(note: BackflowNote): string {
  return note.in_library ? '已入库' : NOTE_STATE_LABELS[note.state]
}

function noteStateType(note: BackflowNote): 'success' | 'warning' | 'default' {
  if (note.in_library) return 'success'
  return note.state === 'quarantined' ? 'warning' : 'default'
}

function yesNo(value: boolean | null): string {
  return value === null ? '—' : value ? '是' : '否'
}

function sessionLabel(row: BackflowHistoryRow): string {
  return `${row.node}${row.attempt ? ` 第 ${row.attempt} 次` : ''}${row.verifier ? ' · 复核' : ''}`
}

function isEvidence(event: BackflowEvent): boolean {
  return event.kind === 'recall' || event.kind === 'pit_without' || event.kind === 'published'
}

function rowClass(event: BackflowEvent): string {
  return isEvidence(event) ? `ex-event--${event.benefit}` : ''
}
</script>

<template>
  <n-flex vertical :size="14" class="experience">
    <n-alert v-if="error" type="error" :bordered="false" :show-icon="false">{{ error }}</n-alert>
    <n-empty v-else-if="missing" description="未获取到本次运行的经验回流数据" size="small" />
    <n-spin v-else-if="!view" style="width: 100%; padding: 60px 0" />
    <n-empty
      v-else-if="empty"
      description="暂无召回记录与笔记"
      size="small"
    />

    <template v-else>
      <!-- 开头一句话说清全局 -->
      <p class="ex-summary">
        <span class="ex-summary-line">
          <template v-if="summary.sent">
            召回经验卡 <strong>{{ summary.sent }}</strong> 张：正向
            <strong class="ex-good">{{ summary.positive }}</strong>、负面
            <strong class="ex-bad">{{ summary.negative }}</strong>、未见差别 {{ summary.compared }}、未出现对应故障
            {{ summary.unseen }}（无从判断）
            <template v-if="summary.mixed">（负面中 {{ summary.mixed }} 张正负兼有）</template>
          </template>
          <template v-else>尚未召回经验卡</template>
          <template v-if="summary.control">
            · 对照组 {{ summary.control }} 张<template v-if="summary.controlUseful"
              >（{{ summary.controlUseful }} 张出现对应故障）</template
            >
          </template>
        </span>
        <span class="ex-summary-line">
          <template v-if="summary.notes">
            产出笔记 <strong>{{ summary.notes }}</strong> 条：已入库
            <strong>{{ summary.notesInLibrary }}</strong>
            <template v-if="summary.notesRecalled">、后续节点召回 {{ summary.notesRecalled }} 条</template>
          </template>
          <template v-else>尚未产出笔记</template>
        </span>
        <!-- 此前运行的对照只作参考：各次运行的条件不同，不改这次运行里每张卡的说法 -->
        <span v-if="summary.earlierSeen" class="ex-summary-line ex-summary-earlier">
          此前运行的对照（{{ summary.historyLogs }} 个控制台的记录）：<strong>{{ summary.earlierSeen }}</strong>
          张卡在未下发它的会话里出现过对应故障<template v-if="summary.earlierKept"
            >，其中 {{ summary.earlierKept }} 张本次运行下发后未出现</template
          >；只作参考，不计入正向
        </span>
      </p>

      <!-- 1. 召回了哪些经验卡，每张的效果 -->
      <section v-if="sentCards.length || controlCards.length">
        <div class="ex-heading">
          召回的经验卡
          <span class="ex-filters">
            <n-button
              size="tiny"
              round
              :type="filter === 'all' ? 'primary' : 'default'"
              :secondary="filter !== 'all'"
              @click="filter = 'all'"
            >
              全部 {{ summary.sent }}
            </n-button>
            <n-button
              v-if="summary.positive"
              size="tiny"
              round
              :type="filter === 'positive' ? 'primary' : 'default'"
              :secondary="filter !== 'positive'"
              @click="filter = 'positive'"
            >
              正向 {{ summary.positive }}
            </n-button>
            <n-button
              v-if="summary.negative || summary.mixed"
              size="tiny"
              round
              :type="filter === 'negative' ? 'error' : 'default'"
              :secondary="filter !== 'negative'"
              @click="filter = 'negative'"
            >
              负面 {{ summary.negative + summary.mixed }}
            </n-button>
            <n-button
              v-if="summary.compared"
              size="tiny"
              round
              :type="filter === 'compared' ? 'primary' : 'default'"
              :secondary="filter !== 'compared'"
              @click="filter = 'compared'"
            >
              未见差别 {{ summary.compared }}
            </n-button>
            <n-button
              v-if="summary.unseen"
              size="tiny"
              round
              :type="filter === 'unseen' ? 'primary' : 'default'"
              :secondary="filter !== 'unseen'"
              @click="filter = 'unseen'"
            >
              未出现对应故障 {{ summary.unseen }}
            </n-button>
          </span>
        </div>

        <div
          v-for="card in shownCards"
          :key="card.record_ref"
          class="ex-card"
          :class="`ex-card--${card.benefit}`"
          @click="toggle(openCards, card.record_ref)"
        >
          <div class="ex-row">
            <span class="ex-effect" :class="`ex-effect--${card.benefit}`">{{ EFFECT_LABELS[readingOf(card)] }}</span>
            <span class="ex-title" :title="plain(card.title)">{{ plain(card.title) }}</span>
            <n-tag v-if="card.origin" size="tiny" :bordered="false" type="success">本次运行产出</n-tag>
            <span class="ex-toggle">
              {{ openCards.has(card.record_ref) ? '收起' : card.benefit === 'neutral' ? '查看' : '查看效果' }}
            </span>
          </div>
          <div class="ex-line">{{ cardLine(card) }}</div>

          <div v-if="openCards.has(card.record_ref)" class="ex-detail" @click.stop>
            <div class="ex-block">
              <div class="ex-block-title">卡片内容</div>
              <dl v-if="hasBody(card)" class="ex-body">
                <template v-for="[key, label] in BODY_SECTIONS" :key="key">
                  <template v-if="card.body[key].length">
                    <dt>{{ label }}</dt>
                    <dd v-for="(text, index) in card.body[key]" :key="index">{{ text }}</dd>
                  </template>
                </template>
              </dl>
              <p v-else-if="card.summary" class="ex-text">{{ card.summary }}</p>
              <p v-else class="ex-muted">该卡片暂无正文。</p>
            </div>

            <div class="ex-block">
              <div class="ex-block-title">本次运行中的效果</div>
              <ul v-if="card.evidence.length" class="ex-evidence">
                <li v-for="(line, index) in card.evidence" :key="index">{{ line }}</li>
              </ul>
              <p v-else class="ex-muted">{{ noEvidenceText(card) }}</p>
            </div>

            <div v-if="card.history.length" class="ex-block">
              <div class="ex-block-title">会话明细</div>
              <div class="ex-table">
                <div class="ex-tr ex-tr--head">
                  <span>节点</span><span>下发</span><span>对应故障</span><span>按卡片执行</span><span>节点结果</span>
                </div>
                <div v-for="row in card.history" :key="row.session_id" class="ex-tr">
                  <span>
                    <a
                      class="ex-link"
                      :href="`/session/${row.session_id}`"
                      @click.prevent="$router.push(`/session/${row.session_id}`)"
                      >{{ sessionLabel(row) }}</a
                    >
                  </span>
                  <span>{{ row.arm === 'pushed' ? (row.after_recall ? '失败后' : '是') : '否' }}</span>
                  <span :class="{ 'ex-mark-bad': row.own_pit === true }">{{ yesNo(row.own_pit) }}</span>
                  <span :class="{ 'ex-mark-bad': row.followed === false }">{{ yesNo(row.followed) }}</span>
                  <span>{{ row.status ? STATUS_LABELS[row.status] ?? row.status : '—' }}</span>
                </div>
              </div>
            </div>

            <div class="ex-meta">
              <span v-if="card.sent_nodes.length">下发节点：{{ card.sent_nodes.join('、') }}</span>
              <span v-if="withheldSessions(card)">命中后未下发 {{ withheldSessions(card) }} 次（对照组）</span>
              <span v-if="card.ledger">{{ LEDGER_LABELS[card.ledger] ?? card.ledger }}</span>
            </div>
          </div>
        </div>
        <p v-if="!shownCards.length" class="ex-muted ex-none">暂无此类卡片。</p>

        <n-collapse v-if="controlCards.length" class="ex-fold">
          <n-collapse-item :title="`未下发的 ${controlCards.length} 张（对照组）`" name="control">
            <div
              v-for="card in controlCards"
              :key="card.record_ref"
              class="ex-card ex-card--small"
              :class="`ex-card--${card.benefit}`"
              @click="toggle(openCards, card.record_ref)"
            >
              <div class="ex-row">
                <span class="ex-effect" :class="`ex-effect--${card.benefit}`">{{ EFFECT_LABELS[readingOf(card)] }}</span>
                <span class="ex-title" :title="plain(card.title)">{{ plain(card.title) }}</span>
                <span class="ex-toggle">{{ openCards.has(card.record_ref) ? '收起' : '查看' }}</span>
              </div>
              <div class="ex-line">{{ cardLine(card) }}</div>
              <div v-if="openCards.has(card.record_ref)" class="ex-detail" @click.stop>
                <div class="ex-block">
                  <div class="ex-block-title">卡片内容</div>
                  <dl v-if="hasBody(card)" class="ex-body">
                    <template v-for="[key, label] in BODY_SECTIONS" :key="key">
                      <template v-if="card.body[key].length">
                        <dt>{{ label }}</dt>
                        <dd v-for="(text, index) in card.body[key]" :key="index">{{ text }}</dd>
                      </template>
                    </template>
                  </dl>
                  <p v-else-if="card.summary" class="ex-text">{{ card.summary }}</p>
                </div>
                <div class="ex-block">
                  <div class="ex-block-title">本次运行中的效果</div>
                  <ul v-if="card.evidence.length" class="ex-evidence">
                    <li v-for="(line, index) in card.evidence" :key="index">{{ line }}</li>
                  </ul>
                  <p v-else class="ex-muted">{{ noEvidenceText(card) }}</p>
                </div>
              </div>
            </div>
          </n-collapse-item>
        </n-collapse>
      </section>

      <!-- 2. 这次运行写出的笔记 -->
      <section v-if="notes.length">
        <div class="ex-heading">
          本次运行产出的笔记
          <span class="ex-muted">{{ notes.length }} 条</span>
        </div>
        <div
          v-for="note in notes"
          :key="note.record_ref"
          class="ex-card ex-card--small ex-card--note"
          @click="toggle(openNotes, note.record_ref)"
        >
          <div class="ex-row">
            <span class="ex-title" :title="plain(note.title)">{{ plain(note.title) }}</span>
            <n-tag size="tiny" :bordered="false" :type="noteStateType(note)">{{ noteState(note) }}</n-tag>
            <span class="ex-toggle">{{ openNotes.has(note.record_ref) ? '收起' : '查看' }}</span>
          </div>
          <div class="ex-line">
            {{ note.node }} · {{ clockShort(note.at) }}<template v-if="note.recalled"
              > · 后续节点召回 {{ note.recalled }} 次</template
            >
          </div>
          <dl v-if="openNotes.has(note.record_ref)" class="ex-body ex-detail" @click.stop>
            <template v-for="[key, label] in NOTE_SECTIONS" :key="key">
              <template v-if="note.content[key]">
                <dt>{{ label }}</dt>
                <dd>{{ note.content[key] }}</dd>
              </template>
            </template>
          </dl>
        </div>
      </section>

      <!-- 3. 经过：默认收起 -->
      <n-collapse v-if="view.timeline.length" class="ex-fold">
        <n-collapse-item title="时间线" name="timeline">
          <div class="ex-line ex-timeline-toggle">
            <n-checkbox v-model:checked="showExposures" size="small">
              显示全部下发记录
            </n-checkbox>
            <span v-if="!showExposures && exposureCount" class="ex-muted">
              另有 {{ exposureCount }} 条下发记录未显示
            </span>
          </div>
          <div class="ex-timeline">
            <div
              v-for="(event, index) in timelineShown"
              :key="index"
              class="ex-event"
              :class="rowClass(event)"
            >
              <span class="ex-muted ex-event-time">{{ clockShort(event.at) }}</span>
              <span class="ex-event-node">{{ event.node }}</span>
              <span class="ex-event-text">{{ eventText(event) }}</span>
              <div v-if="event.command" class="ex-mono ex-clip" :title="event.command">{{ event.command }}</div>
            </div>
            <div v-if="!timelineShown.length" class="ex-muted">暂无记录。</div>
          </div>
        </n-collapse-item>
      </n-collapse>

      <div class="ex-foot">
        <div>{{ footText }}</div>
        <div v-if="errorText">以下数据源读取失败：{{ errorText }}</div>
      </div>
    </template>
  </n-flex>
</template>

<style>
/* 效果的三种颜色：亮暗两档，与流程图的状态色同一套 */
.experience {
  --ex-good: #1a7f37;
  --ex-bad: #cf222e;
}
html[data-theme-mode='dark'] .experience {
  --ex-good: #3fb950;
  --ex-bad: #f85149;
}
</style>

<style scoped>
.experience {
  box-sizing: border-box;
  height: 100%;
  overflow-y: auto;
  padding: 4px 6px 0 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--workflow-controller-text, #3a3a3a);
}
.ex-muted {
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.ex-good {
  color: var(--ex-good);
}
.ex-bad {
  color: var(--ex-bad);
}
.ex-none {
  padding: 6px 2px;
  font-size: 12px;
}
.ex-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
  white-space: pre-wrap;
  word-break: break-all;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.ex-clip {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.ex-link {
  color: var(--workflow-controller-primary, #0969da);
}

.ex-summary {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin: 0;
  font-size: 14px;
}
.ex-summary strong {
  font-weight: 700;
}
.ex-summary-earlier {
  color: var(--workflow-controller-text-muted, #6f6f6f);
}

.ex-heading {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin-bottom: 6px;
  font-size: 13px;
  font-weight: 600;
}
.ex-heading > .ex-muted {
  font-weight: 400;
  font-size: 12px;
}
.ex-filters {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-left: auto;
}

.ex-card {
  margin-bottom: 6px;
  padding: 8px 12px;
  border: 1px solid var(--workflow-controller-border, #d0d7de);
  border-left: 3px solid var(--workflow-controller-border, #d0d7de);
  border-radius: 8px;
  background: var(--workflow-controller-surface, #ffffff);
  cursor: pointer;
}
.ex-card:hover {
  background: var(--workflow-controller-hover, #f3f4f6);
}
.ex-card--positive {
  border-left-color: var(--ex-good);
}
.ex-card--negative,
.ex-card--mixed {
  border-left-color: var(--ex-bad);
}
.ex-card--small {
  padding: 5px 12px;
  font-size: 12px;
}
/* 看不出效果的卡：更轻的一行，让有效果的几张站在前面 */
.ex-card--neutral {
  padding: 5px 12px;
  font-size: 12px;
}
.ex-card--neutral .ex-title {
  font-weight: 500;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.ex-card--note {
  border-left-color: transparent;
}

.ex-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}
.ex-effect {
  flex: none;
  font-size: 12px;
  font-weight: 700;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.ex-effect--positive {
  color: var(--ex-good);
}
.ex-effect--negative,
.ex-effect--mixed {
  color: var(--ex-bad);
}
.ex-title {
  flex: 1 1 auto;
  min-width: 0;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ex-toggle {
  flex: none;
  font-size: 12px;
  font-weight: 400;
  color: var(--workflow-controller-primary, #0969da);
}
.ex-line {
  margin-top: 1px;
  font-size: 12px;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}

.ex-detail {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 8px;
  cursor: default;
}
.ex-block-title {
  margin-bottom: 2px;
  font-size: 12px;
  font-weight: 600;
}
.ex-text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}
.ex-body {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 2px 12px;
  margin: 0;
  font-size: 12px;
}
.ex-body dt {
  color: var(--workflow-controller-text-muted, #6f6f6f);
  white-space: nowrap;
}
.ex-body dd {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}
.ex-evidence {
  margin: 0;
  padding-left: 18px;
  font-size: 12px;
}
.ex-evidence li {
  margin-bottom: 2px;
}
.ex-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 14px;
  font-size: 11px;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.ex-table {
  display: flex;
  flex-direction: column;
  gap: 1px;
  font-size: 12px;
}
.ex-tr {
  display: grid;
  grid-template-columns: minmax(220px, 2.2fr) 0.5fr 1fr 0.7fr 0.8fr;
  gap: 8px;
  align-items: baseline;
}
.ex-tr--head {
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.ex-mark-bad {
  font-weight: 600;
}

.ex-fold {
  margin-bottom: 6px;
}
.ex-timeline-toggle {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 0 0 6px;
}
.ex-timeline {
  max-height: 340px;
  overflow-y: auto;
  padding-right: 4px;
}
.ex-event {
  display: grid;
  grid-template-columns: 44px auto minmax(0, 1fr);
  gap: 0 10px;
  align-items: baseline;
  padding: 3px 8px 3px 10px;
  margin-bottom: 1px;
  border-left: 2px solid transparent;
  font-size: 12px;
}
.ex-event--positive {
  border-left-color: var(--ex-good);
}
.ex-event--negative {
  border-left-color: var(--ex-bad);
}
.ex-event-time {
  font-variant-numeric: tabular-nums;
}
.ex-event-node {
  font-weight: 600;
}
.ex-event-text {
  min-width: 0;
}
.ex-event > .ex-mono {
  grid-column: 2 / -1;
}

.ex-foot {
  padding-top: 8px;
  border-top: 1px solid var(--workflow-controller-divider, #d8dee4);
  font-size: 11px;
  line-height: 1.6;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
</style>
