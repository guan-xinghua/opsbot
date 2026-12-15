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
// crowdmemory 插件 — 一次运行的知识回流：记忆为这次运行做了什么，这次运行又给了记忆什么。
// 好处放在最前面，每一条都点得开看依据；看不出差别的卡片默认收起、小字。数据来自插件的只读接口
// （控制台事件库、Runtime 的库与 outbox、当前 Release）；运行中每 30 秒刷新一次，运行结束即停。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  NAlert,
  NCollapse,
  NCollapseItem,
  NCheckbox,
  NEmpty,
  NFlex,
  NSpin,
  NTag,
} from 'naive-ui'
import BackflowCardDetail from './BackflowCardDetail.vue'
import { RecallApiError, getRunBackflow } from './api'
import type {
  BackflowBenefit,
  BackflowCard,
  BackflowEvent,
  BackflowEventKind,
  BackflowHighlightEvent,
  BackflowHighlightKind,
  BackflowNote,
  BackflowPair,
  BackflowView,
} from './api'

const POLL_MS = 30_000

// active：所在页签是不是正在看的那个；不看时不刷新
const props = withDefaults(defineProps<{ runId: string; terminal: boolean; active?: boolean }>(), {
  active: true,
})

const BENEFIT_LABELS: Record<BackflowBenefit, string> = {
  positive: '有效果',
  negative: '有坏处',
  mixed: '有用也有坏',
  neutral: '看不出差别',
}
const BENEFIT_TAGS: Record<BackflowBenefit, 'success' | 'error' | 'warning' | 'default'> = {
  positive: 'success',
  negative: 'error',
  mixed: 'warning',
  neutral: 'default',
}

// 每条读数底下的一句话；怎么算的在点开后的说明里
const HINTS: Record<BackflowHighlightKind, string> = {
  saved: '卡被扣留的会话踩了坑，这是那些坑花的时间',
  followed: '做法能从命令里认出来的卡，推了的会话照没照做',
  own_card_recalled: '运行里写出的卡，在后面的节点又被推送',
  recall_after_failure: '推了之后命令恢复，没有再踩同一个坑',
  notes_in_library: '运行里写的笔记，已经发布进卡库',
  harm: '推了的会话踩了它讲的坑，扣留的没有',
  not_followed: '有照做核对的会话里，没照卡上的做法做',
  failed_attempts: '被复核否决的节点尝试，点开看复核的结论',
  verifiers_clean: '复核会话结束时，按它自己的命令有没有真实失败计',
  first_try: '执行器第一次尝试就通过复核的节点',
}

const EVENT_LABELS: Record<BackflowEventKind, string> = {
  recall: '召回',
  pit_without: '没卡踩坑',
  note: '写笔记',
  uploaded: '上传',
  published: '进卡库',
  pushed: '推送',
  withheld: '扣留',
}
const NOTE_STATES: Record<BackflowNote['state'], string> = {
  uploaded: '已上传，卡库里还没有',
  uploading: '上传中',
  quarantined: '上传失败，被搁置',
  not_uploaded: '还没上传',
}

const view = ref<BackflowView | null>(null)
const missing = ref(false)
const error = ref('')
// 选中看依据的那条读数（一次一条，依据列在整行的下面）、点开详情的那张卡
const selected = ref<string | null>(null)
// 运行失败时，第一次拿到数据就开在“停在这些节点尝试上”那一条上
const openedOnFailure = ref(false)
const openCards = ref(new Set<string>())
// 时间线默认只列带证据的和笔记的几步；勾上才列每一次推送和扣留
const showAll = ref(false)
let timer: ReturnType<typeof setInterval> | null = null
let inflight = false
let request = 0

const tiles = computed(() => (view.value?.highlights ?? []).filter((item) => item.tone !== 'info'))
const readings = computed(() => (view.value?.highlights ?? []).filter((item) => item.tone === 'info'))
const selectedTile = computed(
  () => tiles.value.find((item) => item.kind === selected.value) ?? null,
)
const notableCards = computed(() => (view.value?.cards ?? []).filter((card) => card.benefit !== 'neutral'))
const quietCards = computed(() => (view.value?.cards ?? []).filter((card) => card.benefit === 'neutral'))

