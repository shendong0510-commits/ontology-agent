// 只接受当前公开行动协议。编辑区、冻结提议和实际效果分开核对，禁止从未核实的字段生成操作。
import { instant } from '../runs/displayTime.ts'
import { fields, identifier, position, unique, validPosition, validText } from '../runs/read.ts'

const kinds = ['object', 'text', 'decimal', 'integer', 'boolean', 'timestamp', 'date', 'choice'] as const
const statuses = ['running', 'waiting_input', 'waiting_confirmation', 'confirmed', 'reconciling', 'ended'] as const
const states = ['drafted', 'validated', 'confirmed', 'submitting', 'unknown', 'applied', 'invalid', 'expired', 'cancelled'] as const
const checks = ['checking', 'unknown', 'unavailable', 'verified'] as const
const reasons = ['completed', 'cancelled', 'expired', 'failed'] as const

export type Parameter = {
  parameterRef: string; name: string; kind: typeof kinds[number]; required: boolean
  hint?: string; unit?: string; hasDefault?: boolean; preservesOnOmit?: boolean; lookupAllowed?: boolean; dependsOn?: string
  options?: { optionRef: string; label: string }[]
}
export type Action = { actionRef: string; name: string; effect: string; parameters: Parameter[] }
export type InputField = { parameterRef: string } & ({ optionRef: string } | { value: string | boolean })
export type ActionInput = { actionRef: string; itemRef?: string; fields: InputField[] }
export type Editor = {
  actions: Action[]; items: ActionInput[]; timeZone?: string; prefills?: { input: ActionInput; source: string }[]
}
export type Value = { name: string; value: string; origin?: string; unit?: string }
export type Change = { name: string; unit?: string; before?: string | null } & (
  { atSubmission: true } | { after: string | null }
)
export type Proposal = {
  itemRef: string; proposalId: string; proposalVersion: number; expiresAt: string
  action: string; effect: string; target: string; parameters: Value[]; changes: Change[]; conditions: string[]; evidenceRefs: string[]
}
export type Item = {
  itemRef: string; state: typeof states[number]; message?: string; action?: string; target?: string; effect?: string
  proposalId?: string; intentRef?: string; operationId?: string; confirmationExpiresAt?: string; appliedAt?: string
  lastCheckedAt?: string; checkState?: typeof checks[number]; parameters?: Value[]; parameterErrors?: Value[]
  changes?: Change[]; conditions?: string[]; withheld?: string[]; evidenceRefs?: string[]
}
export type ActionRef = {
  sessionId: string; runId: string; readOnly: false; version: number; lastEventId: number; status: typeof statuses[number]
}
export type ActionRun = {
  ref: ActionRef; readOnly: false; writesEnabled: boolean; question: string; parentRunId?: string
  message?: string; items: Item[]; editor?: Editor; proposal?: Proposal; endReason?: typeof reasons[number]
}
export type EvidenceSource = {
  ref: string; state: 'verified'; label: string; values: Value[]; coverage?: string; observedAt?: string; release?: string
}
export type Evidence = { evidenceRef: string; items: EvidenceSource[]; formula?: string; limitations?: string[] }
type Removed = { evidenceRef: string; items: { ref: string; state: 'changed' | 'unavailable' | 'unverifiable' }[] }

const optional = (value: unknown, test: (value: unknown) => boolean) => value === undefined || test(value)
const boolean = (value: unknown) => typeof value === 'boolean'
const texts = (value: unknown) => Array.isArray(value) && value.every(validText)
const refs = (value: unknown): value is string[] => Array.isArray(value) && value.every(identifier) && unique(value)
const nullableText = (value: unknown) => value === null || typeof value === 'string' && !value.includes('\0')

function parameter(v: unknown): v is Parameter {
  return fields(v, 'name', 'kind', 'required', 'parameterRef', 'options', 'hasDefault', 'preservesOnOmit', 'unit',
    'hint', 'lookupAllowed', 'dependsOn') && identifier(v.parameterRef) && validText(v.name)
    && kinds.some(k => k === v.kind) && boolean(v.required) && optional(v.unit, validText) && optional(v.hint, validText)
    && optional(v.hasDefault, boolean) && optional(v.preservesOnOmit, boolean) && !(v.hasDefault && v.preservesOnOmit)
    && (v.kind === 'object' ? optional(v.lookupAllowed, boolean) && optional(v.dependsOn, identifier)
      && (!v.dependsOn || v.lookupAllowed === false) : !('lookupAllowed' in v || 'dependsOn' in v))
    && (!('options' in v) || (v.kind === 'object' || v.kind === 'choice') && Array.isArray(v.options)
      && v.options.every(o => fields(o, 'label', 'optionRef') && identifier(o.optionRef) && validText(o.label))
      && unique(v.options.map(o => o.optionRef)))
}

