// 首问和续问共用一份只读提交状态。发出后只允许查证这一份请求，取得回执后交给新任务。
import { useLayoutEffect, useRef, useState } from 'react'
import { LockKeyhole } from 'lucide-react'
import type { Prepare } from '../features/decisions/session'
import { canAskAt, firstQuestion, parseContext, validQuestion } from '../features/runs/ask'
import { QuestionBox } from '../features/runs/Composer'
import { contextPreview } from '../features/runs/displayTime'
import { taskId, type ReadOrigin, type RunRef } from '../features/runs/read'
import { ProfileChoices, Scope } from '../features/sessions/Choices'
import { ConversationFrame, useHistory, type Desktop, type Entry, type History } from '../features/sessions/Workspace'
import { Mark } from '../shared/ui'

const messages = {
  edit: '', sending: '正在提交问题…', unknown: '尚未确认问题是否已受理。',
  conflict: '这次提交的内容与原问题不一致，请核对后再试。',
  invalid: '问题或条件未通过校验，请核对后再提交。',
  checkConflict: '两次提交的内容不一致，仍无法确认问题是否已受理。',
  checkInvalid: '查证未通过，仍无法确认问题是否已受理。',
}

/** 只读同页的不可执行 JSON。重试时不从 DOM 或用户设置重新取条件。 */
function readContext(rehearsal: boolean) {
  const nodes = document.querySelectorAll('#oa-run-context')
  if (!nodes.length) return parseContext(null, rehearsal)
  const node = nodes[0]
  if (nodes.length === 1 && node instanceof HTMLScriptElement && node.type === 'application/json' && !node.src) {
    return parseContext(node.textContent, rehearsal)
  }
}

/** 任务页用同一规则判断能否改问。进入首问页再取当下条件，不从旧任务沿用时点。 */
export function askAccess(rehearsal: boolean) {
  const context = readContext(rehearsal)
  const blocked = !context ? rehearsal ? '演练条件不可用，请从原入口核对演练时间。' : '本次条件无效，请从原入口重新打开。'
    : !crypto.randomUUID ? '当前环境无法安全发起任务。' : ''
  return { context, blocked }
}

export type AskProps = {
  accepted: (receipt: RunRef, question: string, origin: ReadOrigin) => void
  rehearsal: boolean; modelService?: string; denied: () => void
  access: ReturnType<typeof askAccess>; original?: string; prepare?: Prepare
}

export function AskView({ desktop, entry, ...props }: AskProps & { desktop?: Desktop; entry?: Entry }) {
  const history = useHistory(desktop, props.denied)
  const [locked, lock] = useState(false)
  return <ConversationFrame history={history} entry={desktop && entry} locked={locked} welcome={!locked}>
    {!locked && <div className="welcome"><Mark welcome /><h1>想核对什么？</h1></div>}
    <QuestionComposer {...props} history={history} lock={lock} />
  </ConversationFrame>
}

