import { propertyRoles } from "./roles.ts";
import { functionValues } from "./function-signature.ts";
import type { CallRecord } from "./ontology.ts";
import { directionIndex } from "./planner.ts";
import { entityReference, type Entity, type Submission } from "./receipts.ts";
import { rejectVerification, type ReportVerification } from "./rejections.ts";

type Fields = Record<string, unknown>;
type Subject = Pick<Entity, "type" | "key">;
const record = (x: unknown) => x && typeof x === "object" && !Array.isArray(x) ? x as Fields : undefined;
const normalize = (s: string) => s.normalize("NFKC").replace(/\s+/gu, "").toLowerCase();
const idTokens = (text: string) => text.normalize("NFKC").match(/[A-Za-z0-9]+(?:[-_./:][A-Za-z0-9]+)*/g) ?? [];
const referenceId = (s: string) => /[A-Za-z]/.test(s) && /\d|[-_./:]/.test(s) && /^[\w./:-]+$/.test(s);
const idFamily = (id: string) => id.replace(/\d+/g, "#");
const sameSubjectMessage = "所引行与本题定位到的对象不一致。请按已确认的主键或关系重新读取，并引用对应的行。";
const followUp = /[这那]一?[笔条张个批辆票份]|它|该(?:笔|条|项|对象)|第[\d一二三四五六七八九十]+个|\b(it|that one|this one|its|those)\b/iu;
const comparisons = /比较|对比|相比|分别|各自|[两二三四五六七八九十\d]+\s*(?:个|家|位|张|条|笔|种)|\b(compare|versus|vs|both|each|two|three)\b/iu;
const keyValue = (key: unknown) => typeof key === "string" || typeof key === "number" ? String(key).normalize("NFKC") : undefined;
const subjectId = (type: string, key: string) => JSON.stringify([type, key.normalize("NFKC")]);

function functionSubjectKeys(call: CallRecord, type: string) {
  const signature = call.functionParameters;
  if (!signature || (!call.tool.startsWith("fn_") && call.tool !== "run_function")) return [];
  const values = functionValues(call.arguments, signature);
  return Object.entries(signature.fields).flatMap(([name, param]) => {
    if (param.base !== "objectRef" || param.objectType !== type) return [];
    const raw = values[name];
    const items = param.array && Array.isArray(raw) ? raw : [raw];
    return items.flatMap(item => {
      const ref = record(item);
      const key = keyValue(call.tool === "run_function" ? ref?.objectType === type ? ref.primaryKey : undefined : item);
      return key === undefined ? [] : [key];
    });
  });
}

function relatedSubjects(calls: readonly CallRecord[], types: Map<string, Fields>) {
  const links = directionIndex(calls.filter(c => c.tool === "describe_ontology").flatMap(c => c.rows));
  const neighbours = new Map<string, Set<string>>();
  function connect(a: string, b: string) {
    if (!neighbours.has(a)) neighbours.set(a, new Set());
    if (!neighbours.has(b)) neighbours.set(b, new Set());
    neighbours.get(a)!.add(b);
    neighbours.get(b)!.add(a);
  }
  function joinedKeys(type: string, value: unknown, traversed = false): string[] {
    const filter = record(value);
    if (!filter) return [];
    if (Array.isArray(filter.all)) return filter.all.flatMap(part => joinedKeys(type, part, traversed));
    const related = record(filter.related);
    if (related?.quantifier === "any") {
      const edge = links.get(type)?.find(edge => edge.side === related.side);
      return edge ? joinedKeys(edge.to, related.filter, true) : [];
    }
    const pk = types.get(type)?.primaryKey, key = keyValue(filter.value);
    return traversed && pk && filter.property === pk && filter.op === "eq" && key !== undefined ? [subjectId(type, key)] : [];
  }
  for (const call of calls) {
    if (call.tool === "traverse_link") {
      const start = entityReference(record(call.arguments.object) ?? {});
      if (!start) continue;
      for (const row of call.rows) {
        const target = entityReference(row);
        if (target) connect(subjectId(start.type, start.key), subjectId(target.type, target.key));
      }
    } else if (call.tool === "search_objects" && typeof call.arguments.objectType === "string") {
      const type = call.arguments.objectType;
      const targets = joinedKeys(type, record(call.arguments.query)?.filter);
      for (const row of call.rows) {
        const start = entityReference(row);
        if (start?.type === type) for (const target of targets) connect(subjectId(type, start.key), target);
      }
    }
  }
  return (type: string, start: string, target: string) => {
    const wanted = subjectId(type, target), seen = new Set([subjectId(type, start)]);
    for (const id of seen) {
      if (id === wanted) return true;
      for (const neighbour of neighbours.get(id) ?? []) seen.add(neighbour);
    }
    return false;
  };
}

