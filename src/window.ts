import { dayEndPattern, normalizeEndOfDay } from "./tool-time.ts";
import type { CalendarRange, DayPeriod } from "./day-period.ts";
import { functionValues } from "./function-signature.ts";
import type { CallRecord } from "./ontology.ts";
import type { Submission } from "./receipts.ts";
import { rejectVerification, type ReportVerification } from "./rejections.ts";
import { propertyRoles } from "./roles.ts";

type Fields = Record<string, unknown>;
export type AnswerWindow = { objectType: string; property: string; gte: string; lt?: string; lte?: string };
const instant = {
  type: "string", anyOf: [{ format: "date-time" }, { pattern: dayEndPattern.source }],
  description: "带时区的时刻。日终可写成 2026-12-31T24:00:00+08:00，等同于 2027-01-01T00:00:00+08:00。",
};
export const windowSchema = {
  type: "object", required: ["objectType", "property", "gte"], additionalProperties: false,
  properties: { objectType: { type: "string", minLength: 1 }, property: { type: "string", minLength: 1 }, gte: instant, lt: instant, lte: instant },
  oneOf: [{ required: ["lt"] }, { required: ["lte"] }],
};
const obj = (v: unknown): Fields | undefined => v !== null && typeof v === "object" && !Array.isArray(v) ? v as Fields : undefined;

function predicates(filter: unknown): Fields[] {
  const node = obj(filter);
  if (!node) return [];
  return Array.isArray(node.all) ? node.all.flatMap(predicates) : node.property ? [node] : [];
}

function timestamp(value: unknown) {
  if (typeof value !== "string" || !/T\d{2}:\d{2}.*(?:Z|[+-]\d{2}:\d{2})$/i.test(value)) return NaN;
  try { return Date.parse(normalizeEndOfDay(value)); }
  catch { return NaN; }
}

function certainTimestamp(value: unknown) {
  if (typeof value !== "string" || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/i.test(value))
    return NaN;
  const date = value.slice(0, 10);
  const midnight = new Date(date + "T00:00:00Z");
  return Number.isFinite(midnight.getTime()) && midnight.toISOString().slice(0, 10) === date ? timestamp(value) : NaN;
}

function references(value: unknown, type: string): string[] {
  if (Array.isArray(value)) return value.flatMap(item => references(item, type));
  const item = obj(value);
  if (!item) return [];
  const keys = item.objectType === type && item.primaryKey != null ? [String(item.primaryKey)] : [];
  return keys.concat(Object.values(item).flatMap(child => references(child, type)));
}

const objectReads = new Set(["get_object", "search_objects", "query_ontology", "traverse_link", "search_interface_objects"]);
const functionRead = (call: CallRecord) => call.tool.startsWith("fn_") || call.tool === "run_function";
type TimeField = { objectType: string; property: string };

function objectTime(call: CallRecord, row: Fields | undefined, field: TimeField) {
  if (!row || !objectReads.has(call.tool) ||
      (row.objectType ?? call.arguments.objectType ?? (call.tool === "query_ontology" ? call.arguments.type : undefined)) !== field.objectType) return NaN;
  return certainTimestamp(obj(row.properties)?.[field.property]);
}

function outsideReads(calls: readonly CallRecord[], field: TimeField, start: number, end: number, inclusive = false) {
  const outside = (time: number) => time < start || (inclusive ? time > end : time >= end);
  const byKey = new Map<string, Set<boolean>>();
  for (const call of calls) {
    if (call.setup || call.error || !objectReads.has(call.tool)) continue;
    for (const row of call.rows) {
      const key = row.primaryKey, time = objectTime(call, row, field);
      if ((typeof key !== "string" && typeof key !== "number") || !Number.isFinite(time)) continue;
      const values = byKey.get(String(key)) ?? new Set<boolean>();
      values.add(outside(time));
      byKey.set(String(key), values);
    }
  }
  return {
    row: (call: CallRecord, row: Fields | undefined) => outside(objectTime(call, row, field)),
    key: (key: string) => {
      const times = byKey.get(key);
      return times?.size === 1 && times.has(true);
    },
  };
}

