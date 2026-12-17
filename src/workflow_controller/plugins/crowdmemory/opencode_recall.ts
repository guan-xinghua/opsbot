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

// CrowdMemory 步级接入：agent 每跑完一条工具调用，就把它交给 Workflow Controller 的 crowdmemory 插件；
// 工具失败之后、模型下一步之前，与这次失败匹配的经验卡被放到模型面前。
//
// 由运行目录的 .opencode/opencode.json 加载（控制台设置页“测试连接”的结果里给出这一行）：
//   {"plugin": [["<本文件的绝对路径>", {"url": "http://localhost:<hook 端口>"}]]}
//
// 做法：tool.execute.after 把每一条 bash / edit / write 的结果按它发生的顺序回调插件——插件据此在失败发生的
// 那一刻上报、要卡，也为 worker 自己修好的坑代写笔记；experimental.chat.messages.transform 在下一步之前把
// 卡片插成一条单独的消息，并在之后的每一步重新插（插进去的消息不落盘）。工具自己的输出原样保留，所以
// agent 看到的失败、上报给记忆服务的失败里都不会混进卡片本身。任何一步出错都放行：工具照常结束，模型
// 只是拿不到卡片。

const TIMEOUT_MS = 8000
const MAX_NOTES_PER_SESSION = 20
const MAX_SESSIONS = 500
// 一条卡片最多等这么多步去找它所属的那条消息
const PLACING_TRIES = 5
// 工具输入里每个文本字段最多带这么多字符：够看出改了什么，不至于把整份文件塞进请求
const ARG_CHARS = 8000
const OUTPUT_CHARS = 8000
const TRACKED_TOOLS = new Set(["bash", "shell", "edit", "write", "multiedit", "applypatch", "apply_patch", "notebookedit"])

type Message = { info?: { id?: string; sessionID?: string; role?: string }; parts?: any[] }

/** 一张已经送到模型面前的卡片：挂在那条包含失败工具调用的消息后面。 */
type Note = { callID: string; anchor: string; id: string; text: string }

/** 一张刚从 Workflow Controller 拿到、还没找到位置的卡片。 */
type Waiting = { callID: string; text: string; triesLeft: number }

/** 工具输入的一份可发送的副本：长文本截短，嵌套结构原样。 */
function clipped(value: unknown, depth = 0): unknown {
  if (typeof value === "string") return value.length > ARG_CHARS ? value.slice(0, ARG_CHARS) : value
  if (Array.isArray(value)) return depth < 3 ? value.map(item => clipped(item, depth + 1)) : value.length
  if (value && typeof value === "object" && depth < 3) {
    const copy: Record<string, unknown> = {}
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) copy[key] = clipped(item, depth + 1)
    return copy
  }
  return value
}

/** 这条消息里有没有这次工具调用。 */
function hasCall(message: Message | undefined, callID: string): boolean {
  return (
    message?.info?.role === "assistant" &&
    Array.isArray(message.parts) &&
    message.parts.some(part => part?.type === "tool" && part.callID === callID)
  )
}

