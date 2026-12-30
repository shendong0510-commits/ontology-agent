// 从同一任务读取进度、按需查看证据或确认当前一题。切换编号时重建视图与提交状态。
import { useLayoutEffect, useRef, useState } from 'react'
import { CornerUpLeft, RefreshCw, SquarePen } from 'lucide-react'
import type { Prepare } from '../features/decisions/session'
import { RunEvidence } from '../features/evidence/RunEvidence'
import { AnswerPrompt, type AnswerState } from '../features/runs/AnswerChoices'
import { answerSession } from '../features/runs/ask'
import { displayTime, sharedObservation } from '../features/runs/displayTime'
import { goalLinks, questionToRevise, receipts, remainingReceipt, type Receipt } from '../features/runs/progress'
import { RunProgress } from '../features/runs/RunProgress'
import { RunResults } from '../features/runs/RunResults'
import {
  maxReadChecks, runReader, scheduleReadCheck, taskId, visibleRun,
  type AccessFailure, type Claim, type QuestionText, type ReadOrigin, type RunRef, type VerifiedEvidence,
} from '../features/runs/read'
import { ConversationFrame, useHistory, type Desktop, type Entry } from '../features/sessions/Workspace'
import { continuation } from '../features/sessions/directory'
import { QuestionComposer, type AskProps } from './AskView'

const changed = { changed: '来源已变化', unavailable: '来源暂不可用', unverifiable: '来源无法核实' }
const failure = {
  denied: '当前访问已失效，请从原入口重新打开任务。',
  missing: '任务不存在或当前不可见。',
  failed: '无法读取任务，请稍后刷新。',
  invalid: '无法核实任务内容，请刷新后重试。',
}
type View = {
  run?: ReturnType<typeof visibleRun>; notice?: string; checks?: number
  selected?: { claim: Claim; number: number; data?: VerifiedEvidence; issue?: string }
}