/** 仅从当前轮次接收父引用。锁住导航后，查证不再看目录、输入框或当前选择。 */
export function QuestionComposer({ accepted, rehearsal, modelService, denied, access, original, prepare,
  history, parent, lock }: AskProps & {
  history?: History; parent?: Pick<RunRef, 'sessionId' | 'runId'>; lock: (locked: boolean) => void
}) {
  const { context, blocked } = access
  const [phase, setPhase] = useState<keyof typeof messages>('edit')
  const [draft, edit] = useState(original ?? '')
  const input = useRef<HTMLTextAreaElement>(null)
  const command = useRef<{ send: ReturnType<typeof firstQuestion>; origin: ReadOrigin } | null>(null)
  const active = useRef<AbortController | null>(null)
  const checking = phase === 'unknown' || phase === 'checkConflict' || phase === 'checkInvalid'
  const pending = phase === 'sending' || checking
  const ready = validQuestion(draft, original)
  const service = blocked ? undefined : modelService

  useLayoutEffect(() => () => {
    active.current?.abort()
    command.current = null
  }, [])
  useLayoutEffect(() => {
    if (!pending && (!parent || phase !== 'edit')) input.current?.focus({ preventScroll: true })
  }, [pending])

  async function submit() {
    // 同步上锁，不等按钮重绘。未知结果只复用原闭包，不能重新生成键或换正文。
    if (active.current || blocked || !context || !ready || (!checking && history?.unavailable)) return
    if (parent ? taskId(location) !== parent.runId : !canAskAt(location)) return
    const address = location.href
    const request = new AbortController()
    active.current = request
    const profileId = history?.profile?.profileId
    command.current ??= {
      send: firstQuestion(draft, context, { parent, profileId }),
      origin: { profileId, sessionId: parent?.sessionId, parentRunId: parent?.runId },
    }
    lock(true)
    setPhase('sending')
    const { send, origin } = command.current
    const result = await send(request.signal)
    if (request.signal.aborted || location.href !== address) return
    if (typeof result !== 'string') {
      accepted(result, draft, origin)
      return
    }
    if (result === 'denied') return denied()
    active.current = null
    // 查证可能在重新核对条件时就被拒绝。它无法证明原提交未受理，不能因此开放换键重发。
    if (checking && result !== 'unknown') {
      setPhase(result === 'conflict' ? 'checkConflict' : 'checkInvalid')
    } else {
      if (result !== 'unknown') {
        command.current = null
        lock(false)
      }
      setPhase(result)
    }
  }

  if (pending) return <PendingQuestion question={draft} phase={phase} check={submit} />
  const notice = phase === 'invalid' && (parent || history?.profile)
    ? '未通过校验，请核对问题、当前条件和所选配置，或刷新后查看会话状态。' : messages[phase]
  return <div className={history ? 'compose-wrap workspace-compose' : 'compose-wrap'}>
    <QuestionBox input={input} draft={draft} setDraft={value => { edit(value); setPhase('edit') }}
      placeholder={parent ? '继续提问，请写清对象和条件' : '输入你的业务问题'} disabled={!!blocked}
      describedBy={original ? 'revise-hint' : undefined} send={ready && !history?.unavailable ? submit : undefined}>
      <span className="read-mode">{parent ? '继续本会话' : <><LockKeyhole size={14} aria-hidden />只读任务</>}</span>
      {prepare && !original && !parent && <button className="control" type="button" disabled={!ready || [...draft].length > 4000}
        title="用输入的内容起草，手选行动和对象" onClick={() => prepare({ question: draft })}>手选行动</button>}
      {history && <ProfileChoices history={history} />}
    </QuestionBox>
    {history?.unavailable && !history.loading && <p className="process" role="status">
      暂时无法核实所选模型和推理档位。
      <button className="control" onClick={history.retry}>重新读取</button>
      <button className="control" onClick={() => history.choose()}>改用默认配置</button>
    </p>}
    <div className="caption ask-context">
      {original && <span id="revise-hint">修改后将作为新问题提交。</span>}
      {history || service
        ? <Scope ontology={history?.menu?.ontologyLabel} context={context} rehearsal={rehearsal} service={service} />
        : context && contextPreview(context, rehearsal).map(({ name, text }) => <span key={name}>{text}</span>)}
    </div>
    <p role="status" className="process">{blocked || (draft.includes('\0') ? '问题不能包含空字符。' : notice)}</p>
  </div>
}

/** 正常提交只报当前进度，确实未能核实回执后才提供原请求查证。 */
export function PendingQuestion({ question, phase, check }: {
  question: string; phase: 'sending' | 'unknown' | 'checkConflict' | 'checkInvalid'; check: () => void
}) {
  return <div className="scroll-area">
    <div className="reading turn">
      <p className="user-message">{question}</p>
      <p role="status">{messages[phase]}</p>
      {phase !== 'sending' && <>
        <p className="process">查证会重发原问题。离开或刷新页面后，将无法查证这次提交。</p>
        <button className="primary" onClick={check}>查证提交结果</button>
      </>}
    </div>
  </div>
}
