// 校验已受理任务的引用、快照和详情。演示数据、连接设置和业务计算都不参与读取。
import { objectAddress } from '../evidence/objectLinks.ts'
import { instant } from './displayTime.ts'
import { activities, maxProgressSteps, stages, type Progress } from './progress.ts'

export type Goal = {
  goalId: string; kind: 'fact'; coverage: 'complete' | 'partial' | 'unknown'; gap?: string
  summary?: string; summaryRefs?: string[]; sourceCount?: number
}
export type ClaimRow = { group: string; subject: string; fields: { name: string; value: string }[] }
export type Claim = {
  goalId: string; claimId: string; kind: 'fact' | 'advice'; text: string; asOf: string; evidenceRefs: string[]
  role?: 'primary' | 'unresolved' | 'supporting'; row?: ClaimRow
}
type Question = { questionId: string; prompt: string; choices?: { choiceId: string; label: string }[] }
const endReasons = ['delivered', 'insufficient_evidence', 'budget_exhausted', 'cancelled', 'failed', 'rejected'] as const
const guideKinds = ['greeting', 'capabilities', 'out_of_scope'] as const
type Guide = { kind: typeof guideKinds[number]; text: string }
type Position = { sessionId: string; runId: string; version: number; lastEventId: number }
export type RunRef = Position & { status: 'running' | 'ended' | 'waiting_input' }
export type Waiting = Position & { status: 'waiting_input'; pending: Question; question?: string }
export type QuestionText = { question?: string; revisedQuestion?: string }
export type Profile = { profileId: string; model: string; effort: string }
export type SourceRun = { parentRunId?: string; profile?: Profile }
export type ReadOrigin = { sessionId?: string; parentRunId?: string; profileId?: string }
export type Run = Position & QuestionText & SourceRun & { readOnly: true; goals: Goal[]; claims: Claim[]; progress?: Progress } & (
  { status: 'ended'; endReason: typeof endReasons[number]; guide?: Guide } | Waiting
  | { status: 'running' }
)

type Field = { name: string; value: string; origin?: string }
type Source = { ref: string; state: 'verified'; label: string; coverage?: string; values: Field[]; objectUrl?: string }
type Hop = { label: string; refs: string[]; focus?: true }
export type VerifiedEvidence = { claimId: string; items: Source[]; formula: string; limitations: string[]; lineage?: Hop[] }
type Changed = { ref: string; state: 'changed' | 'unavailable' | 'unverifiable' }
type Evidence = VerifiedEvidence | { claimId: string; items: Changed[] }

export const identifier = (v: unknown): v is string => typeof v === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(v)
const text = (v: unknown): v is string => typeof v === 'string' && !!v.trim()
export const validText = (value: unknown): value is string => text(value) && !value.includes('\0')
export const position = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
export const unique = (values: string[]) => new Set(values).size === values.length
const refs = (v: unknown): v is string[] => Array.isArray(v) && v.length > 0 && v.every(identifier) && unique(v)

export type Address = Pick<Location, 'pathname' | 'search' | 'hash'> & { href?: string }

/** 只允许根路径与完整片段。单独的 ? 或 # 在浏览器里也会读成空串，需对照原地址。 */
export function atRoot({ pathname, search, hash, href }: Address) {
  return pathname === '/' && !search && (href === undefined || href.endsWith('/' + hash))
}

/** 任务号不做解码，不能用额外的路径或参数指定任务。 */
export function taskId(address: Address) {
  const id = address.hash.slice('#run='.length)
  return atRoot(address) && address.hash.startsWith('#run=') && identifier(id) ? id : undefined
}

export function fields(v: unknown, ...allowed: string[]): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v) && Object.keys(v).every(k => allowed.includes(k))
}

export function validPosition(v: Record<string, unknown>) {
  return identifier(v.sessionId) && identifier(v.runId) && position(v.version) && position(v.lastEventId)
}

/** 工作台标签只用于展示，不能用服务地址或内部标识推断模型。 */
export const workspaceLabel = (v: unknown): v is string => validText(v) && [...v].length <= 80

export function validProfile(v: unknown): v is Profile {
  return fields(v, 'profileId', 'model', 'effort') && identifier(v.profileId)
    && workspaceLabel(v.model) && !v.model.includes('://')
    && typeof v.effort === 'string' && /^[a-z][a-z0-9_-]{0,31}$/.test(v.effort)
}