function action(v: unknown): v is Action {
  if (!fields(v, 'actionRef', 'name', 'effect', 'parameters') || !identifier(v.actionRef) || !validText(v.name)
    || !validText(v.effect) || !Array.isArray(v.parameters) || !v.parameters.every(parameter)) return false
  const list = v.parameters
  return unique(list.map(p => p.parameterRef)) && list.every(p => !p.dependsOn
    || list.some(start => start.parameterRef === p.dependsOn && start.kind === 'object' && !start.dependsOn))
}

/** 只可提交本版同一行动的选项，缺省值由平台补齐。十进制和整数原样保留，布尔否与省略分开。 */
export function validInput(v: unknown, actions: Action[]): v is ActionInput {
  if (!fields(v, 'actionRef', 'itemRef', 'fields') || !optional(v.itemRef, identifier) || !Array.isArray(v.fields)) return false
  const owner = actions.find(a => a.actionRef === v.actionRef)
  if (!owner) return false
  const seen = new Set<string>()
  for (const f of v.fields) {
    if (!fields(f, 'parameterRef', 'optionRef', 'value') || !identifier(f.parameterRef) || seen.has(f.parameterRef)) return false
    const p = owner.parameters.find(p => p.parameterRef === f.parameterRef)
    if (!p || p.hasDefault) return false
    seen.add(f.parameterRef)
    if (p.kind === 'choice' || p.kind === 'object') {
      if ('value' in f || !p.options?.some(o => o.optionRef === f.optionRef)) return false
    } else if ('optionRef' in f || !(p.kind === 'boolean' ? boolean(f.value) : validText(f.value))
      || p.kind === 'timestamp' && !instant(f.value)) return false
  }
  return owner.parameters.every(p => !p.dependsOn || !seen.has(p.parameterRef) || seen.has(p.dependsOn))
}

/** 一旦服务端分配了逐笔引用，只核对剩余项原顺序，不能把其他项借来当作当前表单。 */
function editor(v: unknown, pending: Item[]): v is Editor {
  if (!fields(v, 'actions', 'items', 'prefills', 'timeZone') || !optional(v.timeZone, validText)
    || !Array.isArray(v.actions) || !v.actions.every(action)
    || !unique(v.actions.map(a => a.actionRef)) || !Array.isArray(v.items)) return false
  const actions = v.actions
  if (pending.length && v.items.length !== pending.length) return false
  return v.items.every((row, i) => validInput(row, actions) && row.itemRef === pending[i]?.itemRef)
    && (!('prefills' in v) || !pending.length && Array.isArray(v.prefills) && v.prefills.every(p =>
      fields(p, 'source', 'input') && validText(p.source) && validInput(p.input, actions) && !p.input.itemRef))
}

function values(v: unknown) {
  return Array.isArray(v) && v.every(row => fields(row, 'name', 'value', 'unit', 'origin') && validText(row.name)
    && validText(row.value) && optional(row.unit, validText) && optional(row.origin, validText))
}

function changes(v: unknown, preview: boolean) {
  return Array.isArray(v) && v.every(row => fields(row, 'name', 'before', 'after', 'atSubmission', 'unit')
    && validText(row.name) && optional(row.unit, validText) && optional(row.before, nullableText)
    && ('atSubmission' in row ? preview && row.atSubmission === true && !('after' in row) : nullableText(row.after)))
}

function proposal(v: unknown, active: Item, version: number): v is Proposal {
  return fields(v, 'itemRef', 'proposalId', 'proposalVersion', 'expiresAt', 'action', 'effect', 'target',
    'parameters', 'changes', 'conditions', 'evidenceRefs') && v.itemRef === active.itemRef && identifier(v.proposalId)
    && (!active.proposalId || v.proposalId === active.proposalId) && position(v.proposalVersion) && v.proposalVersion === version
    && instant(v.expiresAt) && (!active.confirmationExpiresAt || active.confirmationExpiresAt === v.expiresAt)
    && validText(v.action) && validText(v.effect) && validText(v.target) && values(v.parameters)
    && changes(v.changes, true) && texts(v.conditions) && refs(v.evidenceRefs) && v.evidenceRefs.length > 0
}

