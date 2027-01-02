// 在当前任务里先看各目标的直答和明细，再按脚注打开同一条结论的依据。
import { useRef, type FocusEvent, type MouseEvent } from 'react'
import { FloatingDelayGroup } from '@floating-ui/react'
import { ChevronRight } from 'lucide-react'
import { displayTime, observationLabel } from './displayTime'
import type { visibleRun } from './read'
import { resultLayout, type Citation } from './resultLayout'
import { RunCitation, type Trace } from './RunCitation'
import './runResults.css'

type Props = Pick<Trace, 'selected' | 'disabled' | 'inspect'> & {
  run: ReturnType<typeof visibleRun>; rehearsal: boolean; shared?: string; close: () => void
  prepare?: (claimId: string) => void
}
type Answer = ReturnType<typeof resultLayout>[number]

/** 在本轮正文中定位，键盘从目标处接着读，保留原有的脚注与来源编号。 */
function jumpTo(id: string) {
  const section = document.getElementById(id)
  section?.focus({ preventScroll: true })
  section?.scrollIntoView({ block: 'start' })
}

/** 固定首列后，普通单元格也沿用原按钮打开依据和接收回焦。拖选、独立操作及浮层不触发行点击。 */
function inspectRow({ currentTarget: row, target }: MouseEvent<HTMLTableRowElement>) {
  if (!(target instanceof Element) || !row.contains(target) || target.closest('button, a')) return
  const selection = window.getSelection()
  if (selection && !selection.isCollapsed && selection.containsNode(row, true)) return
  row.querySelector<HTMLButtonElement>('.row-claim')?.click()
}

/** 反向 Tab 时浏览器可能把首列下方也当成可见区域。只在聚焦独立按钮时为轮廓让出空间。 */
function revealControl({ currentTarget: scroll, target }: FocusEvent<HTMLDivElement>) {
  if (!target.matches('td button:focus-visible')) return
  const button = target.getBoundingClientRect()
  // 左边另有 16px 的横滚渐隐，不能压住按钮的焦点框。
  const left = scroll.querySelector('th')!.getBoundingClientRect().right + 16 + 4
  const right = scroll.getBoundingClientRect().right - 4
  if (button.left < left) scroll.scrollLeft += button.left - left
  else if (button.right > right) scroll.scrollLeft += button.right - right
}

/** 每行首列保留原生按钮。横线只表示该行没有提供此字段。 */
function FactTable({ table, trace, shared, prepare }: {
  table: Exclude<Answer['facts'][number], Citation>; trace: Trace; shared?: string; prepare?: Props['prepare']
}) {
  return <div className="fact-scroll" role="region" aria-label="明细表" tabIndex={0} onFocus={revealControl}>
    <table className="breakdown">
      <thead><tr><th scope="col">对象</th>
        {table.columns.map(name => <th scope="col" key={name}>{name}</th>)}
        {!shared && <th scope="col">{trace.label}</th>}
        {prepare && <th scope="col">行动</th>}
      </tr></thead>
      <tbody>{table.rows.map(({ entry, subject, values, notes }) =>
        <tr key={entry.claim.claimId} data-selected={trace.selected === entry.claim}
          onClick={trace.disabled ? undefined : inspectRow}>
          <th scope="row"><RunCitation entry={entry} trace={trace} variant="row">{displayTime(subject)}</RunCitation></th>
          {table.columns.map(name => {
            if (notes.has(name)) return <td key={name}>
              <button className="note-link" aria-label={displayTime(subject) + ' ' + name + ' 查看全文'}
                onClick={() => jumpTo('note-' + entry.number)}>查看全文</button>
            </td>
            const value = values.get(name)
            return <td key={name}>{value !== undefined ? displayTime(value) : <>
              <span aria-hidden="true">—</span><span className="sr-only">无</span>
            </>}</td>
          })}
          {!shared && <td>{displayTime(entry.claim.asOf)}</td>}
          {prepare && <td><button className="control row-prepare" aria-label={'从第 ' + entry.number + ' 条事实准备行动'}
            onClick={() => prepare(entry.claim.claimId)}>准备行动</button></td>}
        </tr>)}</tbody>
    </table>
  </div>
}

/** 长文始终可见。对象、时点与脚注仍属于原来那一行，重名对象也能按序号核对。 */
function FactNotes({ notes, trace, shared }: { notes: Answer['notes']; trace: Trace; shared?: string }) {
  return notes.map(({ entry, subject, notes }) =>
    <section className="fact-note" key={entry.claim.claimId} id={'note-' + entry.number} tabIndex={-1}>
      <h3><RunCitation entry={entry} trace={trace}>{displayTime(subject)}</RunCitation></h3>
      {!shared && <p className="process">{trace.label} {displayTime(entry.claim.asOf)}</p>}
      {[...notes].map(([name, value]) => <p key={name}><span>{name}</span>{displayTime(value)}</p>)}
    </section>)
}

