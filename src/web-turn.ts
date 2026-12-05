import { runTurn } from "./live.ts";
import { lateRecordFailure } from "./ontology.ts";
import { configuredModel } from "./model.ts";
import type { ProgressStep, TurnEvent, TurnFailure, TurnRequest, TurnResponse } from "./worker-protocol.ts";

export async function handleTurn({ question, asOf, timeZone, memory, conversationText, reasoningEffort }: TurnRequest, onProgress?: (step: ProgressStep) => void): Promise<TurnResponse | TurnFailure> {

  try {
    new Intl.DateTimeFormat("zh-CN", { timeZone });
  } catch {
    return { error: "TIME_ZONE_INVALID" };
  }
  const model = configuredModel();
  if (model.startsWith("deepseek/") && !process.env.DEEPSEEK_API_KEY) {
    return { error: "AGENT_MODEL_FAILED" };
  }

  const turn = await runTurn(question, { web: true, onProgress, conversationText, "as-of": asOf, "time-zone": timeZone, model, reasoningEffort }, memory ?? undefined);
  const { failureKind } = turn.result;
  if (failureKind === "model") return { error: "AGENT_MODEL_FAILED" };
  if (failureKind === "infrastructure") {
    return { error: turn.result.failure === lateRecordFailure ? "AGENT_KNOWLEDGE_TIME_VIOLATION" : "AGENT_UNAVAILABLE" };
  }
  if (failureKind === "render") return { error: "AGENT_BAD_RESPONSE" };

  if (typeof turn.version !== "number" || typeof turn.scopeFingerprint !== "string" || !turn.scopeFingerprint)
    return { error: "AGENT_BAD_RESPONSE" };

  return {
    reply: {
      outcome: turn.outcome,
      usedFunctions: turn.usedFunctions,
      asOf: turn.asOf,
      timeZone: turn.zone,
      ...(turn.presentation ?? {
        message: "现有查询记录不足以核实这个问题。可以补充对象、单号或业务时点后重试。",
        evidence: [],
        ...(turn.progress && { steps: turn.progress }),
      }),
    },
    version: turn.version,
    modelId: turn.model,
    reasoningEffort: turn.reasoningEffort,
    responseModel: turn.result.responseModel,
    ...(process.env.ONTOLOGY_AGENT_RUNS_DIR && { reads: turn.calls.filter(call => !call.setup)
      .map(({ id, tool, requestId, arguments: args, implementation, total, rows, error, readContext }) =>
        ({ id, tool, requestId, arguments: args, implementation, total: total ?? rows.length, ...(error && { error }),
          ...(Array.isArray(readContext?.knownAtUnapplied) && { knownAtUnapplied: readContext.knownAtUnapplied }),
          ...groundingFor(id, turn.mentions) })) }),
    scopeFingerprint: turn.scopeFingerprint,
    memory: turn.nextMemory ?? null,
  };
}

function groundingFor(call: string, mentions: Awaited<ReturnType<typeof runTurn>>["mentions"]) {
  const matches = mentions.filter(m => m.call === call).map(({ type, term, status, exactCall, candidateCall, candidates }) => ({
    type, term, status, exactCall, candidateCall, candidates: candidates.map(({ key, row }) => ({ key, row })),
  }));
  return matches.length ? { grounding: matches } : {};
}

export async function writeTurn(request: TurnRequest, write: (text: string) => void) {
  const streaming = request.protocol === 2;
  const emit = (event: TurnEvent) => write(JSON.stringify(event) + "\n");
  let result: TurnResponse | TurnFailure;
  try {
    result = await handleTurn(request, streaming ? step => emit({ type: "progress", step }) : undefined);
  } catch { result = { error: "AGENT_UNAVAILABLE" }; }
  if (!streaming) write(JSON.stringify(result));
  else if ("error" in result) emit({ type: "failure", ...result });
  else emit({ type: "result", ...result });
}

if (import.meta.main) {
  try {
    let input = "";
    process.stdin.setEncoding("utf8");
    for await (const chunk of process.stdin) input += chunk;
    await writeTurn(JSON.parse(input), text => process.stdout.write(text));
  } catch {
    process.stdout.write(JSON.stringify({ error: "AGENT_UNAVAILABLE" }));
  }
}