function item(v: unknown): v is Item {
  if (!fields(v, 'itemRef', 'state', 'message', 'action', 'effect', 'target', 'intentRef', 'proposalId', 'operationId',
    'appliedAt', 'confirmationExpiresAt', 'lastCheckedAt', 'checkState', 'conditions', 'parameters', 'parameterErrors',
    'changes', 'withheld', 'evidenceRefs') || !identifier(v.itemRef) || !states.some(s => v.state === s)) return false
  if (v.state === 'applied') {
    if (!instant(v.appliedAt) || !changes(v.changes, false)) return false
  } else if ('appliedAt' in v || 'changes' in v) return false
  return (v.state === 'invalid' || v.state === 'applied' ? validText(v.operationId) : !('operationId' in v))
    && (v.state === 'unknown' || v.state === 'submitting' ? identifier(v.intentRef) : optional(v.intentRef, identifier))
    && [v.message, v.target, v.effect, v.action].every(t => optional(t, validText))
    && optional(v.proposalId, identifier) && optional(v.confirmationExpiresAt, instant) && optional(v.lastCheckedAt, instant)
    && (!('checkState' in v) || checks.some(s => s === v.checkState))
    && optional(v.conditions, texts) && optional(v.withheld, texts) && optional(v.parameters, values)
    && optional(v.parameterErrors, values) && optional(v.evidenceRefs, refs)
}

export function validActionRef(v: unknown): v is ActionRef {
  return fields(v, 'sessionId', 'runId', 'readOnly', 'version', 'lastEventId', 'status')
    && validPosition(v) && v.readOnly === false && statuses.some(s => s === v.status)
}

export function isPending(item: Item) {
  return ['drafted', 'validated', 'confirmed', 'submitting', 'unknown'].includes(item.state)
}

/** 拒绝跨任务、不同阶段拼接和多张同时有效的确认卡。原件不可见时允许服务端撤下历史项。 */
export function validActionRun(v: unknown, id: string): v is ActionRun {
  if (!fields(v, 'ref', 'readOnly', 'writesEnabled', 'question', 'parentRunId', 'message', 'items', 'editor', 'proposal', 'endReason')
    || !validActionRef(v.ref) || v.ref.runId !== id || v.readOnly !== false || !boolean(v.writesEnabled)
    || !validText(v.question) || !optional(v.parentRunId, identifier) || !optional(v.message, validText)
    || !Array.isArray(v.items) || !v.items.every(item) || !unique(v.items.map(i => i.itemRef))) return false
  const { status, version } = v.ref
  const pending = v.items.filter(isPending)
  const active = pending[0]
  if (pending.slice(1).some(i => i.state !== 'drafted')
    || (status === 'ended') !== ('endReason' in v) || (status === 'waiting_input') !== ('editor' in v)
    || (status === 'waiting_confirmation') !== ('proposal' in v)) return false
  switch (status) {
    case 'ended': return !active && reasons.some(reason => reason === v.endReason)
    case 'waiting_input': return (!active || active.state === 'drafted') && editor(v.editor, pending)
    case 'waiting_confirmation': return active?.state === 'validated' && proposal(v.proposal, active, version)
    case 'running': return !active || active.state === 'drafted'
    case 'confirmed': return active?.state === 'confirmed' || (!!v.message && (!active || active.state === 'drafted'))
    case 'reconciling': return active?.state === 'unknown' || active?.state === 'submitting'
  }
}

/** 行动依据号只用于独立行动证据接口，来源变动时拒绝旧值、算式和原说明。 */
export function validActionEvidence(v: unknown, ref: string): v is Evidence | Removed {
  if (!fields(v, 'evidenceRef', 'items', 'formula', 'limitations') || v.evidenceRef !== ref
    || !Array.isArray(v.items) || !v.items.length || !v.items.every(i => identifier(i?.ref))
    || !unique(v.items.map(i => i.ref))) return false
  if (v.items[0].state !== 'verified') return !('formula' in v || 'limitations' in v)
    && v.items.every(i => fields(i, 'ref', 'state') && ['changed', 'unavailable', 'unverifiable'].some(s => i.state === s))
  return optional(v.formula, validText) && optional(v.limitations, texts)
    && v.items.every(i => fields(i, 'ref', 'state', 'label', 'values', 'observedAt', 'release', 'coverage')
      && i.state === 'verified' && validText(i.label) && values(i.values) && optional(i.observedAt, instant)
      && optional(i.release, validText) && optional(i.coverage, validText))
}