/** 索引按原编号列出结论，来源记录数只使用服务端去重后的结果。 */
function SourceIndex({ answer: { sources, goal }, trace, shared, close }: {
  answer: Answer; trace: Trace; shared?: string; close: () => void
}) {
  if (!sources.length) return null
  return <details className="supporting source-index" onToggle={e => {
    // 一条结论在正文和索引都可打开。只在实际触发按钮被折叠时收起详情。
    if (!e.currentTarget.open && trace.selected && e.currentTarget.contains(trace.trigger.current)) {
      trace.trigger.current = null
      close()
    }
  }}>
    <summary>来源依据{goal.sourceCount !== undefined ? '（共 ' + goal.sourceCount + ' 条记录）' : ''}<ChevronRight size={15} /></summary>
    {sources.map(entry => {
      const { claimId, row, text, role, asOf } = entry.claim
      const title = row ? row.subject + ' · ' + row.fields[0].name + ' ' + row.fields[0].value : text
      return <div key={claimId}>
        <RunCitation entry={entry} trace={trace} variant="index">{displayTime(title)}</RunCitation>
        {!shared && goal.summary && role === 'supporting' && <p className="process">{trace.label} {displayTime(asOf)}</p>}
      </div>
    })}
  </details>
}

/** 旧快照没有摘要引用时按原文显示，各条结论仍独立可查。 */
export function RunResults({ run, rehearsal, shared, disabled, selected, inspect, close, prepare }: Props) {
  const trigger = useRef<HTMLButtonElement>(null)
  // 引导直接沿用本次获准的纯文本，不换算其中的时点，也不生成脚注。
  if (run.status === 'ended' && run.guide) return <p id="run-guide" tabIndex={-1} role="status">{run.guide.text}</p>
  const label = observationLabel(rehearsal)
  const trace = { label, disabled, selected, inspect, trigger }
  function sentence(entry: Citation, additional: Citation[] = []) {
    const text = displayTime(entry.claim.text)
    const refs = [entry, ...additional]
    return <div className="claim-line" key={entry.claim.claimId}>
      {refs.length > 1 && text}
      {refs.map(ref => <RunCitation key={ref.claim.claimId} entry={ref} trace={trace}>
        {refs.length === 1 ? text : undefined}
      </RunCitation>)}
      {!shared && <p className="process">{label} {displayTime(entry.claim.asOf)}</p>}
    </div>
  }
  return <FloatingDelayGroup delay={260}>
    {resultLayout(run).map((answer, i) => {
      const { goal, refs, advice, facts, sources, notes } = answer
      if (run.status === 'waiting_input' && !sources.length && !goal.gap) return null
      const summary = goal.summary && displayTime(goal.summary)
      return <section key={goal.goalId} className="answer-note run-result" id={'goal-' + i} tabIndex={-1}>
        {run.goals.length > 1 && <h2 className="process">目标 {i + 1}</h2>}
        {summary && <p className="result-summary">
          {refs.length !== 1 && summary}
          {refs.map(entry => <span key={entry.claim.claimId}>
            <RunCitation entry={entry} trace={trace} variant="summary">
              {refs.length === 1 ? summary : undefined}
            </RunCitation>
            {!shared && <span className="process"> {label} {displayTime(entry.claim.asOf)}</span>}
          </span>)}
          {advice.length > 0 && facts.filter(fact => 'rows' in fact).length > 1 &&
            <button className="note-link" onClick={() => jumpTo('advice-' + i)}>查看建议</button>}
        </p>}
        {facts.map(fact => 'claim' in fact ? sentence(fact, fact.additional) :
          <FactTable key={fact.rows[0].entry.claim.claimId} table={fact} trace={trace} shared={shared} prepare={prepare} />)}
        {goal.gap && <p className="offline">{displayTime(goal.gap)}</p>}
        {advice.length > 0 && <section className="result-advice">
          <h3 id={'advice-' + i} tabIndex={-1}>下一步建议</h3>
          <ul>{advice.map(entry => <li key={entry.claim.claimId}>{sentence(entry)}</li>)}</ul>
        </section>}
        <FactNotes notes={notes} trace={trace} shared={shared} />
        <SourceIndex answer={answer} trace={trace} shared={shared} close={close} />
      </section>
    })}
    {shared && <p className="process observed">{label} {shared}（北京时间）</p>}
  </FloatingDelayGroup>
}