function functionMatchesWindow(call: CallRecord, window: AnswerWindow, period?: DayPeriod, calendar?: CalendarRange) {
  if (!functionRead(call) || call.error || call.setup || !call.functionParameters || (!period && !calendar)) return false;
  const { fields } = call.functionParameters, values = functionValues(call.arguments, call.functionParameters);
  const start = certainTimestamp(window.gte), end = certainTimestamp(window.lt ?? window.lte);
  if (!Number.isFinite(start) || !Number.isFinite(end)) return false;
  if (!period && (window.lt === undefined || start !== timestamp(calendar?.gte) || end !== timestamp(calendar?.lt))) return false;
  const declared = (name: string, base: "date" | "timestamp") => fields[name]?.base === base && !fields[name].array;
  const upper = window.lt === undefined ? "lte" : "lt";
  if (declared("gte", "timestamp") || declared(upper, "timestamp"))
    return declared("gte", "timestamp") && declared(upper, "timestamp") &&
      certainTimestamp(values.gte) === start && certainTimestamp(values[upper]) === end;
  // Date inputs cover whole business dates. A date alone cannot prove a narrower shift.
  if (upper !== "lt") return false;
  const dates = period
    ? period.start === "00:00" && period.end === "24:00" && { startDate: period.date, endDate: period.date }
    : calendar;
  if (!dates) return false;
  if (declared("startDate", "date") || declared("endDate", "date"))
    return declared("startDate", "date") && declared("endDate", "date") &&
      values.startDate === dates.startDate && values.endDate === dates.endDate;
  const dayParameters = Object.keys(fields).filter(name => name !== "asOf" && declared(name, "date"));
  return dates.startDate === dates.endDate && dayParameters.length === 1 && values[dayParameters[0]] === dates.startDate;
}

export function checkWindow(answer: Submission, calls: readonly CallRecord[], types: Map<string, Fields>, period?: DayPeriod,
  report?: ReportVerification, calendar?: CalendarRange, allowFunctionProof = true): string[] {
  if (!("window" in answer)) return [];
  const reject = (reason: Parameters<ReportVerification>[0], message: string) =>
    rejectVerification(report, reason, message, "TIME_CONSTRAINT");
  const window = answer.window;
  if (answer.mode !== "records" || !window || typeof window !== "object") return reject("INVALID_WINDOW", "只有记录答卷可以声明时间窗。");
  const until = window.lt ?? window.lte;
  const start = timestamp(window.gte), end = timestamp(until);
  if ((window.lt === undefined) === (window.lte === undefined) || !(start < end))
    return reject("INVALID_WINDOW", "时间窗须使用带时区的起止时间，结束条件须在 lt、lte 中选择一个。");
  const doc = types.get(window.objectType);
  if (!Array.isArray(doc?.properties) || window.property === propertyRoles(doc).knowledgeTime ||
      !doc.properties.some(p => p.apiName === window.property && obj(p.dataType)?.base === "timestamp"))
    return reject("INVALID_FIELD", "请填写当前类型可见的业务时间属性。");
  const localPeriod = period && window.lt && start === timestamp(period.gte) && end === timestamp(period.lt);
  if (period && (!localPeriod || (period.field && (period.field.objectType !== window.objectType || period.field.property !== window.property))))
    return reject("WINDOW_MISMATCH", "请采用本轮范围指引已定位的业务时段和对应的时间字段。");
  const anchored = new Set<string>();
  const anchors = new Set<string>();
  for (const call of calls) {
    const args = call.arguments, query = obj(args.query);
    if (call.error || call.setup || call.nextCursor || call.truncated || args.cursor || query?.cursor) continue;
    if (localPeriod && args.objectType === window.objectType && ["get_object", "search_objects"].includes(call.tool)) {
      for (const row of call.rows) {
        const actual = timestamp(obj(row.properties)?.[window.property]);
        if (row.primaryKey != null && actual >= start && actual < end) anchored.add(String(row.primaryKey));
      }
    }
    let conditions: Fields[];
    if (call.tool === "search_objects" && args.objectType === window.objectType) conditions = predicates(query?.filter);
    else if (call.tool === "query_ontology" && args.type === window.objectType && Array.isArray(args.where))
      conditions = args.where.filter(c => (!c.type || c.type === args.type) && !c.via?.length);
    else continue;
    const same = conditions.filter(c => c.property === window.property);
    if (!same.some(c => c.op === "gte" && timestamp(c.value) === start) ||
        !same.some(c => c.op === (window.lt !== undefined ? "lt" : "lte") && timestamp(c.value) === end)) continue;
    anchors.add(call.id);
    for (const row of call.rows) if (row.primaryKey != null) anchored.add(String(row.primaryKey));
  }
  let linked = false, functionAnchor = false;
  let known: ReturnType<typeof outsideReads> | undefined;
  for (const source of answer.sources) {
    const call = calls.find(c => c.id === source.call);
    if (!call) continue;
    const functionBound = allowFunctionProof && functionMatchesWindow(call, window, period, calendar);
    functionAnchor ||= functionBound;
    linked ||= anchors.has(call.id) || functionBound;
    for (const index of source.rows ?? call.rows.map((_, i) => i)) {
      const keys = references(call.rows[index], window.objectType);
      const unanchored = keys.filter(key => !anchored.has(key));
      if (unanchored.length) {
        known ??= outsideReads(calls, window, start, end, window.lte !== undefined);
        const outside = known.row(call, call.rows[index]) || unanchored.some(known.key);
        if (outside || !functionBound)
          return reject(outside ? "OUTSIDE_WINDOW" : "EVIDENCE_INSUFFICIENT", `${call.id}/${index} 引用了所声明时段之外的对象。`);
      }
      linked ||= keys.length > 0;
    }
  }
  return (functionAnchor || anchors.size || anchored.size) && linked ? []
    : reject("EVIDENCE_INSUFFICIENT", "请按声明的对象类型、时间属性和起止值查询，并引用命中的对象。范围不明时请提交澄清。");
}

