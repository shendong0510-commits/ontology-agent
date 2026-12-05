import { candidateKeys, candidateRule } from "./candidate-scope.ts";
import type { CalendarRange } from "../day-period.ts";
import type { AgentTool } from "@earendil-works/pi-agent-core";
import { identifier, resolveMention, resolveType, verifyPrimaryKey, type Resolution } from "../grounding.ts";
import { earlierToolResults } from "../ontology.ts";
import type { Entity } from "../receipts.ts";
import { ToolRejection } from "../rejections.ts";
import { rec, type Fields, type Session } from "./guards.ts";
import type { TurnContext } from "./memory.ts";

// A code inside a longer code was not supplied as a separate identifier.
function inQuestion(text: string | undefined, term: string) {
  if (!text || !term) return false;
  if (/^[A-Za-z0-9]+(?:[-_./:][A-Za-z0-9]+)*$/.test(term))
    return text.match(/[A-Za-z0-9]+(?:[-_./:][A-Za-z0-9]+)*/g)?.includes(term) ?? false;
  return text.includes(term);
}

function readContains(value: unknown, type: string, term: string): boolean {
  if (Array.isArray(value)) return value.some(item => readContains(item, type, term));
  const row = rec(value);
  if (!row) return (typeof value === "string" || typeof value === "number") && String(value) === term;
  if (typeof row.objectType === "string" && row.primaryKey != null)
    return (row.objectType === type && (String(row.primaryKey) === term || row.title === term)) ||
      readContains(row.properties, type, term);
  return Object.values(row).some(item => readContains(item, type, term));
}

export function createResolver(session: Session, turn: TurnContext, calendar?: CalendarRange) {
  const { question, currentMemory, prior, chosen, typeDocs } = turn;
  const rule = candidateRule(session.guidance);
  let eligible: Promise<(string | number)[] | undefined> | undefined;
  let checked = false;
  let selected: Set<string> | undefined;
  const fromUser = (term: string) => inQuestion(question, term) || inQuestion(currentMemory?.pendingQuestion, term);
  async function keysForFind(type: string, term: string, signal?: AbortSignal) {
    if (!rule || type !== rule.type || !fromUser(term) || identifier(term)) return;
    eligible ??= candidateKeys(session, rule, turn.task, calendar, signal);
    try {
      const keys = await eligible;
      selected = keys && new Set(keys.map(String));
      checked = true;
      return keys;
    } catch (error) {
      eligible = undefined;
      throw error;
    }
  }

  function allowsChoice(entity: Entity) {
    return entity.type !== rule?.type || (checked && (!selected || selected.has(entity.key)));
  }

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
      if (!doc) throw new ToolRejection("INVALID_OBJECT_TYPE", "请先在本体目录找到可见的对象类型。");
      const type = String(doc.apiName);
      const userMention = fromUser(term);
      const fromRead = () => session.calls.some(c => !c.error && !c.setup &&
        (c.tool.startsWith("fn_") || ["search_objects", "get_object", "traverse_link"].includes(c.tool)) &&
        c.rows.some(row => readContains(row, type, term)));
      if (!userMention && !inQuestion(currentMemory?.lastQuestion, term) &&
          !prior.some(e => e.type === type && (e.key === term || e.title === term)) && !fromRead()) {
        await earlierToolResults();
        if (!fromRead()) throw new ToolRejection("INVALID_LOOKUP_TERM", "定位词须来自当前问题、已走过的关系或本会话确认的对象。");
      }
      const keys = await keysForFind(type, term, signal);
      const match = await resolveMention(session, doc, term, signal, keys);
      await earlierToolResults(); // Apply choices in question order even if the second lookup is faster.
      const mention = JSON.stringify([type, term]);
      if (userMention) mentions.set(mention, match);
      const requiresChoice = userMention && (match.status === "similar" || match.status === "narrow" || match.candidates.length > 1);
      if (requiresChoice) {
        pendingMentions.set(mention, match);
        ambiguousReads.add(match.call);
      } else if ((match.status === "exact" || match.status === "prefix" || match.status === "contains") && match.candidates.length === 1) {
        const { type, key, title } = match.candidates[0];
        if ((match.status === "exact" && inQuestion(question, term)) || (chosen?.type === type && chosen.key === key)) {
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

  async function verifyKey(type: string, key: string, signal?: AbortSignal) {
    const doc = typeDocs.get(type);
    if (!doc) throw new ToolRejection("INVALID_OBJECT_TYPE", `${type} 不在当前消费目录中。`);
    const match = await verifyPrimaryKey(session, doc, key, signal);
    resolved.set(type + "/" + key, match.entity);
    return match.call;
  }

  return { resolver, resolved, mentions, pendingMentions, hasPending, ambiguousReads, confirmRow, verifyKey, fromUser, keysForFind, allowsChoice };
}
