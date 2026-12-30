// 只在当前核准的来源明细中查找和区分记录。
import { displayTime } from '../runs/displayTime.ts'
import type { VerifiedEvidence } from '../runs/read.ts'

type Source = Pick<VerifiedEvidence['items'][number], 'label' | 'values'>
type Heading = { label: string; detail?: string }

const compact = (text: string) => text.trim().replace(/\s+/gu, ' ')

/** 只匹配用户能读到的名称和字段。按展示时区查找，不让内部引用或平台地址参与匹配。 */
export function sourceMatches({ label, values }: Source, query: string) {
  const term = compact(query).toLowerCase()
  const matches = (text: string) => compact(text).toLowerCase().includes(term)
  return !term || matches(displayTime(label)) || values.some(({ name, value, origin }) =>
    matches(name + ' ' + displayTime(value)) || (origin && matches(displayTime(origin))))
}

/** 336px 证据栏内约可排两行全角字。长文留给原详情，不截取片段当作区别。 */
function fitsHeading(name: string, value: string) {
  const limit = 34
  const units = name.length + value.length
  // 一个码点至多两个 UTF-16 码元。只在临界区逐字计数，避免展开长文或把生僻字算作两字。
  return units <= limit || (units <= 2 * limit && [...name, ...value].length <= limit)
}

/** 按原顺序保留每个字段名。重复出现时连首项一起排除，不能只挑其中不带来源的一次。 */
function shortFields({ values }: Source) {
  const fields = new Map<string, string | undefined>()
  for (const field of values) {
    const name = compact(field.name)
    const value = compact(displayTime(field.value))
    const usable = name && value && !fields.has(name) && field.origin === undefined && fitsHeading(name, value)
    fields.set(name, usable ? name + '　' + value : undefined)
  }
  return fields
}

/** 标注与明细一一对应。换算后同刻或仅有空白差别的值不能区分两条来源。 */
export function sourceHeadings(items: readonly Source[]) {
  const headings: Heading[] = items.map(item => ({ label: displayTime(item.label) }))
  const groups = new Map<string, number[]>()
  for (const [i, heading] of headings.entries()) {
    const label = compact(heading.label)
    const group = groups.get(label) ?? []
    group.push(i)
    groups.set(label, group)
  }

  for (const group of groups.values()) {
    if (group.length === 1) continue
    const records = group.map(i => shortFields(items[i]))
    for (const name of records[0].keys()) {
      const details = records.map(fields => fields.get(name))
      if (details.includes(undefined) || new Set(details).size !== group.length) continue
      group.forEach((index, i) => { headings[index].detail = details[i] })
      break
    }
  }
  return headings
}