export function checkOutsidePeriod(answer: Submission, calls: readonly CallRecord[], period: DayPeriod, report?: ReportVerification) {
  const field = period.field;
  if (answer.mode !== "records" || !field) return [];
  const known = outsideReads(calls, field, timestamp(period.gte), timestamp(period.lt));
  for (const source of answer.sources) {
    const call = calls.find(c => c.id === source.call && !c.error && !c.setup);
    if (!call) continue;
    for (const index of source.rows ?? call.rows.map((_, i) => i)) {
      const row = call.rows[index];
      if (known.row(call, row) || (functionRead(call) && references(row, field.objectType).some(known.key)))
        return rejectVerification(report, "OUTSIDE_WINDOW", `${call.id}/${index} 引用了所声明时段之外的对象。`, "TIME_CONSTRAINT");
    }
  }
  return [];
}

export function inferredPeriodWindow(answer: Submission, calls: readonly CallRecord[], types: Map<string, Fields>, period: DayPeriod) {
  const fields = new Map<string, { objectType: string; property: string }>();
  if (period.field) fields.set(period.field.objectType + "/" + period.field.property, period.field);
  else for (const call of calls) {
    if (call.tool !== "search_objects" || call.setup || call.error) continue;
    const objectType = String(call.arguments.objectType), doc = types.get(objectType);
    const query = obj(call.arguments.query);
    const bounds = predicates(query?.filter);
    for (const p of bounds) {
      // A full-day candidate read can also establish a smaller period from its projected original timestamps.
      const coversPeriod = timestamp(p.value) < timestamp(period.gte) && Array.isArray(query?.select) &&
        query.select.includes(p.property) && bounds.some(b => b.property === p.property &&
          (b.op === "lt" || b.op === "lte") && timestamp(b.value) >= timestamp(period.lt));
      if (p.op !== "gte" || !(timestamp(p.value) === timestamp(period.gte) || coversPeriod) || !Array.isArray(doc?.properties) ||
          !doc.properties.some(field => field.apiName === p.property && field.dataType?.base === "timestamp")) continue;
      const property = String(p.property);
      fields.set(objectType + "/" + property, { objectType, property });
    }
  }
  for (const field of fields.values()) {
    const window = { ...field, gte: period.gte, lt: period.lt };
    // A newly recognized function receipt must not add a window to an answer that omitted one.
    if (answer.mode === "records" && !checkWindow({ ...answer, window }, calls, types, period, undefined, undefined, false).length) return window;
  }
}
