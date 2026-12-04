import { propertyRoles } from "./roles.ts";
import type { CallRecord } from "./ontology.ts";
import { entityReference, type Entity, type Submission } from "./receipts.ts";

type Fields = Record<string, unknown>;
type Subject = Pick<Entity, "type" | "key">;
const record = (x: unknown) => x && typeof x === "object" && !Array.isArray(x) ? x as Fields : undefined;
const normalize = (s: string) => s.normalize("NFKC").replace(/\s+/gu, "").toLowerCase();
const idTokens = (text: string) => text.normalize("NFKC").match(/[A-Za-z0-9]+(?:[-_./:][A-Za-z0-9]+)*/g) ?? [];
const referenceId = (s: string) => /[A-Za-z]/.test(s) && /\d|[-_./:]/.test(s) && /^[\w./:-]+$/.test(s);
const idFamily = (id: string) => id.replace(/\d+/g, "#");

export function selectedSubjects(answer: Submission, calls: readonly CallRecord[]): Subject[] {
  return answer.sources.flatMap(source => {
    const call = calls.find(c => c.id === source.call);
    if (!call) return [];
    const rows = source.rows ? source.rows.map(i => call.rows[i]) : call.rows;
    return rows.flatMap(row => row && entityReference(row) || []);
  });
}

export function checkAnswerSubjects(answer: Submission, calls: readonly CallRecord[], types: Map<string, Fields>,
  question: string, prior: readonly Subject[] = [], located: readonly Subject[] = []) {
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
  if (!expected.size && /[这那]一?[笔条张个批辆票份]|它|该(?:笔|条|项|对象)|第[\d一二三四五六七八九十]+个|\b(it|that one|this one|its|those)\b/iu.test(question))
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
      return ["所引对象不在本轮按业务条件定位的结果中。请引用对应查询行，或用业务条件单独核实新对象。"];
  }
  return selectedSubjects(answer, calls).some(ref => expected.has(ref.type) && !expected.get(ref.type)!.has(ref.key))
    ? ["所引行与本题定位到的对象不一致。请按已确认的主键或关系重新读取，并引用对应的行。"] : [];
}
