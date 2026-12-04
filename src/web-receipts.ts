import type { answerContext } from "./answer-context.ts";
import { actionFromReceipt, actionNotice, type ChatAction } from "./action-preview.ts";
import { groupReceipt } from "./aggregate-receipts.ts";
import { provenance, rolesOf, type PropertyRoles } from "./roles.ts";
import type { CallRecord, openOntology } from "./ontology.ts";
import { clarificationCandidates, conversationMessage, distinctCount, receiptLabels, shown, type Submission } from "./receipts.ts";
import type { Resolution } from "./grounding.ts";

type Session = Awaited<ReturnType<typeof openOntology>>;
type Fields = Record<string, unknown>;
type Highlight = { call: string; row: number; fields: string[] };
export type WebSubmission = Submission & { highlights?: Highlight[] };
type Source = { system: string; recordId: string; occurredAt?: string; ingestedAt?: string };
type Evidence = { ref: string; title: string; record: string; sources: Source[]; tool: string; requestId?: string;
  fields: { label: string; value: string }[]; object?: ReturnType<typeof objectLink> };
type WebPresentation = {
  message: string; evidence: Evidence[]; steps: NonNullable<ReturnType<typeof progressStep>>[];
  candidates?: { index: number; label: string; detail: string }[]; action?: ChatAction;
};
const record = (v: unknown): Fields | undefined => v !== null && typeof v === "object" && !Array.isArray(v) ? v as Fields : undefined;

export const highlightSchema = {
  type: "array", maxItems: 5,
  description: "从 sources 已选的行和字段中选出直接回答问句的事实，按结论、支撑数值和时刻的顺序展示。只引用返回字段。",
  items: { type: "object", additionalProperties: false, required: ["call", "row", "fields"], properties: {
    call: { type: "string" }, row: { type: "integer", minimum: 0 },
    fields: { type: "array", minItems: 1, maxItems: 5, uniqueItems: true, items: { type: "string" } },
  } },
};

export function checkHighlights(answer: WebSubmission, calls: readonly CallRecord[]) {
  for (const h of answer.highlights ?? []) {
    const selected = answer.sources.find(s => s.call === h.call);
    const row = calls.find(c => c.id === h.call)?.rows[h.row];
    if (answer.mode !== "records" || !selected || !row || (selected.rows && !selected.rows.includes(h.row)) ||
        h.fields.some(k => (selected.fields && !selected.fields.includes(k)) || (!Object.hasOwn(row, k) && !Object.hasOwn(record(row.properties) ?? {}, k))))
      return ["结论只能引用 sources 已选中的行及实际展示的字段。"];
  }
  return [];
}

function originals(row: Fields, known: Map<string, Source>, roles?: PropertyRoles) {
  const raw = provenance(record(row.properties) ?? row, roles);
  if (!Array.isArray(row.sourceRecords)) return raw;
  for (const ref of row.sourceRecords) {
    if (typeof ref !== "string") continue;
    const split = ref.indexOf(" | ");
    if (split < 1 || split + 3 >= ref.length) continue;
    raw.push(known.get(ref) ?? { system: ref.slice(0, split), recordId: ref.slice(split + 3) });
  }
  return raw;
}

function objectLink(profile: string, row: Fields) {
  if (typeof row.objectType !== "string" || (typeof row.primaryKey !== "string" && typeof row.primaryKey !== "number")) return;
  const type = row.objectType, primaryKey = String(row.primaryKey);
  const params = new URLSearchParams({ type, pk: primaryKey, view: "full" });
  return { type, primaryKey, href: `/p/${encodeURIComponent(profile)}/objects?${params}` };
}

function display(key: string, v: unknown, tz: string) {
  if (/quantity|amount/i.test(key) && typeof v === "string" && /^-?\d+\.\d+$/.test(v))
    return v.replace(/0+$/, "").replace(/\.$/, "");
  return shown(v, tz);
}

