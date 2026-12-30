// 一轮问答分开展示执行摘要和结论依据，避免把过程日志当成业务凭证。
import { useState } from 'react'
import { ArrowUpRight, Check, ChevronRight, Copy, CornerDownRight, Play, RotateCcw } from 'lucide-react'
import { citations, type Answer, type Phrase, type Turn } from '../../shared/model'

type Trace = { active?: string; inspect: (key: string) => void }

/** 数字和旁边的序号是一处点击目标。相同的数字也必须按独立引用定位。 */
function Phrases({ parts, refs, trace }: { parts: Phrase[]; refs: string[]; trace: Trace }) {
  return parts.map((p, i) => typeof p === 'string' ? p :
    <button key={i} className="inline-claim" aria-pressed={trace.active === p.ref}
      title={'查看依据 · ' + p.text} aria-label={p.text + '，查看依据 ' + (refs.indexOf(p.ref) + 1)}
      onClick={() => trace.inspect(p.ref)}>{p.text}<sup>{refs.indexOf(p.ref) + 1}</sup></button>)
}

/** 保留表头和行列语义。首列的按钮把可点击区域扩展到整行。 */
function Breakdown({ table, refs, trace }: { table: NonNullable<Answer['table']>; refs: string[]; trace: Trace }) {
  return <table className="breakdown">
    <caption>{table.caption}</caption>
    <thead><tr>{table.columns.map(c => <th key={c} scope="col">{c}</th>)}</tr></thead>
    <tbody>{table.rows.map(({cells, ref}) =>
      <tr key={ref} data-selected={trace.active === ref}>
        <th scope="row"><button aria-label={'查看依据，' + cells.join('，')} aria-pressed={trace.active === ref}
          onClick={() => trace.inspect(ref)}>{cells[0]}<sup>{refs.indexOf(ref) + 1}</sup></button></th>
        {cells.slice(1).map((cell, i) => <td key={i}>{cell}</td>)}
      </tr>)}</tbody>
  </table>
}

function duration(ms: number) {
  return (ms / 1000).toFixed(1) + ' 秒'
}

/** 仅展开时补齐被下沿截断的操作行。长答复仍从核对过程读起，不跳到末尾。 */
function revealClippedActions(steps: HTMLOListElement | null) {
  const process = steps?.closest('.process')
  const area = process?.closest('.scroll-area')
  const actions = process?.closest('.turn')?.querySelector('.answer-actions')
  if (!process || !area || !actions) return
  const viewport = area.getBoundingClientRect()
  const row = actions.getBoundingClientRect()
  if (row.top >= viewport.bottom || row.bottom <= viewport.bottom) return
  // 给末行留一点空隙，同时保留展开按钮和键盘焦点框。
  const room = Math.max(0, process.getBoundingClientRect().top - viewport.top - 4)
  area.scrollTop += Math.min(room, row.bottom - viewport.bottom + 12)
}

/** 正在核对的步骤只能看到名称。停止后不披露后续步骤、记录或汇总。 */
function Process({ turn, trace }: {turn: Turn; trace: Trace}) {
  const [expanded, setExpanded] = useState(false)
  const { steps } = turn.answer!
  const running = turn.status === 'running'
  const stopped = turn.status === 'stopped'
  const visible = steps.slice(0, turn.stage + Number(running))
  const elapsed = duration(visible.reduce((total, step) => total + step.durationMs, 0))
  const summary = running ? '正在' + steps[turn.stage].name : stopped ? '已停止演示' : turn.answer!.summary ?? '已完成 ' + steps.length + ' 步核对'
  return <section className="process">
    <button className="process-toggle" onClick={() => setExpanded(!expanded)} aria-expanded={expanded}>
      {running && <span className="pulse" />}
      {summary}{!running && !stopped && <span>· &nbsp;{elapsed}</span>}<ChevronRight size={14} />
    </button>
    {expanded && <ol className="steps" ref={revealClippedActions}>
      {visible.map((step,i) => <li key={i}>
        <span className="node">{i < turn.stage && <Check size={12} />}</span>
        <div className="step-content"><b>{step.name}</b>{i < turn.stage && <>
          <p>{step.summary}{step.ref && turn.status === 'completed' &&
            <button onClick={() => trace.inspect(step.ref!)}>依据<ArrowUpRight size={13} /></button>}</p>
          <small>{duration(step.durationMs)}</small></>}</div>
      </li>)}
      <li className="model-snapshot">{turn.choice.connection} · {turn.choice.model} · 推理档位 {turn.choice.effort}</li>
    </ol>}
  </section>
}

function text(parts?: Phrase[]) { return parts?.map(p => typeof p === 'string' ? p : p.text).join('') ?? '' }

export function Reply({ turn, trace, play, notice, latest }: {
  turn: Turn; trace: Trace; play: (question: string, answer: Answer, replay?: boolean) => void
  notice: (text: string) => void; latest: boolean
}) {
  const { answer, question, status } = turn
  const refs = answer ? citations(answer) : []
  async function copy() {
    const table = answer?.table
    const rows = table ? [table.caption, table.columns.join('\t'), ...table.rows.map(r => r.cells.join('\t'))] : []
    try {
      await navigator.clipboard.writeText([text(answer?.lead),...rows,text(answer?.note),'（演示数据）'].filter(Boolean).join('\n'))
      notice('已复制回答')
    } catch { notice('此浏览器不允许复制，请选择文字后复制。') }
  }
  return <article className="turn">
    <div className="user-message">{question}</div>
    {answer && <Process turn={turn} trace={trace} />}
    {answer && status === 'completed' && <div className="delivered">
      <p className="conclusion"><Phrases parts={answer.lead} refs={refs} trace={trace} /></p>
      {answer.table && <Breakdown table={answer.table} refs={refs} trace={trace} />}
      {answer.note && <p className="answer-note"><Phrases parts={answer.note} refs={refs} trace={trace} /></p>}
      <div className="answer-actions">
        <button className="icon" title="复制回答" aria-label="复制回答" onClick={copy}><Copy size={15} /></button>
        {latest && <button className="icon" title="重播核对过程" aria-label="重播核对过程" onClick={() => play(question, answer, true)}><RotateCcw size={15} /></button>}
        {latest && answer.next && <button className="follow" onClick={() => play(answer.next!.question, answer.next!.answer)}>
          <CornerDownRight size={14} />{answer.next.question}
        </button>}
      </div>
    </div>}
    {answer && latest && status === 'stopped' && <button className="plain" onClick={() => play(question, answer, true)}><Play size={14} />重新演示</button>}
    {status === 'offline' && <p className="offline">当前为只读演示，问题仅保留在本页，未发送给模型。</p>}
  </article>
}
