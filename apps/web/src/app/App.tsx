// 工作台把会话、当前证据和下一次提问的配置分开保存。所有状态仅在本页有效。
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Boxes, ChevronDown, Menu, PanelLeft, PanelRight, PanelRightClose } from 'lucide-react'
import { opening, scope } from '../demo/records'
import { EvidencePanel } from '../features/evidence/EvidencePanel'
import { Composer } from '../features/runs/Composer'
import { Reply } from '../features/runs/Reply'
import { blankSession, historyFor } from '../features/sessions/history'
import { Navigation, ScopeDialog, SearchDialog } from '../features/sessions/Navigation'
import { ApiSettings } from '../features/settings/ApiSettings'
import { select, preset, type Connection } from '../features/settings/connection'
import { citations, type Answer, type Conversation, type FocusedEvidence, type Turn } from '../shared/model'
import { Mark, Modal, useNarrow } from '../shared/ui'

type Overlay = 'api' | 'search' | 'nav' | 'scope' | null

export function App() {
  // 独立预览入口直接呈现新对话，默认入口仍展示一轮完整问答。
  const [sessions, setSessions] = useState(() => {
    const existing = opening()
    return new URLSearchParams(location.search).get('new') === '1' ? [blankSession(), ...existing] : existing
  })
  const [id, setId] = useState(sessions[0].id)
  const [connections, setConnections] = useState(preset)
  const [selected, choose] = useState(() => select(preset[0]))
  const [overlay, setOverlay] = useState<Overlay>(null)
  const [hidden, setHidden] = useState(false)
  const [focus, setFocus] = useState<FocusedEvidence | null>(null)
  const [notice, setNotice] = useState('')
  const timeline = useRef<HTMLDivElement>(null)
  const composer = useRef<HTMLDivElement>(null)
  const launchTop = useRef<number | null>(null)
  const returnTarget = useRef<HTMLElement | null>(null)
  const timers = useRef(new Map<string, number>())
  const small = useNarrow('(max-width: 820px)')
  const compact = useNarrow('(max-width: 1120px)')
  const session = sessions.find(c => c.id === id)!
  const latest = session.turns.at(-1)
  const empty = !latest
  const history = historyFor(sessions, id)
  const lastReport = session.turns.findLast(t => t.status === 'completed' && t.answer)
  const firstRef = lastReport?.answer && citations(lastReport.answer)[0]
  const sources = session.turns.flatMap(t => t.status === 'completed' && t.answer
    ? Object.values(t.answer.evidence).flatMap(e => e.records) : [])
  const uniqueSources = Array.from(new Map(sources.map(r => [r.id,r])).values())

  function update(key: string, change: (s: Conversation) => Conversation) {
    setSessions(previous => previous.map(s => s.id === key ? change(s) : s))
  }
  function openSession(key: string) {
    setFocus(null)
    setOverlay(null)
    setId(key)
  }
  function create() {
    if (empty && !session.draft?.trim()) {
      setOverlay(null)
      requestAnimationFrame(() => composer.current?.querySelector('textarea')?.focus())
      return
    }
    const next = blankSession()
    setSessions(prev => [next, ...prev.filter(s => s.turns.length || s.draft?.trim())])
    openSession(next.id)
  }
  function closeEvidence() {
    setFocus(null)
    const original = returnTarget.current
    requestAnimationFrame(() => original?.focus({ preventScroll: true }))
  }
  function inspect(turn: Turn, ref: string) {
    returnTarget.current = document.activeElement as HTMLElement
    setFocus({ turnId: turn.id, ref })
  }
  function save(item: Connection) {
    setConnections(prev => prev.some(c => c.id === item.id)
      ? prev.map(c => c.id === item.id ? item : c) : [...prev, item])
    choose(select(item, item.models.find(m => item.id === selected.connection.id && m.name === selected.model.name), selected.effort))
    setOverlay(null)
    setNotice('已切换至 ' + item.name + '，仅本页有效')
  }
  // 演示事件只推进创建它的那一轮。切换会话、停止或重播不能把迟到结果写到别的任务。
  // 标题可以省略首尾空白，问题保留原文，避免改变定位时引用的字符位置。
  function run(question: string, answer?: Answer, replay = false, title = question.trim()) {
    if (!question.trim() || latest?.status === 'running') return
    // 只有本次提交首问才记录原位。切换到已有会话、改草稿或换模型都不触发位移。
    if (empty && composer.current) launchTop.current = composer.current.getBoundingClientRect().top
    setFocus(null)
    const turn: Turn = {
      id: crypto.randomUUID(), question, answer, stage: 0, status: answer ? 'running' : 'offline',
      choice: { connection: selected.connection.name, model: selected.model.name, effort: selected.effort },
    }
    update(id, c => ({ ...c, title: c.turns.length ? c.title : title,
      turns: [...(replay ? c.turns.slice(0,-1) : c.turns), turn], draft: answer ? c.draft : '' }))
    if (!answer) return
    // 使用各步骤的演示时长，停止时只需撤销当前排队的事件。
    function schedule(stage: number, result: Answer) {
      const timer = window.setTimeout(() => {
        const done = stage + 1 === result.steps.length
        update(id, c => ({ ...c, turns: c.turns.map(t => t.id === turn.id && t.status === 'running'
          ? { ...t, stage: stage + 1, status: done ? 'completed' : 'running' } : t) }))
        if (done) timers.current.delete(turn.id)
        else schedule(stage + 1, result)
      }, result.steps[stage].durationMs)
      timers.current.set(turn.id, timer)
    }
    schedule(0, answer)
  }
  function stop() {
    if (!latest) return
    window.clearTimeout(timers.current.get(latest.id))
    timers.current.delete(latest.id)
    update(id, c => ({ ...c, turns: c.turns.map(t => t.id === latest.id ? { ...t, status: 'stopped' } : t) }))
  }
  useEffect(() => {
    const running = timers.current
    return () => { running.forEach(v => window.clearTimeout(v)); running.clear() }
  }, [])
  useEffect(() => {
    if (!notice) return
    const timeout = setTimeout(() => setNotice(''), 2600)
    return () => clearTimeout(timeout)
  }, [notice])
  useEffect(() => {
    function key(e: KeyboardEvent) {
      if (overlay) return
      if (e.key === 'Escape' && focus && !compact) closeEvidence()
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        if (compact) setFocus(null)
        setOverlay('search')
      }
    }
    document.addEventListener('keydown', key)
    return () => document.removeEventListener('keydown', key)
  }, [focus,overlay,compact])
  useLayoutEffect(() => {
    const area = timeline.current!
    const origin = launchTop.current
    if ((!latest || origin !== null) && matchMedia('(pointer: fine)').matches) {
      // 示例菜单提交后会消失，将焦点交还同一输入区，键盘可以直接继续提问。
      composer.current?.querySelector('textarea')?.focus({ preventScroll: true })
    }
    if (!latest) return
    launchTop.current = null
    if (origin !== null && composer.current && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
      // 用布局前后实际坐标移动同一个输入框，保留焦点，多行输入也不依赖假定高度。
      const delta = origin - composer.current.getBoundingClientRect().top
      composer.current.animate([{transform: 'translateY(' + delta + 'px)'}, {transform: 'none'}],
        {duration: 260, easing: 'cubic-bezier(.2,0,0,1)'})
    }
    // 看历史对话时从最后一轮的提问读起，点击依据不会把正文滚回顶部。
    const target = area.querySelector<HTMLElement>('.turn:last-child')
    if (session.turns.length === 1) area.scrollTop = 0
    else if (target) area.scrollTop += target.getBoundingClientRect().top - area.getBoundingClientRect().top - 26
  }, [id,latest?.id,latest?.status])

  const rail = <Navigation sessions={history} active={id} openSession={openSession} create={create}
    toggle={() => small ? setOverlay(null) : setHidden(true)} search={() => setOverlay('search')}
    settings={() => setOverlay('api')} pin={key => update(key,c => ({...c,pinned: !c.pinned}))} />
  const panel = focus && <EvidencePanel turns={session.turns} selected={focus}
    change={ref => setFocus({...focus,ref})} close={closeEvidence} />
  const togglePanel = focus ? closeEvidence : lastReport && firstRef ? () => inspect(lastReport, firstRef) : undefined
  const running = latest?.status === 'running'
  const offerExamples = !uniqueSources.length && !running
  return <div className={'shell' + (focus && !compact ? ' inspecting' : '')}>
    {!small && !hidden && rail}
    <main className={empty ? 'starting' : undefined}>
      <header className="topbar">
        {(small || hidden) && <button className="icon" aria-label="打开侧栏" onClick={() => small ? setOverlay('nav') : setHidden(false)}>
          {small ? <Menu size={19} /> : <PanelLeft size={18} />}</button>}
        {!empty && <h1 className="ell">{session.title}</h1>}
        {togglePanel && <button className="icon panel-switch" title={focus ? '关闭追溯侧栏' : '打开追溯侧栏'}
          aria-label={focus ? '关闭追溯侧栏' : '打开追溯侧栏'} aria-expanded={!!focus}
          onClick={togglePanel}>
          <span>证据</span>{focus ? <PanelRightClose size={17} /> : <PanelRight size={17} />}</button>}
      </header>
      <div className="scroll-area" hidden={empty} ref={timeline}>
        <div className="reading">
          {session.turns.map(t => <Reply key={t.id} turn={t} latest={t === latest} play={run} notice={setNotice}
            trace={{ active: focus?.turnId === t.id ? focus.ref : undefined, inspect: ref => inspect(t,ref) }} />)}
        </div>
      </div>
      {empty && <div className="welcome">
        <Mark welcome /><h1>想核对什么？</h1>
      </div>}
      <div className="compose-wrap" ref={composer}>
        <Composer draft={session.draft ?? ''} setDraft={draft => update(id,c => ({ ...c,draft }))}
          example={offerExamples ? e => run(e.question, e.answer, false, e.title) : undefined}
          sources={uniqueSources} connections={connections} selection={selected} choose={choose}
          settings={() => setOverlay('api')} running={running} stop={stop} send={() => run(session.draft ?? '')} />
        <div className="caption">
          <button onClick={() => setOverlay('scope')} title="查看本体与数据范围">
            <Boxes size={14} />{scope.ontology}<ChevronDown size={13} />
          </button>
          {offerExamples && <span className="demo-mode">只读演示</span>}
          <span className="as-of">观察时点 {scope.asOf}</span>
        </div>
      </div>
      <div role="status" className={notice ? 'toast' : 'sr-only'}>{notice || (running ? '核对中' : latest?.status === 'completed' ? '核对完成' : '')}</div>
    </main>
    {panel && (compact ? <Modal label="证据追溯" styleName="side-modal" onClose={closeEvidence}>{panel}</Modal> : panel)}
    {overlay === 'nav' && <Modal label="会话导航" styleName="nav-modal" onClose={() => setOverlay(null)}>{rail}</Modal>}
    {overlay === 'api' && <ApiSettings connections={connections} current={selected.connection} save={save} close={() => setOverlay(null)} />}
    {overlay === 'scope' && <ScopeDialog close={() => setOverlay(null)} />}
    {overlay === 'search' && <SearchDialog sessions={history} openSession={openSession} close={() => setOverlay(null)} />}
  </div>
}