/** 父任务和历史选择可独立撤回。绝不从上一份投影补全。 */
export function validSource(v: Record<string, unknown>) {
  return (!('parentRunId' in v) || (identifier(v.parentRunId) && v.parentRunId !== v.runId))
    && (!('profile' in v) || validProfile(v.profile))
}

/** 202 只给出下次读取的身份和位置下界。不能在这里接收题目或结论。 */
export function validRef(v: unknown): v is RunRef {
  return fields(v, 'sessionId', 'runId', 'version', 'lastEventId', 'status') && validPosition(v)
    && (v.status === 'running' || v.status === 'waiting_input' || v.status === 'ended')
}

function question(v: unknown): v is Question {
  if (!fields(v, 'questionId', 'prompt', 'choices') || !identifier(v.questionId) || !text(v.prompt)) return false
  // 只有完全省略选项才是文字题。空数组、空值与损坏选项都不能放开改写。
  if (!('choices' in v)) return true
  return Array.isArray(v.choices) && v.choices.length > 0
    && v.choices.every(c => fields(c, 'choiceId', 'label') && identifier(c.choiceId) && text(c.label))
    && unique(v.choices.map(c => c.choiceId))
    && unique(v.choices.map(c => c.label.normalize('NFKC').trim().toLowerCase()))
}

function goal(v: unknown): v is Goal {
  return fields(v, 'goalId', 'kind', 'coverage', 'gap', 'summary', 'summaryRefs', 'sourceCount')
    && identifier(v.goalId) && v.kind === 'fact'
    && (v.coverage === 'complete' || v.coverage === 'partial' || v.coverage === 'unknown')
    && (v.gap === undefined || text(v.gap))
    && (!('summary' in v) || (v.coverage !== 'unknown' && validText(v.summary)))
    && (!('summaryRefs' in v) || ('summary' in v && refs(v.summaryRefs)))
    && (!('sourceCount' in v) || (v.coverage !== 'unknown' && position(v.sourceCount)))
}

/** 行只带核准的展示值，引用沿用所属事实。拒绝重名列，避免不同值被覆盖。 */
function claimRow(v: unknown): v is ClaimRow {
  return fields(v, 'group', 'subject', 'fields') && identifier(v.group) && validText(v.subject)
    && Array.isArray(v.fields) && v.fields.length > 0
    && v.fields.every(f => fields(f, 'name', 'value') && validText(f.name) && validText(f.value))
    && unique(v.fields.map(f => f.name.trim()))
}

function claim(v: unknown): v is Claim {
  return fields(v, 'goalId', 'claimId', 'kind', 'text', 'asOf', 'evidenceRefs', 'role', 'row')
    && identifier(v.goalId) && identifier(v.claimId) && (v.kind === 'fact' || v.kind === 'advice')
    && text(v.text) && instant(v.asOf)
    && (!('role' in v) || v.role === 'primary' || v.role === 'unresolved' || v.role === 'supporting')
    && (!('row' in v) || (v.kind === 'fact' && claimRow(v.row)))
    && refs(v.evidenceRefs)
}

/** 进展不接收自由文本或技术明细，待答和结束也不能留下进行中的步骤。 */
function progress(v: unknown, status: unknown): v is Progress {
  if (!fields(v, 'sequence', 'steps', 'totalElapsedMs') || !position(v.sequence) || !v.sequence
    || !Array.isArray(v.steps) || !v.steps.length || v.steps.length > maxProgressSteps) return false
  for (const [i, step] of v.steps.entries()) {
    const previous = v.steps[i - 1]
    if (!fields(step, 'stage', 'status', 'activity', 'elapsedMs')
      || typeof step.stage !== 'string' || !Object.hasOwn(stages, step.stage)
      || (previous?.stage === step.stage && previous.activity === step.activity)) return false
    if ('activity' in step && (step.stage !== 'query' || typeof step.activity !== 'string'
      || !Object.hasOwn(activities, step.activity))) return false
    if ('elapsedMs' in step && (step.status === 'active' || !position(step.elapsedMs) || step.elapsedMs % 100)) return false
    if (step.status === 'done') continue
    if (i !== v.steps.length - 1 || step.stage === 'clarify') return false
    if (step.status === 'active' && status === 'running') continue
    if (step.status === 'stopped' && status === 'ended') continue
    return false
  }
  if ('totalElapsedMs' in v) {
    if (status !== 'ended' || !position(v.totalElapsedMs) || v.totalElapsedMs % 100
      || v.steps.length >= maxProgressSteps || v.steps.some(s =>
        s.status !== 'done' || s.stage === 'clarify' || s.elapsedMs === undefined)) return false
    // 只校验独立计时的舍入边界。页面不从粗粒度单步用时推算总数。
    const extra = v.totalElapsedMs - v.steps.reduce((sum, s) => sum + s.elapsedMs, 0)
    if (extra < 0 || extra >= v.steps.length * 100) return false
  }
  return true
}

