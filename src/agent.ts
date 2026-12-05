import { Agent, type AgentTool, type StreamFn, type ThinkingLevel } from "@earendil-works/pi-agent-core";
import { getCurrentSystemPrompt, getCurrentTools, type Api, type Model, type Usage } from "@earendil-works/pi-ai";
import { normalizeToolTimes } from "./tool-time.ts";
import { validateEvidence } from "./evidence.ts";
import { orderedOntologyTools, type CallRecord } from "./ontology.ts";
import type { ReportVerification, ToolReason, VerificationReason } from "./rejections.ts";
import { traceScope, withAgentTrace, withToolSpans } from "./tracing.ts";

const maxTurns = 12;
const maxToolCalls = 24;
const submit = "submit_answer";

type Answer = Record<string, unknown>;
interface RenderContext {
  calls: readonly CallRecord[];
  asOf: string;
  timeZone?: string;
  defaultUnit?: string;
}
export type AnswerRenderer = (answer: Readonly<Answer>, context: RenderContext) => string | Promise<string>;

type FailureKind = "unverified" | "model" | "infrastructure" | "render";
type ToolMetrics = { tool: string; durationMs?: number; call?: string; isError: boolean; feedback?: string };

interface AskOptions extends RenderContext {
  question: string;
  instructions: string;
  includesSessionTime?: boolean;
  answerSchema: object;
  tools: AgentTool[];
  model: Model<Api>;
  streamFn: StreamFn;
  renderer?: AnswerRenderer;
  verify?: (candidate: unknown, calls: readonly CallRecord[], report?: ReportVerification) => string[];
  pendingClarification?: (draft: unknown) => Answer | undefined;
  thinkingLevel?: ThinkingLevel;
  stopRequested?: () => string | undefined;
  onTool?: (name: string, summary: string) => void;
}

const chars = (text: string) => [...text].length;

export function ask(options: AskOptions) {
  return withAgentTrace(async () => {
    const result = await askOnce(options);
    traceScope.getStore()?.turn.outcome(result.answer ? "accepted" : "unverified", result.failureKind, undefined);
    return result;
  });
}

