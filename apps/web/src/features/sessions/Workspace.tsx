// 工作台切换任务时只保留侧栏偏好和用户明确选择的公开标识。每次进入都重新取获准的标题和轮次。
import { useLayoutEffect, useState, type ReactNode } from 'react'
import { Menu, PanelLeft, Search, SquarePen } from 'lucide-react'
import { Modal, useNarrow } from '../../shared/ui'
import type { goalLinks } from '../runs/progress'
import type { AccessFailure, QuestionText, RunRef } from '../runs/read'
import { RailBrand, SearchDialog } from './Navigation'
import { loadCurrent, recentSessions, sessionTurns, visibleHistory, type Directory, type Session, type Turn } from './directory'

export type Entry = { label: string; open: (revise?: string) => void; canRevise: boolean }
export type Desktop = {
  open: (item: Pick<Session, 'sessionId' | 'latestRunId'> | Turn) => void
  selected?: string; choose: (id?: string) => void
  hidden: boolean; hide: (value: boolean) => void
}

/** 这两项仅在同一页的合法只读入口间延续。离开工作台或失权时随组件卸载。 */
export function Workspace({ open, children }: {
  open: Desktop['open']; children: (desktop: Desktop) => ReactNode
}) {
  const [selected, choose] = useState<string>()
  const [hidden, hide] = useState(false)
  return children({ open, selected, choose, hidden, hide })
}

/** 首问直接取目录。任务只在获准快照的会话和状态改变时更新，进度轮询不连带取列表。 */
export function useHistory(desktop: Desktop | undefined, denied: (reason?: AccessFailure) => void,
  run?: RunRef & QuestionText | null) {
  const [list, setList] = useState<Directory | null>()
  const [turns, setTurns] = useState<Turn[] | null>()
  const [attempt, retry] = useState(0)
  const [refresh, renew] = useState(0)
  const enabled = !!desktop && run !== null
  const sessionId = run?.sessionId
  useLayoutEffect(() => {
    setList(undefined)
    if (!enabled) return
    return loadCurrent(recentSessions, result => {
      if (result === 'denied') return denied()
      setList(typeof result === 'string' ? null : result)
    })
  }, [enabled, sessionId, run?.status, denied, attempt, refresh])
  // 单独重试目录不卸载续问框，不丢掉用户已写好的草稿。
  useLayoutEffect(() => {
    setTurns(undefined)
    if (!enabled || !sessionId) return
    return loadCurrent(signal => sessionTurns(sessionId, signal), result => {
      if (result === 'denied' || result === 'missing') return denied(result)
      setTurns(typeof result === 'string' ? null : result.items)
    })
  }, [enabled, sessionId, run?.status, denied, refresh])
  if (!desktop) return
  return {
    ...desktop, ...visibleHistory(list, turns, run, desktop.selected),
    failed: list === null, turnsFailed: turns === null, loading: list === undefined,
    retry: () => retry(n => n + 1),
    // 快照版本、事件位置和状态都不变时，手动刷新仍须撤掉旧目录并重新取授权。
    refresh: () => { setList(undefined); setTurns(undefined); renew(n => n + 1) },
  }
}

export type History = ReturnType<typeof useHistory>

