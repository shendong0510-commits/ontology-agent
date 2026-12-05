import { shown } from "./field-display.ts";
export { shown } from "./field-display.ts";
import { actionFromReceipt, actionNotice, type ActionReference } from "./action-preview.ts";
import { groupDigest, groupReceipt } from "./aggregate-receipts.ts";
import { rejectVerification, type ReportVerification } from "./rejections.ts";
import type { AnswerWindow } from "./window.ts";
import type { CallRecord, openOntology } from "./ontology.ts";

type Fields = Record<string, unknown>;
type Session = Awaited<ReturnType<typeof openOntology>>;
type Selection = { call: string; fields?: string[]; rows?: number[]; countDistinct?: string };
const conversationReplies = {
  greeting: ["你好！有什么想一起看看的吗？", "Hi! What would you like to look into?"],
  thanks: ["不客气，有需要可以接着问。", "You're welcome. Feel free to follow up."],
  goodbye: ["回头见！", "See you next time!"],
  capabilities: ["可以告诉我你想查哪个对象、哪笔单，或者发生了什么。我会在你有权查看的记录里找依据。", "Tell me what happened or which record you want to check. I can look it up within your access scope."],
  evidence: ["点回答里的引用可以看对应的查询凭证。有来源记录时，也能看到来源系统、原始记录号和时间。", "Select a citation in an answer to see its query receipt and, when available, the source system, original record ID and timestamps."],
  offTopic: ["我主要帮你查这个工作区里的业务记录。你也可以先问我能查些什么。", "I help with business records in this workspace. You can ask what I can look up."],
} as const;
type ConversationAct = keyof typeof conversationReplies;
export const conversationActs = Object.keys(conversationReplies);
type ConversationReply = { mode: "conversation"; sources: Selection[]; act: ConversationAct; language?: "zh" | "en"; reason?: never };
export type Submission = ConversationReply | { mode: "records" | "clarify"; sources: Selection[]; reason?: string; window?: AnswerWindow; action?: ActionReference };
export type Entity = { type: string; key: string; title: string };
const rec = (x: unknown): Fields | undefined =>
  typeof x === "object" && x !== null && !Array.isArray(x) ? (x as Fields) : undefined;

function cursor(call: CallRecord) {
  return call.arguments.cursor ?? rec(call.arguments.query)?.cursor ?? rec(call.arguments.page)?.cursor;
}

export function distinctCount(first: CallRecord, cited: readonly CallRecord[], field: string) {
  const values = new Set<string | number | boolean>();
  const pages = new Set<string>();
  let page: CallRecord | undefined = first;
  while (page && !pages.has(page.id)) {
    pages.add(page.id);
    for (const row of page.rows) {
      const fields = Object.hasOwn(row, field) ? row : rec(row.properties);
      if (!fields || !Object.hasOwn(fields, field)) return;
      const raw = fields[field];
      for (const value of Array.isArray(raw) ? raw : [raw]) {
        if (value == null) continue;
        if (typeof value !== "string" && typeof value !== "number" && typeof value !== "boolean") return;
        values.add(value);
      }
    }
    const next: string | undefined = page.nextCursor;
    if (!next) return { count: values.size, pages: [...pages] };
    page = cited.find((c) => c.tool === first.tool && cursor(c) === next);
  }
}

