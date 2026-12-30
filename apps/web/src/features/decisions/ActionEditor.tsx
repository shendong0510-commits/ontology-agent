// 只显示本次任务获准的行动与字段。预填、选候选和逐笔预检互相独立，表单没有回车提交行为。
import { useId, useMemo, useState } from 'react'
import { ChevronRight, Search } from 'lucide-react'
import { validText } from '../runs/read'
import { actionClock, businessTime, resolveLocalTime, timeHint } from './actionTime'
import type { Action, Editor, Parameter } from './contract'
import { changeField, fieldText, initialRows, inputError, pickSource, type Draft } from './draft'
import type { Lookup, Revision } from './session'

type SetField = (value: string, timeError?: string) => void

/** 搜索文字只交给受控查找，不能直接填进对象参数。回车仅用于当前搜索框。 */
function ObjectSearch({ name, submit }: { name: string; submit: (text: string) => void }) {
  const [text, edit] = useState('')
  const valid = validText(text) && [...text].length <= 200
  return <div className="field-search">
    <input type="search" autoComplete="off" value={text} aria-label={'搜索' + name} placeholder={'按名称搜索' + name}
      onChange={e => edit(e.target.value)} onKeyDown={e => {
        if (valid && e.key === 'Enter' && !e.nativeEvent.isComposing && e.keyCode !== 229) {
          e.preventDefault()
          submit(text)
        }
      }} />
    <button type="button" className="control" onClick={() => submit(text)} disabled={!valid}>
      <Search size={15} />搜索
    </button>
  </div>
}

/** 只在用户改动时生成新值。切换输入方式、显示已有值均不修改原时间的偏移和精度。 */
function TimeField({ id, timeZone, value, required, error, set }: {
  id: string; timeZone?: string; value: string; required: boolean; error: string; set: SetField
}) {
  const clock = useMemo(() => actionClock(timeZone), [timeZone])
  const local = clock && businessTime(clock, value)
  const [manual, toggle] = useState(false)
  const canPick = !value || !!local
  const native = !!clock && !manual && (canPick || !!error)
  const props = { id, autoComplete: 'off', 'aria-describedby': id + '-time ' + id + '-notes',
    'aria-required': required, 'aria-invalid': !!error }
  return <>
    {native
      ? <input {...props} type="datetime-local" step={1} value={local?.slice(0, 19) ?? value}
          onInput={e => {
            const field = e.currentTarget
            if (field.validity.badInput) return set('', '请补全日期和时间，或清空全部内容。')
            const next = resolveLocalTime(clock, field.value, value)
            set(next.value, next.error)
          }} />
      : <input {...props} type="text" placeholder="YYYY-MM-DDThh:mm:ss±hh:mm" value={value}
          onChange={e => set(e.target.value)} />}
    <div className="action-time" id={id + '-time'}>
      <small aria-live="polite">{clock && timeZone
        ? timeHint(timeZone, value, local, native)
        : timeZone ? '本机无法识别业务时区 ' + timeZone + '。' : '未提供业务时区。'}</small>
      {clock &&
        <button type="button" className="control" disabled={!native && !canPick} onClick={() => toggle(!manual)}>
          {native ? '手填带偏移时间' : '使用日期选择器'}
        </button>}
      {!native && <small>请填写完整日期、时间和偏移量，精确到秒。UTC 时间可用 Z 结尾。</small>}
    </div>
  </>
}

/** 依赖起点的对象只能用本轮候选。缺省值由平台补，用户省略的可选字段不转成空字符串。 */
function ParameterField({ p, row, timeZone, set, lookup }: {
  p: Parameter; row: Draft; timeZone?: string; set: SetField; lookup?: (text: string) => void
}) {
  const id = useId()
  const value = fieldText(row.input.fields.find(f => f.parameterRef === p.parameterRef))
  const error = row.timeErrors?.get(p.parameterRef) ?? inputError(p, value)
  const noStart = p.dependsOn && !row.input.fields.some(f => f.parameterRef === p.dependsOn)
  const disabled = noStart || row.stale?.includes(p.parameterRef)
  const select = p.kind === 'object' || p.kind === 'choice' || p.kind === 'boolean'
  const search = p.lookupAllowed && lookup && <ObjectSearch name={p.name} submit={lookup} />
  const descriptor = p.preservesOnOmit ? '留空保留原值' : p.hasDefault ? '平台补齐' : p.required ? '必填' : '选填'
  const props = { id, value, autoComplete: 'off', 'aria-describedby': id + '-notes',
    'aria-required': p.required, 'aria-invalid': !!error }
  const options = p.kind === 'boolean'
    ? [{ optionRef: 'true', label: '是' }, { optionRef: 'false', label: '否' }] : p.options ?? []
  return <div className="action-field">
    <div>{p.hasDefault ? p.name : <label htmlFor={id}>{p.name}</label>}{p.unit && '（' + p.unit + '）'}
      <small>{descriptor}</small>
    </div>
    <div>
      {!p.hasDefault && (select
        ? <select {...props} disabled={!!disabled || !options.length} onChange={e => set(e.target.value)}>
            <option value="">{noStart ? '请先选择关联对象' : disabled ? '请先更新候选' : options.length ? '请选择' : '暂无可选项'}</option>
            {!disabled && options.map(o => <option key={o.optionRef} value={o.optionRef}>{o.label}</option>)}
          </select>
        : p.kind === 'timestamp' ? <TimeField key={row.source} id={id} timeZone={timeZone} value={value} required={p.required}
            error={error} set={set} />
        : <input {...props} type={p.kind === 'date' ? 'date' : 'text'}
            inputMode={p.kind === 'decimal' ? 'decimal' : p.kind === 'integer' ? 'numeric' : undefined}
            onChange={e => set(e.target.value)} />)}
      <div id={id + '-notes'}>
        {p.hint && <small>{p.hint}</small>}
        {p.hasDefault && !p.hint && <small>由平台在预检时补齐。</small>}
        {error && <small className="field-error">{error}</small>}
      </div>
      {search && (options.length ? <details className="supporting">
        <summary>搜索其他{p.name}<ChevronRight size={14} /></summary>{search}
      </details> : search)}
    </div>
  </div>
}

