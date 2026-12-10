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

// crowdmemory 插件的只读接口：状态总览与单会话的召回视图。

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