export function checkSources(candidate: unknown, calls: readonly CallRecord[], question = "", report?: ReportVerification): string[] {
  const a = rec(candidate);
  if (!a || !Array.isArray(a.sources) || !["records", "clarify", "conversation"].includes(String(a.mode)))
    return rejectVerification(report, "INVALID_SOURCE", "请按结构引用已执行的查询。", "EVIDENCE_MISMATCH");
  if (a.mode === "conversation") {
    if (typeof a.act !== "string" || !Object.hasOwn(conversationReplies, a.act) ||
        (a.language !== undefined && a.language !== "zh" && a.language !== "en") ||
        a.sources.length || a.reason !== undefined || (a.highlights !== undefined && !(Array.isArray(a.highlights) && !a.highlights.length)) ||
        calls.some(c => !c.setup && !["describe_ontology", "get_type"].includes(c.tool)))
      return rejectVerification(report, "EVIDENCE_MISMATCH", "普通对话只提交 act、语言和空 sources。已查询业务记录时请核对证据或澄清。");
    return [];
  }
  if (a.mode === "records" && !a.sources.length)
    return rejectVerification(report, "EVIDENCE_INSUFFICIENT", "业务结论至少引用一次实际读取。", "EVIDENCE_MISMATCH");
  if (a.mode === "clarify" && !a.reason)
    return rejectVerification(report, "INVALID_CLARIFICATION", "请选择需要澄清的条件。", "VERIFICATION_FAILED");
  const seen = new Set<string>();
  const ids = new Set(a.sources.map((s) => rec(s)?.call));
  const cited = calls.filter((call) => ids.has(call.id));
  const current = [...calls].reverse().find((call) => !call.error && call.readContext)?.readContext;
  const authorized = [...calls]
    .reverse()
    .find((call) => !call.error && call.readContext?.scopeFingerprint)?.readContext;
  for (const source of a.sources) {
    const s = rec(source);
    const call = calls.find((c) => c.id === s?.call);
    if (!call?.readContext || !call.requestId || call.error || seen.has(call.id))
      return rejectVerification(report, "INVALID_SOURCE", "请在每项的 call 填入本轮成功查询的编号，例如 c4。相同编号只填一次，程序会展示该查询的各行。", "VERIFICATION_FAILED");
    if (call.aggregate && groupDigest(call.rows) !== call.aggregate.digest)
      return rejectVerification(report, "EVIDENCE_MISMATCH", "聚合组与本轮原始回执不一致，请重新查询。");
    if ((call.setup || ["describe_ontology", "get_type"].includes(call.tool)) && a.mode === "records")
      return rejectVerification(report, "INVALID_SOURCE", "目录或连接检查不能作为业务记录交卷。", "VERIFICATION_FAILED");
    if (call.tool === "find_objects" && !call.primaryKeyCheck && a.mode === "records")
      return rejectVerification(report, "CANDIDATES_PENDING", "对象候选只用于定位和澄清。请按已确认的主键重新读取业务事实。", "OBJECT_MISMATCH");
    const indices = s?.rows;
    if (indices !== undefined && (!Array.isArray(indices) || !indices.length ||
      new Set(indices).size !== indices.length || indices.some(i => !Number.isInteger(i) || i < 0 || i >= call.rows.length) ||
      call.nextCursor || cursor(call) || s?.countDistinct !== undefined))
      return rejectVerification(report, "INVALID_SOURCE", "rows 只用于完整单页的明细，填写不同的有效零基行号。跨页或统计整组时请引用完整结果。", "EVIDENCE_MISMATCH");
    if (a.mode === "records" && indices === undefined && call.tool === "search_objects" && call.rows.length > 1) {
      const later = calls.slice(calls.indexOf(call) + 1);
      const narrowed = later.filter(c => !c.error && c.tool === "search_objects" && c.total === 1 &&
        c.arguments.objectType === call.arguments.objectType).map(c => c.rows[0]?.primaryKey);
      const focused = narrowed.filter(key => key != null && cited.some(c => c.tool.startsWith("fn_") &&
        Object.values(rec(c.arguments.parameters) ?? c.arguments).includes(key)));
      const matches = call.rows.flatMap((r, i) => focused.includes(r.primaryKey) ? [i] : []);
      if (matches.length && matches.length < call.rows.length)
        return rejectVerification(report, "CANDIDATES_PENDING",
          `${call.id} 含其他候选，后续函数只查了其中的行 ${matches.join(",")}。请引用唯一对象查询，或在 rows 明确指定问题需要的行。`, "OBJECT_MISMATCH");
    }
    if (
      call.readContext.profileId !== current?.profileId ||
      call.readContext.ontologyVersion !== current?.ontologyVersion ||
      (call.readContext.scopeFingerprint &&
        call.readContext.scopeFingerprint !== authorized?.scopeFingerprint)
    ) {
      return rejectVerification(report, "SOURCE_CONTEXT_MISMATCH", "所引记录已超过当前本体版本或权限范围，请重新读取。", "EVIDENCE_MISMATCH");
    }
    if (
      a.mode === "records" &&
      call.nextCursor &&
      !cited.some((next) => next.tool === call.tool && cursor(next) === call.nextCursor)
    ) {
      return rejectVerification(report, "EVIDENCE_INSUFFICIENT", "结果尚有下一页，请引用所有结果页或缩小范围。", "EVIDENCE_MISMATCH");
    }
    if (
      a.mode === "records" &&
      cursor(call) &&
      !cited.some((previous) => previous.tool === call.tool && previous.nextCursor === cursor(call))
    ) {
      return rejectVerification(report, "EVIDENCE_INSUFFICIENT", "请补上前一页的证据引用。", "EVIDENCE_MISMATCH");
    }
    if (
      s?.fields !== undefined &&
      (!Array.isArray(s.fields) ||
        s.fields.some(
          (k) =>
            typeof k !== "string" ||
            call.rows.some((r, i) => (!Array.isArray(indices) || indices.includes(i)) && !Object.hasOwn(r, k) && !Object.hasOwn(rec(r.properties) ?? {}, k)),
        ))
    )
      return rejectVerification(report, "INVALID_FIELD", "选择的字段必须存在于所引的返回行。", "EVIDENCE_MISMATCH");
    if (
      s?.countDistinct !== undefined &&
      (a.mode !== "records" ||
        cursor(call) ||
        typeof s.countDistinct !== "string" ||
        !call.rows.length ||
        !distinctCount(call, cited, s.countDistinct))
    )
      return rejectVerification(report, "EVIDENCE_INSUFFICIENT", "去重计数需要从第一页引用完整查询，并选择返回行中实际存在的编号、文本或数值字段。", "EVIDENCE_MISMATCH");
    seen.add(call.id);
  }
  if (a.mode === "clarify" && a.reason !== "需要明确业务时点" &&
      candidateEntities(a as Submission, calls) === undefined)
    return rejectVerification(report, "INVALID_CLARIFICATION", "请只引用需要用户选择的那一组对象，选出匹配的行。关联查询是佐证，不能把不同对象类型混在同一组选项里。", "OBJECT_MISMATCH");
  const asksForCount = question.split(/[，。、,!?！？]/u).some(part =>
    /(?:几|多少)(?:次|张|笔|种)|how many (?:times|distinct|different)\b/iu.test(part) &&
    !/分别|各自|每[个笔张条]|(?:最近|近|前|第|这|那)几/u.test(part));
  if (a.mode === "records" && asksForCount && cited.some(c => c.rows.length > 1) &&
    !a.sources.some(s => rec(s)?.countDistinct !== undefined) &&
    !cited.some(c => c.aggregate?.metrics.some(m => ["count", "countValues", "countDistinct"].includes(String(m.op)))))
    return rejectVerification(report, "EVIDENCE_INSUFFICIENT",
      "问题问到了整组的次数或数量。请在涵盖该组的来源填写 countDistinct，按能标识一次业务的编号去重；问每次的明细可另引逐笔记录。", "EVIDENCE_MISMATCH");
  return [];
}

