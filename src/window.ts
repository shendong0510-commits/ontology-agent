import { dayEndPattern, normalizeEndOfDay } from "./tool-time.ts";
import type { DayPeriod } from "./day-period.ts";
import type { CallRecord } from "./ontology.ts";
import type { Submission } from "./receipts.ts";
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

function references(value: unknown, type: string): string[] {
  if (Array.isArray(value)) return value.flatMap(item => references(item, type));
  const item = obj(value);
  if (!item) return [];
  const keys = item.objectType === type && item.primaryKey != null ? [String(item.primaryKey)] : [];
  return keys.concat(Object.values(item).flatMap(child => references(child, type)));
}

export function checkWindow(answer: Submission, calls: readonly CallRecord[], types: Map<string, Fields>, period?: DayPeriod): string[] {
  if (!("window" in answer)) return [];
  const window = answer.window;
  if (answer.mode !== "records" || !window || typeof window !== "object") return ["只有记录答卷可以声明时间窗。"];
  const until = window.lt ?? window.lte;
  if ((window.lt === undefined) === (window.lte === undefined) || !(timestamp(window.gte) < timestamp(until)))
    return ["时间窗须使用带时区的起止时间，结束条件须在 lt、lte 中选择一个。"];
  const doc = types.get(window.objectType);
  if (!Array.isArray(doc?.properties) || window.property === propertyRoles(doc).knowledgeTime ||
      !doc.properties.some(p => p.apiName === window.property && obj(p.dataType)?.base === "timestamp"))
    return ["请填写当前类型可见的业务时间属性。"];
  const localPeriod = period && window.lt && timestamp(window.gte) === timestamp(period.gte) && timestamp(until) === timestamp(period.lt);
  if (period && (!localPeriod || (period.field && (period.field.objectType !== window.objectType || period.field.property !== window.property))))
    return ["请采用本轮范围指引已定位的业务时段和对应的时间字段。"];
  const anchored = new Set<string>();
  const anchors = new Set<string>();
  for (const call of calls) {
    const args = call.arguments, query = obj(args.query);
    if (call.error || call.setup || call.nextCursor || call.truncated || args.cursor || query?.cursor) continue;
    if (localPeriod && args.objectType === window.objectType && ["get_object", "search_objects"].includes(call.tool)) {
      for (const row of call.rows) {
        const actual = timestamp(obj(row.properties)?.[window.property]);
        if (row.primaryKey != null && actual >= timestamp(window.gte) && actual < timestamp(until)) anchored.add(String(row.primaryKey));
      }
    }
    let conditions: Fields[];
    if (call.tool === "search_objects" && args.objectType === window.objectType) conditions = predicates(query?.filter);
    else if (call.tool === "query_ontology" && args.type === window.objectType && Array.isArray(args.where))
      conditions = args.where.filter(c => (!c.type || c.type === args.type) && !c.via?.length);
    else continue;
    const same = conditions.filter(c => c.property === window.property);
    if (!same.some(c => c.op === "gte" && timestamp(c.value) === timestamp(window.gte)) ||
        !same.some(c => c.op === (window.lt !== undefined ? "lt" : "lte") && timestamp(c.value) === timestamp(until))) continue;
    anchors.add(call.id);
    for (const row of call.rows) if (row.primaryKey != null) anchored.add(String(row.primaryKey));
  }
  let linked = false;
  for (const source of answer.sources) {
    const call = calls.find(c => c.id === source.call);
    if (!call) continue;
    linked ||= anchors.has(call.id);
    for (const index of source.rows ?? call.rows.map((_, i) => i)) {
      const keys = references(call.rows[index], window.objectType);
      if (keys.some(key => !anchored.has(key))) return [`${call.id}/${index} 引用了所声明时段之外的对象。`];
      linked ||= keys.length > 0;
    }
  }
  return (anchors.size || anchored.size) && linked ? [] : ["请按声明的对象类型、时间属性和起止值查询，并引用命中的对象。范围不明时请提交澄清。"];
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
    if (answer.mode === "records" && !checkWindow({ ...answer, window }, calls, types, period).length) return window;
  }
}
