// 展开时只回看本轮获准的模型选择和核对步骤，不另发请求。选择本身不表示模型已调用。
import { Check, ChevronRight, Minus } from 'lucide-react'
import { profileLabel } from '../sessions/Choices'
import { elapsedText, progressTitle, stepText, type Receipt } from './progress'
import type { visibleRun } from './read'

type Props = {
  run: ReturnType<typeof visibleRun>; canAnswer: boolean; paused: boolean
  rehearsal: boolean; zone: boolean; received?: Receipt
}

/** 保留原生折叠与键盘交互。自动刷新只替换当前步骤，不打断回看。 */
export function RunProgress({ run, canAnswer, paused, rehearsal, zone, received }: Props) {
  const title = progressTitle(run, canAnswer, paused, received)
  if (!title) return null
  const steps = run.progress?.steps
  // 只比较当前可见的已计时步骤。零表示不足 0.1 秒，保留文字，不能据此画出比例。
  const longestMs = steps?.reduce((max, step) => Math.max(max, step.elapsedMs ?? 0), 0)
  return <div className="process run-progress">
    {rehearsal && !run.claims.length && '演练 · '}
    {steps || run.profile ? <details>
      <summary>
        {steps?.at(-1)?.status === 'active'
          ? <><span className="current-step">{title}</span><span className="history-title">核对过程</span></>
          : title}
        <ChevronRight size={14} aria-hidden />
      </summary>
      {run.profile && <p className="model-snapshot">本轮所选　{profileLabel(run.profile)}</p>}
      {steps && <ol className="steps" aria-label="核对过程">
        {steps.map((step, i) => <li key={i} aria-current={step.status === 'active' && !paused ? 'step' : undefined}>
          <span className="node" aria-hidden>
            {step.status === 'active' ? <span className={paused ? 'paused' : 'pulse'} />
              : step.status === 'done' ? <Check size={11} /> : <Minus size={11} />}
          </span>
          <span>{stepText(step, steps[i - 1], paused)}</span>
          {step.elapsedMs !== undefined && <small>
            {elapsedText(step.elapsedMs)}
            {step.elapsedMs > 0 && <progress aria-hidden value={step.elapsedMs} max={longestMs}
              className={step.elapsedMs === longestMs ? 'longest' : undefined} />}
          </small>}
        </li>)}
      </ol>}
    </details> : title}
    {zone && ' · 北京时间'}
  </div>
}