export function selectedSubjects(answer: Submission, calls: readonly CallRecord[]): Subject[] {
  return answer.sources.flatMap(source => {
    const call = calls.find(c => c.id === source.call);
    if (!call) return [];
    const rows = source.rows ? source.rows.map(i => call.rows[i]) : call.rows;
    return rows.flatMap(row => row && entityReference(row) || []);
  });
}

export function checkAnswerSubjects(answer: Submission, calls: readonly CallRecord[], types: Map<string, Fields>,
  question: string, prior: readonly Subject[] = [], located: readonly Subject[] = [],
  report?: ReportVerification, functionLocated: readonly Subject[] = located) {
  if (answer.mode === "conversation" || !answer.sources.length) return [];
  const tokens = new Set(idTokens(question)), words = normalize(question);
  const mentioned = (value: string) => referenceId(value) || /^[\da-z]+$/i.test(value)
    ? tokens.has(value) : normalize(value).length >= 2 && words.includes(normalize(value));
  const expected = new Map<string, Set<string>>();
  function allow(type: string, key: string) {
    if (!expected.has(type)) expected.set(type, new Set());
    expected.get(type)!.add(key);
  }
  for (const subject of located) allow(subject.type, subject.key);
  function anchored(value: unknown, doc?: Fields): boolean {
    const p = record(value);
    if (!p) return false;
    if (Array.isArray(p.all)) return p.all.some(part => anchored(part, doc));
    if (Array.isArray(p.any)) return p.any.length > 0 && p.any.every(part => anchored(part, doc));
    const related = record(p.related);
    if (related) return related.quantifier === "any" && anchored(related.filter);
    const values = p.op === "in" && Array.isArray(p.value) ? p.value : p.op === "eq" ? [p.value] : [];
    return values.length > 0 && values.every(v => (typeof v === "string" || typeof v === "number") &&
      (p.property === doc?.primaryKey || p.property === doc?.titleProperty || referenceId(String(v))) && mentioned(String(v)));
  }

  // A business filter, key lookup or traversal establishes which identities its rows prove.
  const grounded = new Map<string, Set<string>>();
  function businessFilter(value: unknown, knowledgeTime?: unknown): boolean {
    const p = record(value);
    if (!p) return false;
    if (Array.isArray(p.all)) return p.all.some(part => businessFilter(part, knowledgeTime));
    if (Array.isArray(p.any)) return p.any.length > 0 && p.any.every(part => businessFilter(part, knowledgeTime));
    if (p.related) return record(p.related)?.quantifier === "any";
    return typeof p.property === "string" && p.property !== knowledgeTime;
  }
  const successful = calls.filter(c => !c.setup && !c.error);
  for (const call of successful) {
    const type = String(call.arguments.objectType);
    const doc = types.get(type);
    if (!doc || !["search_objects", "get_object"].includes(call.tool)) continue;
    const scoped = call.tool === "get_object" ? mentioned(String(call.arguments.primaryKey)) :
      anchored(record(call.arguments.query)?.filter, doc);
    const hasFilter = call.tool === "get_object" || businessFilter(record(call.arguments.query)?.filter, propertyRoles(doc).knowledgeTime);
    for (const row of call.rows) {
      const ref = entityReference(row);
      if (!ref) continue;
      if (hasFilter) {
        if (!grounded.has(ref.type)) grounded.set(ref.type, new Set());
        grounded.get(ref.type)!.add(ref.key);
      }
      if (scoped || mentioned(ref.key) || mentioned(ref.title)) allow(ref.type, ref.key);
      // A syntactically valid sibling can be the only row returned. Its identifier family
      // still lets us compare the explicit key without guessing the domain from a prefix.
      if (referenceId(ref.key) && /\d/.test(ref.key))
        for (const token of tokens) if (idFamily(token) === idFamily(ref.key)) allow(ref.type, token);
    }
  }
  if (!expected.size && followUp.test(question))
    for (const ref of prior) allow(ref.type, ref.key);

  // A traversal from an established subject also proves its returned neighbours,
  // including a parent or child of the same object type.
  for (const call of successful) {
    if (call.tool !== "traverse_link") continue;
    const start = record(call.arguments.object);
    if (!start) continue;
    const sourceType = String(start.objectType), sourceKey = String(start.primaryKey);
    const fromQuestion = expected.get(sourceType)?.has(sourceKey);
    if (!fromQuestion && !grounded.get(sourceType)?.has(sourceKey)) continue;
    for (const row of call.rows) {
      const ref = entityReference(row);
      if (!ref) continue;
      if (fromQuestion) allow(ref.type, ref.key);
      if (!grounded.has(ref.type)) grounded.set(ref.type, new Set());
      grounded.get(ref.type)!.add(ref.key);
    }
  }
  for (const source of answer.sources) {
    const page = successful.find(c => c.id === source.call);
    if (!page || page.tool !== "search_objects") continue;
    const type = String(page.arguments.objectType);
    const known = grounded.get(type);
    if (!known?.size) continue;
    const filter = record(page.arguments.query)?.filter;
    // Independent business queries can establish distinct subjects in a comparison.
    if (businessFilter(filter, propertyRoles(types.get(type) ?? {}).knowledgeTime)) continue;
    const rows = source.rows ? source.rows.map(index => page.rows[index]) : page.rows;
    if (rows.some(row => row?.primaryKey != null && !known.has(String(row.primaryKey)) &&
        !expected.get(type)?.has(String(row.primaryKey))))
      return rejectVerification(report, "OBJECT_MISMATCH", "所引对象不在本轮按业务条件定位的结果中。请引用对应查询行，或用业务条件单独核实新对象。");
  }
  if (selectedSubjects(answer, calls).some(ref => expected.has(ref.type) && !expected.get(ref.type)!.has(ref.key)))
    return rejectVerification(report, "OBJECT_MISMATCH", sameSubjectMessage);
  if (answer.mode !== "records" || !functionLocated.length || comparisons.test(question)) return [];

  const current = new Map<string, Set<string>>();
  for (const { type, key } of functionLocated) {
    if (!current.has(type)) current.set(type, new Set());
    current.get(type)!.add(key.normalize("NFKC"));
  }
  const continued = followUp.test(question) || /^\s*(?:[这那]|继续|接着|再查|再看)/u.test(question);
  let related: ReturnType<typeof relatedSubjects> | undefined;
  for (const source of answer.sources) {
    const call = successful.find(c => c.id === source.call);
    if (!call?.functionParameters) continue;
    for (const [type, keys] of current) {
      if (keys.size !== 1) continue;
      const [key] = keys;
      const inputs = functionSubjectKeys(call, type);
      if (!inputs.length || inputs.includes(key)) continue;
      if (inputs.some(input => [...(expected.get(type) ?? [])].some(value => input === value.normalize("NFKC")) ||
          mentioned(input) || (continued && prior.some(ref => ref.type === type && ref.key.normalize("NFKC") === input)))) continue;
      // A name explicitly supplied for a second object may have been confirmed by a key guard.
      if (successful.some(read => read.tool === "find_objects" && read.arguments.objectType === type &&
          read.rows.some(row => inputs.includes(keyValue(row.primaryKey) ?? "") && typeof row.title === "string" && mentioned(row.title)))) continue;
      related ??= relatedSubjects(successful, types);
      if (!inputs.some(input => related!(type, key, input))) return rejectVerification(report, "OBJECT_MISMATCH", sameSubjectMessage);
    }
  }
  return [];
}