/** 只在首问工作台恢复原话。改写受理时事件先行，未能派发也可能直接在下一位置结束。 */
function validQuestions(v: Record<string, unknown>, workspace: boolean) {
  if (!('question' in v || 'revisedQuestion' in v)) return true
  if (!workspace || !validText(v.question)) return false
  const { status, version, lastEventId: event } = v
  if (version === 1 && (status === 'running' && event === 1
    || (status === 'waiting_input' || status === 'ended') && event === 2)) return !('revisedQuestion' in v)
  if ('revisedQuestion' in v && (!validText(v.revisedQuestion) || v.revisedQuestion.trim() === v.question.trim())) return false
  return status === 'running' && (version === 1 && event === 3 || version === 2 && event === 4)
    || status === 'ended' && version === 2 && (event === 4 || event === 5)
}

/** 待答目标尚无结论，其他独立目标可以已有结论。不能把旧题放进结束快照。 */
export function validRun(v: unknown, runId: string, allowRunning = false, sessions = false): v is Run {
  if (!fields(v, 'sessionId', 'runId', 'version', 'lastEventId', 'readOnly', 'goals', 'claims',
    'status', 'pending', 'endReason', 'progress', 'question', 'revisedQuestion', 'profile', 'parentRunId', 'guide')
    || !validPosition(v) || v.runId !== runId || v.readOnly !== true
    || (('parentRunId' in v || 'profile' in v) && (!allowRunning || !sessions || !validSource(v)))
    || !validQuestions(v, allowRunning)
    || ('progress' in v && !progress(v.progress, v.status))
    || !Array.isArray(v.goals) || !v.goals.every(goal) || !Array.isArray(v.claims) || !v.claims.every(claim)) return false
  const delivered = v.status === 'ended' && v.endReason === 'delivered'
  // 引导只在首问直接交付，不与业务过程、改写或结论拼接。原话和会话字段仍按上面的入口核权。
  if ('guide' in v) {
    const { guide } = v
    return delivered && v.version === 1 && v.lastEventId === 2 && !v.goals.length && !v.claims.length
      && !('pending' in v || 'progress' in v || 'revisedQuestion' in v)
      && fields(guide, 'kind', 'text') && guideKinds.some(kind => kind === guide.kind)
      && validText(guide.text) && [...guide.text].length <= 400
  }
  const goals = new Set(v.goals.map(g => g.goalId))
  if (goals.size !== v.goals.length || !unique(v.claims.map(c => c.claimId)) || !v.claims.every(c => goals.has(c.goalId))) return false
  // 摘要、来源数和建议只依赖本目标可见的事实。来源数已按业务记录去重，不能按引用个数核算。
  const facts = new Map(v.claims.filter(c => c.kind === 'fact').map(c => [c.claimId, c.goalId]))
  const answered = new Set(facts.values())
  if (!delivered && v.claims.some(c => c.role || c.row || c.kind === 'advice')) return false
  if (v.claims.some(c => c.kind === 'advice' && !answered.has(c.goalId))) return false
  for (const g of v.goals) {
    if ((g.summary || g.sourceCount !== undefined) && (!delivered || !answered.has(g.goalId))) return false
    if (g.summaryRefs?.some(ref => facts.get(ref) !== g.goalId)) return false
  }
  if (v.status === 'running') return allowRunning && !('pending' in v) && !('endReason' in v)
    && !v.claims.length && v.goals.every(g => g.coverage === 'unknown')
  if (v.status === 'ended') return !('pending' in v) && endReasons.some(reason => reason === v.endReason)
  return v.status === 'waiting_input' && !('endReason' in v) && question(v.pending)
    && v.goals.some(g => g.coverage === 'unknown' && !answered.has(g.goalId))
}

