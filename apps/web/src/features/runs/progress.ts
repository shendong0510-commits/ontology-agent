// 进展只解释实际做过的事。命中、数值和证据是否充分都由本次获准的结论说明。
import type { Run, visibleRun } from './read.ts'

export const stages = {
  definitions: '核对可用的业务定义',
  understand: '梳理问题中的对象和条件',
  expand: '补看相关定义',
  query: '查找相关记录',
  verify: '核对记录与依据',
  clarify: '请你补充或确认',
}
export const activities = { measure: '核算数值', evaluate: '核对规则', compare: '比较结果' }
type Step = (
  { stage: 'query'; activity?: keyof typeof activities }
  | { stage: Exclude<keyof typeof stages, 'query'>; activity?: never }
) & ({ status: 'active'; elapsedMs?: never } | { status: 'done' | 'stopped'; elapsedMs?: number })
export type Progress = { sequence: number; steps: Step[]; totalElapsedMs?: number }
// 快照只保留最近这些步骤。达到上限时，不能排除更早已经查过记录。
export const maxProgressSteps = 32

export const receipts = { question: '问题已受理', choice: '已收到选择', text: '已收到改写后的问题' }
export type Receipt = keyof typeof receipts
const coverage = { complete: '已核实', partial: '部分已核实', unknown: '尚未核实' }
const ended = {
  delivered: '核对结束', insufficient_evidence: '依据不足', budget_exhausted: '已达到本次查询上限',
  cancelled: '任务已取消', failed: '本次核对未能完成', rejected: '本次请求未获准执行',
}

/** 撤回依据也会让结论变空，不能把它或部分核实的结果当成从未得出结论。 */
function unverified(run: ReturnType<typeof visibleRun>) {
  return run.status === 'ended' && run.endReason === 'insufficient_evidence'
    && !run.claims.length && !run.withdrawn.size && run.goals.every(g => g.coverage === 'unknown')
}

/** 只复用本次快照获准的完整文字。能否改问不依赖步骤历史或本页曾收到的回执。 */
export function questionToRevise(run: ReturnType<typeof visibleRun>) {
  if (unverified(run)) return run.revisedQuestion ?? run.question
}

/** 首问由快照接管。补答后若仍只有原来的提问步骤或没有进展，可沿用本页查实的回执。 */
export function remainingReceipt(run: Run, received?: Receipt) {
  if (run.status === 'running' && received !== 'question'
    && (!run.progress || run.progress.steps.at(-1)?.stage === 'clarify')) return received
}

/** 单目标按最新获准问法定位，多目标分别保留各自的位置和核实结果。 */
export function goalLinks(run: ReturnType<typeof visibleRun>, original?: string) {
  const single = (run.revisedQuestion ?? run.question ?? original)?.trim() || (run.status === 'waiting_input' ? '待确认的问题'
    : run.status === 'running' ? '核对进度' : '核对结果')
  if (run.question && !run.goals.length) {
    const target = run.status === 'ended' && run.guide ? 'run-guide' : 'run-status'
    return [{ goalId: run.runId, heading: single, target }]
  }
  const answered = new Set(run.claims.map(c => c.goalId))
  return run.goals.map((g, i) => {
    const heading = run.goals.length === 1 ? single : '目标 ' + (i + 1) + (g.coverage ? ' · ' + coverage[g.coverage] : '')
    const empty = !g.gap && !answered.has(g.goalId)
    let target = 'goal-' + i
    if (run.status === 'running') target = 'run-status'
    else if (empty && run.status === 'waiting_input') target = 'pending'
    else if (empty && run.goals.length === 1) target = 'run-status'
    return { goalId: g.goalId, heading, target }
  })
}

/** 只描述查询动作。空结果、不可核实和真实零值由正文分别呈现。 */
export function stepText({ stage, status, activity }: Step, previous?: Step, paused = false) {
  const action = activity ? activities[activity]
    : stage === 'definitions' && previous ? '重新核对业务定义' : stages[stage]
  if (status === 'stopped') return '停在“' + action + '”'
  if (status === 'active') return (paused ? '上次刷新时正在' : '正在') + action
  // 进入过这项操作也可能只得到局部结果。步骤不替正文判断核算是否成立。
  if (activity) return action
  if (stage === 'clarify') return '已请你补充或确认'
  if (stage === 'query') return '已完成记录查询'
  return '已' + action
}

/** 服务端已向下取整到 100 毫秒。只换算展示单位，不用轮询间隔推算缺失值。 */
export function elapsedText(ms: number) {
  return ms === 0 ? '小于 0.1 秒' : (ms / 1000).toFixed(1) + ' 秒'
}

/** 等待和结束以当前快照为准。轮询暂停后不把上次看见的动作说成仍在执行。 */
export function progressTitle(run: ReturnType<typeof visibleRun>, canAnswer: boolean, paused: boolean, received?: Receipt) {
  const steps = run.progress?.steps
  const last = steps?.at(-1)
  if (run.status === 'waiting_input') {
    if (!canAnswer) return '等待答复 · 当前仅可查看'
    return run.pending.choices ? '请确认下方选项' : '请改写完整问题'
  }
  if (run.status === 'ended') {
    // 引导没有业务核对，所选模型也不能证明做过查询。
    if (run.guide) return
    if (unverified(run) && steps && steps.length < maxProgressSteps
      && (last?.stage === 'understand' || last?.stage === 'expand')
      && !steps.some(s => s.stage === 'query' || s.stage === 'verify')) return '未能确定查询方式'
    const reason = ended[run.endReason]
    if (last?.status === 'stopped') return reason + ' · ' + stepText(last, steps?.at(-2))
    if (run.endReason !== 'delivered' || !run.claims.length || run.goals.some(g => !g.coverage)) return reason
    // 核对步骤结束不代表每个目标都有结论。
    const answered = new Set(run.claims.filter(c => c.role !== 'unresolved').map(c => c.goalId))
    if (!run.goals.some(g => g.coverage !== 'unknown' && answered.has(g.goalId))) return '仍有未核实项'
    if (run.goals.some(g => g.coverage !== 'complete' || g.gap || !answered.has(g.goalId))
      || run.claims.some(c => c.role === 'unresolved')) return '部分结果已核实'
    // 历史可能截断。只有服务端核准全程用时且结论仍完整可见，才能同时报出总步数。
    if (run.progress?.totalElapsedMs !== undefined && !run.withdrawn.size) {
      const ms = run.progress.totalElapsedMs
      return '已完成 ' + run.progress.steps.length + ' 步核对 · 用时' + (ms ? ' ' : '') + elapsedText(ms)
    }
    return last?.status === 'done' ? '核对过程' : reason
  }
  if (last?.status === 'active') return stepText(last, steps?.at(-2), paused)
  if (received) return receipts[received]
  if (last?.stage === 'clarify') return '已收到答复'
  return last ? stepText(last, steps?.at(-2)) : receipts.question
}