export const CrowdMemoryStepRecall = async (_input: any, options?: any) => {
  const base = String(options?.url || process.env.WORKFLOW_CONTROLLER_HOOK_URL || "").replace(/\/+$/, "")
  // 子代理会话 → 启动它的会话（session.created 事件的 parentID）
  const parents = new Map<string, string>()
  const waiting = new Map<string, Waiting[]>()
  const notes = new Map<string, Note[]>()
  // 正在做上下文压缩的会话：压缩提示词用的那份历史副本不做插入
  const compacting = new Set<string>()
  let sequence = 0

  /** 子代理会话所属的根会话：内核只记得根会话与它管理的会话的对应关系。 */
  const rootOf = (sessionID: string): string => {
    let current = sessionID
    for (let depth = 0; depth < 5; depth += 1) {
      const parent = parents.get(current)
      if (parent === undefined) return current
      current = parent
    }
    return current
  }

  const forget = (sessionID: string): void => {
    parents.delete(sessionID)
    waiting.delete(sessionID)
    notes.delete(sessionID)
    compacting.delete(sessionID)
  }

  return {
    event: async ({ event }: any) => {
      try {
        if (event?.type === "session.created") {
          const info = event.properties?.info
          if (info?.parentID) parents.set(String(info.id), String(info.parentID))
        } else if (event?.type === "session.deleted") {
          forget(String(event.properties?.info?.id ?? event.properties?.sessionID ?? ""))
        }
      } catch {
        // fail-open
      }
    },

    "tool.execute.after": async (input: any, output: any) => {
      try {
        const tool = String(input?.tool ?? "").toLowerCase()
        if (!base || !TRACKED_TOOLS.has(tool)) return
        const native = String(input?.sessionID ?? "")
        const root = rootOf(native)
        const text = typeof output?.output === "string" ? output.output : ""
        // every result, in the order the tools ran: the plugin reports failures at once and keeps the rest in order
        const response = await fetch(`${base}/plugins/crowdmemory/after-tool`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            session_id: root,
            native_session_id: native,
            subagent: native !== root,
            call_id: String(input?.callID ?? ""),
            tool,
            args: clipped(input?.args ?? {}),
            exit: Number.isInteger(output?.metadata?.exit) ? output.metadata.exit : null,
            output: text.slice(-OUTPUT_CHARS),
            error: output?.error ? String(output?.error).slice(0, 2000) : null,
            // 这次调用结束的时刻（秒）：请求可能要等插件手里的锁，到达的时刻会晚于调用
            at: Date.now() / 1000,
          }),
          signal: AbortSignal.timeout(TIMEOUT_MS),
        })
        if (!response.ok) return
        const inject = (await response.json())?.inject
        if (typeof inject?.text !== "string" || !inject.text.trim()) return

        const queue = waiting.get(native) ?? []
        if (queue.length < MAX_NOTES_PER_SESSION) queue.push({ callID: String(input?.callID ?? ""), text: inject.text, triesLeft: PLACING_TRIES })
        waiting.set(native, queue)
        for (const key of notes) {
          if (notes.size <= MAX_SESSIONS) break
          notes.delete(key)
          waiting.delete(key)
        }
      } catch {
        // fail-open：拿不到卡片，这一步照常进行
      }
    },

    "experimental.session.compacting": async (input: any) => {
      compacting.add(String(input?.sessionID ?? ""))
    },

    "experimental.chat.messages.transform": async (_input: unknown, output: { messages?: Message[] }) => {
      try {
        const messages = output?.messages
        if (!Array.isArray(messages) || messages.length === 0) return
        const sessionID = String(messages[messages.length - 1]?.info?.sessionID ?? "")
        if (!sessionID || compacting.delete(sessionID)) return

        const placed = notes.get(sessionID) ?? []
        const queue = waiting.get(sessionID) ?? []
        const stillWaiting: Waiting[] = []
        for (const item of queue) {
          let index = -1
          for (let candidate = messages.length - 1; candidate >= 0; candidate -= 1) {
            if (hasCall(messages[candidate], item.callID)) {
              index = candidate
              break
            }
          }
          if (index < 0) {
            // 这一步的历史里还没有那条消息：留给下一步再找
            item.triesLeft -= 1
            if (item.triesLeft > 0) stillWaiting.push(item)
            continue
          }
          const anchor = String(messages[index]?.info?.id ?? "")
          sequence += 1
          placed.push({
            callID: item.callID,
            anchor,
            id: `${anchor || "msg"}_crowdmemory_${sequence}`,
            text: item.text,
          })
        }
        if (stillWaiting.length > 0) waiting.set(sessionID, stillWaiting)
        else waiting.delete(sessionID)
        if (placed.length === 0) return
        notes.set(sessionID, placed)

        // 插进去的消息不落盘：每一步都重新插回原位，同一处的多条保持先后
        let previous: { anchor: string; after: number } | undefined
        for (const note of placed) {
          if (messages.some(message => message?.info?.id === note.id)) {
            previous = undefined
            continue
          }
          let at =
            previous?.anchor === note.anchor
              ? previous.after
              : messages.findIndex(message => message?.info?.id === note.anchor)
          if (at < 0) {
            previous = undefined
            continue
          }
          at += 1
          messages.splice(at, 0, {
            info: { id: note.id, sessionID, role: "user", time: { created: Date.now() } },
            parts: [{ id: `prt_${note.id}`, sessionID, messageID: note.id, type: "text", text: note.text, synthetic: true }],
          })
          previous = { anchor: note.anchor, after: at }
        }
      } catch {
        // fail-open：这一步照常进行，只是没有卡片
      }
    },
  }
}

export default CrowdMemoryStepRecall
