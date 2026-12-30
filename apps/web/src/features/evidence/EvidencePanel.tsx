// 按所选结论展示来源。切换数字时同步替换公式、限制和记录，避免继续看上一项的依据。
import type { ReactNode } from 'react'
import { ChevronRight, FileText, Link2 } from 'lucide-react'
import { scope } from '../../demo/records'
import { Close } from '../../shared/ui'
import { evidenceFor, type FocusedEvidence, type Turn } from '../../shared/model'

/** 两种只读视图共用追溯栏和返回操作，各自提供已核准的内容。 */
export function EvidenceFrame({ number, close, children }: { number: number; close: () => void; children: ReactNode }) {
  return <aside className="evidence" aria-label="证据详情">
    <header className="dialog-title"><h2>{number > 0 && <span className="source-number">{number}</span>}证据追溯</h2><Close label="关闭证据" onClick={close} /></header>
    {children}
  </aside>
}

/** 打开期间也按当前轮次重取可见依据。引用失效时清除旧记录，只保留退出入口。 */
export function EvidencePanel({ turns, selected, change, close }: {
  turns: Turn[]; selected: FocusedEvidence; change: (ref: string) => void; close: () => void
}) {
  const { item, number = 0, related = [] } = evidenceFor(turns, selected) ?? {}
  return <EvidenceFrame number={number} close={close}>
    {item ? <div className="evidence-scroll" key={selected.turnId + ':' + selected.ref}>
      <div className="evidence-top" aria-live="polite">
        <h3>{item.label}<strong>{item.value}</strong></h3>
        <p>截至 {item.asOf ?? scope.asOf} · {scope.zone}</p>
      </div>
      {item.formula && <div className="equation">{item.formula}</div>}
      <p className="rule">{item.rule}</p>
      <section className="source-block">
        <h4>来源记录 <span>{item.records.length}</span></h4>
        {item.records.map(r => <details key={r.id} className="record" open={item.records.length === 1}>
          <summary>
            <FileText size={16} />
            <span>{r.title}<small>{r.id}</small></span><b>{r.value}</b><ChevronRight size={15} />
          </summary>
          <dl>{r.details.map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>
        </details>)}
      </section>
      {item.limit && <div className="evidence-limit">{item.limit}</div>}
      {related.length > 0 && <section className="related">
        <h4>关联结论</h4>
        {related.map(({key, label, value}) => <button key={key} onClick={() => change(key)}>
          <Link2 size={15} />{label}<b>{value}</b><ChevronRight size={15} />
        </button>)}
      </section>}
    </div> : <div className="evidence-scroll" role="status">这项依据当前不可用。</div>}
  </EvidenceFrame>
}
