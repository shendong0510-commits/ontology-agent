import type { CallRecord, openOntology } from "./ontology.ts";
import { propertyRoles } from "./roles.ts";
import { entityReference, type Entity, type Submission } from "./receipts.ts";
import { rejectVerification, ToolRejection, type ReportVerification } from "./rejections.ts";

type Fields = Record<string, unknown>;
type Session = Pick<Awaited<ReturnType<typeof openOntology>>, "lookup">;
type Match = Entity & { row: number };
export interface Resolution {
  type: string;
  term: string;
  status: "exact" | "prefix" | "contains" | "similar" | "missing" | "narrow";
  call: string;
  exactCall: string;
  candidateCall?: string;
  nameMatch?: boolean;
  candidates: Match[];
}

const choiceLimit = 8;
const obj = (value: unknown): Fields | undefined =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Fields : undefined;
const normalized = (value: string) => value.normalize("NFKC").toLowerCase().replace(/\s+/gu, "");
const labelsOf = (field: Fields): string[] =>
  [field.displayName, ...(Array.isArray(field.aliases) ? field.aliases : [])].filter((v): v is string => typeof v === "string" && v.trim() !== "");
// Preserve punctuation and case in identifiers. A nearby number can be a different order.
export function identifier(text: string) {
  const value = text.normalize("NFKC");
  return /^(?=.*\d)[a-z\d][a-z\d/_.:-]*$/i.test(value) || /^[A-Z]+(?:[-_/][A-Z]+)+$/.test(value);
}

export function vocabularyMatches(catalog: Fields[], question: string) {
  const text = normalized(question);
  return catalog.flatMap(type => {
    const properties: Fields[] = Array.isArray(type.properties) ? type.properties : [];
    return [type, ...properties].flatMap(field => {
      const terms = labelsOf(field).filter(v => normalized(v).length >= 2 && text.includes(normalized(v)));
      if (!terms.length) return [];
      return [{ field: field === type ? String(type.apiName) : type.apiName + "." + field.apiName, terms }];
    });
  }).sort((a, b) => Math.max(...b.terms.map(t => t.length)) - Math.max(...a.terms.map(t => t.length))).slice(0, 16);
}

export function resolveType(types: Map<string, Fields>, requested: string) {
  const direct = types.get(requested);
  if (direct) return direct;
  const name = normalized(requested);
  const matches = [...types.values()].filter(type => labelsOf(type).some(label => normalized(label) === name));
  if (matches.length > 1) throw new ToolRejection("INVALID_OBJECT_TYPE",
    `多个可见对象类型使用这个名称，请核对角色后指定 API 名：${matches.map(t => t.apiName).join("、")}`);
  return matches[0];
}

function completePrefix(term: string, matched: string): boolean {
  const needle = normalized(term);
  if (Array.from(needle).length < 3) return false;
  const chars = Array.from(matched.normalize("NFKC").toLowerCase());
  let prefix = "";
  for (const [i, char] of chars.entries()) {
    if (!/\s/u.test(char)) prefix += char;
    if (prefix.length < needle.length) continue;
    const next = chars[i + 1] ?? "";
    // A following Han character is a valid boundary. Digits and letters inside a model or word are not.
    return prefix === needle && !!next && (/\p{Script=Han}/u.test(next) || !/[\p{L}\p{N}]/u.test(next));
  }
  return false;
}

