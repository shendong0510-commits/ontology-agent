// 行动命令仅由显式点击触发。受理引用是新快照的位置下界，查看、轮询和网络恢复都只发 GET。
import { atRoot, identifier, sameOrigin, validText, type Address } from '../runs/read.ts'
import {
  isPending, validActionEvidence, validActionRef, validActionRun, validInput,
  type ActionInput, type ActionRef, type ActionRun, type Evidence,
} from './contract.ts'

type Context = Readonly<Record<string, string>>
export type Origin = { sessionId: string; parentRunId: string; parentClaimId?: string } | { question: string; sessionId?: string }
export type Prepare = (origin: Origin) => void
export type Lookup = { actionRef: string; parameterRef: string; text: string }
export type Revision = { mode: 'preview' | 'select'; items: ActionInput[]; lookup?: Lookup }
export type Command = Revision | 'edit' | 'confirm' | 'reject' | 'cancel' | 'check'
type Problem = 'denied' | 'missing' | 'conflict' | 'invalid' | 'paused' | 'unknown'
type Receipt = ActionRef | Problem

/** 宿主在根页注入已核应用条件。这里只决定是否呈现入口，每次访问仍由同源服务独立授权。 */
export function trustedDesktop(host: Pick<Location, 'protocol' | 'hostname'>, page: Document, topLevel: boolean) {
  function marked(name: string, value: string) {
    const tags = page.head.querySelectorAll('meta[name="' + name + '"]')
    return tags.length === 1 && tags[0].getAttribute('content') === value
  }
  return topLevel && host.protocol === 'http:' && host.hostname === '127.0.0.1'
    && marked('oa-workspace', 'ask-answer-rehearsal-v1') && marked('oa-actions', 'controlled-actions-v1')
}

export function actionId(address: Address) {
  const id = address.hash.slice('#action='.length)
  return atRoot(address) && address.hash.startsWith('#action=') && identifier(id) ? id : undefined
}

/** 只在进行中短轮询。未决状态的手动查证须经点击，不能让页面反复登记查证。 */
export function inFlight(run: ActionRun) {
  const active = run.items.find(isPending)
  return run.ref.status === 'running' || run.ref.status === 'confirmed'
    || active?.state === 'submitting' || active?.state === 'unknown' && active.checkState === 'checking'
}

function failure(status: number): Problem {
  if (status === 401 || status === 403) return 'denied'
  if (status === 404) return 'missing'
  if (status === 409) return 'conflict'
  return status === 422 ? 'invalid' : 'unknown'
}

/** 每次用户命令冻结请求体和一个浏览器幂等键。失败只读取约定分类，不能把平台错误正文回显。 */
function post(path: string, data: object, sessionId?: string) {
  const body = JSON.stringify(data)
  const key = crypto.randomUUID()
  return async (signal: AbortSignal): Promise<Receipt> => {
    try {
      const response = await fetch(path, {
        ...sameOrigin, method: 'POST', body, signal,
        headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
      })
      if (response.status === 503 && (await response.json())?.code === 'writes_paused') return 'paused'
      if (response.status !== 202) return failure(response.status)
      const ref: unknown = await response.json()
      return validActionRef(ref) && (!sessionId || ref.sessionId === sessionId) ? ref : 'unknown'
    } catch {
      return 'unknown'
    }
  }
}

/** 接续只发同会话公开引用。手选以用户明确填写的原话和宿主范围起草，不带任何行动参数。 */
export function prepareAction(origin: Origin, context: Context) {
  const { sessionId } = origin
  if (sessionId !== undefined && !identifier(sessionId)) throw new Error('会话引用无效')
  const path = '/api/v1/action-runs'
  if ('parentRunId' in origin) {
    const { parentRunId, parentClaimId } = origin
    if (!sessionId || !identifier(parentRunId) || (parentClaimId !== undefined && !identifier(parentClaimId))) {
      throw new Error('回答引用无效')
    }
    return post(path, { purpose: 'prepare', sessionId, parentRunId, parentClaimId }, sessionId)
  }
  if (!validText(origin.question) || [...origin.question].length > 4000) throw new Error('请填写起草内容')
  return post(path, { purpose: 'prepare', question: origin.question, context, sessionId }, sessionId)
}

/** 从当前公开快照构造封闭命令。提交决策不能同时传入替换参数，修改仅使原提议失效。 */
function commandFor(run: ActionRun, command: Command) {
  const { ref, proposal, editor, writesEnabled } = run
  const active = run.items.find(isPending)
  const expectedVersion = ref.version
  const send = (suffix: string, payload: object = {}) =>
    post('/api/v1/runs/' + ref.runId + suffix, { expectedVersion, ...payload }, ref.sessionId)
  if (ref.status === 'ended') return
  if (command === 'cancel') {
    if (active?.state !== 'unknown' && active?.state !== 'submitting') return send('/cancellations')
    return
  }
  if (command === 'check') {
    if (active?.state === 'unknown' && active.intentRef && active.checkState !== 'checking') {
      return send('/actions/' + active.intentRef + '/checks')
    }
    return
  }
  if (command === 'edit') {
    if (proposal) return send('/drafts', { mode: 'edit', itemRef: proposal.itemRef })
    return
  }
  if (command === 'confirm' || command === 'reject') {
    if (!proposal || command === 'confirm' && (!writesEnabled || Date.now() >= Date.parse(proposal.expiresAt))) return
    return send('/proposals/' + proposal.proposalId + '/decisions', {
      proposalVersion: proposal.proposalVersion, decision: command,
    })
  }
  if (!editor || !writesEnabled) return
  const { items, mode, lookup } = command
  if ((mode !== 'select' && mode !== 'preview') || !items.length || active && items.length !== 1
    || !items.every(row => row.itemRef === active?.itemRef
    && validInput(row, editor.actions))) return
  if (lookup) {
    const action = editor.actions.find(a => a.actionRef === lookup.actionRef)
    if (mode !== 'select' || items.length !== 1 || lookup.actionRef !== items[0].actionRef
      || !action?.parameters.some(p => p.parameterRef === lookup.parameterRef && p.lookupAllowed)
      || !validText(lookup.text) || [...lookup.text].length > 200) return
  }
  const search = lookup && { actionRef: lookup.actionRef, parameterRef: lookup.parameterRef, text: lookup.text }
  return send('/drafts', { mode, itemRef: active?.itemRef, items, lookup: search })
}

