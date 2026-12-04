import type { AgentTool } from "@earendil-works/pi-agent-core";
import { resolveMention, resolveType, type Resolution } from "../grounding.ts";
import { references, type Entity } from "../receipts.ts";
import { rec, type Fields, type Session } from "./guards.ts";
import type { TurnContext } from "./memory.ts";

export function createResolver(session: Session, turn: TurnContext) {
  const { question, task, currentMemory, prior, chosen, typeDocs } = turn;
  const resolved = new Map<string, Entity>();
  const mentions = new Map<string, Resolution>();
  const pendingMentions = new Map<string, Resolution>();
  const hasPending = (type: string) => [...pendingMentions.values()].some(match => match.type === type);
  const ambiguousReads = new Set<string>();
  const resolver: AgentTool = {
    name: "resolve_object",
    label: "定位业务对象",
    description: "用问句中的完整原词定位编号或名称。先精确查，名称近似时列出需确认的候选及原始行号。编号未命中时可按同一编号查其他业务编号字段。",
    parameters: {
      type: "object",
      required: ["type", "term"],
      properties: { type: { type: "string" }, term: { type: "string", minLength: 1 } },
    },
    async execute(_id, value, signal) {
      const { type: requested, term } = value as { type: string; term: string };
      const doc = resolveType(typeDocs, requested);
      if (!doc) throw new Error("请先在本体目录找到可见的对象类型。");
      const type = String(doc.apiName);
      const discovered = session.calls.filter(c => !c.error && !c.setup && !ambiguousReads.has(c.id))
        .flatMap(c => c.tool.startsWith("fn_") ? c.rows.flatMap(row => Object.values(row).flatMap(v => {
          const values = Array.isArray(v) ? v : [v];
          return values.flatMap(value => {
            const ref = rec(value);
            return ref && typeof ref.objectType === "string" && typeDocs.has(ref.objectType) &&
              (typeof ref.primaryKey === "string" || typeof ref.primaryKey === "number")
              ? [{ type: ref.objectType, key: String(ref.primaryKey), title: String(ref.title ?? ref.primaryKey) }] : [];
          });
        })) : ["traverse_link", "search_objects", "get_object"].includes(c.tool) ? references(c) : []);
      if (
        !task.includes(term) && !currentMemory?.lastQuestion?.includes(term) &&
        ![...prior, ...discovered].some((e) => e.type === type && (e.key === term || e.title === term))
      ) {
        throw new Error("定位词须来自当前问题、已走过的关系或本会话确认的对象。");
      }
      const match = await resolveMention(session, doc, term, signal);
      if (match.candidateCall) ambiguousReads.add(match.candidateCall);
      const mention = JSON.stringify([type, term]);
      mentions.set(mention, match);
      const requiresChoice = match.status === "similar" || match.status === "narrow" || match.candidates.length > 1;
      if (requiresChoice) {
        pendingMentions.set(mention, match);
        ambiguousReads.add(match.call);
      } else if ((match.status === "exact" || match.status === "prefix" || match.status === "contains") && match.candidates.length === 1) {
        const { type, key, title } = match.candidates[0];
        if ((match.status === "exact" && question.includes(term)) || (chosen?.type === type && chosen.key === key)) {
          for (const [id, pending] of pendingMentions) {
            if (pending.type === type && pending.candidates.some(e => e.key === key)) pendingMentions.delete(id);
          }
        }
        if (!hasPending(type)) resolved.set(type + "/" + key, { type, key, title });
      }
      return {
        content: [
          {
            type: "text" as const,
            text: JSON.stringify({ ...match, requiresChoice }),
          },
        ],
        details: { call: match.call },
      };
    },
  };

  function confirmRow(type: string, row: Fields) {
    if (row.primaryKey == null || hasPending(type)) return;
    const key = String(row.primaryKey);
    resolved.set(type + "/" + key, { type, key, title: String(row.title ?? key) });
  }
  return { resolver, resolved, mentions, pendingMentions, hasPending, ambiguousReads, confirmRow };
}