export async function resolveMention(session: Session, doc: Fields, term: string, signal?: AbortSignal, primaryKeys?: (string | number)[]): Promise<Resolution> {
  const type = String(doc.apiName);
  const { entry } = await session.lookup("find_objects", { objectType: type, text: term, limit: choiceLimit, ...(primaryKeys && { primaryKeys }) }, signal);
  const result = (status: Resolution["status"], candidates: Match[] = [], nameMatch = false): Resolution => ({
    type, term, status, candidates, call: entry.id, exactCall: entry.id,
    ...(entry.rows.length > 0 && { candidateCall: entry.id }), ...(nameMatch && { nameMatch }),
  });
  const incomplete = entry.truncated || entry.exhaustive === false || entry.rows.length > choiceLimit;
  const hits = entry.rows.flatMap((row, i) => {
    const entity = entityReference({ ...row, objectType: type });
    const field = (Array.isArray(doc.properties) ? doc.properties as Fields[] : []).find(p => p.apiName === row.matchedProperty);
    const name = field?.semanticRole === "name" || (typeof row.matchedProperty === "string" &&
      row.matchedProperty === doc.titleProperty && row.matchedProperty !== doc.primaryKey &&
      field?.semanticRole !== "identifier" && field?.semanticRole !== "sourceRecordId");
    return entity ? [{ match: row.match, name, text: String(row.matchedText), entity: { ...entity, row: i } }] : [];
  });
  const exact = hits.filter(hit => hit.match === "exact");
  if (exact.length) {
    const [first] = exact;
    // The platform sorts exact matches before weaker ones. A cut-off tail of codes
    // cannot displace a single exact match at the head of the returned page.
    if (exact.length === 1 && first.entity.row === 0 && entry.rows[1]?.match !== "exact" &&
        (!first.name || (!incomplete && hits.length === 1))) return result("exact", [first.entity], first.name);
    const choices = exact.every(hit => !hit.name) ? exact : hits;
    return result("similar", choices.slice(0, choiceLimit).map(hit => hit.entity));
  }
  if (incomplete) return result("narrow");
  if (!hits.length) return result("missing");
  const [only] = hits;
  if (hits.length === 1 && only.name && (only.match === "prefix" || only.match === "contains"))
    return result(only.match, [only.entity], true);
  const prefixes = hits.filter(hit => hit.match === "prefix");
  if (prefixes.length === 1 && !prefixes[0].name && completePrefix(term, prefixes[0].text))
    return result("prefix", [prefixes[0].entity]);
  return result("similar", hits.map(hit => hit.entity));
}

export async function verifyPrimaryKey(session: Session, doc: Fields, key: string, signal?: AbortSignal) {
  const type = String(doc.apiName);
  const property = doc.primaryKey;
  if (typeof property !== "string") throw new ToolRejection("INVALID_FIELD", `当前本体目录未提供 ${type} 的主键字段。`);
  const properties: Fields[] = Array.isArray(doc.properties) ? doc.properties : [];
  const field = properties.find(p => p.apiName === property);
  const primaryKey = obj(field?.dataType)?.base === "integer" ? Number(key) : key;
  if (typeof primaryKey === "number" && (!Number.isSafeInteger(primaryKey) || String(primaryKey) !== key))
    throw new ToolRejection("PRIMARY_KEY_INVALID", `${type} 的主键须为整数的完整十进制表示。`);
  // Use the resolver's scoped, time-bound lookup. Restrict it to the exact key so
  // a matching title or a truncated set of similar codes cannot prove identity.
  const { entry } = await session.lookup("find_objects", {
    objectType: type, text: key, primaryKeys: [primaryKey], properties: [property], limit: 2,
  }, signal);
  const subject = `${type} 主键 ${key} [${entry.id}]`;
  if (entry.rows.length > 1 || (entry.total ?? 0) > 1)
    throw new ToolRejection("PRIMARY_KEY_NOT_UNIQUE", `${subject} 查到多条记录，无法确认唯一对象。`);
  if (!entry.exhaustive || entry.truncated || entry.nextCursor || (entry.total !== undefined && entry.total !== entry.rows.length))
    throw new ToolRejection("PRIMARY_KEY_CHECK_INCOMPLETE", `${subject} 的核对结果不完整，无法确认唯一对象。`);
  const row = entry.rows[0];
  const entity = row && entityReference(row);
  if (entity?.type !== type || row.primaryKey !== primaryKey || row.match !== "exact" || row.matchedProperty !== property) {
    if (!row) entry.primaryKeyCheck = "missing";
    throw new ToolRejection("PRIMARY_KEY_NOT_FOUND", `${subject} 在本轮时点和消费范围内查不到完全匹配的主键。`);
  }
  entry.primaryKeyCheck = "exact";
  return { entity, call: entry.id };
}