/** 手动刷新和收回失效项都从无旧内容的状态开始，详情重新核权失败至多触发一次快照读取。 */
export function RunView({ id, allowRunning, allowAnswer, rehearsal, modelService, sent, denied, entry, prepare,
  desktop, ask, origin, floor }: {
  id: string; allowRunning: boolean; allowAnswer: boolean; rehearsal: boolean; modelService?: string
  sent?: { receipt: RunRef; question: string }; denied: (reason?: AccessFailure) => void
  entry?: Entry; prepare?: Prepare; desktop?: Desktop; ask?: Pick<AskProps, 'access' | 'accepted'>
  origin?: ReadOrigin; floor?: RunRef
}) {
  const [reader] = useState(() => runReader(id, allowRunning, sent?.receipt ?? floor, desktop ? origin ?? {} : undefined))
  const [answers] = useState(() => allowAnswer ? answerSession(reader) : undefined)
  const [answer, setAnswer] = useState<AnswerState>({})
  // 旧宿主只显示本页收到回执的文字。快照一旦接管，整个任务都不能再借用本地字面。
  const [local, setLocal] = useState<QuestionText | undefined>({ question: sent?.question })
  const [received, setReceived] = useState<Receipt | undefined>(sent ? 'question' : undefined)
  const [view, show] = useState<View>({})
  const [asking, setAsking] = useState(false)
  const refresh = useRef<HTMLButtonElement>(null)
  const trigger = useRef<HTMLButtonElement | null>(null)
  const { run, selected, notice, checks = 0 } = view
  const history = useHistory(desktop, denied, run ?? null)
  const next = run && continuation(run, history?.turns)
  const paused = checks >= maxReadChecks && run?.status === 'running'
  const original = run?.question ?? local?.question
  const revision = run?.revisedQuestion ?? local?.revisedQuestion

  function clearConversation() {
    trigger.current = null
    setAnswer({})
    setLocal(undefined)
    setReceived(undefined)
  }

  function clear(reason: AccessFailure) {
    reader.cancel()
    answers?.clear()
    clearConversation()
    show({ notice: failure[reason] })
    denied(reason)
  }

  async function reload(message = '', claimId?: string, attempt = 0) {
    if (taskId(location) !== id) return
    trigger.current = null
    if (!attempt) {
      history?.refresh()
      answers?.cancel()
      setAnswer({})
      show({ notice: message })
    }
    const result = await reader.snapshot()
    if (!result || taskId(location) !== id) return
    if (typeof result === 'string') {
      if (result === 'denied' || result === 'missing') clear(result)
      else {
        // 损坏或倒退的快照不能继续展示旧对话。未知提交的查证键仍由原会话保管。
        if (result === 'invalid') clearConversation()
        show({ notice: failure[result] + (answers?.awaitingReceipt ? '答复是否受理仍待查证。' : '') })
      }
      return
    }
    if (desktop || result.question || (result.status === 'ended' && result.guide)) setLocal(undefined)
    const value = answers?.resume(result, !!desktop || !local || !!result.question)
    if (value !== undefined) setAnswer({ value, phase: 'unknown' })
    // 进展接管后即丢弃回执，之后手动刷新或快照撤下步骤都不会重放旧提示。
    setReceived(previous => remainingReceipt(result, previous))
    show({ run: visibleRun(result, run?.withdrawn, claimId), notice: message, checks: attempt })
  }

  async function confirm(value: string) {
    if (!answers || answer.phase === 'sending' || run?.status !== 'waiting_input' || taskId(location) !== id) return
    // 待答时也可能有独立结论。先停掉在途详情，避免其迟到的结果重新打开旧题。
    reader.cancel()
    trigger.current = null
    show({ run })
    setAnswer({ value, phase: 'sending' })
    const result = await answers.submit(run, value)
    if (!result || taskId(location) !== id) return
    if (result === 'denied') clear(result)
    else if (result === 'stale') void reload('题目或任务状态已变化。')
    else if (result === 'accepted') {
      // 只有旧宿主沿用已查实的本页文字。已接管的快照必须独立授权并给出改写原文。
      setReceived(run.pending.choices ? 'choice' : 'text')
      if (!run.pending.choices) setLocal(previous => previous && { ...previous, revisedQuestion: value })
      void reload()
    } else if (result === 'invalid' && run.pending.choices) setAnswer({ phase: result })
    else setAnswer({ value, phase: result })
  }

  useLayoutEffect(() => scheduleReadCheck(run?.status, checks, attempt => void reload('', undefined, attempt)),
    [run, checks])

  useLayoutEffect(() => {
    // 严格模式立即清理的那次挂载不发请求。切换任务和离页统一在卸载时清理。
    let disposed = false
    queueMicrotask(() => { if (!disposed) void reload() })
    return () => {
      disposed = true
      reader.cancel()
      answers?.clear()
    }
  }, [reader, answers])

  function close() {
    reader.cancel()
    show({ run, notice })
    // 原生对话框卸载前，主列控件无法获得焦点。等本次收起完成再返回发起位置。
    const button = trigger.current
    requestAnimationFrame(() => {
      const folded = button?.closest('details:not([open])')
      const target = folded?.querySelector('summary') ?? button
      target?.focus({ preventScroll: true })
    })
    trigger.current = null
  }

  async function inspect(claim: Claim, number: number, button: HTMLButtonElement) {
    trigger.current = button
    const current = { claim, number }
    show({ run, notice, selected: current })
    const result = await reader.evidence(claim)
    if (!result || taskId(location) !== id) return
    if (result === 'failed') {
      show({ run, notice, selected: { ...current, issue: '依据加载失败，请稍后重试。' } })
    } else if (result === 'denied') {
      clear(result)
      requestAnimationFrame(() => refresh.current?.focus())
    } else if (typeof result !== 'string' && 'formula' in result) {
      show({ run, notice, selected: { ...current, data: result } })
    } else {
      // 即使同一目标还有独立结论，也不能继续用旧的完整覆盖说明。
      const reason = result === 'missing' ? '这项依据当前不可见'
        : result === 'invalid' ? '无法核实这项依据'
        : [...new Set(result.items.map(item => changed[item.state]))].join('、')
      void reload(reason + '，已收回相关结论。', claim.claimId)
      requestAnimationFrame(() => refresh.current?.focus())
    }
  }

  const claims = run?.claims ?? []
  // 引导可以续问，但没有待核对的结论，也不能从这一轮起草行动。
  const businessEnded = run?.status === 'ended' && !run.guide
  const shared = sharedObservation(claims)
  // 共用时刻由正文标注时区。各笔时点不同或仅缺口包含时点时，在进度旁统一标注。
  const zone = !shared && (claims.length || run?.goals.some(g => g.gap && displayTime(g.gap) !== g.gap))
  const goals = run && goalLinks(run, revision ?? original)
  // 新问题和修改后再问共用提交锁。后者不能借用仅在本页回显的原话或改写。
  const revise = entry?.canRevise && run && !answers?.awaitingReceipt && questionToRevise(run)
  const locked = asking || !!answers?.awaitingReceipt
  function lockSubmission(value: boolean) {
    if (value) {
      // 续问一旦发出，旧依据的回包不能触发刷新或重新挂载输入框。
      reader.cancel()
      trigger.current = null
      show({ run, notice })
    }
    setAsking(value)
  }
  // 只有当前已交付的事实可以接续。传入同会话引用，数值、原问和条件均由服务端重新核验。
  const fromAnswer = prepare && businessEnded && run.endReason === 'delivered'
    && claims.some(c => c.kind === 'fact') && !run.withdrawn.size
    ? (parentClaimId?: string) => {
        if (taskId(location) === id) prepare({ sessionId: run.sessionId, parentRunId: id, parentClaimId })
      } : undefined
  const panel = selected && <RunEvidence {...selected} rehearsal={rehearsal} close={close} prepare={fromAnswer} />
  const tools = !asking && <button className="control refresh-task" ref={refresh}
    disabled={answer.phase === 'sending'} onClick={() => void reload()}><RefreshCw size={15} />刷新任务</button>
  const parentRunId = run?.parentRunId
  return <ConversationFrame history={history} entry={entry} run={run} goals={asking ? undefined : goals}
    locked={locked} evidence={panel} close={close} tools={tools}>
      {!asking && <div className="scroll-area">
        <div className="reading turn run-content">
          {history && run && parentRunId &&
            <button className="control turn-origin" disabled={locked} onClick={() => history.open({
              sessionId: run.sessionId, latestRunId: parentRunId,
            })}><CornerUpLeft size={14} />回看上一问</button>}
          {original && <p className="user-message">{original}</p>}
          {revision && <p className="user-message"><span className="process">改写后的问题</span><br />{revision}</p>}
          <div id="run-status" tabIndex={-1} role="status" aria-atomic="false">
            {/* 回执只说明已收到答复，不保留旧选项，也不推断核对结果。 */}
            {!run && received && <p className="process">{receipts[received]}</p>}
            {!run && !received && !notice && <p className="process">正在读取任务…</p>}
            {notice && <p className="process">{notice}</p>}
            {run && <RunProgress run={run} canAnswer={!!answers} paused={paused}
              rehearsal={rehearsal} zone={!!zone} received={received} />}
            {paused && <p>自动刷新已暂停。请点“刷新任务”查看最新进度。</p>}
            {businessEnded && !claims.length && !run.goals.some(g => g.gap) && !notice &&
              <p className="answer-note">当前没有可查看的结论。</p>}
          </div>
          {run?.status === 'waiting_input' && <div id="pending" tabIndex={-1}>{answers
            ? <AnswerPrompt key={run.pending.questionId} question={run.pending} original={original}
                modelService={modelService} ontology={history?.menu?.ontologyLabel}
                answer={answer} edit={value => setAnswer({ value })} confirm={confirm} />
            : <>
                <p>{run.pending.prompt}</p>
                {run.pending.choices && <ol>{run.pending.choices.map(c => <li key={c.choiceId}>{c.label}</li>)}</ol>}
              </>}</div>}
          {run && run.status !== 'running' && <RunResults run={run} rehearsal={rehearsal} shared={shared}
            selected={selected?.claim} disabled={answer.phase === 'sending'} inspect={inspect} close={close} prepare={fromAnswer} />}
          {prepare && businessEnded && <StartAction key={run.version} prepare={prepare}
            sessionId={run.sessionId} fromAnswer={fromAnswer} modelService={modelService} />}
          {revise && <div className="answer-actions">
            <button className="control" onClick={() => entry?.open(revise)}><SquarePen size={15} />修改后再问</button>
          </div>}
          {history?.turnsFailed && <p className="process answer-note">暂时无法核对本会话的轮次，请刷新任务。</p>}
          {next?.busy && <p className="process answer-note">本会话还有{next.busy.status === 'waiting_input' ? '待答复' : '进行中'}的问题。
            <button className="control" onClick={() => desktop?.open(next.busy)}>回到该问题</button>
          </p>}
        </div>
      </div>}
      {ask && history && next?.parent && <QuestionComposer {...ask} denied={denied} history={history}
        rehearsal={rehearsal} modelService={modelService} parent={next.parent} lock={lockSubmission} />}
  </ConversationFrame>
}

/** 手选只沿用当前会话，不带父结论。输入和按回车均不发命令。 */
function StartAction({ sessionId, prepare, fromAnswer, modelService }: {
  sessionId: string; prepare: Prepare; fromAnswer?: () => void; modelService?: string
}) {
  const [draft, edit] = useState('')
  const [open, setOpen] = useState(false)
  return <div className="start-action">
    <div className="action-tools">
      {fromAnswer && <button className="primary" onClick={() => fromAnswer()}>准备行动</button>}
      <button className="control" aria-expanded={open} onClick={() => setOpen(!open)}>手选起草</button>
    </div>
    {open && <div className="action-manual">
      <textarea autoFocus autoComplete="off" aria-label="手选起草内容" placeholder="写下要办的事，手选行动和对象"
        rows={2} value={draft} onChange={e => edit(e.target.value)} />
      {modelService && <p className="model-notice">请只输入模拟问题。{modelService} 可能收到获准的提议片段。</p>}
      <button className="primary" disabled={!draft.trim() || draft.includes('\0') || [...draft].length > 4000}
        onClick={() => prepare({ question: draft, sessionId })}>开始起草</button>
    </div>}
  </div>
}