const cardsCaption = computed(() => {
  const benefit = view.value?.counters.benefit ?? {}
  const parts: string[] = []
  const good = (benefit.positive ?? 0) + (benefit.mixed ?? 0)
  if (good) parts.push(`${good} 张有说得上的事`)
  if (benefit.negative) parts.push(`${benefit.negative} 张有坏处`)
  parts.push(`其余 ${benefit.neutral ?? 0} 张看不出差别`)
  return parts.join('，')
})

const notesCaption = computed(() => {
  const notes = view.value?.notes ?? []
  const count = (state: BackflowNote['state']) => notes.filter((note) => note.state === state && !note.in_library).length
  const parts = [`进卡库 ${notes.filter((note) => note.in_library).length}`]
  for (const state of ['uploaded', 'uploading', 'quarantined', 'not_uploaded'] as const) {
    if (count(state)) parts.push(`${NOTE_STATES[state]} ${count(state)}`)
  }
  return `这次运行写的笔记 ${notes.length} 篇：${parts.join('，')}`
})

function isEvidence(event: BackflowEvent): boolean {
  // 每一次推送和扣留是经过，不是证据；带颜色的，和笔记从写出、上传到进卡库的几步，才是
  return event.benefit !== 'neutral' || (event.kind !== 'pushed' && event.kind !== 'withheld')
}

const timelineShown = computed(() => {
  const all = view.value?.timeline ?? []
  return showAll.value ? all : all.filter(isEvidence)
})
const exposureCount = computed(() => (view.value?.timeline ?? []).filter((event) => !isEvidence(event)).length)

function stop(): void {
  if (timer !== null) clearInterval(timer)
  timer = null
}

async function refresh(): Promise<void> {
  if (inflight || !props.active) return
  inflight = true
  const current = ++request
  try {
    const next = await getRunBackflow(props.runId)
    if (current !== request) return
    view.value = next
    missing.value = false
    error.value = ''
    if (
      !openedOnFailure.value &&
      next.status === 'failed' &&
      selected.value === null &&
      next.highlights.some((item) => item.kind === 'failed_attempts')
    ) {
      openedOnFailure.value = true
      selected.value = 'failed_attempts'
    }
    if (props.terminal) stop()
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
  if (!props.terminal) timer = setInterval(() => void refresh(), POLL_MS)
})

onBeforeUnmount(stop)

watch(
  () => props.terminal,
  (done) => {
    if (!done) return
    stop()
    void refresh()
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
    // 换了一次运行：旧数据、点开的状态都清掉
    view.value = null
    missing.value = false
    error.value = ''
    selected.value = null
    openedOnFailure.value = false
    openCards.value = new Set()
    showAll.value = false
    stop()
    if (!props.terminal) timer = setInterval(() => void refresh(), POLL_MS)
    void refresh()
  },
)

function toggle(set: Set<string>, key: string): void {
  if (set.has(key)) set.delete(key)
  else set.add(key)
}

function select(kind: string): void {
  selected.value = selected.value === kind ? null : kind
}

const pad = (part: number) => String(part).padStart(2, '0')

