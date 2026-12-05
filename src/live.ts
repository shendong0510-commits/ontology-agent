import { mkdir, mkdtemp, writeFile } from "node:fs/promises";
import { isAbsolute, join } from "node:path";
import { createInterface } from "node:readline/promises";
import { stdin, stdout } from "node:process";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";
import { getSupportedThinkingLevels } from "@earendil-works/pi-ai";
import { rankedFunctions } from "./turn/verified-questions.ts";
import { resolveCalendar, resolveDayPeriod } from "./day-period.ts";
import { answerContext } from "./answer-context.ts";
import { ask } from "./agent.ts";
import { configuredModel, selectModel } from "./model.ts";
import { runsRoot } from "./run-directory.ts";
import { openOntology, type CallRecord } from "./ontology.ts";
import { createQueryTool } from "./planner.ts";
import { prefetch } from "./turn/prefetch.ts";
import { renderReceipts, type Submission } from "./receipts.ts";
import { presentWeb, progressStep, type WebSubmission } from "./web-receipts.ts";
import { guardTools } from "./turn/guards.ts";
import { nextMemory, prepareTurn, type WorkingMemory } from "./turn/memory.ts";
import { buildInstructions, catalogLayout } from "./turn/prompt.ts";
import { createResolver } from "./turn/resolver.ts";
import { answerSchema, turnVerification, webAnswerSchema } from "./turn/verify.ts";
import { traceScope, withAgentTrace } from "./tracing.ts";

export type { WorkingMemory } from "./turn/memory.ts";
export { verifySubmission, webAnswerSchema } from "./turn/verify.ts";

type Options = { onPhase?: (phase: string) => void; onProgress?: (step: NonNullable<ReturnType<typeof progressStep>>) => void; model?: string; reasoningEffort?: ThinkingLevel; "as-of"?: string; "time-zone"?: string; "run-dir"?: string; web?: boolean; conversationText?: string };

function citedFunctions(answer: Submission | undefined, calls: CallRecord[]) {
  return [...new Set((answer?.sources ?? []).flatMap(source => {
    const call = calls.find(c => c.id === source.call && !c.error);
    if (call?.tool.startsWith("fn_")) return [String(call.implementation?.apiName ?? call.tool.slice(3))];
    return call?.tool === "run_function" ? [String(call.implementation?.apiName ?? call.arguments.function)] : [];
  }))];
}

export function runTurn(question: string, input: Options, memory?: WorkingMemory) {
  return withAgentTrace(() => runTurnOnce(question, input, memory));
}

