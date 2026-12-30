// 每张卡只解释一笔公开状态。预检、确认等待、未决与实际结果用各自的字段和操作。
import { ChevronRight } from 'lucide-react'
import { displayTime } from '../runs/displayTime'
import { isPending, type ActionRun, type Change, type Item, type Proposal, type Value } from './contract'
import type { Command } from './session'

export const stateLabel: Record<Item['state'], string> = {
  drafted: '待核对', validated: '待确认', confirmed: '已确认，等待提交', submitting: '正在提交',
  unknown: '结果未明', applied: '平台已生效', invalid: '平台已拒绝', expired: '已失效', cancelled: '已取消',
}
const checkLabel = {
  checking: '正在查证原操作…', unknown: '尚未查明原操作是否生效。', unavailable: '暂时无法查证原操作。', verified: '已查证',
}
export type Trace = {
  refs: string[]; selected?: string
  inspect: (reference: string, button: HTMLButtonElement) => void
}

/** 当前未决项和已结束项共用标题。圆点只跟随结果文字，侧栏仍直接使用纯文本标签。 */
export function ItemTitle({ item: { state, action, target } }: { item: Item }) {
  const label = stateLabel[state]
  const result = state === 'applied' || state === 'unknown' || state === 'invalid'
  const subject = [action, target].filter(Boolean).join(' · ')
  return <>
    {result ? <span className="action-state" data-state={state}>{label}</span> : label}
    {subject && ' · ' + subject}
  </>
}

/** 业务参数和变更不含类型标记。原样核对偏移、小数和文本，避免擅自换算其中的时间片段。 */
function Values({ values }: { values: Value[] }) {
  return <dl className="action-values">{values.map((v, i) => <div key={i}>
    <dt>{v.name}</dt>
    <dd>{v.value}{v.unit && ' ' + v.unit}{v.origin && <small>{v.origin}</small>}</dd>
  </div>)}</dl>
}

/** 只给实际值附单位，原值未展示和已知无值分别标明。 */
function changeText(value: Change['before'], unit?: string) {
  if (value === undefined) return '—'
  if (value === null || value === '') return '无'
  return value + (unit ? ' ' + unit : '')
}

/** 新建记录的可选字段也可能为 null。只有本字段从有值变为 null 才显示清空。 */
function afterText(change: Change) {
  if ('atSubmission' in change) return '提交时生成'
  if (change.after === null && change.before != null && change.before !== '') return '清空'
  return changeText(change.after, change.unit)
}

function ChangeTable({ rows, preview = false }: { rows: Change[]; preview?: boolean }) {
  const before = rows.some(row => 'before' in row)
  return <table className="breakdown action-changes">
    <caption>{preview ? '预计变更' : '实际变更'}</caption>
    <thead><tr><th scope="col">字段</th>{before && <th scope="col">原值</th>}<th scope="col">{preview ? '预计值' : '生效值'}</th></tr></thead>
    <tbody>{rows.map((change, i) => <tr key={i}>
      <th scope="row">{change.name}</th>
      {before && <td>{changeText(change.before, change.unit)}</td>}
      <td>{afterText(change)}</td>
    </tr>)}</tbody>
  </table>
}

function Sources({ refs, trace }: { refs?: string[]; trace: Trace }) {
  if (!refs?.length) return null
  return <div className="action-links">{refs.map(ref => {
    const n = trace.refs.indexOf(ref) + 1
    return <button key={ref} className="inline-claim" aria-pressed={trace.selected === ref}
      aria-label={'查看核查依据 ' + n} onClick={e => trace.inspect(ref, e.currentTarget)}>
      查看核查依据<sup>{n}</sup>
    </button>
  })}</div>
}

