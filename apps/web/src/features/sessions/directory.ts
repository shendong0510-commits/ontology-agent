// 受信宿主只给最近窗口和公开的模型组合。标题用于查找，进入具体任务还需重新读取快照。
import { instant } from '../runs/displayTime.ts'
import {
  fields, get, identifier, unique, validPosition, validProfile, validSource, workspaceLabel,
  type Profile, type QuestionText, type RunRef, type SourceRun,
} from '../runs/read.ts'

export type Session = { sessionId: string; latestRunId: string; updatedAt: string; title?: string }
export type Turn = RunRef & SourceRun & { readOnly: true; title?: string }
export type Menu = { ontologyLabel?: string; profiles?: Profile[]; defaultProfileId?: string }
export type Directory = { items: Session[]; workspace?: Menu }

/** 只有宿主明确声明兼容版本才读取列表，构建开关和地址在入口另外核对。 */
export function hasSessions(page: Document) {
  const tags = page.head.querySelectorAll('meta[name="oa-sessions"]')
  return tags.length === 1 && tags[0].getAttribute('content') === 'workspace-sessions-v1'
}

function validMenu(v: unknown): v is Menu {
  if (!fields(v, 'ontologyLabel', 'profiles', 'defaultProfileId')
    || ('ontologyLabel' in v && !workspaceLabel(v.ontologyLabel))) return false
  if (!('profiles' in v)) return !('defaultProfileId' in v)
  const list = v.profiles
  return Array.isArray(list) && list.every(validProfile) && identifier(v.defaultProfileId)
    && list.some(p => p.profileId === v.defaultProfileId) && unique(list.map(p => p.profileId))
    && unique(list.map(p => JSON.stringify([p.model, p.effort])))
}

function validDirectory(v: unknown): v is Directory {
  return fields(v, 'items', 'workspace') && (!('workspace' in v) || validMenu(v.workspace))
    && Array.isArray(v.items) && v.items.length <= 30
    && v.items.every(s => fields(s, 'sessionId', 'latestRunId', 'updatedAt', 'title')
      && identifier(s.sessionId) && identifier(s.latestRunId) && instant(s.updatedAt)
      && (!('title' in s) || workspaceLabel(s.title)))
    && unique(v.items.map(s => s.sessionId)) && unique(v.items.map(s => s.latestRunId))
}

function validTurns(v: unknown, sessionId: string): v is { items: Turn[] } {
  return fields(v, 'items') && Array.isArray(v.items) && v.items.length > 0 && v.items.length <= 30
    && v.items.every(t => fields(t, 'sessionId', 'runId', 'version', 'lastEventId', 'status',
      'readOnly', 'title', 'parentRunId', 'profile')
      && t.sessionId === sessionId && t.readOnly === true && validPosition(t) && !!t.version && !!t.lastEventId
      && (t.status === 'running' || t.status === 'waiting_input' || t.status === 'ended')
      && validSource(t) && (!('title' in t) || workspaceLabel(t.title)))
    && unique(v.items.map(t => t.runId))
}

export function recentSessions(signal: AbortSignal) {
  return get('/api/v1/sessions', signal, validDirectory)
}

export function sessionTurns(sessionId: string, signal: AbortSignal) {
  if (!identifier(sessionId)) throw new Error('会话编号无效')
  return get('/api/v1/sessions/' + sessionId + '/runs', signal, v => validTurns(v, sessionId))
}

/** 换页、重取或卸载时中止读取。即使传输仍返回旧响应，也不能更新标题或触发新页面失权。 */
export function loadCurrent<T>(load: (signal: AbortSignal) => Promise<T>, apply: (result: T) => void, page = location) {
  const { href } = page
  const request = new AbortController()
  const current = () => !request.signal.aborted && page.href === href
  queueMicrotask(async () => {
    if (!current()) return
    const result = await load(request.signal)
    if (current()) apply(result)
  })
  return () => request.abort()
}

/** 明确选过的标识不受目录失败或默认项变化影响。找不到时留给用户重新选择。 */
export function chosenProfile(menu?: Menu, selected?: string) {
  return menu?.profiles?.find(p => p.profileId === (selected ?? menu.defaultProfileId))
}

/** 只拼本次结果。当前快照撤下问题时，迟到的标题不能经搜索或左栏重现。 */
export function visibleHistory(list?: Directory | null, turns?: Turn[] | null,
  run?: RunRef & QuestionText | null, selected?: string) {
  const menu = list?.workspace
  const profile = chosenProfile(menu, selected)
  const withdrawn = run && !run.question && run.runId
  return {
    menu, profile, unavailable: !!selected && !profile,
    recent: list?.items.map(s => s.latestRunId === withdrawn ? { ...s, title: undefined } : s),
    turns: turns?.map(t => t.runId === withdrawn ? { ...t, title: undefined } : t),
  }
}

/** 切换模型优先保留同档，随后选该模型的部署默认或首个可用档。 */
export function forModel(profiles: Profile[], model: string, effort: string, defaultId?: string) {
  const choices = profiles.filter(p => p.model === model)
  return choices.find(p => p.effort === effort) ?? choices.find(p => p.profileId === defaultId) ?? choices[0]
}

/** 任务可能在最近窗口之外。当前快照核定父任务，完整的最近窗口核对是否已有在途轮次。 */
export function continuation(run: RunRef & { endReason?: string }, turns?: Turn[]) {
  if (!turns || run.status !== 'ended') return
  const busy = turns.find(t => t.status !== 'ended')
  if (busy) return busy.runId === run.runId ? undefined : { busy }
  if (run.endReason === 'delivered') return { parent: { sessionId: run.sessionId, runId: run.runId } }
}