function fact(key: string, label: string, value: string, unit: string, raw: unknown) {
  if (key === "status" && typeof raw === "string" && /^(已|未|待|正在)/u.test(raw)) return value;
  const delta = label.match(/^(.+)相对(.+)的分钟差$/u);
  if (delta && typeof raw === "number" && Number.isFinite(raw)) {
    if (raw === 0) return `${delta[1]}与${delta[2]}一致`;
    return `${delta[1]}比${delta[2]}${raw > 0 ? "晚" : "早"} ${Math.abs(raw)} 分钟`;
  }
  if (unit) {
    // A qualifier belongs to the measure, not the number: “含退货 50 件”
    // would make the total sound like a count of returns.
    const qualified = label.match(/^(.+?)[，,]\s*((?:含|包含|包括|不含|不包括).+)$/u);
    return qualified ? `${qualified[1]} ${value} ${unit}（${qualified[2]}）` : `${label} ${value} ${unit}`;
  }
  if (typeof raw === "number" || (typeof raw === "string" && /^\d{4}-\d\d-\d\dT/.test(raw)))
    return `${label} ${value}`;
  return `${label}是${value}`;
}

export function progressStep(s: Session, call: CallRecord, includeDiscovery: boolean) {
  if (call.setup || (!includeDiscovery && ["get_type", "describe_ontology"].includes(call.tool))) return;
  const title = receiptLabels(s, call).title;
  return { label: (s.redact ? s.redact(title) : title).slice(0, 500),
    summary: call.error ? "本次查询未完成" : `查到 ${call.total ?? call.rows.length} 条记录`, failed: !!call.error };
}

