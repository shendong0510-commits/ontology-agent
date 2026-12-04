import type { AgentTool } from "@earendil-works/pi-agent-core";
import type { openOntology } from "./ontology.ts";
type Session = Awaited<ReturnType<typeof openOntology>>;
export type LocationSpec = { startTypes: string[]; centerType: string; identifier: string; time: string };
type Term = { type: string; kind: "title" | "key" | "code" | "serial"; text: string; value?: string; certain?: boolean };
type Input = { terms: Term[]; time?: { text: string; utc?: string; certain?: boolean } };
type Link = { source: string; target: string; sourceToTarget: { apiName: string; cardinality: string }; targetToSource: { apiName: string } };
const normalize = (value: unknown) => String(value ?? "").normalize("NFKC").toLowerCase().replace(/\s+/gu, "");

export async function createFinder(session: Session, { centerType: center, startTypes, identifier, time: timeRole }: LocationSpec) {
  const [codeType, code] = identifier.split(".");
  const timeField = timeRole.split(".")[1];
  const { entry } = await session.lookup("describe_ontology", { pageSize: 200 });
  const types = new Map(entry.rows.filter(row => row.kind === "objectType")
    .map(row => [String(row.apiName), row]));
  const select = (type: string) => [types.get(type)?.titleProperty, type === codeType ? code : null,
    type === center ? timeField : null].filter(Boolean);
  async function read(type: string, filter?: object) {
    const rows = [];
    let cursor: string | undefined;
    do {
      const query = { pageSize: 200, select: select(type), cursor, filter };
      const { entry, nextCursor } = await session.lookup("search_objects", { objectType: type, query });
      rows.push(...entry.rows.map(({ primaryKey, title, properties }, row) =>
        ({ primaryKey, title, properties: properties as Record<string, unknown>, evidence: { call: entry.id, row } })));
      cursor = nextCursor;
    } while (cursor);
    return rows;
  }
  async function find({ terms, time }: Input) {
    const utc = time?.certain !== false ? time?.utc : undefined;
    const uncertain = [...terms.filter(term => term.certain === false).map(term => term.text), ...(time && !utc ? [time.text] : [])];
    const groups = new Map<string, Awaited<ReturnType<typeof read>>>();
    const unmatched: string[] = [];
    for (const { type, kind, text, value, certain } of terms) {
      if (certain === false) continue;
      const needle = normalize(kind === "serial" ? value ?? text : text);
      const doc = types.get(type);
      let matches: Awaited<ReturnType<typeof read>> = [];
      if (needle && doc && (kind !== "code" || type === codeType)) {
        const field = kind === "key" ? doc.primaryKey : kind === "code" ? code : kind === "serial" ? doc.titleProperty : undefined;
        const { entry: page } = await session.lookup("find_objects", {
          objectType: type, text: kind === "serial" ? value ?? text : text, limit: 8,
          ...(typeof field === "string" && { properties: [field] }),
        });
        if (page.truncated || page.exhaustive === false) {
          uncertain.push(text);
          return { unmatched, uncertain, candidates: {} };
        }
        const keys = page.rows.filter(row => {
          if (kind === "key" || kind === "code") return row.match === "exact";
          if (kind === "title") return row.match !== "fuzzy";
          return (normalize(row.matchedText).match(/\d+(?:-\d+)?/g) ?? []).some(token =>
            token === needle || (/^\d+$/.test(needle) && Number(token.split("-").at(-1)) === Number(needle)));
        }).map(row => row.primaryKey);
        if (keys.length) {
          // Candidate rows identify objects. Read their scoped fields for evidence and comparisons.
          const records = await read(type, { property: doc.primaryKey, op: "in", value: keys });
          matches = keys.flatMap(key => records.filter(row => row.primaryKey === key));
        }
      }
      const prior = groups.get(type);
      const combined = prior ? matches.filter(row => prior.some(item => item.primaryKey === row.primaryKey)) : matches;
      if (!matches.length || (prior?.length && !combined.length)) unmatched.push(text);
      groups.set(type, combined);
    }
    if (unmatched.length) return { unmatched, uncertain, candidates: {} };
    const edges = (type: string) => (entry.rows as unknown as Link[]).filter(link => link.source === type
      && (startTypes.includes(link.target) || groups.has(link.target)) && link.sourceToTarget.cardinality === "ONE");
    async function align(type: string, parents: string[] = []): Promise<Awaited<ReturnType<typeof read>> | undefined> {
      const pinned = groups.get(type);
      const filters: object[] = [];
      for (const link of edges(type).filter(edge => !parents.includes(edge.target))) {
        const rows = await align(link.target, [...parents, type]);
        if (rows) filters.push({ related: { side: link.sourceToTarget.apiName, quantifier: "any", filter: {
          property: types.get(link.target)?.primaryKey, op: "in", value: rows.map(row => row.primaryKey),
        } } });
      }
      if (type === center && utc) filters.push({ property: timeField, op: "eq", value: utc });
      if (!filters.length) return pinned;
      const rows = await read(type, { all: filters });
      const matched = pinned ? rows.filter(row => pinned.some(item => item.primaryKey === row.primaryKey)) : rows;
      groups.set(type, matched);
      return matched;
    }
    for (const type of [...startTypes, center]) await align(type);
    const target = groups.get(center);
    if (target?.length && target.length <= 200) for (const link of edges(center)) {
      if (groups.get(link.target)?.length !== 1) groups.set(link.target, await read(link.target, { related: {
        side: link.targetToSource.apiName, quantifier: "any",
        filter: { property: types.get(center)?.primaryKey, op: "in", value: target.map(row => row.primaryKey) },
      } }));
    }
    return { unmatched, uncertain, candidates: Object.fromEntries([...groups].map(([type, rows]) => [type, {
      total: rows.length, items: rows.slice(0, 3).map(({ primaryKey, title, evidence }) => ({ primaryKey, title, evidence })),
      basis: [...terms.filter(term => term.type === type && term.certain !== false).map(term => term.text), ...(type === center && utc ? [time!.text] : []), "已核对本体候选"],
      distinct: rows.length > 3 ? Object.fromEntries(select(type).map(field => [String(field),
        [...new Set(rows.map(row => row.properties?.[String(field)]).filter(value => value != null))]])) : undefined,
    }])) };
  }
  return { find, tool: {
    name: "find_objects",
    label: "定位对象",
    description: "先提交从问句抽取的原词。显式编号单独用 key 或 code，不能省略。title 查名称片段。serial 的 value 填阿拉伯数字。只提供明确的目标时刻 UTC。不确定的条件设 certain:false。",
    parameters: { type: "object", required: ["terms"], properties: {
      terms: { type: "array", items: { type: "object", required: ["type", "kind", "text"], properties: {
        type: { enum: [...types.keys()] }, kind: { enum: ["title", "key", "code", "serial"] },
        text: { type: "string" }, value: { type: "string" }, certain: { type: "boolean" },
      } } },
      time: { type: "object", required: ["text"], properties: { text: { type: "string" }, utc: { type: "string", format: "date-time" }, certain: { type: "boolean" } } },
    } },
    async execute(_id, args) {
      return { content: [{ type: "text", text: session.redact(JSON.stringify(await find(args as Input))) }], details: {} };
    },
  } satisfies AgentTool };
}