function fieldLabels(s: Session, call: CallRecord): Map<string, string> {
  const schema = rec(s.definitions.find((d) => d.name === call.tool)?.outputSchema);
  const data = rec(rec(schema?.properties)?.data);
  const rows = rec(rec(data?.properties)?.rows);
  const properties = rec(rec(rows?.items)?.properties) ?? {};
  const labels = new Map<string, string>();
  for (const [key, value] of Object.entries(properties)) {
    const title = rec(value)?.title;
    if (typeof title === "string") labels.set(key, title);
  }
  const impl = call.implementation;
  if (impl && !labels.size) {
    const definition = s.calls
      .filter((c) => c.tool === "describe_ontology" && !c.error)
      .flatMap((c) => c.rows)
      .find(
        (d) =>
          d.kind === "functionSignature" &&
          d.apiName === impl.apiName &&
          d.signatureVersion === impl.signatureVersion &&
          d.implementationVersion === impl.implementationVersion,
      );
    const fields = rec(definition?.returns)?.fields;
    if (Array.isArray(fields))
      for (const field of fields) {
        if (
          typeof field.apiName === "string" &&
          typeof field.displayName === "string" &&
          Object.hasOwn(properties, field.apiName)
        )
          labels.set(field.apiName, field.displayName);
      }
  }
  return labels;
}

