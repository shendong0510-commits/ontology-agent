// 会话导航与临时搜索只读当前内存列表，名称和消息均不会写入浏览器存储。
import { useState } from 'react'
import { Boxes, Settings, Check, PanelLeft, Pin, PinOff, Search, SquarePen } from 'lucide-react'
import { Mark, Modal, Close } from '../../shared/ui'
import { scope } from '../../demo/records'
import type { Conversation } from '../../shared/model'

/** 演示与真实入口共用标志、收起按钮和点击范围。 */
export function RailBrand({ toggle }: { toggle: () => void }) {
  return <div className="brand"><Mark />Ontology Agent
    <button className="icon" title="收起侧栏" aria-label="收起侧栏" onClick={toggle}><PanelLeft size={17} /></button>
  </div>
}

export function Navigation({ sessions, active, openSession, create, toggle, search, settings, pin }: {
  sessions: Conversation[]; active: string; openSession: (id: string) => void; create: () => void
  toggle: () => void; search: () => void; settings: () => void; pin: (id: string) => void
}) {
  return <nav className="rail" aria-label="侧边导航">
    <RailBrand toggle={toggle} />
    <div className="nav-commands">
      <button onClick={create} aria-current={sessions.some(s => s.id === active) ? undefined : 'page'}><SquarePen size={17} />新建对话</button>
      <button onClick={search}><Search size={17} />搜索会话<kbd>Ctrl K</kbd></button>
    </div>
    <div className="history">
      {[true,false].map(pinned => {
        const group = sessions.filter(c => !!c.pinned === pinned)
        return group.length > 0 && <section key={String(pinned)}>
          <h3>{pinned ? '已置顶' : '最近会话'}</h3>
          {group.map(c => <div key={c.id} className={'thread' + (active === c.id ? ' current' : '')}>
            <button className="thread-name" aria-current={active === c.id ? 'page' : undefined} title={c.title} onClick={() => openSession(c.id)}>
              <span className="ell">{c.title}</span>{c.turns.at(-1)?.status === 'running' && <i className="pulse" aria-label="运行中" />}
            </button>
            <button className={'icon pin' + (pinned ? ' visible' : '')} title={pinned ? '取消置顶' : '置顶会话'} aria-label={(pinned ? '取消置顶 ' : '置顶 ') + c.title}
              onClick={() => pin(c.id)}>{pinned ? <><Pin className="pinned" size={14}/><PinOff className="unpinned" size={14}/></> : <Pin size={14} />}</button>
          </div>)}
        </section>
      })}
    </div>
    <div className="rail-foot">
      <button onClick={settings}><Settings size={17} />API 配置</button>
    </div>
  </nav>
}

/** 真实入口只传获准标题，不用占位名或历史正文做匹配。 */
export function SearchDialog({ sessions, openSession, close, titlesOnly = false }: {
  sessions: { id: string; title: string; pinned?: boolean; turns?: Conversation['turns'] }[]
  openSession: (id: string) => void; close: () => void; titlesOnly?: boolean
}) {
  const [query,setQuery] = useState('')
  const hint = titlesOnly ? '搜索最近会话标题' : '搜索会话标题或问题'
  const matches = sessions.filter(c => (titlesOnly ? c.title : [c.title,...(c.turns ?? []).map(t => t.question)].join(' '))
    .toLowerCase().includes(query.toLowerCase().trim()))
  return <Modal label="搜索会话" onClose={close} styleName="search-dialog">
    <header className="dialog-title"><Search size={18} /><input autoComplete="off" value={query} placeholder={hint} aria-label={hint}
      onChange={e => setQuery(e.target.value)} onKeyDown={e => {
        if (e.key === 'Enter' && !e.nativeEvent.isComposing && e.keyCode !== 229 && matches.length) openSession(matches[0].id)
      }} /><Close onClick={close} /></header>
    <div className="search-list">
      {matches.map(c => <button key={c.id} className="opt" onClick={() => openSession(c.id)}>
        <span className="ell">{c.title}</span>{c.pinned && <Pin size={14} />}</button>)}
      {!matches.length && <p>没有符合条件的会话，试试其他关键词。</p>}
    </div>
  </Modal>
}

export function ScopeDialog({ close }: { close: () => void }) {
  return <Modal label="本体与数据范围" onClose={close} styleName="scope-dialog">
    <header className="dialog-title"><h2>本体与数据范围</h2><Close onClick={close} /></header>
    <div className="scope-info">
      <strong><Boxes size={19} />{scope.ontology}本体<Check size={17} /></strong>
      <dl>
        <div><dt>可见工厂</dt><dd>{scope.plant}</dd></div>
        <div><dt>观察时点</dt><dd>{scope.asOf}</dd></div>
        <div><dt>业务时区</dt><dd>{scope.zone}</dd></div>
        <div><dt>访问方式</dt><dd>只读演示</dd></div>
      </dl>
      <p>当前展示本地样例。每条依据随原记录显示数据时间，库存等来源可能早于观察时点。</p>
    </div>
  </Modal>
}
