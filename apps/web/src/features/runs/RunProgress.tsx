// 从本轮获准的步骤回看过程，按目标跳转到当前结论或来源索引。两者之间没有逐步对应关系。
import { Check, ChevronRight, Minus } from 'lucide-react'
import { useState } from 'react'
import { profileLabel } from '../sessions/Choices'
import { activities, elapsedText, progressTitle, stages, stepText, type Receipt } from './progress'
import type { visibleRun } from './read'

type Props = {
  run: ReturnType<typeof visibleRun>; canAnswer: boolean; paused: boolean
  rehearsal: boolean; zone: boolean; received?: Receipt
}

/** 沿用主列的目标编号。打开来源索引不发请求，点击具体脚注时再复核原件。 */
function locateResult(index: number, sources = false) {
  const goal = document.getElementById('goal-' + index)
  const list = sources && goal?.querySelector<HTMLDetailsElement>('.source-index')
  if (list) list.open = true
  const target = list ? list.querySelector('summary') : goal
  target?.focus({ preventScroll: true })
  target?.scrollIntoView({ block: 'start' })
}

/** 长过程先看用过的查证方法和最近三步，按需原序回看。自动刷新不改变用户的展开选择。 */
export function RunProgress({ run, canAnswer, paused, rehearsal, zone, received }: Props) {
  const [expanded, expand] = useState(false)
  const title = progressTitle(run, canAnswer, paused, received)
  if (!title) return null
  const steps = run.progress?.steps ?? []
  const long = steps.length > 6
  const methods = long && new Set(steps.filter(s => s.stage === 'query' || s.stage === 'verify' || s.stage === 'definitions')
    .map(s => s.activity ? activities[s.activity] : stages[s.stage]))
  const start = long && !expanded ? steps.length - 3 : 0
  const visible = steps.slice(start)
  const targets = new Set(run.status === 'ended' && run.endReason === 'delivered' ? run.claims.map(c => c.goalId) : [])
  // 只比较当前可见的已计时步骤。零表示不足 0.1 秒，保留文字，不能据此画出比例。
  const longestMs = visible.reduce((max, step) => Math.max(max, step.elapsedMs ?? 0), 0)
  return <div className="process run-progress">
    {rehearsal && !run.claims.length && '演练 · '}
    {steps.length || run.profile || targets.size ? <details>
      <summary>
        {steps.at(-1)?.status === 'active'
          ? <><span className="current-step">{title}</span><span className="history-title">核对过程</span></>
          : title}
        <ChevronRight size={14} aria-hidden />
      </summary>
      {run.profile && <p className="model-snapshot">本轮所选　{profileLabel(run.profile)}</p>}
      {methods && methods.size > 0 && <p className="read-methods">{[...methods].join(' · ')}</p>}
      {long && <button className="previous-steps" aria-expanded={expanded} onClick={() => expand(!expanded)}>
        {expanded ? '收起较早步骤' : '查看较早步骤'}<ChevronRight size={14} aria-hidden />
      </button>}
      {visible.length > 0 && <ol className="steps" aria-label="核对过程">
        {visible.map((step, i) => <li key={start + i} aria-current={step.status === 'active' && !paused ? 'step' : undefined}>
          <span className="node" aria-hidden>
            {step.status === 'active' ? <span className={paused ? 'paused' : 'pulse'} />
              : step.status === 'done' ? <Check size={11} /> : <Minus size={11} />}
          </span>
          <span>{stepText(step, steps[start + i - 1], paused)}</span>
          {step.elapsedMs !== undefined && <small>
            {elapsedText(step.elapsedMs)}
            {step.elapsedMs > 0 && <progress aria-hidden value={step.elapsedMs} max={longestMs}
              className={step.elapsedMs === longestMs ? 'longest' : undefined} />}
          </small>}
        </li>)}
      </ol>}
      {targets.size > 0 && run.goals.map((goal, i) => targets.has(goal.goalId) &&
        <div key={goal.goalId} className="result-links" role="group"
          aria-label={run.goals.length > 1 ? '目标 ' + (i + 1) : '核对结果'}>
          {run.goals.length > 1 && <span>目标 {i + 1}</span>}
          <button onClick={() => locateResult(i)}>查看结论</button>
          <button onClick={() => locateResult(i, true)}>查看来源依据</button>
        </div>)}
    </details> : title}
    {zone && ' · 北京时间'}
  </div>
}