/** 自动复核时保留本轮所有失效编号，避免第二项失效让第一项重新出现。手动刷新重新核对整份快照。 */
export function visibleRun(run: Run, previous?: ReadonlySet<string>, invalid?: string) {
  const withdrawn = invalid ? new Set(previous).add(invalid) : new Set<string>()
  const affected = new Set<string>()
  // 原件失效时，同一笔建议不能继续借用这份依据。其他记录的独立建议照常显示。
  const missing = new Set(run.claims.filter(c => c.kind === 'fact' && withdrawn.has(c.claimId))
    .flatMap(c => c.evidenceRefs))
  const claims = run.claims.filter(c => {
    if (c.kind === 'advice' && c.evidenceRefs.some(ref => missing.has(ref))) return false
    if (!withdrawn.has(c.claimId)) return true
    affected.add(c.goalId)
    return false
  })
  // 详情与快照冲突时，原范围、缺口和统计都可能泄露失效项。新快照已经重核的独立目标照常显示。
  const goals = run.goals.map(g => affected.has(g.goalId)
    ? { ...g, coverage: undefined, gap: undefined, summary: undefined, summaryRefs: undefined, sourceCount: undefined } : g)
  return { ...run, claims, goals, withdrawn }
}

/** 按服务端给出的角色摆放，再为整份快照编号。折叠项也占号，展开时后续引用不会错位。 */
export function resultGroups(run: ReturnType<typeof visibleRun>) {
  const groups = run.goals.map(goal => ({
    goal, primary: [] as Claim[], other: [] as Claim[], supporting: [] as Claim[],
  }))
  const byId = new Map(groups.map(group => [group.goal.goalId, group]))
  for (const claim of run.claims) {
    const group = byId.get(claim.goalId)!
    if (claim.role === 'primary') group.primary.push(claim)
    else if (group.goal.summary && claim.role === 'supporting') group.supporting.push(claim)
    else group.other.push(claim)
  }
  let number = 0
  const row = (claim: Claim) => ({ claim, number: ++number })
  return groups.map(({ goal, primary, other, supporting }) => ({
    goal, shown: [...primary, ...other].map(row), supporting: supporting.map(row),
  }))
}

function source(v: unknown): v is Source {
  return fields(v, 'ref', 'state', 'label', 'coverage', 'values', 'objectUrl') && v.state === 'verified' && text(v.label)
    && (!('objectUrl' in v) || objectAddress(v.objectUrl))
    && (v.coverage === undefined || text(v.coverage)) && Array.isArray(v.values)
    && v.values.every(f => fields(f, 'name', 'value', 'origin') && text(f.name) && text(f.value)
      && (f.origin === undefined || text(f.origin)))
}

/** 只认本条详情中的真实引用，同一引用不能撑起两跳。路径可不包含规则、算式等核验条目。 */
function validLineage(value: unknown, items: Source[]): value is Hop[] {
  if (!Array.isArray(value) || value.length < 3 || value.length > items.length) return false
  const available = new Set(items.map(item => item.ref))
  let focused = false
  for (const hop of value) {
    if (!fields(hop, 'label', 'refs', 'focus') || !validText(hop.label)
      || !refs(hop.refs) || !hop.refs.every(ref => available.delete(ref))) return false
    if ('focus' in hop) {
      if (hop.focus !== true || focused) return false
      focused = true
    }
  }
  return true
}

/** 核实结果必须覆盖每个引用。只披露变化的结果允许非空子集，不能夹带原值。 */
export function validEvidence(v: unknown, target: Claim): v is Evidence {
  if (!fields(v, 'claimId', 'items', 'formula', 'limitations', 'lineage') || v.claimId !== target.claimId
    || !Array.isArray(v.items) || !v.items.length) return false
  const refs = new Set(target.evidenceRefs)
  if (!v.items.every(item => refs.delete(item?.ref))) return false
  if ('formula' in v || 'limitations' in v || 'lineage' in v) {
    return refs.size === 0 && v.items.every(source) && text(v.formula)
      && (!('lineage' in v) || validLineage(v.lineage, v.items))
      && Array.isArray(v.limitations) && v.limitations.every(text)
  }
  return v.items.every(item => fields(item, 'ref', 'state')
    && (item.state === 'changed' || item.state === 'unavailable' || item.state === 'unverifiable'))
}

export type AccessFailure = 'denied' | 'missing'
type Failure = AccessFailure | 'failed' | 'invalid'

export const sameOrigin = {
  mode: 'same-origin', redirect: 'error', cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer',
} as const

// 连续可见时，行动间隔合计 193 秒，只读合计 509 秒，覆盖默认 480 秒运行期。达到上限仅暂停刷新。
export const maxChecks = 40
export const maxReadChecks = 120

/** 行动沿用较长间隔，避免加快预检与提交查证期间的快照复核。 */
export function scheduleCheck(completed: number, check: (attempt: number) => void, page = document) {
  if (completed >= maxChecks) return
  const delay = completed === 0 ? 1000 : completed === 1 ? 2000 : 5000
  return scheduleVisible(completed, delay, check, page)
}

