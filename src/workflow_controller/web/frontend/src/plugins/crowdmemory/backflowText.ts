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

// “经验回流”面板用的文字 helper：时间、时长、时间线上一件事的一句话。纯函数，组件和测试共用。

import type { BackflowEvent } from './api'

// 卡片的效果给使用者的说法；mixed 是正向和负面的证据都有
export type EffectFilter = 'all' | 'positive' | 'negative' | 'neutral'

export const EFFECT_LABELS = {
  positive: '正向',
  negative: '负面',
  mixed: '正负都有',
  neutral: '无明显效果',
} as const

// 表里正向的在前、负面的其次、无明显效果的在后
export const EFFECT_ORDER = { positive: 0, negative: 1, mixed: 2, neutral: 3 } as const

// 一条笔记在去卡库路上的位置
export const NOTE_STATE_LABELS = {
  uploaded: '已上传，待入库',
  uploading: '上传中',
  quarantined: '上传失败（已隔离）',
  not_uploaded: '待上传',
} as const

const pad = (part: number) => String(part).padStart(2, '0')

export function clock(epoch: number | null | undefined): string {
  if (epoch == null) return '—'
  const date = new Date(epoch * 1000)
  if (Number.isNaN(date.getTime())) return '—'
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function clockShort(epoch: number | null | undefined): string {
  // 只有时分：同一行里已经写了节点和次数，日期在页头
  if (epoch == null) return '—'
  const date = new Date(epoch * 1000)
  if (Number.isNaN(date.getTime())) return '—'
  return `${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function minutesText(minutes: number): string {
  return minutes >= 1 ? `${minutes} 分钟` : '不足 1 分钟'
}

// 笔记的标题里模型常把 Markdown 的特殊字符转义（\_、\*）：显示时还原
export function plain(text: string | null | undefined): string {
  return (text ?? '').replace(/\\([_`*#[\]<>])/g, '$1')
}

function quote(title: string | null | undefined): string {
  const text = plain(title)
  return text ? `《${text}》` : ''
}

// 时间线上一件事的一句话
export function eventText(event: BackflowEvent): string {
  const card = quote(event.card)
  switch (event.kind) {
    case 'recall':
      return event.benefit === 'positive'
        ? `失败后召回${card}，命令于 ${event.recovered_in} 秒后恢复`
        : `失败后召回${card}，同一错误随后再次出现`
    case 'pit_without': {
      const cost = `耗时 ${minutesText(event.minutes ?? 0)}`
      return `未下发${card}，会话出现对应故障，${event.failed_attempt ? `该次尝试因此失败，${cost}` : cost}`
    }
    case 'note':
      return `产出笔记${quote(event.note)}`
    case 'uploaded':
      return `上传笔记${quote(event.note)}`
    case 'published':
      return `笔记${quote(event.note)}入库`
    case 'pushed':
      return `下发卡片${card}`
    default:
      return event.trigger === 'after_failure' ? `失败后命中${card}，未下发（对照组）` : `卡片${card}未下发（对照组）`
  }
}
