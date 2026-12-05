import type { AgentTool } from "@earendil-works/pi-agent-core";
import { earlierToolResults, type openOntology } from "../ontology.ts";
import { entityReference, functionResultLabels } from "../receipts.ts";
import type { createResolver } from "./resolver.ts";

export type Fields = Record<string, unknown>;
export type Session = Awaited<ReturnType<typeof openOntology>>;
export const rec = (x: unknown): Fields | undefined =>
  typeof x === "object" && x !== null && !Array.isArray(x) ? (x as Fields) : undefined;

export function guardTools(session: Session, web: boolean | undefined,
  { resolved, hasPending, keysForFind, verifyKey }: Pick<ReturnType<typeof createResolver>, "resolved" | "hasPending" | "keysForFind" | "verifyKey">) {
  return session.tools.map((tool) => {
    if (tool.name === "find_objects") {
      return {
        ...tool,
        async execute(id, args, signal, onUpdate) {
          const data = args as Fields;
          const keys = await keysForFind(String(data.objectType), String(data.text), signal);
          return tool.execute(id, keys ? { ...data, primaryKeys: keys } : args, signal, onUpdate);
        },
      } satisfies AgentTool;
    }
    const generic = tool.name === "run_function";
    if (!generic && !tool.name.startsWith("fn_")) return tool;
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
      return match ? [{ field: k, type: match[1] }] : [];
    });
    return {
      ...tool,
      async execute(id, args, signal, onUpdate) {
        const values = generic || grouped ? (rec((args as Fields).parameters) ?? {}) : (args as Fields);
        if (web && typeof values.asOf === "string" && Date.parse(values.asOf) !== Date.parse(session.asOf))
          throw new Error("请按页面选定的业务时点查询。");
        // The generic function tool supplies typed references rather than bare keys.
        const keys = generic ? Object.values(values).flatMap(value => entityReference(rec(value) ?? {}) ?? [])
          : refs.flatMap(({ field, type }) => {
            const value = values[field];
            if (value == null) return [];
            return (Array.isArray(value) ? value : [value]).map(key => ({ type, key: String(key) }));
          });
        // A preceding tool in the same batch may already be confirming the key.
        if (keys.some(({ type, key }) => !resolved.has(type + "/" + key))) await earlierToolResults();
        const keyChecks: { type: string; key: string; call: string }[] = [];
        for (const { type, key } of keys) {
          if (hasPending(type)) throw new Error(`${type} 有待确认的候选对象，请先明确要查询的对象。`);
          if (!resolved.has(type + "/" + key)) keyChecks.push({ type, key, call: await verifyKey(type, key, signal) });
        }
        const result = await tool.execute(id, args, signal, onUpdate);
        const content = [...result.content];
        if (keyChecks.length) content.push({ type: "text", text: JSON.stringify({ keyChecks }) });
        const call = session.calls.find((c) => c.id === rec(result.details)?.call);
        if (generic || !call || call.error) return keyChecks.length ? { ...result, content } : result;
        const labels = await functionResultLabels(session, call, signal);
        const guide = call.nextCursor
          ? "此查询还有下一页，需要汇总时继续取完。"
          : `原始业务单号可直接作凭证。已覆盖问题时提交 {"mode":"records","sources":[{"call":"${call.id}"}]}，整组次数补 countDistinct。用户另外问到的数量、时刻或明细若不在本回执，按返回的对象引用用 query_ontology 继续查。`;
        return {
          ...result,
          content: [
            ...content,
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