export function presentWeb(answer: WebSubmission, s: Session, tz: string, mentions: Resolution[] = [], includeDiscovery = false, context?: ReturnType<typeof answerContext>): WebPresentation {
  const steps = s.calls.flatMap(call => progressStep(s, call, includeDiscovery) ?? []);
  if (answer.mode === "conversation") return { message: conversationMessage(answer, s), evidence: [], steps: includeDiscovery ? steps : [] };
  const action = answer.action && actionFromReceipt(answer.action, s.calls);
  const cited = answer.sources.map(source => s.calls.find(c => c.id === source.call)!);
  const roles = rolesOf(s.catalog);
  const known = new Map<string, Source>();
  for (const c of s.calls) if (!c.setup && !c.error) for (const row of c.rows)
    for (const src of provenance(record(row.properties) ?? row, roles.get(String(row.objectType)))) known.set(src.system + " | " + src.recordId, src);
  const evidence: Evidence[] = [];
  const facts = new Map<string, Map<string, string>>();
  const totals: string[] = [];
  for (const source of answer.sources) {
    const c = cited.find(x => x.id === source.call)!;
    const { title, type, labels } = receiptLabels(s, c);
    if (!c.rows.length) {
      // Empty queries have a call receipt but no invented zero-th result row.
      evidence.push({ ref: c.id, title, record: "查询结果为空", sources: [], fields: [], tool: c.tool, requestId: c.requestId });
      const miss = mentions.find(m => m.status === "missing" && m.exactCall === c.id);
      totals.push(miss ? `按“${miss.term}”查找${title}，当前可见范围内没有匹配记录 [${c.id}]。` :
        `在所选时点和查询条件下，${title}为 0 条 [${c.id}]。`);
    }
    if (source.countDistinct) {
      const count = distinctCount(c, cited, source.countDistinct);
      if (count) totals.push(`${labels.get(source.countDistinct) ?? source.countDistinct}去重后共 ${count.count} 个 [${count.pages.join("、")}]。`);
    }
    for (const [i, row] of c.rows.entries()) {
      if (source.rows && !source.rows.includes(i)) continue;
      const props = record(row.properties);
      const group = groupReceipt(c, row);
      const values = group ? { ...row, key: group.key, values: group.values, objectCount: row.objectCount } : props ? { primaryKey: row.primaryKey, title: row.title, ...props } : row;
      const keys = source.fields ?? (c.tool === "preview_action" ? ["displayName", "warnings"] :
        group ? ["key", "values", "objectCount"] : Object.keys(values));
      const ref = c.id + "/" + i;
      const rowFacts = new Map<string, string>();
      const fields = keys.map(k => {
        const label = labels.get(k) ?? k, value = display(k, values[k], tz);
        const unit = /quantity|amount/i.test(k) && typeof values.unit === "string" && keys.includes("unit") ? values.unit : "";
        rowFacts.set(k, fact(k, label, value, unit, values[k]));
        return { label, value };
      });
      facts.set(ref, rowFacts);
      const obj = objectLink(s.profile!, row);
      const identity = obj ? `${labels.get(String(type?.primaryKey)) ?? "主键"} ${obj.primaryKey}` :
        Object.values(row).map(record).find(v => typeof v?.objectType === "string" && v.primaryKey != null)?.primaryKey;
      evidence.push({ ref, title, tool: c.tool, requestId: c.requestId,
        record: group ? [group.key, group.qualifier].filter(Boolean).join(" · ") : identity ? String(identity) : title + " · 第 " + (i + 1) + " 条",
        sources: group?.sources ?? originals(row, known, roles.get(String(row.objectType))), fields, ...(obj && { object: obj }) });
    }
  }
  if (answer.mode === "clarify") {
    const candidates = clarificationCandidates(answer, s.calls).map((e, i) => {
      const row = evidence.find(item => item.object?.type === e.type && item.object.primaryKey === e.key);
      const selected = answer.sources.find(source => source.call === row?.ref.split("/")[0]);
      const detail = selected?.fields && row ? row.fields.filter(f => f.value !== e.key && f.value !== e.title)
        .slice(0, 5).map(f => f.label + " " + f.value).join("，") : "";
      return { index: i + 1, label: e.title, detail: detail || e.type + " / " + e.key };
    });
    const similar = mentions.find(m => m.status === "similar" && cited.some(c => c.id === m.call));
    const message = similar ? `“${similar.term}”没有精确匹配。请确认下面的相近名称，也可以补充完整名称或编号。` :
      answer.reason === "需要明确业务时点" ? "要查哪个日期、几点的业务记录？" :
      candidates.length || answer.reason === "需要明确对象" ? "你要查的是哪一个对象？可以选择候选，也可以补充名称或单号。" : "请补充要查询的业务范围。";
    return { message: action ? message + "\n\n" + actionNotice : message, evidence, steps, candidates, ...(action && { action }) };
  }
  const highlights = [...(answer.highlights ?? [])];
  // Identification rows explain which batch was matched; an observed outcome leads them.
  const contextOnly = (h: Highlight) => h.fields.every(k => /Id$|Code$|No$|Name$|Window(?:Start|End)$|^(primaryKey|title)$/.test(k));
  highlights.sort((x, y) => Number(contextOnly(x)) - Number(contextOnly(y)));
  const leads = highlights.map(h => {
    const ref = h.call + "/" + h.row, f = facts.get(ref)!;
    const hasQuantity = h.fields.some(k => /quantity|amount/i.test(k));
    const descriptive = h.fields.filter(k => k !== "sourceRecords" && !(k === "unit" && hasQuantity));
    return (descriptive.length ? descriptive : h.fields).map(k => f.get(k)).join("，") + " [" + ref + "]。";
  });
  if (!leads.length) {
    for (const e of evidence.filter(e => e.fields.length).slice(0, 3))
      leads.push(e.fields.slice(0, 4).map(f => f.label + "为" + f.value).join("，") + " [" + e.ref + "]。");
  }
  for (const source of context?.names ?? []) {
    if (evidence.some(e => e.ref === source.ref)) continue;
    const { entity, call, ref } = source;
    evidence.push({ ref, title: "对象定位", record: entity.title, tool: call.tool, requestId: call.requestId,
      sources: [], fields: [{ label: "名称", value: entity.title }],
      object: objectLink(s.profile!, { objectType: entity.type, primaryKey: entity.key }) });
  }
  const summary = [...leads, ...totals].join("\n\n");
  // Keep every requested row accessible even when only the key facts lead the message.
  const groups = cited.filter(c => c.rows.length).map(c => receiptLabels(s, c).title + " [" + c.id + "]");
  return { message: [summary, context?.message, groups.length ? "查询明细可查看" + groups.join("、") + "。" : "", action && actionNotice].filter(Boolean).join("\n\n"),
    evidence, steps, ...(action && { action }) };
}
