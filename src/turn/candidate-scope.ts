import type { openOntology, ScopeGuidance } from "../ontology.ts";
import type { CalendarRange } from "../day-period.ts";
import { ToolRejection } from "../rejections.ts";

type Session = Pick<Awaited<ReturnType<typeof openOntology>>, "lookup">;
type Predicate = Record<string, unknown>;
const norm = (s: string) => s.normalize("NFKC").toLowerCase().replace(/\s+/gu, "");

// Scope authors name the demand field, date and available qualifier columns. No industry type is implicit.
export function candidateRule(guide?: ScopeGuidance) {
  const clauses = guide?.text.match(/候选范围\s*[：:]\s*([^。\n]+)/u)?.[1].split(/[；;]/u);
  const root = clauses?.[0].trim().match(/^(\w+)=(\w+)\.(\w+)@(\w+)$/u);
  if (!root || !clauses) return;
  const qualifiers = clauses.slice(1).flatMap(c => {
    const spec = c.trim().match(/^(\w+)\.(\w+)=(\w+)$/u);
    return spec ? [{ type: spec[1], title: spec[2], foreign: spec[3] }] : [];
  });
  return { type: root[1], source: root[2], key: root[3], date: root[4], qualifiers };
}

export async function candidateKeys(session: Session, rule: NonNullable<ReturnType<typeof candidateRule>>,
  question: string, range: CalendarRange | undefined, signal?: AbortSignal) {
  const conditions: Predicate[] = range ? [
    { property: rule.date, op: "gte", value: range.gte }, { property: rule.date, op: "lt", value: range.lt },
  ] : [];
  const text = norm(question);
  for (const qualifier of rule.qualifiers) {
    const page = await session.lookup("search_objects", { objectType: qualifier.type,
      query: { select: [qualifier.title], pageSize: 200 } }, signal, "preparation");
    if (page.entry.nextCursor) throw new ToolRejection("QUERY_SCOPE_TOO_LARGE", "限定名称超过本次可核对范围，请给出更具体的名称。");
    const titles = page.entry.rows.map(r => ({ key: r.primaryKey, title: norm(String(r.title ?? "")) }));
    const keys = titles.filter(({ title }) => {
      if (title && text.includes(title)) return true;
      // Accept the longest mentioned prefix only when it identifies a single master record.
      for (let length = title.length - 1; length >= 2; length--) {
        const prefix = title.slice(0, length);
        if (text.includes(prefix) && titles.filter(t => t.title.startsWith(prefix)).length === 1) return true;
      }
      return false;
    }).map(t => t.key);
    if (keys.length) conditions.push({ any: keys.map(value => ({ property: qualifier.foreign, op: "eq", value })) });
  }
  if (!conditions.length) return;
  const result = await session.lookup("search_objects", { objectType: rule.source,
    query: { select: [rule.key, rule.date], filter: { all: conditions }, pageSize: 200 } }, signal, "preparation");
  if (result.entry.nextCursor) throw new ToolRejection("QUERY_SCOPE_TOO_LARGE", "限定范围内的记录超过 200 行，请缩小对象范围或日期。");
  return [...new Set(result.entry.rows.flatMap(row => {
    const key = (row.properties as Record<string, unknown> | undefined)?.[rule.key];
    return typeof key === "string" || typeof key === "number" ? [key] : [];
  }))];
}
