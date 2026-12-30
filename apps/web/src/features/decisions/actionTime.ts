// 只用公开的业务时区转换行动时间。原生选择器给出的日期和钟点必须能对应唯一时刻才能发送。
import { instant } from '../runs/displayTime.ts'

/** 缺少时区或当前浏览器没有这份时区数据时保留手填偏移。传 undefined 给 Intl 会误用机器时区。 */
export function actionClock(timeZone?: string) {
  if (!timeZone || /^[+-]/.test(timeZone)) return
  try {
    return new Intl.DateTimeFormat('en-GB', {
      timeZone, year: 'numeric', month: '2-digit', day: '2-digit', era: 'short',
      hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit',
    })
  } catch {
    return
  }
}

/** 用该秒在业务时区的日期和钟点求偏移，不能把跨日当作同一天。契约无法表示历史上的秒级偏移。 */
function zonedSecond(clock: Intl.DateTimeFormat, millis: number) {
  const p = Object.fromEntries(clock.formatToParts(millis).map(part => [part.type, part.value]))
  if (p.era !== 'AD' || p.year.length > 4) return
  const local = p.year.padStart(4, '0') + '-' + p.month + '-' + p.day + 'T' + p.hour + ':' + p.minute + ':' + p.second
  const minutes = (Date.parse(local + 'Z') - millis) / 60000
  if (!Number.isInteger(minutes) || Math.abs(minutes) >= 24 * 60) return
  const hh = String(Math.floor(Math.abs(minutes) / 60)).padStart(2, '0')
  const mm = String(Math.abs(minutes) % 60).padStart(2, '0')
  return local + (minutes < 0 ? '-' : '+') + hh + ':' + mm
}

/** 只转换显示副本。选择器显示整秒，切换手填可核对提交值的原始精度和偏移。 */
export function businessTime(clock: Intl.DateTimeFormat, value: string) {
  if (!instant(value)) return
  const fraction = value.match(/\.\d+/)?.[0] ?? ''
  const local = zonedSecond(clock, Date.parse(value.toUpperCase().replace(fraction, '')))
  return local && local.slice(0, 19) + fraction + local.slice(19)
}

/** 从已换算的时刻读取偏移。选择器与原值使用不同偏移时，只说明显示方式，提交仍保留原值。 */
export function timeHint(timeZone: string, value: string, local: string | undefined, native: boolean) {
  const name = timeZone === 'Asia/Shanghai' ? '北京时间' : timeZone
  if (!local) return '业务时区 ' + name
  const offset = local.slice(-6)
  const zone = name + '（' + offset + '）'
  if (!native) return '业务时区 ' + zone
  if (!value.endsWith(offset)) return '按' + zone + '显示，保留原值'
  return '按' + zone + '提交' + (value.includes('.') ? '，保留小数秒' : '')
}

/** 选择器会省略零秒。仅在日期、钟点和偏移能原样回算时接受，歧义值保留在表单中等待显式选择。 */
export function resolveLocalTime(clock: Intl.DateTimeFormat, input: string, previous = ''): { value: string; error?: string } {
  if (!input) return { value: '' }
  const value = input.length === 16 ? input + ':00' : input
  if (value.length !== 19 || !instant(value + 'Z')) return { value, error: '请填写有效的日期和时间。' }
  if (businessTime(clock, previous)?.slice(0, 19) === value) return { value: previous }

  // 取前后各一天的偏移覆盖时钟切换两侧。逐个回算，无需假设夏令时一定相差一小时。
  const wall = Date.parse(value + 'Z')
  const offsets = new Set([-1, 0, 1].map(d => zonedSecond(clock, wall + d * 86400000)?.slice(-6)))
  const matches = [...offsets].filter(offset => offset && zonedSecond(clock, Date.parse(value + offset)) === value + offset)
  if (matches.length === 1) return { value: value + matches[0] }
  if (matches.length > 1) return { value, error: '该时刻重复出现，请手填偏移量（' + matches.join(' 或 ') + '）。' }
  return { value, error: offsets.has(undefined) ? '无法核实此时刻的偏移量，请手动填写。'
    : '该时刻在业务时区不存在，请改选时间或手填带偏移的时刻。' }
}
