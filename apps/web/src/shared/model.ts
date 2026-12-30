// 页面只消费已核准的文字、明细和来源引用，业务条件与计算留给服务端。
export interface Source {
  id: string
  title: string
  value: string
  details: [string, string][]
}

/** 同一条记录可证明不同结论，范围和计算口径随结论返回。 */
export interface Evidence {
  label: string
  value: string
  formula?: string
  rule: string
  records: Source[]
  related?: string[]
  limit?: string
  asOf?: string
}

export type Phrase = string | { text: string; ref: string }
export type Step = { name: string; summary: string; durationMs: number; ref?: string }

export interface Answer {
  summary?: string
  steps: Step[]
  lead: Phrase[]
  note?: Phrase[]
  table?: {
    caption: string
    columns: string[]
    rows: { cells: string[]; ref: string }[]
  }
  evidence: Record<string, Evidence>
  next?: { question: string; answer: Answer }
}

/** 编号仅用于本轮可见的文中引用。跳转由结论引用决定，不用位置或数值匹配。 */
export function citations(answer: Answer) {
  const links = (parts: Phrase[]) => parts.flatMap(p => typeof p === 'string' ? [] : [p.ref])
  const refs = [...links(answer.lead), ...(answer.table?.rows.map(r => r.ref) ?? []), ...links(answer.note ?? [])]
  return [...new Set(refs)]
}

export type Choice = { connection: string; model: string; effort: string }
export interface Turn {
  id: string
  question: string
  choice: Choice
  answer?: Answer
  status: 'running' | 'stopped' | 'completed' | 'offline'
  stage: number
}

/** 只保存点击位置。会话快照更新后，旧回答不能继续给侧栏提供数据。 */
export interface FocusedEvidence { turnId: string; ref: string }

/** 同名引用只能在原轮次解析。缺项时不回查其他回答，也不从已不可见的关联项取标签。 */
export function evidenceFor(turns: Turn[], { turnId, ref }: FocusedEvidence) {
  const turn = turns.find(t => t.id === turnId)
  if (turn?.status !== 'completed' || !turn.answer) return
  const { evidence } = turn.answer
  const get = (key: string) => Object.hasOwn(evidence, key) ? evidence[key] : undefined
  const item = get(ref)
  if (!item) return
  const related = (item.related ?? []).flatMap(key => {
    const other = get(key)
    return other ? [{ key, label: other.label, value: other.value }] : []
  })
  return { item, number: citations(turn.answer).indexOf(ref) + 1, related }
}

export interface Conversation {
  id: string
  title: string
  turns: Turn[]
  pinned?: boolean
  draft?: string
}