async function read<T>(path: string, signal: AbortSignal, valid: (data: unknown) => data is T): Promise<T | Problem> {
  try {
    const get = () => fetch(path, { ...sameOrigin, method: 'GET', signal })
    let response = await get()
    // 服务端复核原件时任务也可能推进。只为读冲突重取一次，绝不重发写命令。
    if (response.status === 409 && !signal.aborted) response = await get()
    if (response.status !== 200) return failure(response.status)
    const data: unknown = await response.json()
    return valid(data) ? data : 'invalid'
  } catch (error) {
    return error instanceof SyntaxError ? 'invalid' : 'unknown'
  }
}

/** 任务内串行接收快照和命令。换页或关闭依据会废止迟到的结果，原键待查期间不能另发同项命令。 */
export function actionSession(id: string, receipt?: ActionRef) {
  if (!identifier(id) || receipt && (!validActionRef(receipt) || receipt.runId !== id)) throw new Error('行动引用无效')
  const path = '/api/v1/action-runs/' + id
  let floor = receipt
  let current: ActionRun | undefined
  let active: AbortController | undefined
  let detail: AbortController | undefined
  let pending: { send: ReturnType<typeof post>; command: Command; ref: ActionRef } | undefined
  let retired: string | undefined
  let posting = false

  function close() { detail?.abort(); detail = undefined }
  function clear() {
    close()
    active?.abort()
    active = current = pending = undefined
    posting = false
  }
  function fresh(ref: ActionRef) {
    return ref.runId === id && (!floor || ref.sessionId === floor.sessionId && ref.version >= floor.version
      && ref.lastEventId >= floor.lastEventId && (ref.version > floor.version || ref.status === floor.status))
  }

  async function snapshot() {
    if (posting) return
    close()
    active?.abort()
    current = undefined
    active = new AbortController()
    const { signal } = active
    const result = await read(path, signal, v => validActionRun(v, id))
    if (signal.aborted) return
    active = undefined
    if (typeof result === 'string') {
      if (result === 'denied' || result === 'missing') clear()
      return result
    }
    if (!fresh(result.ref)) return 'invalid' as const
    current = result
    floor = result.ref
    if (result.proposal && !result.writesEnabled) retired = result.proposal.proposalId
    if (pending && floor.version > pending.ref.version) pending = undefined
    // 停写可能不推进任务版本。即使上次命令丢包，也不能留下一个可重新确认的旧入口。
    if (pending && !result.writesEnabled && (pending.command === 'confirm' || pending.command === 'edit'
      || typeof pending.command === 'object')) pending = undefined
    return result
  }

  /** 仅同一快照可以发起新命令。回执丢失后先由调用方读取最新状态，仍在原位才允许手动查原键。 */
  async function submit(run: ActionRun, command: Command | 'receipt') {
    if (active || current !== run || (command === 'receipt') !== !!pending) return
    if (run.proposal && run.proposal.proposalId === retired && (command === 'confirm' || pending?.command === 'confirm')) return
    if (command !== 'receipt') {
      const send = commandFor(run, command)
      if (!send) return
      pending = { command, send, ref: run.ref }
    }
    if (!pending || pending.command === 'confirm' && (!run.writesEnabled || !run.proposal
      || Date.now() >= Date.parse(run.proposal.expiresAt))) return
    close()
    active = new AbortController()
    const { signal } = active
    posting = true
    const response = await pending.send(signal)
    if (signal.aborted) return
    posting = false
    active = undefined
    const result = command === 'receipt' && response === 'invalid' ? 'unknown' : typeof response === 'string' ? response
      : fresh(response) && response.version > run.ref.version && response.lastEventId > run.ref.lastEventId ? response : 'unknown'
    if (run.proposal && (result === 'paused' || result === 'conflict')) retired = run.proposal.proposalId
    if (result !== 'unknown') pending = undefined
    // 422 没有受理，保留当前可改输入。其他结果只能重取快照，不能再从原对象发下一条命令。
    if (result !== 'invalid') current = undefined
    if (typeof result !== 'string') floor = result
    return result
  }

  return {
    snapshot, submit, clear, close,
    get pending() { return pending?.command },
    get posting() { return posting },
    get retired() { return retired },
    async evidence(run: ActionRun, reference: string) {
      if (current !== run || !identifier(reference) || !(run.proposal?.evidenceRefs.includes(reference)
        || run.items.some(i => i.evidenceRefs?.includes(reference)))) return
      close()
      detail = new AbortController()
      const { signal } = detail
      const result = await read(path + '/evidence/' + reference, signal, v => validActionEvidence(v, reference))
      if (signal.aborted || current !== run) return
      detail = undefined
      if (typeof result === 'string') return result
      return result.items[0].state === 'verified' ? result as Evidence : result.items[0].state
    },
  }
}