async function runTurnOnce(question: string, input: Options, memory?: WorkingMemory) {
  let notify: ((call: CallRecord) => void) | undefined;
  input.onPhase?.("open-ontology");
  const session = await openOntology("discover", { asOf: input["as-of"] }, call => notify?.(call));
  const onProgress = input.onProgress;
  const progress: NonNullable<ReturnType<typeof progressStep>>[] = [];
  if (onProgress) notify = call => {
    const step = progressStep(session, call, true);
    if (step) {
      progress.push(step);
      onProgress(step);
    }
  };
  try {
    input.onPhase?.("prepare");
    const modelSpec = configuredModel(input.model);
    const model = await selectModel(modelSpec, input.reasoningEffort);
    const effort = input.reasoningEffort ?? (model.model.provider === "deepseek" ? "high" : undefined);
    if (effort !== undefined && !getSupportedThinkingLevels(model.model).includes(effort))
      throw new Error("所选模型不支持这个推理等级。");
    const tz = input["time-zone"] ?? "UTC";
    const turn = prepareTurn(session, question, memory);
    const period = resolveDayPeriod(turn.task, session.asOf, tz, session.guidance, session.catalog);
    const scopeFingerprint = session.readContext?.scopeFingerprint;
    const scopeZone = session.guidance?.text.match(/日内时段[（(]([^()（）]+)[）)]/u)?.[1] ?? tz;
    const calendar = resolveCalendar(turn.task, session.asOf, scopeZone);
    const resolution = createResolver(session, turn, calendar);
    const planner = session.tools.some(tool => tool.name === "search_objects")
      ? createQueryTool(session, resolution.confirmRow, period) : undefined;
    const layout = catalogLayout(session.catalog);
    const anchors = await prefetch(session, question);
    const matches = rankedFunctions(turn.task, session.definitions);
    const instructions = [
      matches.length ? "匹配的已验证问法（优先使用能回答本轮问题的函数）："+ JSON.stringify(matches) : "",
      calendar ? "已换算的业务日期："+JSON.stringify(calendar) : "",
      buildInstructions({
      ...turn, catalog: session.catalog, guidance: session.guidance, layout, question: turn.task, anchors: anchors.hints, period,
      tz, asOf: session.asOf, web: input.web, conversationText: input.conversationText,
      }),
    ].filter(Boolean).join("\n");
    let presentation: ReturnType<typeof presentWeb> | undefined;
    input.onPhase?.("model");
    const result = await ask({
      question,
      instructions, includesSessionTime: true,
      answerSchema: input.web ? webAnswerSchema : answerSchema,
      asOf: session.asOf || "需明确",
      timeZone: tz,
      ...model,
      ...(input.web && { streamFn: (selected, context, opts) => model.streamFn(selected, context, {
        ...opts, timeoutMs: 60_000, maxRetries: 0,
        fetch: (url, init) => fetch(url, { ...init, redirect: "error" }),
      }) }),
      tools: [resolution.resolver, ...(planner ? [planner] : []), ...guardTools(session, input.web, resolution.resolved, resolution.keysForFind)],
      calls: session.calls,
      thinkingLevel: effort,
      stopRequested: session.failure,
      ...turnVerification(session, turn, resolution, tz, input.web, period),
      renderer: (answer) => {
        const mentions = [...resolution.mentions.values()];
        const draft = answer as unknown as WebSubmission;
        const context = answerContext(draft, session.calls, mentions, period, tz);
        if (!input.web) {
          const functions = citedFunctions(draft, session.calls);
          const label = functions.length ? "使用本体函数：" + functions.join("、") : "本轮未引用本体函数";
          return [context.message, renderReceipts(draft, session, tz), label].filter(Boolean).join("\n\n");
        }
        presentation = presentWeb(draft, session, tz, mentions, !!onProgress, context, onProgress && progress);
        return presentation.message;
      },
    });
    input.onPhase?.("assemble");
    const stored = nextMemory(result.answer as Submission | undefined, session, turn, resolution.resolved, resolution.hasPending);
    traceScope.getStore()?.turn.outcome(stored.outcome, result.failureKind, session.readContext?.ontologyVersion);
    return {
      result,
      outcome: stored.outcome,
      usedFunctions: citedFunctions(result.answer as Submission | undefined, session.calls),
      nextMemory: stored.nextMemory,
      calls: session.calls,
      mentions: [...resolution.mentions.values()],
      stamp: turn.signature,
      catalogTier: layout.tier,
      prefetch: { elapsedMs: anchors.elapsedMs, calls: anchors.calls },
      scopeFingerprint,
      entities: stored.entities,
      candidates: stored.candidates,
      pendingQuestion: stored.pendingQuestion,
      presentation,
      progress: onProgress && !presentation ? progress : undefined,
      asOf: session.asOf,
      lastQueryAt: stored.lastQueryAt,
      profile: session.profile,
      version: session.readContext?.ontologyVersion,
      model: model.model.id,
      reasoningEffort: effort,
      requestedModel: modelSpec,
      zone: tz,
      question,
    };
  } finally {
    await session.close();
  }
}

export async function runLiveCli(command: string, question: string | undefined, options: Options) {
  const parent = options["run-dir"];
  if (parent && !isAbsolute(parent)) throw new Error("--run-dir 需要绝对路径。");
  if (parent) await mkdir(parent, { recursive: false });
  const where = parent ?? await runsRoot();
  let memory: WorkingMemory | undefined;
  let index = 0;
  async function turn(text: string) {
    const start = performance.now();
    const onPhase = process.env.ONTOLOGY_BENCH_DIAGNOSTICS === "1"
      ? (phase: string) => console.error(`[live] turn=${index + 1} phase=${phase}`) : undefined;
    const out = await runTurn(text, { ...options, onPhase }, memory);
    onPhase?.("write-answer");
    const elapsedMs = Math.round(performance.now() - start);
    const path = await mkdtemp(join(where, "answer-"));
    const { result, calls, entities, nextMemory, ...header } = out;
    const record = {
      ...header,
      turn: ++index,
      elapsedMs,
      effort: out.reasoningEffort ?? "default",
      calls,
      submission: result.answer,
      responseModel: result.responseModel,
      steps: result.steps,
      failure: result.failure,
      failureKind: result.failureKind,
    };
    await writeFile(join(path, "trace.json"), JSON.stringify(record, null, 2) + "\n", "utf8");
    const message = result.message ?? result.failure ?? "未得到可核实的答案。";
    await writeFile(join(path, "answer.txt"), message + "\n", "utf8");
    console.log(message + "\n查询记录 " + path);
    memory = nextMemory;
    if (!result.answer) process.exitCode = 1;
  }
  if (command === "ask") {
    await turn(question!);
    return;
  }
  const io = createInterface({ input: stdin, output: stdout });
  try {
    if (stdin.isTTY) stdout.write("问题（输入 /exit 结束）> ");
    for await (const q of io) {
      if (q.trim() === "/exit") break;
      if (q.trim()) await turn(q);
      if (stdin.isTTY) stdout.write("问题（输入 /exit 结束）> ");
    }
  } finally {
    io.close();
  }
}
