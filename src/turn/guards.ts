import type { AgentTool } from "@earendil-works/pi-agent-core";
import { earlierToolResults, type openOntology } from "../ontology.ts";
import { functionResultLabels, type Entity } from "../receipts.ts";

export type Fields = Record<string, unknown>;
export type Session = Awaited<ReturnType<typeof openOntology>>;
export const rec = (x: unknown): Fields | undefined =>
  typeof x === "object" && x !== null && !Array.isArray(x) ? (x as Fields) : undefined;

export function guardTools(session: Session, web: boolean | undefined, resolved: ReadonlyMap<string, Entity>,
  keysForFind?: (type: string, term: string, signal?: AbortSignal) => Promise<(string | number)[] | undefined>) {
  return session.tools.map((tool) => {
    if (tool.name === "find_objects" && keysForFind) {
      return {
        ...tool,
        async execute(id, args, signal, onUpdate) {
          const data = args as Fields;
          const keys = await keysForFind(String(data.objectType), String(data.text), signal);
          return tool.execute(id, keys ? { ...data, primaryKeys: keys } : args, signal, onUpdate);
        },
      } satisfies AgentTool;
    }
    if (!tool.name.startsWith("fn_")) {
      if (!web) return tool;
      return {
        ...tool,
        async execute(id, args, signal, onUpdate) {
          const data = args as Fields;
          if (tool.name === "run_function") {
            const at = rec(data.parameters)?.asOf;
            if (typeof at === "string" && Date.parse(at) !== Date.parse(session.asOf))
              throw new Error("请按页面选定的业务时点查询。");
          }
          return tool.execute(id, args, signal, onUpdate);
        },
      } satisfies AgentTool;
    }
    const schema = rec(rec(tool.parameters)?.properties) ?? {};
    const grouped = rec(rec(schema.parameters)?.properties);
    const props = grouped ?? schema;
    const refs = Object.entries(props).flatMap(([k, v]) => {
      const field = rec(v);
      const options = Array.isArray(field?.anyOf) ? field.anyOf : [field];
      const match = options
        .map((entry) => rec(rec(entry)?.items) ?? rec(entry))
        .map((entry) => String(entry?.description ?? "").match(/^([A-Z][A-Za-z0-9]*) 主键/))
        .find(Boolean);
      return match ? [[k, match[1]]] : [];
    });
    return {
      ...tool,
      async execute(id, args, signal, onUpdate) {
        const values = grouped ? (rec((args as Fields).parameters) ?? {}) : (args as Fields);
        if (web && typeof values.asOf === "string" && Date.parse(values.asOf) !== Date.parse(session.asOf))
          throw new Error("请按页面选定的业务时点查询。");
        for (const [k, type] of refs) {
          const value = values[k];
          if (value == null) continue;
          const keys = Array.isArray(value) ? value : [value];
          const missing = () => keys.some((key) => !resolved.has(type + "/" + String(key)));
          if (missing()) await earlierToolResults();
          if (missing())
            throw new Error(`请先用 resolve_object 核对 ${type} 的主键和唯一性。`);
        }
        const result = await tool.execute(id, args, signal, onUpdate);
        const call = session.calls.find((c) => c.id === rec(result.details)?.call);
        if (!call || call.error) return result;
        const labels = await functionResultLabels(session, call, signal);
        const guide = call.nextCursor
          ? "此查询还有下一页，需要汇总时继续取完。"
          : `原始业务单号可直接作凭证。已覆盖问题时提交 {"mode":"records","sources":[{"call":"${call.id}"}]}，整组次数补 countDistinct。用户另外问到的数量、时刻或明细若不在本回执，按返回的对象引用用 query_ontology 继续查。`;
        return {
          ...result,
          content: [
            ...result.content,
            {
              type: "text" as const,
              text: `返回字段 ${JSON.stringify(Object.fromEntries(labels))}\n${guide}`,
            },
          ],
        };
      },
    } satisfies AgentTool;
  });
}