/** 依赖对象改选后先换整套引用，未核实的旧候选不会作为新起点的选项。 */
function requiresOptions(action: Action, row: Draft) {
  return action.parameters.some(p => p.kind === 'object' && p.lookupAllowed !== true
    && (!p.dependsOn || row.input.fields.some(f => f.parameterRef === p.dependsOn)))
}

/** 初次可选多笔，但只预检第一笔。已有项号时服务端保管其余项，任何编辑都只指向当前一项。 */
export function ActionEditor({ editor, disabled, send }: {
  editor: Editor; disabled: boolean; send: (command: Revision) => void
}) {
  const [rows, change] = useState(() => initialRows(editor))
  const [row, ...rest] = rows
  const { input } = row
  const action = editor.actions.find(a => a.actionRef === input.actionRef)
  const sources = editor.prefills ?? []
  const missing = action?.parameters.filter(p => p.required && !p.hasDefault
    && !input.fields.some(f => f.parameterRef === p.parameterRef)) ?? []
  const malformed = !!row.timeErrors?.size || action?.parameters.some(p =>
    inputError(p, fieldText(input.fields.find(f => f.parameterRef === p.parameterRef))))
  const multi = rest.length > 0
  const refresh = !!action && (multi || requiresOptions(action, row))
  function select(next: Draft[], lookup?: Lookup) {
    send({ mode: 'select', items: next.map(r => r.input), lookup })
  }
  function setField(owner: Action, parameter: Parameter, value: string, timeError?: string) {
    const next = changeField(row, editor, owner, parameter, value, timeError)
    change([next, ...rest])
    // 多选会固定后续各项，须由用户明确核定分笔后再换表。单项仅请求候选，不请求预检。
    if (!multi && value && !malformed && owner.parameters.some(p => p.dependsOn === parameter.parameterRef)) {
      select([next])
    }
  }
  return <fieldset className="action-editor" disabled={disabled}>
    <legend className="sr-only">核对行动和参数</legend>
    {sources.length === 1 && <p className="action-source">来自原回答　{sources[0].source}</p>}
    {sources.length > 1 && <div className="action-prefills">
      <h3>从原回答选取分笔</h3>
      <p className="process">按勾选顺序逐笔核对并确认。</p>
      {sources.map(({ source, input: candidate }, index) => {
        const pos = rows.findIndex(r => r.source === index)
        const name = editor.actions.find(a => a.actionRef === candidate.actionRef)?.name
        return <label key={index}>
          <input type="checkbox" autoComplete="off" checked={pos >= 0}
            onChange={() => change(pickSource(editor, rows, index))} />
          <span>{source}{editor.actions.length > 1 && ' · ' + name}</span>
          {pos >= 0 && <small>第 {pos + 1} 笔</small>}
        </label>
      })}
    </div>}
    <div className="action-field">
      <label htmlFor="draft-action">行动</label>
      <div>
        <select id="draft-action" autoComplete="off" value={input.actionRef} disabled={multi}
          onChange={e => change([{ input: { actionRef: e.target.value, itemRef: input.itemRef, fields: [] } }])}>
          <option value="">请选择行动</option>
          {editor.actions.map(a => <option key={a.actionRef} value={a.actionRef}>{a.name}</option>)}
        </select>
        {action && <small>{action.effect}</small>}
      </div>
    </div>
    {action?.parameters.map(p => <ParameterField key={p.parameterRef} p={p} row={row} timeZone={editor.timeZone}
      set={(value, error) => setField(action, p, value, error)}
      lookup={multi || malformed ? undefined
        : text => select(rows, { actionRef: action.actionRef, parameterRef: p.parameterRef, text })} />)}
    {missing.length > 0 && <p className="action-missing">还需填写　{missing.map(p => p.name).join('、')}</p>}
    <div className="action-tools">
      <button type="button" className="primary" disabled={!action || !!missing.length || !!malformed}
        onClick={() => send({ mode: 'preview', items: rows.map(r => r.input) })}>
        {multi ? '确定分笔并预检第 1 笔' : '预检本项'}
      </button>
      {refresh && <button type="button" className="control" disabled={!!malformed} onClick={() => select(rows)}>
        {multi ? '确定分笔并更新候选' : '更新候选'}
      </button>}
    </div>
  </fieldset>
}