function clock(epoch: number | null | undefined): string {
  if (epoch == null) return ''
  const date = new Date(epoch * 1000)
  if (Number.isNaN(date.getTime())) return ''
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function pair(value: BackflowPair | undefined): string {
  return value ? `${value[0]}/${value[1]}` : '—'
}

function minutesText(minutes: number): string {
  return minutes >= 1 ? `${minutes} 分钟` : '不到 1 分钟'
}

// 笔记的标题里模型常把 Markdown 的特殊字符转义（\_、\*）：显示时还原
function plain(text: string | null | undefined): string {
  return (text ?? '').replace(/\\([_`*#[\]<>])/g, '$1')
}

function quote(title: string | null | undefined): string {
  const text = plain(title)
  return text ? `《${text}》` : ''
}

function joined(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(' · ')
}

// 一条读数的依据，一件事一句话
function evidenceText(kind: BackflowHighlightKind, event: BackflowHighlightEvent): string {
  const card = quote(event.card)
  switch (kind) {
    case 'saved': {
      const cost = minutesText(event.minutes ?? 0)
      return joined(
        clock(event.at),
        event.node,
        event.attempt ? `第 ${event.attempt} 次尝试` : null,
        card,
        event.failed_attempt ? `卡被扣留，踩了它讲的坑，这次尝试因此失败，花了 ${cost}` : `卡被扣留，踩了它讲的坑，花了 ${cost}`,
      )
    }
    case 'followed':
      return `${card} 推了的 ${pair(event.pushed)} 照做了；扣留的 ${pair(event.withheld)} 自己做对了`
    case 'harm':
      return `${card} 推了的 ${pair(event.pushed)} 踩了它讲的坑；扣留的 ${pair(event.withheld)} 踩了`
    case 'own_card_recalled':
      return `${event.node} 写的${quote(event.title)}，又被推送 ${event.recalled} 次`
    case 'notes_in_library':
      return `${event.node} 写的${quote(event.title)}`
    case 'recall_after_failure':
      return joined(
        clock(event.at),
        event.node,
        card,
        event.recovered_in != null ? `${event.recovered_in} 秒后命令恢复` : null,
      )
    case 'not_followed':
      return `${card} ${event.arm === 'pushed' ? '推了，没照做' : '扣留后，没做对'}`
    case 'failed_attempts':
      return joined(
        clock(event.at),
        event.node,
        event.attempt ? `第 ${event.attempt} 次尝试` : null,
        event.minutes ? `花了 ${minutesText(event.minutes)}` : null,
      )
    default:
      return ''
  }
}

function eventText(event: BackflowEvent): string {
  const card = quote(event.card)
  switch (event.kind) {
    case 'recall':
      return event.benefit === 'positive'
        ? `失败后命中${card}并推送，${event.recovered_in} 秒后命令恢复`
        : `失败后命中${card}并推送，之后同一个错误又出现`
    case 'pit_without': {
      const cost = `花了 ${minutesText(event.minutes ?? 0)}`
      return `卡被扣留，踩了${card}讲的坑，${event.failed_attempt ? `这次尝试因此失败，${cost}` : cost}`
    }
    case 'note':
      return `写了笔记${quote(event.note)}`
    case 'uploaded':
      return `${quote(event.note)}上传`
    case 'published':
      return `${quote(event.note)}进了卡库`
    case 'pushed':
      return `推送${card}`
    default:
      return event.trigger === 'after_failure' ? `报错后命中${card}，被试验扣留` : `扣留${card}`
  }
}

function pushes(card: BackflowCard): number {
  return (card.pushed.executor ?? 0) + (card.pushed.verifier ?? 0)
}

function holds(card: BackflowCard): number {
  return (card.withheld.executor ?? 0) + (card.withheld.verifier ?? 0)
}

function noteState(note: BackflowNote): string {
  return note.in_library ? `进卡库${note.recalled ? `，当次又被推送 ${note.recalled} 次` : ''}` : NOTE_STATES[note.state]
}

const footText = computed(() => {
  const current = view.value
  if (!current) return ''
  const counters = current.counters
  return [
    `推送 ${(counters.pushed.executor ?? 0) + (counters.pushed.verifier ?? 0)} 次（执行器 ${counters.pushed.executor ?? 0} · 复核 ${counters.pushed.verifier ?? 0}）`,
    `扣留 ${(counters.withheld.executor ?? 0) + (counters.withheld.verifier ?? 0)} 次`,
    `报错后命中 ${counters.after_failure_pushed + counters.after_failure_withheld} 次`,
    `踩坑 ${counters.pits} 次，共 ${minutesText(counters.pit_minutes)}`,
    `更新于 ${clock(current.built_at)}`,
  ].join(' · ')
})

const errorText = computed(() =>
  Object.entries(view.value?.errors ?? {})
    .map(([source, reason]) => `${source}：${reason}`)
    .join('；'),
)
</script>

<template>
  <n-flex vertical :size="14" class="backflow">
    <n-alert v-if="error" type="error" :bordered="false" :show-icon="false">{{ error }}</n-alert>
    <n-empty v-else-if="missing" description="插件没有读到这次运行的知识回流" size="small" />
    <n-spin v-else-if="!view" style="width: 100%; padding: 60px 0" />

    <n-empty
      v-else-if="!view.highlights.length && !view.cards.length && !view.notes.length"
      description="这次运行还没有卡片的推送、扣留或笔记"
      size="small"
    />

    <template v-else>
      <!-- 1. 好处在最前面，坏处一样大；点一条，依据列在整行的下面 -->
      <div v-if="tiles.length" class="bf-tiles">
        <div
          v-for="item in tiles"
          :key="item.kind"
          class="bf-tile"
          :class="[`bf-tile--${item.tone}`, { 'bf-tile--open': selected === item.kind }]"
          @click="select(item.kind)"
        >
          <div class="bf-tile-value" :class="{ 'bf-tile-value--long': item.value.length > 6 }">
            {{ item.value }}
          </div>
          <div class="bf-tile-title">{{ item.title }}</div>
          <div class="bf-tile-hint">
            {{ HINTS[item.kind] }}
            <template v-if="item.withheld">；没推卡的会话自己照做的 {{ item.withheld }}</template>
          </div>
          <div v-if="item.events.length" class="bf-tile-more">
            {{ selected === item.kind ? '收起依据' : `依据 ${item.count} 条` }}
          </div>
        </div>
      </div>
      <div
        v-if="selectedTile"
        class="bf-evidence-box"
        :class="`bf-evidence-box--${selectedTile.tone}`"
      >
        <div class="bf-evidence-head">{{ selectedTile.title }} · {{ selectedTile.value }}</div>
        <div v-for="(event, index) in selectedTile.events" :key="index" class="bf-evidence">
          <div>{{ evidenceText(selectedTile.kind, event) }}</div>
          <!-- 复核结论的摘录：说哪一项没满足、原因在哪的几句；完整的在会话页 -->
          <ul v-if="event.verdict?.length" class="bf-verdict">
            <li v-for="(line, lineIndex) in event.verdict" :key="lineIndex">{{ line }}</li>
          </ul>
          <router-link v-if="event.verifier" class="bf-link" :to="`/session/${event.verifier}`">
            复核的完整结论
          </router-link>
          <div v-if="event.command" class="bf-mono bf-clip" :title="event.command">{{ event.command }}</div>
        </div>
        <div v-if="selectedTile.count > selectedTile.events.length" class="bf-muted">
          另有 {{ selectedTile.count - selectedTile.events.length }} 条，见时间线
        </div>
        <div class="bf-muted">{{ selectedTile.detail }}</div>
      </div>

      <!-- 这次运行的读数：不归功于卡片，小字 -->
      <div v-if="readings.length" class="bf-readings">
        <span v-for="item in readings" :key="item.kind" :title="item.detail">
          {{ item.title }} <strong>{{ item.value }}</strong>
        </span>
      </div>

      <!-- 2. 卡片：有效果、有坏处的在前；其余收成一行，点开也是小字 -->
      <section>
        <div class="bf-heading">
          卡片 <span class="bf-muted">{{ cardsCaption }}</span>
        </div>
        <div
          v-for="card in notableCards"
          :key="card.record_ref"
          class="bf-card"
          :class="`bf-card--${card.benefit}`"
        >
          <div class="bf-card-head" @click="toggle(openCards, card.record_ref)">
            <n-tag size="small" :bordered="false" :type="BENEFIT_TAGS[card.benefit]">
              {{ BENEFIT_LABELS[card.benefit] }}
            </n-tag>
            <span class="bf-card-title" :title="plain(card.title)">{{ plain(card.title) }}</span>
            <span class="bf-muted bf-card-note">{{ card.evidence[0] }}</span>
          </div>
          <BackflowCardDetail v-if="openCards.has(card.record_ref)" :card="card" />
        </div>
        <n-collapse v-if="quietCards.length" class="bf-quiet">
          <n-collapse-item :title="`其余 ${quietCards.length} 张看不出差别`" name="quiet">
            <div v-for="card in quietCards" :key="card.record_ref" class="bf-quiet-row">
              <div class="bf-quiet-head" @click="toggle(openCards, card.record_ref)">
                <span class="bf-quiet-title" :title="plain(card.title)">{{ plain(card.title) }}</span>
                <span class="bf-muted">推 {{ pushes(card) }} · 扣 {{ holds(card) }}</span>
              </div>
              <BackflowCardDetail v-if="openCards.has(card.record_ref)" :card="card" />
            </div>
          </n-collapse-item>
        </n-collapse>
      </section>

      <!-- 3. 时间线：默认只列带证据的和笔记的几步 -->
      <section>
        <div class="bf-heading">
          时间线
          <n-checkbox v-model:checked="showAll" size="small">显示每一次推送和扣留</n-checkbox>
          <span class="bf-muted">{{ showAll ? `${timelineShown.length} 条` : `${exposureCount} 次推送和扣留没列出` }}</span>
        </div>
        <div class="bf-timeline">
          <div
            v-for="(event, index) in timelineShown"
            :key="index"
            class="bf-event"
            :class="`bf-event--${event.benefit}`"
          >
            <span class="bf-muted bf-event-time">{{ clock(event.at) }}</span>
            <n-tag size="tiny" :bordered="false" :type="event.benefit === 'positive' ? 'success' : event.benefit === 'negative' ? 'error' : 'default'">
              {{ EVENT_LABELS[event.kind] }}
            </n-tag>
            <span class="bf-event-body">
              <span class="bf-event-node">{{ event.node }}</span>{{ event.verifier ? '（复核）' : '' }}
              · {{ eventText(event) }}
            </span>
            <div v-if="event.command" class="bf-mono bf-clip bf-event-command" :title="event.command">
              {{ event.command }}
            </div>
          </div>
          <div v-if="!timelineShown.length" class="bf-muted bf-none">还没有可列的事</div>
        </div>
      </section>

      <!-- 4. 这次运行写给记忆的：点开才看 -->
      <n-collapse v-if="view.notes.length">
        <n-collapse-item :title="notesCaption" name="notes">
          <div v-for="note in view.notes" :key="note.record_ref" class="bf-note">
            <span class="bf-note-title" :title="plain(note.title)">{{ plain(note.title) }}</span>
            <span class="bf-muted bf-note-meta">{{ note.node }} · {{ clock(note.at) }}</span>
            <n-tag size="tiny" :bordered="false" :type="note.in_library ? 'success' : note.state === 'quarantined' ? 'warning' : 'default'">
              {{ noteState(note) }}
            </n-tag>
          </div>
        </n-collapse-item>
      </n-collapse>

      <div class="bf-foot">
        <div>{{ footText }}</div>
        <div v-if="errorText">没读到：{{ errorText }}</div>
      </div>
    </template>
  </n-flex>
</template>

<style>
/* 好处和坏处各一个强调色：亮暗两档，与流程图的状态色同一套 */
.backflow {
  --bf-good: #1a7f37;
  --bf-bad: #cf222e;
}
html[data-theme-mode='dark'] .backflow {
  --bf-good: #3fb950;
  --bf-bad: #f85149;
}
</style>

<style scoped>
.backflow {
  box-sizing: border-box;
  height: 100%;
  overflow-y: auto;
  padding: 4px 6px 0 0;
  font-size: 13px;
  color: var(--workflow-controller-text, #3a3a3a);
}
.bf-muted {
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.bf-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-all;
}
.bf-clip {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.bf-none {
  font-size: 12px;
}

/* 1. 好处条 */
.bf-tiles {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(228px, 1fr));
  gap: 10px;
  align-items: start;
}
.bf-tile {
  color: var(--workflow-controller-text, #3a3a3a);
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid transparent;
  cursor: pointer;
}
.bf-tile--good {
  border-color: color-mix(in srgb, var(--bf-good) 38%, transparent);
  background: color-mix(in srgb, var(--bf-good) 8%, var(--workflow-controller-surface, #ffffff));
}
.bf-tile--bad {
  border-color: color-mix(in srgb, var(--bf-bad) 38%, transparent);
  background: color-mix(in srgb, var(--bf-bad) 8%, var(--workflow-controller-surface, #ffffff));
}
.bf-tile--good .bf-tile-value {
  color: var(--bf-good);
}
.bf-tile--bad .bf-tile-value {
  color: var(--bf-bad);
}
.bf-tile-value {
  font-size: 26px;
  font-weight: 700;
  line-height: 1.25;
  font-variant-numeric: tabular-nums;
}
.bf-tile-value--long {
  font-size: 20px;
}
.bf-tile-title {
  margin-top: 2px;
  font-size: 13px;
  font-weight: 600;
  line-height: 1.5;
}
.bf-tile-hint {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.bf-tile-more {
  margin-top: 4px;
  font-size: 12px;
  text-decoration: underline;
  text-underline-offset: 3px;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.bf-tile--good.bf-tile--open {
  box-shadow: inset 0 0 0 1px var(--bf-good);
}
.bf-tile--bad.bf-tile--open {
  box-shadow: inset 0 0 0 1px var(--bf-bad);
}
.bf-evidence-box {
  padding: 10px 14px;
  border-radius: 8px;
  border: 1px solid var(--workflow-controller-border, #d0d7de);
  background: var(--workflow-controller-surface, #ffffff);
}
.bf-evidence-box--good {
  border-color: color-mix(in srgb, var(--bf-good) 38%, transparent);
}
.bf-evidence-box--bad {
  border-color: color-mix(in srgb, var(--bf-bad) 38%, transparent);
}
.bf-evidence-head {
  margin-bottom: 8px;
  font-size: 13px;
  font-weight: 600;
}
.bf-evidence {
  margin-bottom: 8px;
  font-size: 12px;
  line-height: 1.6;
}
.bf-verdict {
  margin: 2px 0;
  padding-left: 18px;
}
.bf-verdict li {
  margin-bottom: 2px;
}
.bf-link {
  color: var(--workflow-controller-primary, #0969da);
}

/* 这次运行的读数 */
.bf-readings {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 18px;
  font-size: 12px;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.bf-readings strong {
  color: var(--workflow-controller-text, #3a3a3a);
}

/* 2. 卡片 */
.bf-heading {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 12px;
  margin-bottom: 8px;
  font-size: 13px;
  font-weight: 600;
}
.bf-card {
  margin-bottom: 8px;
  padding: 8px 12px;
  border-radius: 8px;
  border-left: 3px solid var(--bf-good);
  background: var(--workflow-controller-surface, #ffffff);
}
.bf-card--negative {
  border-left-color: var(--bf-bad);
}
.bf-card--mixed {
  border-left-color: var(--bf-bad);
}
.bf-card-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  cursor: pointer;
  line-height: 1.6;
}
.bf-card-title {
  font-weight: 600;
}
.bf-card-note {
  font-size: 12px;
}
.bf-quiet :deep(.n-collapse-item-arrow) {
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
.bf-quiet-row {
  padding: 4px 0;
  border-bottom: 1px solid var(--workflow-controller-divider, #d8dee4);
  font-size: 12px;
}
.bf-quiet-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  cursor: pointer;
  line-height: 1.6;
}
.bf-quiet-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}

/* 3. 时间线 */
.bf-timeline {
  max-height: 340px;
  overflow-y: auto;
  padding-right: 4px;
}
.bf-event {
  display: grid;
  grid-template-columns: 86px auto minmax(0, 1fr);
  gap: 4px 10px;
  align-items: baseline;
  padding: 5px 8px 5px 10px;
  margin-bottom: 2px;
  border-left: 2px solid transparent;
  border-radius: 4px;
  font-size: 12px;
  line-height: 1.6;
}
.bf-event--positive {
  border-left-color: var(--bf-good);
  background: color-mix(in srgb, var(--bf-good) 6%, transparent);
}
.bf-event--negative {
  border-left-color: var(--bf-bad);
  background: color-mix(in srgb, var(--bf-bad) 6%, transparent);
}
.bf-event--neutral {
  border-left-color: var(--workflow-controller-border, #d0d7de);
}
.bf-event-time {
  font-variant-numeric: tabular-nums;
}
.bf-event-node {
  font-weight: 600;
}
.bf-event-command {
  grid-column: 2 / -1;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}

/* 4. 笔记 */
.bf-note {
  display: grid;
  grid-template-columns: minmax(0, 2.4fr) minmax(0, 1fr) auto;
  gap: 4px 12px;
  align-items: baseline;
  padding: 4px 0;
  border-bottom: 1px solid var(--workflow-controller-divider, #d8dee4);
  font-size: 12px;
  line-height: 1.6;
}
.bf-note-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.bf-note-meta {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 页脚：中性的计数，小字 */
.bf-foot {
  padding-top: 8px;
  border-top: 1px solid var(--workflow-controller-divider, #d8dee4);
  font-size: 11px;
  line-height: 1.6;
  color: var(--workflow-controller-text-muted, #6f6f6f);
}
</style>
