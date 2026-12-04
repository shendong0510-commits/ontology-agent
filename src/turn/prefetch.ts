import type { openOntology } from "../ontology.ts";

type Session = Pick<Awaited<ReturnType<typeof openOntology>>, "hintPage" | "definitions">;
type Hint = { objectType: string; primaryKey: string | number; title: string; matchedProperty: string };

function fragment(question: string, labels: string[]) {
  const quoted = question.match(/[“「《"'‘]([^”」》"'’]{1,100})[”」》"'’]/u);
  if (quoted) return quoted[1].trim();
  const identifier = question.match(/[A-Za-z0-9][A-Za-z0-9_.:/-]{1,79}/);
  if (identifier) return identifier[0];
  let text = question;
  for (const label of labels.filter(Boolean).sort((a,b) => b.length - a.length))
    text = text.replace(label, " ");
  return text.split(/(?:请问|请查|请帮我|帮我|查一下|查询|查找|看看|关于|多少|哪些|怎么|的|[\s，。！？、？,!?])/u)
    .map(s => s.trim()).filter(s => s.length >= 2 && s.length <= 32)[0];
}

export async function prefetch(session: Session, question: string) {
  const hints: Hint[] = [];
  const start = performance.now();
  let calls = 0;
  if (!process.env.ONTOLOGY_AGENT_ABLATE?.split(",").some(flag => flag.trim() === "prefetch") && question.trim()) {
    const signal = AbortSignal.timeout(1500);
    const schema = session.definitions.find(t => t.name === "describe_ontology")?.inputSchema.properties;
    const ranked = !!schema && Object.hasOwn(schema, "rankForQuestion");
    try {
      calls++;
      const types = await session.hintPage("describe_ontology", { kind: "objectType", q: [...question].slice(0,500).join(""), pageSize: 3,
        ...(ranked && { rankForQuestion: true }) }, signal);
      if (session.definitions.some(t => t.name === "find_objects")) {
        for (const doc of types.slice(0,3)) {
          if (signal.aborted || typeof doc.apiName !== "string") break;
          const term = fragment(question, [doc.apiName, String(doc.displayName ?? ""), ...(Array.isArray(doc.aliases) ? doc.aliases.map(String) : [])]);
          if (!term) continue;
          calls++;
          const candidates = await session.hintPage("find_objects", { objectType: doc.apiName, text: term, limit: 3 }, signal);
          for (const row of candidates.slice(0,3)) {
            if ((typeof row.primaryKey === "string" || typeof row.primaryKey === "number") && typeof row.title === "string")
              hints.push({ objectType: doc.apiName, primaryKey: row.primaryKey, title: row.title, matchedProperty: String(row.matchedProperty ?? "") });
          }
        }
      }
    } catch { /* Hints have no authority. Normal reads retain their own error handling. */ }
  }
  return { hints, calls, elapsedMs: Math.round(performance.now() - start) };
}
