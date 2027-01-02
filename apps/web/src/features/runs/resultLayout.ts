// 只整理可见结论的阅读顺序。分组、字段、摘要引用和来源数都以本次快照为准。
import { resultGroups, type Claim, type visibleRun } from './read.ts'

type Run = ReturnType<typeof visibleRun>
export type Citation = ReturnType<typeof resultGroups>[number]['shown'][number]
type Sentence = Citation & { additional?: Citation[] }

/** 只让普通事实共用原句。时间格式化可能掩盖精度差异，引用的顺序也须逐项一致。 */
function sameSentence(a: Claim, b: Claim) {
  return !a.row && !b.row && !a.role && !b.role && a.text === b.text && a.asOf === b.asOf
    && a.evidenceRefs.length === b.evidenceRefs.length && a.evidenceRefs.every((ref, i) => ref === b.evidenceRefs[i])
}

/** 同组字段按首次出现排列。窄列放不下的长文另排，保留同列其他行的短值及原引用。 */
function table(entries: Citation[]) {
  const columns = new Set<string>()
  const rows = entries.map(entry => {
    // 没有结构化行的句子各自成组，只有同组的多条事实会进入这里。
    const { subject, fields } = entry.claim.row!
    const values = new Map<string, string>()
    const notes = new Map<string, string>()
    for (const { name, value } of fields) {
      columns.add(name)
      // 760px 阅读列的一行约 48 个全角字。只按排版长度分流，不截句或解释字段语义。
      if (value.length > 48) notes.set(name, value)
      else values.set(name, value)
    }
    return { entry, subject, values, notes }
  })
  return { columns: [...columns], rows }
}

/** 保留整份快照的脚注编号。建议独立成列时还原服务端顺序，不受主要结论前置影响。 */
export function resultLayout(run: Run) {
  const order = new Map(run.claims.map((claim, i) => [claim, i]))
  return resultGroups(run).map(({ goal, shown, supporting }) => {
    const sources = [...shown, ...supporting]
    const byId = new Map(sources.map(entry => [entry.claim.claimId, entry]))
    const refs = goal.summaryRefs?.map(id => byId.get(id)!) ?? []
    const advice: Citation[] = []
    const groups = new Map<string | Claim, Citation[]>()
    for (const entry of shown) {
      const { claim } = entry
      if (claim.kind === 'advice') {
        advice.push(entry)
        continue
      }
      const key = claim.row?.group ?? claim
      if (!groups.has(key)) groups.set(key, [])
      groups.get(key)!.push(entry)
    }
    advice.sort((a, b) => order.get(a.claim)! - order.get(b.claim)!)
    const facts: (Sentence | ReturnType<typeof table>)[] = []
    for (const entries of groups.values()) {
      if (entries.length > 1) {
        facts.push(table(entries))
        continue
      }
      // 只有同一条已引用的原句可省略。保留所有未决项、明细表和未被引用的独立事实。
      const [entry] = entries
      if (entry.claim.role !== 'unresolved' && refs.includes(entry) && entry.claim.text === goal.summary) continue
      // 按原快照判断相邻，避免移走建议、收起来源或前置主项后误把两段连起来。
      const previous = facts.at(-1)
      if (previous && 'claim' in previous && sameSentence(previous.claim, entry.claim)
        && order.get((previous.additional?.at(-1) ?? previous).claim)! + 1 === order.get(entry.claim)) {
        previous.additional ??= []
        previous.additional.push(entry)
      } else facts.push({ ...entry }) // 排版信息只附在正文副本，脚注和来源索引各自独立。
    }
    const notes = facts.flatMap(fact => 'claim' in fact ? [] : fact.rows.filter(row => row.notes.size))
    return { goal, refs, facts, advice, sources, notes }
  })
}
