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

export type RecallPush = {
  iteration: number
  trigger: string
  records: string[]
  cards: RecallCard[]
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
  status: 'pending' | 'sent' | 'skipped' | 'dropped'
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
  pushes: RecallPush[]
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
  arm: string
  opencode_db: string | null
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