export function clarificationFor(pending: Iterable<Resolution>): Submission | undefined {
  const matches = [...pending];
  if (!matches.length) return;
  const options = matches.find(m => m.candidates.length);
  if (!options) return { mode: "clarify", reason: "需补充业务条件", sources: [] };
  return { mode: "clarify", reason: "需要明确对象",
    sources: [{ call: options.call, rows: options.candidates.map(entity => entity.row) }] };
}

// Only a whole identity lookup establishes that an identifier is missing. An empty
// search restricted by other properties cannot establish that.
function equalities(call: CallRecord, doc: Fields) {
  if (call.tool === "find_objects" && !call.arguments.properties && !call.arguments.primaryKeys && call.exhaustive && !call.truncated && !call.rows.length)
    return [{ term: String(call.arguments.text), primary: true }];
  if (call.tool !== "search_objects") return [];
  const filter = obj(obj(call.arguments.query)?.filter);
  const parts: unknown[] = Array.isArray(filter?.all) ? filter.all : [filter];
  const identities = parts.map(obj).filter(p => !(p?.property === propertyRoles(doc).knowledgeTime && p?.op === "lte"));
  if (identities.length !== 1) return [];
  const group = identities[0];
  const predicates = (Array.isArray(group?.any) ? group.any : [group]).map(obj);
  if (!predicates.length || predicates.some(p => p?.op !== "eq" || typeof p.property !== "string")) return [];
  const first = predicates[0]!;
  if (predicates.some(p => String(p!.value) !== String(first.value))) return [];
  const primary = predicates.every(p => p!.property === doc.primaryKey || p!.property === doc.titleProperty);
  return [{ term: String(first.value), primary }];
}

export function identifierEvidence(calls: readonly CallRecord[], types: Map<string, Fields>, question: string) {
  const tokens = new Set(question.normalize("NFKC").match(/[a-z\d]+(?:[-_./][a-z\d]+)*/gi) ?? []);
  const missing = new Map<string, string[]>();
  const matched = new Set<string>();
  const objects = new Set<string>();
  for (const call of calls) {
    if (call.setup || call.error) continue;
    const type = String(call.arguments.objectType), doc = types.get(type);
    if (!doc) continue;
    const terms = call.tool === "get_object" ? [{ term: String(call.arguments.primaryKey), primary: true }] : equalities(call, doc);
    for (const { term, primary } of terms) {
      if (!identifier(term) || !tokens.has(term.normalize("NFKC"))) continue;
      const id = type + "/" + term;
      if (call.rows.length) {
        matched.add(id);
        for (const row of call.rows) {
          const ref = entityReference(row);
          if (ref) objects.add(ref.type + "/" + ref.key);
        }
      }
      else if (primary && (call.total === 0 || call.tool === "find_objects")) missing.set(id, [...(missing.get(id) ?? []), call.id]);
    }
  }
  return { missing: [...missing].filter(([id]) => !matched.has(id)).map(([, ids]) => ids), objects };
}

export function checkRequestedIds(answer: Submission, calls: readonly CallRecord[], types: Map<string, Fields>, question: string,
  report?: ReportVerification) {
  if (answer.mode !== "records") return [];
  const cited = new Set(answer.sources.map(source => source.call));
  const { missing: missedCalls, objects } = identifierEvidence(calls, types, question);
  if (!missedCalls.length) return [];
  const unrelated = answer.sources.some(source => {
    const page = calls.find(c => c.id === source.call);
    if (!page) return true;
    return (source.rows ?? page.rows.map((_, i) => i)).some(i => {
      const ref = entityReference(page.rows[i]);
      return !ref || !objects.has(ref.type + "/" + ref.key);
    });
  });
  if (missedCalls.some(ids => !ids.some(id => cited.has(id))) || unrelated)
    return rejectVerification(report, "PRIMARY_KEY_NOT_FOUND",
      `指定编号未命中。用原编号核对其他已发布的业务编号字段，或引用空查询 ${missedCalls.map(ids => ids[0]).join("、")}。其他编号的记录不能证明该对象的事实。`, "OBJECT_MISMATCH");
  return [];
}