export async function functionResultLabels(s: Session, call: CallRecord, signal?: AbortSignal) {
  const labels = fieldLabels(s, call);
  const name = call.implementation?.apiName;
  if (labels.size || typeof name !== "string") return labels;
  await s.lookup("describe_ontology", { kind: "functionSignature", q: name, pageSize: 8 }, signal);
  return fieldLabels(s, call);
}

export function renderReceipts(submission: Submission, s: Session, tz: string): string {
  if (submission.mode === "conversation") return conversationMessage(submission, s);
  const lines: string[] = [];
  if (submission.action) {
    const action = actionFromReceipt(submission.action, s.calls);
    if (action) lines.push(action.label + "：" + actionNotice + "\n" + action.href);
  }
  const cited = s.calls.filter((c) => submission.sources.some((source) => source.call === c.id));
  if (submission.mode === "clarify") {
    const candidates = clarificationCandidates(submission, s.calls);
    lines.push(
      submission.reason === "需要明确业务时点"
        ? "要按哪个日期、几点的业务记录查询？"
        : submission.reason === "需要明确对象" || candidates.length
          ? "请指定要查的对象，可以给出名称或主键。"
          : "请补充要查的业务范围。",
    );
    candidates.forEach((e, i) => lines.push(`${i + 1}. ${e.title}（${e.type} / ${e.key}）`));
    if (candidates.length) {
      if (submission.sources.some(({ call }) => s.calls.find((c) => c.id === call)?.nextCursor))
        lines.push("还有其他同名对象。也可以提供更具体的名称或主键。");
      return lines.join("\n");
    }
  }
  const instants = new Set(
    submission.sources
      .map(({ call: id }) => {
        const args = s.calls.find((c) => c.id === id)?.arguments;
        return args?.asOf ?? rec(args?.parameters)?.asOf;
      })
      .filter((at): at is string => typeof at === "string"),
  );
  if (instants.size) {
    lines.push(`查询截至 ${[...instants].map((at) => shown(at, tz)).join("、")}（${tz}）`);
  }
  for (const source of submission.sources) {
    const call = s.calls.find((c) => c.id === source.call)!;
    const { type, title, labels } = receiptLabels(s, call);
    const count =
      call.total !== undefined && call.total > call.rows.length
        ? `本页 ${call.rows.length} 条，共 ${call.total} 条`
        : `${call.rows.length} 条`;
    lines.push(`${title} · ${source.rows ? `选中 ${source.rows.length} 条（查询共 ${call.rows.length} 条）` : count} · [${call.id}]`);
    if (source.countDistinct) {
      const result = distinctCount(call, cited, source.countDistinct);
      if (!result) throw new Error("找不到去重计数所需的查询页或字段。");
      lines.push(
        `${labels.get(source.countDistinct) ?? source.countDistinct}合计 ${result.count} 个不同值 [${result.pages.join("、")}]`,
      );
    }
    for (const [i, row] of call.rows.entries()) {
      if (source.rows && !source.rows.includes(i)) continue;
      const group = groupReceipt(call, row, tz);
      if (group) {
        lines.push(`${group.key}，${group.values}，对象数 ${row.objectCount} [${call.id}/${i}]`);
        if (group.qualifier) lines.push(group.qualifier + "：" + [
          ...group.sources.map(s => s.system + " / " + s.recordId), ...group.withoutOriginal,
        ].join("、"));
        continue;
      }
      const props = rec(row.properties);
      const fields = props ? { primaryKey: row.primaryKey, title: row.title, ...props } : row;
      const keys = source.fields?.length ? [...source.fields] : Object.keys(fields);
      if (props && source.fields && !keys.includes("primaryKey") && !keys.includes(String(type?.primaryKey))) keys.unshift("primaryKey");
      const values = keys.map((k) => `${labels.get(k) ?? k} ${shown(fields[k], tz)}`);
      const reference = `[${call.id}/${i}]`;
      if (values.length > 5) {
        lines.push(`${reference} ${values[0]}`, ...values.slice(1).map((value) => "  " + value));
      } else {
        lines.push(values.join(" · ") + " " + reference);
      }
    }
  }
  return lines.join("\n");
}

