// 表单只维护本版引用和用户显式输入。重新选择起点即清除依赖值，预检和业务运算均由服务端执行。
import { instant } from '../runs/displayTime.ts'
import { validText } from '../runs/read.ts'
import type { Action, ActionInput, Editor, InputField, Parameter } from './contract.ts'

export type Draft = { input: ActionInput; source?: number; stale?: string[]; timeErrors?: Map<string, string> }
const empty = (): Draft => ({ input: { actionRef: '', fields: [] } })

export function fieldText(field?: InputField) {
  if (!field) return ''
  return 'optionRef' in field ? field.optionRef : String(field.value)
}

/** 如果已分配稳定项号，只允许编辑和发送当前一项。只有完全匹配的唯一预填才显示为已选。 */
export function initialRows(editor: Editor): Draft[] {
  if (!editor.items.length) return [empty()]
  const items = editor.items[0].itemRef ? editor.items.slice(0, 1) : editor.items
  return items.map(input => {
    const sources = (editor.prefills ?? []).flatMap(({ input: other }, i) =>
      other.actionRef === input.actionRef && other.fields.length === input.fields.length && other.fields.every(f =>
        fieldText(f) === fieldText(input.fields.find(v => v.parameterRef === f.parameterRef))) ? [i] : [])
    return { input, source: sources.length === 1 ? sources[0] : undefined }
  })
}

/** 选中后才带入这一笔的整套对象和数量。撤下它时不将已经改过的字段转给下一笔。 */
export function pickSource(editor: Editor, rows: Draft[], index: number): Draft[] {
  const source = editor.prefills?.[index]
  if (!source || rows[0].input.itemRef) return rows
  if (!rows.some(r => r.source === index)) {
    return [...rows.filter(r => r.source !== undefined), { input: source.input, source: index }]
  }
  const remaining = rows.filter(r => r.source !== index)
  if (remaining.length) return remaining
  const [base] = initialRows(editor)
  return base.source === undefined ? [base] : [empty()]
}

/** 只按同一行动内的依赖引用清旧候选。修改原预填对象时也撤下同笔建议值，不能沿用原数量。 */
export function changeField(row: Draft, editor: Editor, action: Action, parameter: Parameter, value: string,
  timeError?: string): Draft {
  const { input, source } = row
  const ref = parameter.parameterRef
  const dependent = action.parameters.filter(p => p.dependsOn === ref).map(p => p.parameterRef)
  const prior = source === undefined ? undefined : editor.prefills?.[source]?.input
  const different = parameter.kind === 'object' && prior?.fields.some(f => f.parameterRef === ref)
  const fields = input.fields.filter(f => f.parameterRef !== ref && !dependent.includes(f.parameterRef)
    && !(different && 'value' in f && prior?.fields.some(v => v.parameterRef === f.parameterRef)))
  if (value !== '') {
    if (parameter.kind === 'choice' || parameter.kind === 'object') fields.push({ parameterRef: ref, optionRef: value })
    else fields.push({ parameterRef: ref, value: parameter.kind === 'boolean' ? value === 'true' : value })
  }
  // 原生控件输入不完整时也会返回空串。单独保存本笔错误，防止把半填的可选时间当成主动省略。
  const timeErrors = new Map(row.timeErrors)
  if (different) prior?.fields.forEach(f => timeErrors.delete(f.parameterRef))
  if (timeError) timeErrors.set(ref, timeError)
  else timeErrors.delete(ref)
  return { ...row, input: { ...input, fields }, timeErrors, stale: [...new Set([...(row.stale ?? []), ...dependent])] }
}

/** 校验输入格式即可。数量范围、日期边界和发布约束由平台核实，不经过浮点或本地时区换算。 */
export function inputError(p: Parameter, value: string) {
  if (!value || p.hasDefault || p.kind === 'choice' || p.kind === 'object') return ''
  if (!validText(value)) return '请填写有效内容，或留空省略。'
  if (p.kind === 'decimal' && !/^-?[0-9]+(?:\.[0-9]+)?$/.test(value)) return '请填写十进制数。'
  if (p.kind === 'integer' && !/^-?[0-9]+$/.test(value)) return '请填写整数。'
  if (p.kind === 'timestamp' && !instant(value)) return '请填写带秒和时区的完整时间。'
  return ''
}