async function askOnce(options: AskOptions) {
  const tracing = traceScope.getStore()?.turn;
  const { asOf, calls, timeZone, defaultUnit } = options;
  const evidenceHint = options.verify ? "按 submit_answer 的参数说明引用查询回执。" : "证据用返回的调用编号和零基行号。";
  const systemPrompt = `事实只用实际工具结果。${evidenceHint}
收齐证据后调用 submit_answer 交卷。核对失败时根据工具反馈改一次。
${options.includesSessionTime ? "" : `当前数据时刻：${asOf}\n\n`}${options.instructions}`;
  const steps: ReturnType<typeof snapshotTurn>[] = [];
  let answer: Answer | undefined;
  let attempts = 0;
  let toolCount = 0;
  const overLimit = new Set<string>();
  let started = 0;
  let inputChars = 0;
  let systemChars = 0;
  let toolDefinitionChars = 0;
  let modelFailed = false;
  let responseModel = options.model.id;
  let tools: ToolMetrics[] = [];

  function snapshotTurn(step: number, usage: Usage) {
    return { step, elapsedMs: Math.round(performance.now() - started), inputChars, usage, tools };
  }

  const submitTool: AgentTool = {
    name: submit,
    executionMode: "sequential",
    label: "交卷",
    description: "提交结构化答卷及证据。",
    parameters: options.answerSchema,
    // Candidate order and row offsets come from the resolver's receipt. Let the same
    // schema and evidence checks validate it without asking the model to transcribe it.
    prepareArguments(input) {
      const prepared = normalizeToolTimes(options.answerSchema, input);
      return options.pendingClarification?.(prepared) ?? prepared;
    },
    async execute(id, candidate) {
      const reasonCodes = new Set<VerificationReason>();
      const errors = (options.verify ?? validateEvidence)(candidate, calls, tracing && ((reason, legacy) => {
        if (legacy) reasonCodes.add(legacy);
        reasonCodes.add(reason);
      }));
      tracing?.verify(id, errors.length > 0, [...reasonCodes]);
      if (!errors.length) answer = candidate as Answer;
      const text = errors.length ? errors.slice(0, 8).join("\n") : "答卷通过核对。";
      return { content: [{ type: "text", text }], details: {}, isError: errors.length > 0 };
    },
  };

  const allTools = withToolSpans([...orderedOntologyTools(options.tools), submitTool]);
  const agent = new Agent({
    initialState: { model: options.model, systemPrompt, tools: allTools, ...(options.thinkingLevel && { thinkingLevel: options.thinkingLevel }) },
    toolExecution: "parallel",
    streamFn(model, context, streamOptions) {
      systemChars = chars(getCurrentSystemPrompt(context.messages));
      toolDefinitionChars = chars(JSON.stringify(getCurrentTools(context.messages)));
      inputChars = systemChars + toolDefinitionChars;
      for (const message of context.messages) {
        if (message.role === "system") continue;
        inputChars += chars(typeof message.content === "string" ? message.content : JSON.stringify(message.content));
      }
      tracing?.startModel(model.id);
      return options.streamFn(model, context, streamOptions);
    },
    async beforeToolCall({ toolCall }) {
      const block = (code: ToolReason, reason: string) => {
        tracing?.rejectTool(toolCall.id, code);
        return { block: true, reason };
      };
      const stop = options.stopRequested?.();
      if (stop) return block("STOP_REQUESTED", stop);
      if (answer) return block("ANSWER_ALREADY_ACCEPTED", "已收到通过核对的答卷。");
      if (overLimit.has(toolCall.id)) return block("TOOL_LIMIT_REACHED", "已到工具调用上限。");
      const repeatedSubmit = toolCall.name === submit && tools.some(call => call.tool === submit);
      if (repeatedSubmit) return block("SUBMISSION_ALREADY_ATTEMPTED", "请先看本轮交卷结果，再修正。");
    },
    finishTurn({ message, toolResults }) {
      modelFailed = message.stopReason === "error" || message.stopReason === "aborted";
      if (modelFailed || options.stopRequested?.() || answer || attempts >= 2
        || steps.length + 1 >= maxTurns || toolCount >= maxToolCalls) return { action: "end" };
      if (!toolResults.length) return { action: "continue" };
    },
    prepareNextTurnWithContext({ toolResults, context }) {
      if (options.verify && (steps.length >= maxTurns - 3 || toolCount >= maxToolCalls - 4)) {
        const text = "请从已有回执提交能核实的答案。证据不足时提交澄清请求。";
        return { context: { ...context, tools: [allTools[allTools.length - 1]] },
          messages: [{ role: "user", content: text, timestamp: Date.now() }] };
      }
      if (toolResults.length) return;
      return { messages: [{ role: "user", content: "请继续核对并用 submit_answer 交卷。", timestamp: Date.now() }] };
    },
  });

  agent.subscribe((event) => {
    if (event.type === "turn_start") {
      started = performance.now();
      tools = [];
      overLimit.clear();
    } else if (event.type === "tool_execution_start") {
      tracing?.startTool(event.toolCallId, allTools.some(t => t.name === event.toolName) ? event.toolName : "unknown_tool", event.args);
      if (++toolCount > maxToolCalls) overLimit.add(event.toolCallId);
    } else if (event.type === "message_end" && event.message.role === "assistant") {
      tracing?.endModel(event.message);
    } else if (event.type === "turn_end" && event.message.role === "assistant") {
      responseModel = event.message.responseModel ?? event.message.model;
      steps.push(snapshotTurn(steps.length + 1, event.message.usage));
    }
    if (event.type !== "tool_execution_end") return;
    if (!overLimit.has(event.toolCallId) && event.toolName === submit && !tools.some(call => call.tool === submit)) {
      attempts++;
    }
    const call = event.result.details?.call;
    tracing?.endTool(event.toolCallId, event.toolName, event.isError, calls.find(c => c.id === call));
    const summary = event.result.content?.find((block: { type: string }) => block.type === "text")?.text;
    const feedback = event.isError && event.toolName === submit && typeof summary === "string"
      ? { feedback: summary.slice(0, 360) } : {};
    tools.push({ tool: event.toolName, durationMs: event.durationMs, call, isError: event.isError, ...feedback });
    if (!call) {
      options.onTool?.(event.toolName, summary ?? "已返回");
    }
  });

  await agent.prompt(options.question);
  const metrics = { steps, systemChars, toolDefinitionChars, responseModel,
    totalInputChars: steps.reduce((sum, step) => sum + step.inputChars, 0),
  };
  const failed = (failureKind: FailureKind, failure: string) =>
    ({ ...metrics, answer: undefined, message: undefined, failure, failureKind });
  const stopped = options.stopRequested?.();
  if (stopped) return failed("infrastructure", stopped);
  if (!answer && !modelFailed && options.verify) {
    const clarification = options.pendingClarification?.(undefined);
    if (clarification?.mode === "clarify" && !options.verify(clarification, calls).length) answer = clarification;
  }
  if (!answer) return modelFailed ? failed("model", "模型运行中止。")
    : failed("unverified", attempts >= 2 ? "两次答卷均未通过核对。" : "步数用完，未收到通过核对的答卷。");
  try {
    const message = await options.renderer?.(answer, { calls, asOf, timeZone, defaultUnit });
    if (options.renderer && (typeof message !== "string" || !message.trim())) throw new Error("应返回非空正文。");
    return { ...metrics, answer, message, failure: undefined, failureKind: undefined };
  } catch (error) {
    return failed("render", error instanceof Error ? `答卷正文生成失败：${error.message}` : "答卷正文生成失败。");
  }
}