export function conversationMessage(answer: ConversationReply, s: Session): string {
  const english = answer.language === "en";
  const act = answer.act;
  const message = conversationReplies[act][english ? 1 : 0];
  if (act !== "capabilities") return message;
  const names = s.definitions.filter(d => d.name.startsWith("fn_") && d.title).map(d => d.title);
  if (!names.length) return message;
  return message + (english ? " Available queries include " : "这里能查的有") + names.slice(0, 5).join(english ? ", " : "、") + (english ? "." : "。");
}

export function entityReference(row: Fields): Entity | undefined {
  if (typeof row.objectType === "string" && (typeof row.primaryKey === "string" || typeof row.primaryKey === "number"))
    return { type: row.objectType, key: String(row.primaryKey), title: String(row.title ?? row.primaryKey) };
}

export function references(call: CallRecord): Entity[] {
  return call.rows.flatMap(row => entityReference(row) ?? []);
}

function candidateEntities(submission: Submission, calls: readonly CallRecord[]): Entity[] | undefined {
  if (submission.mode !== "clarify" || submission.reason === "需要明确业务时点") return [];
  const narrowed = submission.sources.filter(s => s.rows?.length);
  // A receipt may also cite downstream records. Only the alternatives offered to the
  // user get an ordinal that a follow-up such as "第2个" can resolve.
  const choices = narrowed.length ? narrowed : submission.sources;
  const entities = new Map<string, Entity>();
  for (const source of choices) {
    const call = calls.find(c => c.id === source.call)!;
    const rows = source.rows ? source.rows.map(i => call.rows[i]) : call.rows;
    for (const entity of references({ ...call, rows })) entities.set(entity.type + "/" + entity.key, entity);
  }
  const options = [...entities.values()];
  if (new Set(options.map(e => e.type)).size > 1) return undefined;
  return options.length > 1 || submission.reason === "需要明确对象" ? options : [];
}

export function clarificationCandidates(submission: Submission | undefined, calls: readonly CallRecord[]): Entity[] {
  return submission ? candidateEntities(submission, calls) ?? [] : [];
}

export function receiptLabels(s: Session, call: CallRecord) {
  const type = s.catalog.find(d => d.apiName === (call.rows[0]?.objectType ?? call.arguments.objectType));
  const title = String(s.definitions.find(d => d.name === call.tool)?.title ?? type?.displayName ?? call.tool);
  const labels = fieldLabels(s, call);
  if (Array.isArray(type?.properties)) for (const p of type.properties) {
    if (typeof p.apiName === "string" && typeof p.displayName === "string") labels.set(p.apiName, p.displayName);
  }
  if (call.tool === "preview_action") {
    labels.set("displayName", "预览行动");
    labels.set("warnings", "提交条件提示");
    labels.set("expectedEdits", "预期变化");
  }
  labels.set("primaryKey", "主键");
  labels.set("title", "名称");
  return { type, title, labels };
}
