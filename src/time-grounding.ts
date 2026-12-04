import { propertyRoles } from "./roles.ts";
import type { CallRecord } from "./ontology.ts";
import type { Submission } from "./receipts.ts";

type Fields = Record<string, unknown>;
const obj = (v: unknown): Fields | undefined => v !== null && typeof v === "object" && !Array.isArray(v) ? v as Fields : undefined;

// Approximate clock times can identify a batch in a comparison. Keep the user's
// clock and half-day; the business has not supplied a universal tolerance in minutes.
export function comparisonClock(question: string) {
  if (!/各|分别|比较|对比|哪(?:一|个|款|种)|优先/u.test(question)) return;
  const hit = question.normalize("NFKC").match(/(早上|早晨|上午|下午|晚上)\s*(大约|大概|约)?\s*(\d{1,2}|十[一二三四五六七八九]?|[一二两三四五六七八九])\s*(?::(\d{2})|[点时](?:(半)|(\d{1,2})分?)?)\s*(左右|前后|附近)?/u);
  if (!hit || !(hit[2] || hit[7])) return;
  const han = "一二三四五六七八九十";
  const digits = hit[3].replace("两", "二");
  const clockHour = Number(digits) || (digits.startsWith("十") && digits.length === 2
    ? 11 + han.indexOf(digits[1]) : han.indexOf(digits) + 1);
  const minute = Number(hit[4] ?? hit[6] ?? (hit[5] ? 30 : 0));
  const morning = ["早上", "早晨", "上午"].includes(hit[1]);
  if (clockHour < 1 || clockHour > 23 || minute > 59 || (morning && clockHour > 12)) return;
  const hour = !morning && clockHour < 12 ? clockHour + 12 : clockHour;
  return { text: hit[0].trim(), minute: hour * 60 + minute, morning };
}

export type ComparisonClock = NonNullable<ReturnType<typeof comparisonClock>>;

function directPredicates(filter: unknown): Fields[] {
  const node = obj(filter);
  if (!node) return [];
  // A date on the other side of a link, or in just one OR branch, cannot bound the root row.
  return Array.isArray(node.all) ? node.all.flatMap(directPredicates) : node.property ? [node] : [];
}

function boundsMatch(lo: string, hi: string, clock: ComparisonClock, format: Intl.DateTimeFormat) {
  const start = Date.parse(lo), end = Date.parse(hi);
  if (!Number.isFinite(start) || !Number.isFinite(end) || start >= end) return false;
  const local = (time: number) => {
    const parts = Object.fromEntries(format.formatToParts(time).map(p => [p.type, p.value]));
    return { date: [parts.year, parts.month, parts.day].join("-"), minute: Number(parts.hour) * 60 + Number(parts.minute) };
  };
  const a = local(start), b = local(end);
  return a.date === b.date && a.minute <= clock.minute && clock.minute <= b.minute &&
    (clock.morning ? b.minute <= 12 * 60 : a.minute >= 12 * 60);
}

export function checkComparisonClock(answer: Submission, calls: readonly CallRecord[], types: Map<string, Fields>, clock: ComparisonClock, zone: string) {
  if (answer.mode !== "records") return [];
  const format = new Intl.DateTimeFormat("en-GB", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  const anchored = new Map<string, Set<string>>();
  const anchorReads = new Set<string>();
  for (const call of calls) {
    const type = String(call.arguments.objectType), doc = types.get(type);
    const props = doc?.properties;
    if (call.error || call.setup || call.tool !== "search_objects" || call.nextCursor || obj(call.arguments.query)?.cursor || !Array.isArray(props)) continue;
    const predicates = directPredicates(obj(call.arguments.query)?.filter);
    const bounded = predicates.some(lo => {
      if (lo.op !== "gte" && lo.op !== "gt" || typeof lo.value !== "string" || lo.property === propertyRoles(doc).knowledgeTime) return false;
      if (!props.some((p: Fields) => p.apiName === lo.property && obj(p.dataType)?.base === "timestamp")) return false;
      return predicates.some(hi => (hi.op === "lt" || hi.op === "lte") && hi.property === lo.property &&
        typeof hi.value === "string" && boundsMatch(String(lo.value), hi.value, clock, format));
    });
    if (!bounded) continue;
    anchorReads.add(call.id);
    const keys = anchored.get(type) ?? new Set<string>();
    for (const row of call.rows) if (row.primaryKey != null) keys.add(String(row.primaryKey));
    anchored.set(type, keys);
  }
  let linked = false;
  for (const source of answer.sources) {
    const call = calls.find(c => c.id === source.call);
    if (!call) continue;
    linked ||= anchorReads.has(call.id);
    for (const i of source.rows ?? call.rows.map((_, i) => i)) {
      const row = call.rows[i];
      const refs = [row, ...Object.values(row).flatMap(v => Array.isArray(v) ? v : [v]).map(obj)];
      let rowLinked = false;
      for (const ref of refs) {
        const keys = anchored.get(String(ref?.objectType));
        if (!keys || ref?.primaryKey == null) continue;
        if (!keys.has(String(ref.primaryKey))) return [`${call.id}/${i} 引用了所问时段之外的对象。请按该时段命中的主键选择行。`];
        rowLinked = true;
      }
      if (anchored.size && call.tool.startsWith("fn_") && !rowLinked)
        return [`${call.id}/${i} 缺少能对应到所问时段的对象引用。请用命中对象的明细或带对象引用的函数回执核对。`];
      linked ||= rowLinked;
    }
  }
  return linked ? [] : [`请先用 query_ontology 按“${clock.text}”对应的业务时间字段做有起止的范围查询，保留名称、主体和日期条件。只引用命中对象及其明细。范围会改变答案时请向用户确认起止时间。`];
}
