// 任务与详情共用服务端时点格式。只改变显示文字，不改原始快照、编号或业务日。
const iso = /\d{4}-\d\d-\d\dT(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)/
const full = new RegExp('^' + iso.source + '$', 'i')
// 不截取较长的标识、路径或带有多余时区位数的无效时间。中文可紧邻完整时点。
const embedded = new RegExp('(?<![\\w+./-])' + iso.source + '(?![\\w+/-]|[.:]\\w)', 'gi')
const shanghai = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit',
})

/** 首问日期时间保留任意小数精度，排除解析时会被自动进位的无效日期。 */
export function dateTime(value: unknown): value is string {
  if (typeof value !== 'string' || !full.test(value)) return false
  const date = value.slice(0, 10)
  return !date.startsWith('0000') && Number.isFinite(Date.parse(date)) && new Date(date).toISOString().startsWith(date)
}

/** 已核准的事件快照只接受至多六位小数，不能按首问条件放宽。 */
export function instant(value: unknown) {
  return dateTime(value) && !/\.\d{7}/.test(value)
}

/** 部署标识只改变观察时点的名称，事件、窗口与覆盖时间沿用原说明。 */
export function observationLabel(rehearsal: boolean) {
  return rehearsal ? '演练时间' : '观察时点'
}

/** 同一瞬间的不同偏移可共用一行。保留最长的小数表示，微秒不同则仍须逐条标明。 */
export function sharedObservation(claims: readonly { asOf: string }[]) {
  // 历史时钟回拨时本地钟点可能相同。先比较真实毫秒与余下的微秒，最后才换成展示文字。
  let shared: { value: string; fraction: string } | undefined
  for (const { asOf } of claims) {
    const fraction = asOf.match(/\.(\d+)/)?.[1] ?? ''
    if (shared && (Date.parse(asOf) !== Date.parse(shared.value)
      || fraction.padEnd(6, '0') !== shared.fraction.padEnd(6, '0'))) return
    if (!shared || fraction.length > shared.fraction.length) shared = { value: asOf, fraction }
  }
  return shared && displayTime(shared.value)
}

/** 逐个换算带时区的时点。小数从原文取，避免 Date 截断毫秒之后的精度。 */
export function displayTime(text: string): string {
  return text.replace(embedded, (value, fraction = '') => {
    if (!dateTime(value)) return value
    const time = new Date(value.toUpperCase().replace(fraction, ''))
    const parts = Object.fromEntries(shanghai.formatToParts(time).map(p => [p.type, p.value]))
    const date = parts.year.padStart(4, '0') + '-' + parts.month + '-' + parts.day
    const seconds = parts.second === '00' && !/[1-9]/.test(fraction) ? '' : ':' + parts.second + fraction
    return date + ' ' + parts.hour + ':' + parts.minute + seconds
  })
}

/** 仅预览已通过校验的条件。时区紧跟观察时点，缺省时紧跟首项实际换算的条件。 */
export function contextPreview(context: Readonly<Record<string, string>>, rehearsal: boolean) {
  let zoneAt = Object.hasOwn(context, 'asOf') ? 'asOf' : undefined
  return Object.entries(context).map(([name, value]) => {
    const text = displayTime(value)
    if (!zoneAt && text !== value) zoneAt = name
    const label = name === 'asOf' ? observationLabel(rehearsal) : name === 'scope' ? '范围' : name
    return { name, text: label + '　' + text + (zoneAt === name ? '（北京时间）' : '') }
  })
}
