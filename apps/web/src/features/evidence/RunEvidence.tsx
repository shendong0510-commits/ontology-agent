// 只读回答与行动共用核验条目和开合方式，公式、单位与限制均来自本次已核实的详情。
import { ChevronRight, FileText } from 'lucide-react'
import { useId, useLayoutEffect, useRef, useState } from 'react'
import { displayTime, observationLabel } from '../runs/displayTime'
import type { Claim, VerifiedEvidence } from '../runs/read'
import type { EvidenceSource } from '../decisions/contract'
import { EvidenceFrame } from './EvidencePanel'
import { sourceHeadings, sourceMatches } from './distinctSources'
import { objectTemplate, platformObject } from './objectLinks'

/** 引用序号由正文传入。切换或再次请求时立即卸载原记录，包括已展开的字段。 */
export function RunEvidence({ claim, number, data, issue, rehearsal, close, prepare }: {
  claim: Claim; number: number; data?: VerifiedEvidence; issue?: string; rehearsal: boolean; close: () => void
  prepare?: (claimId: string) => void
}) {
  const content = useRef<HTMLDivElement>(null)
  // 换到对应的证据后，下一次 Tab 就能展开原文和来源，不必穿过所有其他结论。
  useLayoutEffect(() => { content.current?.focus({ preventScroll: true }) }, [claim.claimId])
  return <EvidenceFrame number={number} close={close}>
    <div className="evidence-scroll run-evidence" aria-live="polite" key={claim.claimId}
      ref={content} tabIndex={-1} role="region" aria-label={'依据 ' + number}>
      {!data ? <p>{issue ?? '正在核实依据…'}</p> : <>
        <div className="evidence-top">
          {claim.row && <h3>{displayTime(claim.row.subject)}</h3>}
          <details className="claim-original">
            <summary>结论全文<ChevronRight size={15} /></summary>
            <p>{displayTime(claim.text)}</p>
          </details>
          <p>{observationLabel(rehearsal)} {displayTime(claim.asOf)}（北京时间）</p>
          {prepare && claim.kind === 'fact' && <button className="control" onClick={() => prepare(claim.claimId)}>
            从本条准备行动
          </button>}
        </div>
        {data.lineage && <ol className="evidence-path" aria-label="本条依据的关联路径" tabIndex={0}>
          {data.lineage.map(({ label, refs, focus }, i) => <li key={refs[0]}>
            {i > 0 && <span aria-hidden="true">→</span>}
            <span className="path-step" aria-current={focus}>
              {displayTime(label)}{refs.length > 1 && ' ×' + refs.length}
            </span>
          </li>)}
        </ol>}
        <EvidenceSources {...data} template={objectTemplate()} searchable={data.items.length >= 8} />
      </>}
    </div>
  </EvidenceFrame>
}

/** 原生链接只接收已经匹配的完整网址。新平台独立认证，不附带本页地址。 */
function ObjectLink({ url, template }: { url: string; template: string }) {
  const href = platformObject(url, template)
  if (!href) return null
  return <a className="platform-link" href={href} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
    在平台查看 <span aria-hidden="true">↗</span>
  </a>
}

// 旧快照也要求非空 formula。只省略明确的原值占位说明，保留具体规则、算式和未决原因。
const originalOnly = new Set([
  '直接读取原值', '按筛选条件和实际关联核对原值。', '按唯一标识找到记录，直接读取所问属性。',
  '逐页核对后只有一笔符合全部条件，直接读取该记录的属性。', '按快照范围逐行核对原值和单位。',
  '只列明已核实的数值。', '只列已核实的原值。',
])

/** 只读断言的来源没有额外单位和版本。行动的观察时间不代表平台实际提交时间。 */
export function EvidenceSources({ items, formula, limitations, template, searchable }: {
  items: (EvidenceSource & { objectUrl?: string })[]; formula?: string; limitations?: string[]; template?: string
  searchable?: boolean
}) {
  const detailId = useId()
  const [query, search] = useState('')
  // 过滤时仍沿用整份详情的标题和位置，不能把第十笔重新编号为第一笔。
  const headings = sourceHeadings(items)
  const matches = [...items.entries()].filter(([, item]) => !searchable || sourceMatches(item, query))
  return <>
    {formula && !originalOnly.has(formula) && <div className="equation">{displayTime(formula)}</div>}
    <section className="source-block">
      {/* 除原始记录外还可能有规则判断、核算及独立查空，不能把条目数当作对象数。 */}
      <h4>核验条目 <span>{query.trim() && matches.length + ' / '}{items.length}</span></h4>
      {searchable && <input type="search" className="source-search" aria-label="查找来源或字段" placeholder="查找来源或字段"
        autoComplete="off" value={query} onChange={e => search(e.target.value)} onKeyDown={e => {
          if (e.key === 'Escape' && query && !e.nativeEvent.isComposing) {
            e.preventDefault()
            e.stopPropagation()
            search('')
          }
        }} />}
      {!matches.length && <p className="process">没有匹配的核验条目。</p>}
      {matches.map(([i, item]) => <details key={item.ref} className="record" open={matches.length === 1}>
        <summary aria-describedby={headings[i].detail && `${detailId}-${i}`}>
          {/* 同名来源也能按本次详情中的位置区分。序号只用于阅读，原件始终按引用定位。 */}
          {items.length === 1 ? <FileText size={16} />
            : <span className="record-position" aria-hidden="true">{i + 1}</span>}
          <span>
            <span className="sr-only">来源 {i + 1}，</span>{headings[i].label}
            {/* 标注仅作描述，保留原有的来源名称，避免重复朗读。 */}
            {headings[i].detail && <span className="record-detail" id={`${detailId}-${i}`} aria-hidden="true">
              {headings[i].detail}
            </span>}
          </span>
          <ChevronRight size={15} />
        </summary>
        {item.objectUrl && template && <ObjectLink url={item.objectUrl} template={template} />}
        {item.observedAt && <p>观察时点 {displayTime(item.observedAt)}（北京时间）</p>}
        {item.release && <p>发布版本 {item.release}</p>}
        {item.coverage && <p>{displayTime(item.coverage)}</p>}
        {!!item.values.length && <dl>{item.values.map((field, i) => <div key={i}>
          <dt>{field.name}</dt>
          <dd>{displayTime(field.value)}{field.unit && ' ' + field.unit}
            {field.origin && <small>来源　{displayTime(field.origin)}</small>}</dd>
        </div>)}</dl>}
        <details className="record-ref">
          <summary>引用编号<span className="sr-only">（来源 {i + 1}）</span><ChevronRight size={14} /></summary>
          <small>{item.ref}</small>
        </details>
      </details>)}
    </section>
    {limitations?.map((limit, i) => <p className="evidence-limit" key={i}>{displayTime(limit)}</p>)}
  </>
}
