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

// crowdmemory 插件的只读接口：状态总览、单会话的召回视图，与一次运行的知识回流视图。

export type RecallCard = {
  record_ref: string
  title: string
  score: number | null
  trust: string | null
  reasons: string[]
}

// where：step = 失败之后、模型下一步之前送到的卡片；node_start = 节点第一条工具调用之后送到的卡片；
// boundary = 轮次结尾成为下一轮 prompt 的卡片
export type RecallPush = {
  iteration: number
  where: 'step' | 'node_start' | 'boundary'
  step: number | null
  // trigger：session_start = 节点开始的卡片；after_failure = 失败之后的卡片；fixed_note = 只有固定提示
  trigger: string
  // 这次注入里带着节点开始的固定提示（机器上的固定信息，不经过记忆服务）
  fixed_note?: boolean
  records: string[]
  cards: RecallCard[]
}

// 插件代写的经验笔记：worker 自己修好的一个坑（真实的命令失败 → 改了文件 → 同一条命令重跑通过）
export type RecallNote = {
  iteration: number
  title: string
  topic_key: string
  fix_kind: string
  failure_ref: string
  rerun_ref: string
  record_ref: string | null
  revision: number | null
}

export type RecallToolResult = {
  call_ref: string
  tool: string
  ok: boolean
  source: string
  iteration: number
  command?: string | null
  path?: string | null
  exit_code?: number | null
  error_tail?: string | null
  status: 'pending' | 'sent' | 'skipped' | 'held' | 'dropped'
}

export type RecallError = {
  where: string
  code: string
  message: string
}

export type RecallSessionView = {
  session_id: string
  session_ref: string
  handle: string | null
  iteration: number
  ended: boolean
  seen: number
  failed: number
  sent: number
  injected: number
  notes: number
  // graph 节点的结论：passed / failed / skipped / stopped，等复核时是 pending；普通会话为 null
  verdict: string | null
  // 复核一个节点的会话：只收这个节点开始的卡，失败不上报、不代写笔记
  verifier?: boolean
  pushes: RecallPush[]
  // 为 worker 修好的坑代写的笔记；held 是留到会话结束才上报的失败数（只读命令、agent 自己打印的退出码）
  notes_detail?: RecallNote[]
  held?: number
  open_pits?: number
  counts: Record<string, number>
  recent: RecallToolResult[]
  errors: RecallError[]
}

export type RecallRuntimeView = {
  reachable: boolean
  code?: string
  message?: string
  host_id?: string | null
  sessions?: { active?: number; ended?: number }
  recent_errors?: unknown[]
  release?: Record<string, { status?: string | null; release_commit?: string | null }>
  outbox?: { pending?: number; sent?: number; inflight?: number; quarantine?: number } | null
}

export type RecallStatusView = {
  adapter_id: string
  endpoint: string | null
  project: string
  inject: boolean
  runtime_down: boolean | null
  totals: Record<string, number>
  runtime: RecallRuntimeView
  sessions: Array<{
    session_id: string
    session_ref: string
    handle: string | null
    iteration: number
    ended: boolean
    seen: number
    failed: number
    sent: number
    injected: number
    pushes: number
    notes: number
    verdict: string | null
    verifier?: boolean
    last_error: RecallError | null
  }>
}

export class RecallApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

const PREFIX = '/api/v1/plugins/crowdmemory'

async function requestJson<T>(url: string): Promise<T> {
  const response = await fetch(url, { cache: 'no-store' })
  if (!response.ok) {
    let detail = `HTTP ${response.status}`
    const body = await response.text().catch(() => '')
    if (body) {
      try {
        const value = JSON.parse(body) as { detail?: unknown }
        detail = typeof value.detail === 'string' ? value.detail : body.slice(0, 240)
      } catch {
        detail = body.slice(0, 240)
      }
    }
    throw new RecallApiError(detail, response.status)
  }
  return response.json() as Promise<T>
}

export async function getRecallSession(sessionId: string): Promise<RecallSessionView> {
  return requestJson<RecallSessionView>(
    `${PREFIX}/sessions/${encodeURIComponent(sessionId)}`,
  )
}

export async function getRecallStatus(): Promise<RecallStatusView> {
  return requestJson<RecallStatusView>(`${PREFIX}/status`)
}

// ---- 一次运行的知识回流：记忆为这次运行做了什么，这次运行又给了记忆什么 ----

// positive = 有证据说这张卡有用；negative = 有证据说它有害；mixed = 两样都有；neutral = 看不出差别
export type BackflowBenefit = 'positive' | 'negative' | 'mixed' | 'neutral'

// [有这事的会话数, 能判定的会话数]
export type BackflowPair = [number, number]

export type BackflowHighlightKind =
  // 没推卡时踩坑的代价
  | 'saved'
  // 推了卡，命令里照做了
  | 'followed'
  // 这次运行写出的卡，当次又被推送
  | 'own_card_recalled'
  // 失败后命中卡并推送，之后坑过去了
  | 'recall_after_failure'
  // 这次运行写回卡库的卡
  | 'notes_in_library'
  // 推了之后反而踩坑的卡
  | 'harm'
  // 卡到了，命令里没照做
  | 'not_followed'
  // 被复核否决的节点尝试
  | 'failed_attempts'
  // 复核会话检查时没踩坑
  | 'verifiers_clean'
  // 节点一次就过
  | 'first_try'