/** 最近会话与当前会话的不同轮次各有入口。只读单任务构建仍用原目标导航。 */
export function ConversationFrame({ history, entry, run, goals, locked, welcome, tools, children, evidence, close }: {
  history?: History; entry?: Entry; run?: RunRef & QuestionText; goals?: ReturnType<typeof goalLinks>
  locked: boolean; welcome?: boolean; tools?: ReactNode; children: ReactNode; evidence?: ReactNode; close?: () => void
}) {
  const [overlay, setOverlay] = useState<'nav' | 'search'>()
  const [localHidden, hideLocal] = useState(false)
  const small = useNarrow('(max-width: 820px)')
  const compact = useNarrow('(max-width: 1120px)')
  const hidden = history?.hidden ?? localHidden
  const hide = history?.hide ?? hideLocal
  const collapsed = small || hidden
  const recent = history?.recent
  const expanded = history?.turns && history.turns.length > 1 ? history.turns : undefined
  // 展开过的会话只在本会话中高亮当前轮，搜索仍覆盖完整的获准最近列表。
  const others = expanded ? recent?.filter(s => s.sessionId !== run?.sessionId) : recent
  const canSearch = !!recent && !locked
  const dismiss = () => setOverlay(undefined)
  useLayoutEffect(() => {
    if (!history) return
    function shortcut(e: KeyboardEvent) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k' && !e.isComposing) {
        e.preventDefault()
        if (canSearch && !document.querySelector('dialog[open]')) setOverlay('search')
      }
    }
    document.addEventListener('keydown', shortcut)
    return () => document.removeEventListener('keydown', shortcut)
  }, [!!history, canSearch])
  useLayoutEffect(() => { if (!canSearch && overlay === 'search') dismiss() }, [canSearch, overlay])
  const start = entry && <button className="control" disabled={locked}
    onClick={() => { dismiss(); entry.open() }}><SquarePen size={17} />{entry.label}</button>
  const search = history && <button disabled={!canSearch} onClick={() => setOverlay('search')}>
    <Search size={17} />搜索会话<kbd>Ctrl K</kbd>
  </button>
  function thread(item: Session | Turn) {
    const turn = 'runId' in item
    const active = turn ? item.runId === run?.runId : item.sessionId === run?.sessionId
    const title = item.title ?? (turn ? '只读任务' : '未命名会话')
    return <div key={turn ? item.runId : item.sessionId} className={'thread' + (active ? ' current' : '')}>
      <button className="thread-name" aria-current={active ? 'page' : undefined}
        title={title} disabled={locked} onClick={() => history?.open(item)}>
        <span className="ell">{title}</span>
        {turn && item.status !== 'ended' && <small>{item.status === 'running' ? '运行中' : '待答复'}</small>}
      </button>
    </div>
  }
  const rail = <nav className="rail" aria-label="任务导航">
    <RailBrand toggle={() => small ? dismiss() : hide(true)} />
    {start && <div className="nav-commands">{start}{search}</div>}
    <div className="history">
      {expanded && <section>
        <h3>本会话</h3>{expanded.map(thread)}
      </section>}
      {!!goals?.length && (!history || goals.length > 1) && <section>
        <h3>当前任务</h3>
        {goals.map(g => <div key={g.goalId} className="thread">
          <button className="thread-name" title={g.heading} onClick={() => {
            const target = document.getElementById(g.target)
            dismiss()
            requestAnimationFrame(() => target?.focus())
          }}><span className="ell">{g.heading}</span></button>
        </div>)}
      </section>}
      {history && (!expanded || others?.length !== 0) && <section>
        <h3>最近会话</h3>
        {others?.map(thread)}
        {!recent?.length && <p className="history-note">{history.failed ? '暂时无法读取最近会话。'
          : recent ? '暂无会话' : '正在读取…'}</p>}
        {history.failed && <button className="control" disabled={locked} onClick={history.retry}>重新读取</button>}
      </section>}
    </div>
  </nav>
  return <div className={'shell' + (evidence && !compact ? ' inspecting' : '')} onKeyDown={e => {
    if (!compact && evidence && e.key === 'Escape' && !overlay && !(e.target as Element).closest('dialog')) close?.()
  }}>
    {!collapsed && rail}
    <main className={welcome ? 'starting ask-start' : undefined}>
      <header className="topbar">
        {collapsed && <button className="icon" aria-label="打开侧栏" title="打开侧栏"
          onClick={() => small ? setOverlay('nav') : hide(false)}>{small ? <Menu size={19} /> : <PanelLeft size={17} />}</button>}
        {collapsed && start}
        {collapsed && history && <button className="icon" title="搜索会话" aria-label="搜索会话" disabled={!canSearch}
          onClick={() => setOverlay('search')}><Search size={17} /></button>}
        {!welcome && <h1 className="ell">{history && (run?.revisedQuestion ?? run?.question) || '只读任务'}</h1>}
        {tools}
      </header>
      {children}
    </main>
    {evidence && close && (compact ? <Modal label="证据追溯" styleName="side-modal" onClose={close}>
      {evidence}</Modal> : evidence)}
    {small && overlay === 'nav' && <Modal label="任务导航" styleName="nav-modal" onClose={dismiss}>{rail}</Modal>}
    {overlay === 'search' && history && recent && canSearch && <SearchDialog titlesOnly
      sessions={recent.flatMap(s => s.title ? [{ id: s.sessionId, title: s.title }] : [])} close={dismiss}
      openSession={id => { const item = recent.find(s => s.sessionId === id); if (item) history.open(item) }} />}
  </div>
}