/** 只为刚读完的运行中快照排下一次。待答、结束和读失败都没有后续自动请求。 */
export function scheduleReadCheck(status: Run['status'] | undefined, completed: number,
  check: (attempt: number) => void, page = document) {
  if (status !== 'running' || completed >= maxReadChecks) return
  const delay = completed === 0 ? 1000 : completed < 30 ? 2000 : 5000
  return scheduleVisible(completed, delay, check, page)
}

/** 隐藏时暂停，重新可见时按原次数立即核对。发起前先撤掉定时器和监听，避免慢请求被重复触发。 */
function scheduleVisible(completed: number, delay: number, check: (attempt: number) => void, page: Document) {
  const timer = setTimeout(start, delay)
  function cancel() {
    clearTimeout(timer)
    page.removeEventListener('visibilitychange', start)
  }
  function start() {
    clearTimeout(timer)
    if (page.hidden) return
    cancel()
    check(completed + 1)
  }
  page.addEventListener('visibilitychange', start)
  return cancel
}

/** 认证由同源宿主逐次完成。请求不接受自定义地址或凭据，错误不读取服务端正文。 */
export async function get<T>(path: string, signal: AbortSignal, valid: (value: unknown) => value is T): Promise<T | Failure> {
  try {
    const response = await fetch(path, { ...sameOrigin, method: 'GET', signal })
    if (response.status === 401 || response.status === 403) return 'denied'
    if (response.status === 404) return 'missing'
    if (response.status !== 200) return 'failed'
    const data: unknown = await response.json()
    return valid(data) ? data : 'invalid'
  } catch (error) {
    return error instanceof SyntaxError ? 'invalid' : 'failed'
  }
}

/** 只在页面内保留当前结果。新读取、关闭或卸载会使已到达但尚未解析的响应一起失效。 */
export function runReader(runId: string, allowRunning = false, receipt?: RunRef, origin?: ReadOrigin) {
  if (!identifier(runId)) throw new Error('任务编号无效')
  const path = '/api/v1/runs/' + runId
  let floor: Position | undefined = receipt
  let sequence = 0
  let retired: { questionId: string; version: number } | undefined
  let active: AbortController | undefined
  function cancel() { active?.abort() }
  function current(ref: Position) {
    return ref.runId === runId && (!floor || (floor.runId === runId && ref.sessionId === floor.sessionId
      && ref.version >= floor.version && ref.lastEventId >= floor.lastEventId))
  }
  async function latest<T>(url: string, valid: (value: unknown) => value is T) {
    cancel()
    active = new AbortController()
    const { signal } = active
    const result = await get(url, signal, valid)
    if (!signal.aborted) return result
  }
  return {
    cancel,
    /** 补答登记先推进位置，核定后才加版本。原题失效时也不能被滞后的 GET 重新打开。 */
    retire(questionId: string, ref?: RunRef) {
      if (!floor || !allowRunning) return false
      if (ref && (!current(ref) || ref.lastEventId === floor.lastEventId
        || (ref.status === 'waiting_input' && ref.version === floor.version))) return false
      retired = { questionId, version: floor.version }
      if (ref) floor = ref
      return true
    },
    async snapshot() {
      const result = await latest(path, v => validRun(v, runId, allowRunning, !!origin))
      if (!result || typeof result === 'string') return result
      // 同位置也要采用本次授权结果。只记下界，不以版本命中为由缓存旧正文或选项。
      const { sessionId, version, lastEventId } = result
      if (!current(result) || (origin?.sessionId && result.sessionId !== origin.sessionId)
        || (origin?.parentRunId && result.parentRunId && result.parentRunId !== origin.parentRunId)
        || (origin?.profileId && result.profile && result.profile.profileId !== origin.profileId)
        || (result.progress && result.progress.sequence < sequence)
        || (retired && result.status === 'waiting_input'
        && (version <= retired.version || result.pending.questionId === retired.questionId))) return 'invalid' as const
      // 新快照可以收回进展。只保留防倒退的序号，绝不用旧步骤补齐本次响应。
      sequence = result.progress?.sequence ?? sequence
      floor = { runId, sessionId, version, lastEventId }
      return result
    },
    evidence(target: Claim) {
      if (!identifier(target.claimId)) throw new Error('结论编号无效')
      return latest(path + '/claims/' + target.claimId + '/evidence', v => validEvidence(v, target))
    },
  }
}
