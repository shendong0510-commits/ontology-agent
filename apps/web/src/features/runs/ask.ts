// 只向同源运行服务提交首问或当前题的答复。结果不明时，仅保留同键同正文的查证操作。
import { dateTime } from './displayTime.ts'
import { atRoot, identifier, sameOrigin, validRef, validText, type Address, type Run, type RunRef, type Waiting, type runReader } from './read.ts'

export { validText }

type Context = Readonly<Record<string, string>>
const forbidden = new Set(['actor', 'userId', 'application', 'clientId', 'role', 'token', 'tools', 'approval', 'readOnly', 'thread_id'])

/** 提问构建只从首页或显式提问片段进入，任务和异常链接都不能编辑首问。 */
export function canAskAt(address: Address) {
  return atRoot(address) && (address.hash === '' || address.hash === '#ask')
}

/** 编辑器会把回车换行统一成换行。比较时忽略这种变化和首尾空白，提交仍保留用户输入。 */
export function validQuestion(value: string, original?: string) {
  if (!validText(value)) return false
  if (original === undefined) return true
  return value.trim().replace(/\r\n?/g, '\n') !== original.trim().replace(/\r\n?/g, '\n')
}

/** 普通首问可省略条件。演练必须明确提供有效时点，不能靠浏览器或受理时间补齐。 */
export function parseContext(raw: string | null, rehearsal = false): Context | undefined {
  try {
    const parsed = JSON.parse(raw ?? '{}')
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return
    if (rehearsal && !Object.hasOwn(parsed, 'asOf')) return
    const entries = Object.entries(parsed)
    if (!entries.every(([key, value]) => validText(key) && !forbidden.has(key) && validText(value)
      && (key !== 'asOf' || dateTime(value)))) return
    // 字符串表每项恰有两个 JSON 字符串。若重复键被解析器合并，拒绝有歧义的条件。
    if ((raw?.match(/"(?:[^"\\]|\\.)*"/g)?.length ?? 0) !== entries.length * 2) return
    return Object.freeze(parsed)
  } catch {
    return
  }
}

/** 每份命令只生成一次键和正文。查证不再读取输入框、宿主条件或选项，也不自动重试。 */
function command<C extends string>(path: string, data: object, conflict: (response: Response) => C | Promise<C>) {
  const key = crypto.randomUUID()
  const body = JSON.stringify(data)
  return async (signal: AbortSignal): Promise<RunRef | C | 'denied' | 'invalid' | 'unknown'> => {
    try {
      const response = await fetch(path, {
        ...sameOrigin, method: 'POST', body, signal,
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
      })
      if ([401, 403, 404].includes(response.status)) return 'denied'
      if (response.status === 409) return await conflict(response)
      if (response.status === 422) return 'invalid'
      if (response.status !== 202) return 'unknown'
      const receipt: unknown = await response.json()
      return validRef(receipt) ? receipt : 'unknown'
    } catch {
      return 'unknown'
    }
  }
}

export type QuestionTarget = { parent?: Pick<RunRef, 'sessionId' | 'runId'>; profileId?: string }

/** 首问与续问均创建新任务。仅提取父引用，历史文字、结果和模型参数不随请求传递。 */
export function firstQuestion(question: string, context: Context, { parent, profileId }: QuestionTarget = {}) {
  if (!validText(question) || (profileId !== undefined && !identifier(profileId))
    || (parent !== undefined && (!identifier(parent?.sessionId) || !identifier(parent?.runId)))) {
    throw new Error('问题或引用无效')
  }
  const sessionId = parent?.sessionId
  const parentRunId = parent?.runId
  const data = { question, readOnly: true, context: Object.keys(context).length ? context : undefined,
    sessionId, parentRunId, profileId }
  const send = command('/api/v1/runs', data, () => 'conflict' as const)
  return async (signal: AbortSignal) => {
    const ref = await send(signal)
    if (sessionId && typeof ref !== 'string' && (ref.sessionId !== sessionId || ref.runId === parentRunId)) {
      return 'unknown' as const
    }
    return ref
  }
}

/** 只有原题冲突能证明当前题目失效。其余错误不得清空原键后换键重发。 */
async function answerConflict(response: Response) {
  const problem = await response.json()
  if (problem?.code === 'question_conflict') return 'stale' as const
  return problem?.code === 'idempotency_conflict' ? 'conflict' as const : 'unknown' as const
}

/** 已知原问时禁止原样重交。没有展示许可时仍须由服务端核对是否实际改写。 */
export function validAnswer(question: Waiting['pending'], value: string, original?: string) {
  if ('choices' in question) return Array.isArray(question.choices) && question.choices.some(c => c.choiceId === value)
  return validText(value) && value.trim() !== original?.trim()
}

function answerQuestion({ sessionId, runId, pending, version, lastEventId, question }: Waiting, value: string) {
  const { questionId } = pending
  if (!identifier(runId) || !identifier(questionId) || !validAnswer(pending, value, question)) throw new Error('答复无效')
  const path = '/api/v1/runs/' + runId + '/questions/' + questionId + '/answers'
  const choice = 'choices' in pending
  const data = choice ? { expectedVersion: version, choiceId: value } : { expectedVersion: version, text: value }
  // 将查证绑定到同一题型和位置，不能把旧题的文字回填到新题。
  function matches(run: Run | Waiting) {
    return run.status === 'waiting_input' && run.sessionId === sessionId && run.runId === runId
      && run.pending.questionId === questionId && version === run.version && lastEventId === run.lastEventId
      && choice === ('choices' in run.pending)
  }
  return { questionId, choice, value, matches, send: command(path, data, answerConflict) }
}

/** 每个任务独立保管一份在途答复。刷新中止等待但保留原键，离页或失权才直接丢弃。 */
export function answerSession(reader: ReturnType<typeof runReader>) {
  let pending: ReturnType<typeof answerQuestion> | undefined
  let active: AbortController | undefined
  function cancel() {
    active?.abort()
    active = undefined
  }
  function clear() { cancel(); pending = undefined }
  return {
    cancel, clear,
    // 刷新会暂时收起题目，甚至可能读失败。能否另开问题要看原命令是否仍待查证。
    get awaitingReceipt() { return !!pending },
    /** 任务已推进就只显示新快照。原位置仍在待答时仅允许查证，不能另交答复。 */
    resume(run: Run, hideText = false) {
      if (!pending) return
      if (pending.matches(run)) {
        // 只保留查证所需的原命令，不能从未决正文把已撤下的文字填回输入框。
        if (hideText && !pending.choice) pending.value = ''
        return pending.value
      }
      clear()
    },
    async submit(run: Waiting, value: string) {
      if (active || (pending && (!pending.matches(run) || pending.value !== value))) return
      const checking = !!pending
      pending ??= answerQuestion(run, value)
      active = new AbortController()
      const { signal } = active
      const result = await pending.send(signal)
      if (signal.aborted) return
      active = undefined
      if (typeof result !== 'string') {
        if (!reader.retire(pending.questionId, result)) return 'unknown' as const
        clear()
        return 'accepted' as const
      }
      // 查证本身未通过校验，不能据此推断第一次没有登记。
      if (checking && result === 'invalid') return 'checkInvalid' as const
      if (result === 'stale') reader.retire(pending.questionId)
      if (result === 'stale' || result === 'denied' || result === 'invalid') clear()
      return result
    },
  }
}
