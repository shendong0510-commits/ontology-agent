// 桌面行动任务只依赖本页最新授权快照。刷新与网络恢复不重演意图，操作和查看依据分别核权。
import { useLayoutEffect, useRef, useState } from 'react'
import { CornerUpLeft, Menu, PanelLeft, RefreshCw, SquarePen } from 'lucide-react'
import { Confirmation, ItemDetails, ItemTitle, Results, stateLabel, type Trace } from '../features/decisions/ActionCards'
import { ActionEditor } from '../features/decisions/ActionEditor'
import { isPending, type ActionRef, type ActionRun, type Evidence } from '../features/decisions/contract'
import { actionId, actionSession, inFlight, type Command } from '../features/decisions/session'
import { EvidenceFrame } from '../features/evidence/EvidencePanel'
import { EvidenceSources } from '../features/evidence/RunEvidence'
import { maxChecks, scheduleCheck } from '../features/runs/read'
import { Mark, Modal, useNarrow } from '../shared/ui'

const failures = {
  missing: '当前任务不存在或已不可见。', denied: '当前访问已失效，请重新打开入口。',
  invalid: '无法核实本次行动内容，请刷新任务。', unknown: '暂时无法核实行动，请恢复连接后刷新任务。',
  conflict: '任务已变化，请刷新核对。', paused: '已暂停新写入。仍可查看和查证原操作。',
}
const stages = {
  running: '正在核对本项输入和依据…', waiting_input: '核对行动和输入', waiting_confirmation: '请核对后确认',
  confirmed: '已确认，等待提交', reconciling: '核对提交结果', ended: '行动已结束',
}
const outcome = { failed: '任务已停止', expired: '确认已过期', completed: '本次行动已处理完毕', cancelled: '已取消未发送项' }

type View = {
  run?: ActionRun; notice?: string; checks?: number; busy?: boolean
  selected?: { ref: string; number: number; data?: Evidence; issue?: string }
}

/** 本地只负责到期禁用。平台是否接收过操作、凭据是否失效，均以服务端查证结果为准。 */
function useExpired(expiresAt?: string) {
  const [elapsed, setElapsed] = useState<string>()
  useLayoutEffect(() => {
    if (!expiresAt) return
    const deadline = Date.parse(expiresAt)
    let timer: ReturnType<typeof setTimeout>
    function check() {
      const remaining = deadline - Date.now()
      if (remaining > 0) timer = setTimeout(check, Math.min(remaining, 2 ** 31 - 1))
      else setElapsed(expiresAt)
    }
    check()
    return () => clearTimeout(timer)
  }, [expiresAt])
  return !!expiresAt && (expiresAt === elapsed || Date.now() >= Date.parse(expiresAt))
}

function ActionEvidence({ selected, close }: { selected: NonNullable<View['selected']>; close: () => void }) {
  const content = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => { content.current?.focus({ preventScroll: true }) }, [selected.ref])
  return <EvidenceFrame number={selected.number} close={close}>
    <div key={selected.ref} ref={content} className="evidence-scroll run-evidence" tabIndex={-1}
      role="region" aria-live="polite" aria-label={'核查依据 ' + selected.number}>
      {selected.data ? <>
        <div className="evidence-top"><h3>本项核查依据</h3></div>
        <EvidenceSources {...selected.data} />
      </> : <p>{selected.issue ?? '正在核实本项依据…'}</p>}
    </div>
  </EvidenceFrame>
}

