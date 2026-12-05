import type { CalendarRange, DayPeriod } from "../day-period.ts";
import { actionFromReceipt } from "../action-preview.ts";
import type { ask } from "../agent.ts";
import type { CallRecord } from "../ontology.ts";
import { checkRequestedIds, clarificationFor, identifier } from "../grounding.ts";
import { checkSources, clarificationCandidates, conversationActs, type Entity, type Submission } from "../receipts.ts";
import { rejectVerification, type ReportVerification, type VerificationReason } from "../rejections.ts";
import { checkAnswerSubjects } from "../subjects.ts";
import { checkOutsidePeriod, checkWindow, inferredPeriodWindow, windowSchema } from "../window.ts";
import { checkHighlights, highlightSchema, type WebSubmission } from "../web-receipts.ts";
import { rec, type Fields, type Session } from "./guards.ts";
import type { TurnContext } from "./memory.ts";
import type { createResolver } from "./resolver.ts";

export const answerSchema = {
  type: "object",
  additionalProperties: false,
  required: ["mode", "sources"],
  properties: {
    mode: { type: "string", enum: ["records", "clarify", "conversation"] },
    act: { type: "string", enum: conversationActs, description: "仅供普通对话。按本轮发言的用意选择，不可用来回答具体业务事实。" },
    language: { type: "string", enum: ["zh", "en"], description: "普通对话的回复语言，默认中文。" },
    sources: {
      type: "array",
      maxItems: 20,
      items: {
        type: "object",
        required: ["call"],
        additionalProperties: false,
        properties: {
          call: {
            type: "string",
            pattern: "^c[1-9][0-9]*$",
            description: "来自工具结果的调用编号，例如 c4。一个编号涵盖其所有返回行。",
          },
          fields: {
            type: "array",
            items: { type: "string" },
            minItems: 1,
            uniqueItems: true,
            description: "可省略。需要裁剪列时填返回行的字段 API 名。",
          },
          rows: {
            type: "array", items: { type: "integer", minimum: 0 }, minItems: 1, uniqueItems: true,
            description: "单页返回多个候选而问题只问其中某批时，填匹配记录的零基行号。建议直接引用筛选后的唯一查询。整组计数引用全部行。",
          },
          countDistinct: {
            type: "string",
            description:
              "整组一共几单、几次或几种需要跨行去重时填写业务编号字段。使用字段 API 名，数组按元素去重。程序从所有引用页计算合计。",
          },
        },
      },
    },
    action: {
      type: "object", additionalProperties: false, required: ["call"],
      properties: { call: { type: "string", pattern: "^c[1-9][0-9]*$", description: "成功的 preview_action 调用编号。" } },
    },
    window: windowSchema,
    reason: { enum: ["需要明确对象", "需要明确业务时点", "需补充业务条件"] },
  },
};

export const webAnswerSchema = { ...answerSchema, properties: { ...answerSchema.properties, highlights: highlightSchema } };