// 一条好处（或坏处）的依据：字段随好处的种类而定
export type BackflowHighlightEvent = {
  at?: number | null
  node?: string
  card?: string | null
  // saved、failed_attempts：哪次尝试、花了多久；saved 还有那次尝试是否因此失败、踩坑的命令
  attempt?: number | null
  minutes?: number
  failed_attempt?: boolean
  command?: string | null
  // own_card_recalled、notes_in_library：哪篇笔记
  title?: string
  recalled?: number
  // recall_after_failure：推了之后多少秒命令恢复
  recovered_in?: number | null
  // followed、harm：[照做的会话, 可判定的会话]、[踩了它讲的坑的会话, 可判定的会话]
  pushed?: BackflowPair
  withheld?: BackflowPair
  // not_followed：推了没照做，还是扣留后没做对
  arm?: 'pushed' | 'withheld'
  // failed_attempts：复核会话，和它的结论里说哪一项没满足、原因在哪的几句
  verifier?: string | null
  verdict?: string[]
}

export type BackflowHighlight = {
  // good = 好处；bad = 坏处；info = 这次运行的读数，不归功于卡片
  tone: 'good' | 'bad' | 'info'
  kind: BackflowHighlightKind
  title: string
  value: string
  count: number
  total?: number
  events: BackflowHighlightEvent[]
  // followed：卡被扣留的会话里，没人提醒也照卡上的做法做的占比
  withheld?: string
  // 这条读数是怎么算的
  detail: string
}

export type BackflowHistoryRow = {
  session_id: string
  node: string
  verifier: boolean
  attempt: number | null
  status: string | null
  // 推给了这个会话，还是对它扣留
  arm: 'pushed' | 'withheld'
  at: number | null
  // 这个会话有没有踩这张卡讲的坑；null = 无从判定
  own_pit: boolean | null
  // 这个会话有没有照卡上的做法做；null = 这张卡的做法认不出来
  followed: boolean | null
}

export type BackflowCard = {
  memory_id: string | null
  record_ref: string
  title: string
  summary: string
  kind: string
  // 中心线上账上的状态：trial、verified、suspended
  ledger: string | null
  benefit: BackflowBenefit
  // 节点开始时推送、扣留的会话数，执行器和复核会话分开
  pushed: Partial<Record<'executor' | 'verifier', number>>
  withheld: Partial<Record<'executor' | 'verifier', number>>
  // 命令失败后按报错签名命中：推了的、被试验扣留的次数
  after_failure: Partial<Record<'pushed' | 'withheld', number>>
  // 踩了这张卡讲的坑的会话数 [有, 可判定]，推了的一栏、扣留的一栏
  pits: { pushed: BackflowPair; withheld: BackflowPair }
  // 花在它讲的坑上的分钟数；扣留一栏是上限（假设推了就不会踩）
  cost: { pushed: number; withheld: number }
  // 做法能从命令里认出来的卡：照做的会话数 [有, 可判定]
  followed: { pushed: BackflowPair; withheld: BackflowPair }
  // 卡到了的节点里，第一次尝试就通过的会话数 [有, 已结束]
  first_try: { pushed: BackflowPair; withheld: BackflowPair }
  // 这次运行里关于这张卡能说的话，最能说明问题的在前
  evidence: string[]
  // 这次运行自己写的卡：写在哪个节点
  origin: { kind: 'this_run'; node: string; at: number } | null
  nodes: string[]
  // 能判定的会话，一个一行
  history: BackflowHistoryRow[]
}

export type BackflowNoteState = 'uploaded' | 'uploading' | 'quarantined' | 'not_uploaded'

export type BackflowNote = {
  record_ref: string
  title: string
  kind: string | null
  node: string
  at: number | null
  state: BackflowNoteState
  uploaded_at: number | null
  memory_id: string | null
  in_library: boolean
  // 这篇笔记成了卡以后，在同一次运行里又被推送的次数
  recalled: number
  release: string | null
  published_at: number | null
}

export type BackflowEventKind =
  | 'pushed'
  | 'withheld'
  // 命令失败后命中卡并推送
  | 'recall'
  | 'note'
  | 'uploaded'
  | 'published'
  // 卡被扣留的会话里，踩了这张卡讲的坑
  | 'pit_without'

export type BackflowEvent = {
  at: number | null
  kind: BackflowEventKind
  // positive、negative 的是证据；neutral 的是经过
  benefit: BackflowBenefit
  node?: string
  verifier?: boolean
  card?: string
  record_ref?: string
  note?: string
  // pushed、withheld：session_start = 节点开始的卡片；after_failure = 失败之后命中的卡片
  trigger?: string
  // recall、pit_without：踩坑的那条命令
  command?: string | null
  // recall：推了之后多少秒命令恢复
  recovered_in?: number | null
  // pit_without
  minutes?: number
  failed_attempt?: boolean
  attempt?: number | null
  release?: string | null
}

export type BackflowView = {
  run_id: string
  status: string
  started: number | null
  ended: number | null
  // 能说的话：好处在前，坏处其次，再是这次运行的读数
  highlights: BackflowHighlight[]
  counters: {
    pushed: Partial<Record<'executor' | 'verifier', number>>
    withheld: Partial<Record<'executor' | 'verifier', number>>
    cards_shown: number
    after_failure_pushed: number
    after_failure_withheld: number
    notes: number
    notes_in_library: number
    pits: number
    pit_minutes: number
    verifiers: number
    verifiers_clean: number
    nodes_ended: number
    nodes_first_try: number
    failed_attempts: number
    benefit: Partial<Record<BackflowBenefit, number>>
  }
  // 有效果的在前，有坏处的其次，看不出差别的最后
  cards: BackflowCard[]
  notes: BackflowNote[]
  timeline: BackflowEvent[]
  sources: { release: string | null; release_at: number | null }
  built_at: number
  // 哪一处数据没读到，为什么
  errors: Record<string, string>
}

export async function getRunBackflow(runId: string): Promise<BackflowView> {
  return requestJson<BackflowView>(`${PREFIX}/runs/${encodeURIComponent(runId)}/backflow`)
}