/** 路由按任务号重建会话。离开、撤权或任务切换后不再接受上一会话的响应。 */
export function ActionView({ id, receipt, denied, start }: {
  id: string; receipt?: ActionRef; denied: () => void; start: () => void
}) {
  const [session] = useState(() => actionSession(id, receipt))
  const [view, show] = useState<View>({})
  const [nav, setNav] = useState(false)
  const [hidden, setHidden] = useState(false)
  const small = useNarrow('(max-width: 820px)')
  const compact = useNarrow('(max-width: 1120px)')
  const trigger = useRef<HTMLButtonElement | null>(null)
  const refresh = useRef<HTMLButtonElement>(null)
  const current = useRef<HTMLElement>(null)
  const focusNext = useRef(false)
  const { run, selected, notice, busy, checks = 0 } = view
  const expired = useExpired(run?.proposal?.expiresAt)
  const pending = session.pending
  const locked = !!busy || !!pending
  const active = run?.items.find(isPending)
  const index = active ? run!.items.indexOf(active) : -1
  const retired = !!run?.proposal && session.retired === run.proposal.proposalId
  const refs = [...new Set(run?.items.flatMap(i =>
    i.state === 'validated' ? run.proposal?.evidenceRefs ?? [] : i.evidenceRefs ?? []))]
  const trace: Trace = { refs, selected: selected?.ref, inspect }

  function revoke() {
    session.clear()
    trigger.current = null
    show({})
    denied()
  }

  async function reload(message = '', attempt = 0) {
    if (session.posting || actionId(location) !== id) return
    trigger.current = null
    // 手动刷新立即撤下旧内容，短轮询仅在原进度上等待下一份完整快照。
    show(old => ({ run: attempt ? old.run : undefined, busy: true, checks: attempt }))
    const result = await session.snapshot()
    if (!result || actionId(location) !== id) return
    if (result === 'denied' || result === 'missing') return revoke()
    if (typeof result === 'string') {
      show({ notice: failures[result] })
      return
    }
    show({ run: result, notice: message, checks: attempt })
  }

  async function send(command: Command | 'receipt') {
    if (!run || busy || session.posting || actionId(location) !== id) return
    trigger.current = null
    const response = session.submit(run, command)
    if (!session.posting) return
    show({ run, busy: true, notice: '正在核对请求…' })
    const result = await response
    if (!result || actionId(location) !== id) return
    if (result === 'denied' || result === 'missing') return revoke()
    if (result === 'invalid') {
      show({ run, notice: '请求没有通过校验，请核对输入内容、字段类型和所选对象。' })
      return
    }
    // 命令已受理、版本冲突或回包丢失都先查原任务。未核对状态前不提供新的提交入口。
    focusNext.current = true
    const message = result === 'paused' ? failures.paused
      : result === 'conflict' ? '任务或确认资格已变化，请按最新内容核对。'
      : result === 'unknown' ? '未收到有效回执，已重新读取原任务。'
      : typeof command === 'object' && command.mode === 'select' ? '已更新可选对象，请核对输入。' : ''
    void reload(message)
  }

  useLayoutEffect(() => {
    let disposed = false
    queueMicrotask(() => { if (!disposed) void reload() })
    const online = () => { if (!session.posting) void reload() }
    window.addEventListener('online', online)
    return () => {
      disposed = true
      session.clear()
      window.removeEventListener('online', online)
    }
  }, [session])

  useLayoutEffect(() => {
    if (!run || busy) return
    if (focusNext.current) {
      focusNext.current = false
      current.current?.focus()
    }
    if (inFlight(run) && !selected) return scheduleCheck(checks, attempt => void reload('', attempt))
  }, [run, checks, busy, selected])

  function close() {
    session.close()
    show(old => ({ ...old, selected: undefined }))
    const button = trigger.current
    trigger.current = null
    // 窄桌面对话框关闭后再回焦，若原记录已折叠则回到本项标题。
    requestAnimationFrame(() => {
      const folded = button?.closest('details:not([open])')
      const target = folded?.querySelector('summary') ?? button
      target?.focus({ preventScroll: true })
    })
  }

  async function inspect(ref: string, button: HTMLButtonElement) {
    if (!run || busy || actionId(location) !== id) return
    trigger.current = button
    const entry = { ref, number: refs.indexOf(ref) + 1 }
    show({ ...view, selected: entry })
    const result = await session.evidence(run, ref)
    if (!result || actionId(location) !== id) return
    if (result === 'denied') return revoke()
    if (result === 'unknown') {
      show({ ...view, selected: { ...entry, issue: '依据加载失败，请稍后重试。' } })
    } else if (typeof result !== 'string') {
      show({ ...view, selected: { ...entry, data: result } })
    } else {
      // 当前卡片依赖这组依据，撤下原件时也收回可确认内容，不能只关侧栏后仍保留按钮。
      trigger.current = null
      show({ notice: '本项依据已变化或无法复核，相关内容已收起。请刷新任务。' })
      requestAnimationFrame(() => refresh.current?.focus())
    }
  }

  // 入口还接受可选的改问原文，不能把点击事件作为待改写的问题传回。
  const newQuestion = <button className="control" onClick={() => start()}><SquarePen size={17} />新问题</button>
  const rail = <nav className="rail" aria-label="任务导航">
    <div className="brand"><Mark />Ontology Agent
      <button className="icon" aria-label="收起侧栏" onClick={() => small ? setNav(false) : setHidden(true)}>
        <PanelLeft size={17} />
      </button>
    </div>
    <div className="nav-commands">
      {newQuestion}
      {run?.parentRunId && <button className="control" onClick={() => { location.hash = 'run=' + run.parentRunId }}>
        <CornerUpLeft size={17} />返回原回答
      </button>}
    </div>
    {!!run?.items.length && <div className="history">
      <h3>本次行动</h3>
      {run.items.map((item, i) => <div className={'thread' + (item === active ? ' current' : '')} key={item.itemRef}>
        <button className="thread-name" onClick={() => {
          const target = document.getElementById('item-' + item.itemRef)
          setNav(false)
          requestAnimationFrame(() => {
            const details = target?.querySelector(':scope > details')
            if (details instanceof HTMLDetailsElement) details.open = true
            target?.focus()
          })
        }}><span className="ell">第 {i + 1} 笔 · {stateLabel[item.state]}</span></button>
      </div>)}
    </div>}
  </nav>
  const panel = selected && <ActionEvidence selected={selected} close={close} />
  const confirmReceipt = pending === 'confirm'
  const disabledReceipt = confirmReceipt && (expired || !run?.writesEnabled)
  return <div className="shell" onKeyDown={e => {
    if (!compact && selected && e.key === 'Escape') close()
  }}>
    {!small && !hidden && rail}
    <main>
      <header className="topbar">
        {(small || hidden) && <button className="icon" aria-label="打开侧栏"
          onClick={() => small ? setNav(true) : setHidden(false)}>{small ? <Menu size={19} /> : <PanelLeft size={17} />}</button>}
        {(small || hidden) && newQuestion}
        <h1>行动核对</h1>
        <button className="control" ref={refresh} disabled={busy} onClick={() => void reload()}>
          <RefreshCw size={15} />刷新任务
        </button>
      </header>
      <div className="scroll-area">
        <div className="reading turn run-content action-run" onToggle={e => {
          const node = e.target
          if (node instanceof HTMLDetailsElement && !node.open && node.contains(trigger.current)) close()
        }}>
          {run && <p className="user-message">{run.question}</p>}
          <div role="status">
            {notice && <p className="process">{notice}</p>}
            {!run && !notice && <p className="process">正在读取行动任务…</p>}
            {run?.message && <p className="action-condition">{run.message}</p>}
            {run && !run.writesEnabled && !run.message && !notice && !run.endReason &&
              <p className="process">当前不能发起新写入。已有结果仍可查看和查证。</p>}
            {checks >= maxChecks && run && inFlight(run) && <p>自动刷新已暂停。请刷新任务查看进度。</p>}
          </div>
          {run && <>
            <Results items={run.items} locked={locked} send={send} trace={trace} />
            <section ref={current} className="action-current" id={active && 'item-' + active.itemRef} tabIndex={-1}>
              <p className="process" role="status">
                {active && run.items.length > 1 && '第 ' + (index + 1) + ' 笔，共 ' + run.items.length + ' 笔　'}
                {run.endReason ? outcome[run.endReason] : stages[run.ref.status]}
              </p>
              {active && !run.proposal && <>
                {!run.editor && <h2><ItemTitle item={active} /></h2>}
                <ItemDetails item={active} trace={trace} locked={locked} send={send} />
              </>}
              {run.editor && <ActionEditor key={run.ref.version} editor={run.editor}
                disabled={locked || !run.writesEnabled} send={send} />}
              {retired && run.writesEnabled && <p className="process">原确认资格已失效，请修改后重新预检。</p>}
              {run.proposal && <Confirmation proposal={run.proposal} enabled={run.writesEnabled && !retired}
                expired={expired} locked={locked} trace={trace} send={send} />}
              {pending && !busy && <div className="action-receipt">
                <p>尚未确认上次请求是否已受理。可先刷新查看进度。
                  {confirmReceipt ? '重新确认可能会提交这项行动。' : '查证会重发上次请求。'}
                </p>
                <button className="primary" disabled={disabledReceipt} onClick={() => void send('receipt')}>
                  {confirmReceipt ? '重新确认提交' : '查证提交结果'}
                </button>
              </div>}
              {!locked && !run.endReason && run.ref.status !== 'reconciling' &&
                <button className="control cancel-action" onClick={() => void send('cancel')}>
                  {run.items.length > 1 ? '取消剩余项' : '取消本次行动'}
                </button>}
            </section>
            {index >= 0 && run.items.slice(index + 1).map((item, i) => item.state === 'drafted' &&
              <section tabIndex={-1} className="action-queued" id={'item-' + item.itemRef} key={item.itemRef}>
                第 {index + i + 2} 笔　等待前一笔结束
              </section>)}
          </>}
        </div>
      </div>
    </main>
    {panel && (compact ? <Modal label="证据追溯" styleName="side-modal" onClose={close}>{panel}</Modal> : panel)}
    {small && nav && <Modal label="任务导航" styleName="nav-modal" onClose={() => setNav(false)}>{rail}</Modal>}
  </div>
}