export function verifySubmission(candidate: unknown, calls: readonly CallRecord[], context: {
  question: string; types: Map<string, Fields>; zone: string; ambiguousReads: ReadonlySet<string>;
  web?: boolean; prior?: readonly Pick<Entity, "type" | "key">[]; located?: readonly Entity[];
  functionLocated?: readonly Entity[]; period?: DayPeriod; calendar?: CalendarRange;
  fromUser?: (term: string) => boolean; allowsChoice?: (entity: Entity) => boolean;
}) {
  const codes = new Set<VerificationReason>();
  const report: ReportVerification = (reason, legacy) => {
    if (legacy) codes.add(legacy);
    codes.add(reason);
  };
  const ref = rec(candidate)?.action;
  if (ref !== undefined && (rec(candidate)?.mode === "conversation" || typeof rec(ref)?.call !== "string" ||
      !actionFromReceipt({ call: String(rec(ref)?.call) }, calls)))
    return { errors: rejectVerification(report, "INVALID_SOURCE", "行动链接必须引用本轮成功的 preview_action 调用。", "EVIDENCE_MISMATCH"),
      reasonCodes: [...codes], windowRejected: false };
  const errors = checkSources(candidate, calls, context.question, report);
  const answer = candidate as WebSubmission;
  if (!errors.length && answer.mode === "clarify" && context.fromUser && answer.sources.some(source => {
    const call = calls.find(c => c.id === source.call);
    return call?.tool === "find_objects" && !context.fromUser!(String(call.arguments.text));
  })) errors.push(...rejectVerification(report, "INVALID_CLARIFICATION", "该定位词来自查询结果。请用已经核实的业务明细作答。", "VERIFICATION_FAILED"));
  if (!errors.length && answer.mode === "clarify" && answer.reason === "需要明确对象" && context.ambiguousReads.size &&
      !answer.sources.some(s => context.ambiguousReads.has(s.call)))
    errors.push(...rejectVerification(report, "CANDIDATES_PENDING", "请引用本轮需要确认的候选记录。", "OBJECT_MISMATCH"));
  if (!errors.length && answer.mode === "clarify" && context.allowsChoice) {
    const candidates = clarificationCandidates(answer, calls);
    const codeLookup = answer.sources.every(s => {
      const call = calls.find(c => c.id === s.call);
      return call?.tool === "find_objects" && identifier(String(call.arguments.text));
    });
    if (!codeLookup && candidates.some(e => !context.allowsChoice!(e)))
      errors.push(...rejectVerification(report, "INVALID_CLARIFICATION", "请用 resolve_object 按本轮问题的对象范围和日期核对候选，只引用范围内的记录。", "OBJECT_MISMATCH"));
  }
  if (!errors.length) errors.push(...checkRequestedIds(answer, calls, context.types, context.question, report));
  if (!errors.length) errors.push(...checkAnswerSubjects(answer, calls, context.types, context.question,
    context.prior, context.located, report, context.functionLocated));
  const { period, calendar } = context;
  const windowErrors = errors.length ? [] : checkWindow(answer, calls, context.types, period, report, calendar);
  if (!errors.length && answer.mode === "records" && !("window" in answer) && period?.field &&
      !inferredPeriodWindow(answer, calls, context.types, period))
    windowErrors.push(...checkOutsidePeriod(answer, calls, period, report));
  errors.push(...windowErrors);
  if (!errors.length && answer.mode === "records" && answer.sources.some(s => context.ambiguousReads.has(s.call)))
    errors.push(...rejectVerification(report, "CANDIDATES_PENDING", "相近名称或重名的候选页只用于澄清。请重新按已确认的对象读取业务事实。", "OBJECT_MISMATCH"));
  if (!errors.length && context.web) errors.push(...checkHighlights(answer, calls, report));
  return { errors, reasonCodes: [...codes], windowRejected: windowErrors.length > 0 };
}

export function turnVerification(
  session: Session, turn: TurnContext, resolution: ReturnType<typeof createResolver>, tz: string, web?: boolean, period?: DayPeriod,
  calendar?: CalendarRange,
): Required<Pick<Parameters<typeof ask>[0], "pendingClarification" | "verify">> {
  const { currentMemory, task, typeDocs, chosen, prior } = turn;
  const { pendingMentions, ambiguousReads } = resolution;
  let windowRejected = false;
  return {
    pendingClarification: draft => {
      const names = clarificationFor(pendingMentions.values());
      if (names) return names;
      if (period && rec(draft)?.mode === "records" && Array.isArray(rec(draft)?.sources) &&
          !checkSources(draft, session.calls, task).length && (!rec(draft)?.window || checkWindow(draft as Submission, session.calls, typeDocs, period, undefined, calendar).length)) {
        const window = inferredPeriodWindow(draft as WebSubmission, session.calls, typeDocs, period);
        if (window) return { ...draft as WebSubmission, window };
      }
      if (!period && windowRejected && draft === undefined) return { mode: "clarify", reason: "需补充业务条件", sources: [] };
      if (!period && windowRejected && rec(draft)?.mode === "records" && !checkSources(draft, session.calls, task).length &&
          checkWindow(draft as Submission, session.calls, typeDocs, period).length)
        return { mode: "clarify", reason: "需补充业务条件", sources: [] };
    },
    verify: (candidate, calls, report) => {
      const mentions = [...resolution.mentions.values()].filter(m => m.candidates.length === 1);
      const checked = verifySubmission(candidate, calls, { question: task, types: typeDocs, zone: tz, ambiguousReads, web, period, calendar, fromUser: resolution.fromUser, allowsChoice: resolution.allowsChoice,
        located: mentions.filter(m => m.nameMatch).map(m => m.candidates[0]),
        functionLocated: mentions.filter(m => m.nameMatch || m.status === "exact").map(m => m.candidates[0]),
        prior: chosen ? [chosen] : currentMemory?.subjects ?? prior });
      windowRejected ||= checked.windowRejected;
      for (const reason of checked.reasonCodes) report?.(reason);
      return checked.errors;
    },
  };
}
