import type { CallRecord, openOntology } from "./ontology.ts";
import { propertyRoles } from "./roles.ts";
import { knowledgeCutoff } from "./planner.ts";
import { entityReference, type Entity, type Submission } from "./receipts.ts";

type Fields = Record<string, unknown>;
type Session = Pick<Awaited<ReturnType<typeof openOntology>>, "lookup" | "asOf">;
type Match = Entity & { row: number };
export interface Resolution {
  type: string;
  term: string;
  status: "exact" | "prefix" | "similar" | "missing" | "narrow";
  call: string;
  exactCall: string;
  candidateCall?: string;
  candidates: Match[];
}

const poolSize = 48;
const choiceLimit = 8;
const obj = (value: unknown): Fields | undefined =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Fields : undefined;
const normalized = (value: string) => value.normalize("NFKC").toLowerCase().replace(/\s+/gu, "");
const labelsOf = (field: Fields): string[] =>
  [field.displayName, ...(Array.isArray(field.aliases) ? field.aliases : [])].filter((v): v is string => typeof v === "string" && v.trim() !== "");
// Preserve punctuation and case in identifiers. A nearby number can be a different order.
function identifier(text: string) {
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
  if (matches.length > 1) throw new Error(`多个可见对象类型使用这个名称，请核对角色后指定 API 名：${matches.map(t => t.apiName).join("、")}`);
  return matches[0];
}

function similarity(term: string, title: string) {
  if (term === title) return 3;
  if (title.includes(term)) return 2 + term.length / title.length;
  if (term.length < 3 || Math.abs(term.length - title.length) > 1) return 0;
  const [short, long] = term.length <= title.length ? [term, title] : [title, term];
  let i = 0;
  while (i < short.length && short[i] === long[i]) i++;
  const suffix = long.slice(i + 1);
  if (short.length < long.length) return Number(short.slice(i) === suffix);
  if (short.slice(i + 1) === suffix) return 1;
  return Number(short[i] === long[i + 1] && short[i + 1] === long[i] && short.slice(i + 2) === long.slice(i + 2));
}

function isNamePrefix(term: string, title: string) {
  const prefix = term.normalize("NFKC").trim();
  const name = title.normalize("NFKC").trim();
  if (Array.from(prefix).length < 3 || !name.startsWith(prefix)) return false;
  const rest = name.slice(prefix.length);
  // Chinese names can continue without a space. Don't turn a partial model
  // number or half an English word into a confirmed business object.
  return /^[\s\p{P}]/u.test(rest) || (/\p{Script=Han}$/u.test(prefix) && /^\p{Script=Han}/u.test(rest));
}

function fragments(term: string) {
  const chunks = term.normalize("NFKC").match(/[\p{L}\p{N}]+/gu) ?? [];
  const grams = new Set<string>();
  for (const chunk of chunks) {
    const chars = Array.from(chunk);
    for (let i = 1; i < chars.length; i++) {
      const pair = chars[i - 1] + chars[i];
      for (const value of [pair, pair.toLowerCase(), pair.toUpperCase()]) grams.add(value);
    }
  }
  return [...grams];
}

export async function resolveMention(session: Session, doc: Fields, term: string, signal?: AbortSignal): Promise<Resolution> {
  const type = String(doc.apiName), key = String(doc.primaryKey), title = String(doc.titleProperty ?? key);
  const fields = [...new Set([key, title])];
  const props = new Map<string, Fields>((Array.isArray(doc.properties) ? doc.properties : []).map(p => [p.apiName, p]));
  const base = (field: string) => obj(props.get(field)?.dataType)?.base;
  const cutoff = knowledgeCutoff(doc, session.asOf);
  const read = (filter: Fields, pageSize: number) => session.lookup("search_objects", {
    objectType: type, query: { filter: cutoff ? { all: [filter, cutoff] } : filter, pageSize, select: fields },
  }, signal);
  const predicates = fields.flatMap(property => {
    if (base(property) !== "integer") return [{ property, op: "eq", value: term as string | number }];
    return /^-?\d+$/.test(term) && Number.isSafeInteger(Number(term)) ? [{ property, op: "eq", value: Number(term) }] : [];
  });
  if (!predicates.length) throw new Error("该类型使用整数编号，请提供完整的数字编号。");
  const exact = await read({ any: predicates }, 20);
  const result = (status: Resolution["status"], call = exact.entry.id, candidates: Match[] = []): Resolution =>
    ({ type, term, status, call, exactCall: exact.entry.id, candidates });
  const indexed = (call: CallRecord) => call.rows.flatMap((row, i) => {
    const entity = entityReference(row);
    return entity ? [{ ...entity, row: i }] : [];
  });
  if (exact.total) {
    if (exact.nextCursor || exact.total > choiceLimit) return result("narrow");
    return result("exact", exact.entry.id, indexed(exact.entry));
  }
  // Only names get a lexical fallback. Compare every row of a bounded, scoped result;
  // the first page of a larger result says nothing about the best match.
  const needle = normalized(term);
  if (title === key || base(title) !== "string" || identifier(term) || needle.length < 2 || needle.length > 40)
    return result("missing");
  const grams = fragments(term);
  if (!grams.length) return result("missing");
  const found = await read({ any: grams.slice(0, 48).map(value => ({ property: title, op: "contains", value })) }, poolSize);
  const candidateCall = found.entry.id;
  if (found.nextCursor || found.total > poolSize) return { ...result("narrow", candidateCall), candidateCall };
  const rows = indexed(found.entry);
  const sameName = rows.filter(entity => normalized(entity.title) === needle);
  if (sameName.length) {
    if (sameName.length > choiceLimit) return { ...result("narrow", candidateCall), candidateCall };
    return { ...result("exact", candidateCall, sameName), candidateCall };
  }
  const candidates = rows.map(entity => ({ entity, score: similarity(needle, normalized(entity.title)) }))
    .filter(item => item.score > 0).sort((a, b) => b.score - a.score || a.entity.row - b.entity.row)
    .map(item => item.entity);
  if (candidates.length > choiceLimit) return { ...result("narrow", candidateCall), candidateCall };
  if (candidates.length === 1 && isNamePrefix(term, candidates[0].title))
    return { ...result("prefix", candidateCall, candidates), candidateCall };
  return { ...(candidates.length ? result("similar", candidateCall, candidates) : result("missing")), candidateCall };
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
// search that also filters by supplier or a delivery window cannot establish that.
function equalities(call: CallRecord, doc: Fields) {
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
      else if (primary && call.total === 0) missing.set(id, [...(missing.get(id) ?? []), call.id]);
    }
  }
  return { missing: [...missing].filter(([id]) => !matched.has(id)).map(([, ids]) => ids), objects };
}

export function checkRequestedIds(answer: Submission, calls: readonly CallRecord[], types: Map<string, Fields>, question: string) {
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
    return [`指定编号未命中。用原编号核对其他已发布的业务编号字段，或引用空查询 ${missedCalls.map(ids => ids[0]).join("、")}。其他编号的记录不能证明该对象的事实。`];
  return [];
}