/** 确认只对本笔本版有效。旧资格停用后仍可尝试编辑，成功重新预检前没有第二张确认卡。 */
export function Confirmation({ proposal: p, enabled, expired, trace, locked, send }: {
  proposal: Proposal; enabled: boolean; expired: boolean; trace: Trace; locked: boolean; send: (command: Command) => void
}) {
  return <section className="action-review">
    <h2>{p.action} · {p.target}</h2>
    <p className="action-effect">{p.effect}</p>
    <p className="process">确认截止 {displayTime(p.expiresAt)}（北京时间）</p>
    <h3>本次参数</h3>
    <Values values={p.parameters} />
    <ChangeTable rows={p.changes} preview />
    {p.conditions.map((c, i) => <p key={i} className="action-condition">{c}</p>)}
    <Sources refs={p.evidenceRefs} trace={trace} />
    {expired && <p role="status" className="action-condition">已过确认期限，请刷新任务查看当前进度。</p>}
    {!locked && <div className="action-tools">
      <button className="primary" disabled={!enabled || expired} onClick={() => send('confirm')}>确认提交本项</button>
      <button className="control" onClick={() => send('edit')}>修改后重检</button>
      <button className="control" onClick={() => send('reject')}>拒绝本项</button>
    </div>}
  </section>
}

/** 在途项没有预计值或重提入口。即使已停写、查不到或凭据过期，仍可按原意图查证。 */
export function ItemDetails({ item, trace, locked, send, operationInSummary }: {
  item: Item; trace: Trace; locked: boolean; send: (command: Command) => void; operationInSummary?: boolean
}) {
  const { state, checkState } = item
  const waiting = state === 'unknown'
  const rejected = state === 'invalid'
  return <>
    {item.effect && <p className="action-effect">{item.effect}</p>}
    {item.message && <p>{item.message}</p>}
    {state === 'confirmed' && <p>正在核对并准备提交…</p>}
    {state === 'submitting' && <p>正在提交，等待平台结果…</p>}
    {waiting && !item.message && !checkState && <p>原操作可能已生效。请查证这笔操作，避免重复办理。</p>}
    {item.operationId && (rejected || state === 'applied' && !operationInSummary)
      && <p className="action-operation">操作号　{item.operationId}</p>}
    {item.appliedAt && <p className="process">生效时间 {displayTime(item.appliedAt)}（北京时间）</p>}
    {checkState && (checkState === 'verified' || waiting && !item.message) &&
      <p className="action-condition">{checkLabel[checkState]}</p>}
    {item.lastCheckedAt && <p className="process">上次查证 {displayTime(item.lastCheckedAt)}（北京时间）</p>}
    {item.conditions?.map((c, i) => <p className="action-condition" key={i}>{c}</p>)}
    {!!item.parameterErrors?.length && <Values values={item.parameterErrors} />}
    {!!item.changes?.length && <ChangeTable rows={item.changes} />}
    {item.withheld?.map((note, i) => <p className="evidence-limit" key={i}>{note}</p>)}
    {rejected && !item.conditions?.length && !item.parameterErrors?.length && !item.message &&
      <p className="process">平台未提供可见的拒绝原因。</p>}
    {!!item.parameters?.length && <details className="supporting">
      <summary>{state === 'drafted' ? '上次预检参数' : '本项参数'}<ChevronRight size={15} /></summary>
      <Values values={item.parameters} />
    </details>}
    <Sources refs={item.evidenceRefs} trace={trace} />
    {waiting && !locked && checkState !== 'checking' && <div className="action-tools">
      <button className="primary" onClick={() => send('check')}>查证原操作</button>
    </div>}
  </>
}

/** 全部处理完后将每笔已生效的操作号移至各自摘要。拒绝原因与对应操作号仍一起留在详情。 */
export function Results({ items, trace, send, locked }: {
  items: ActionRun['items']; trace: Trace; send: (command: Command) => void; locked: boolean
}) {
  const complete = items.length > 1 && !items.some(isPending)
  return <>{items.map((item, index) => {
    if (isPending(item)) return null
    const title = <ItemTitle item={item} />
    const operation = complete && item.state === 'applied' && item.operationId
    const detail = <ItemDetails item={item} trace={trace} locked={locked} send={send} operationInSummary={!!operation} />
    return <section id={'item-' + item.itemRef} key={item.itemRef} tabIndex={-1} className="action-result">
      {items.length === 1 ? <><h2>{title}</h2>{detail}</> : <details className="supporting">
        <summary>
          <span>第 {index + 1} 笔　{title}
            {operation && <span className="action-operation">操作号　{operation}</span>}
          </span>
          <ChevronRight size={16} />
        </summary>
        {detail}
      </details>}
    </section>
  })}</>
}
