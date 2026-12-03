import { runTurn, type WorkingMemory } from "./live.ts";
import { configuredModel } from "./model.ts";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";

interface TurnRequest {
  question: string;
  asOf: string;
  timeZone: string;
  reasoningEffort?: ThinkingLevel;
  memory?: WorkingMemory;
}

async function main() {
  let input = "";
  process.stdin.setEncoding("utf8");
  for await (const chunk of process.stdin) input += chunk;
  const { question, asOf, timeZone, memory, reasoningEffort } = JSON.parse(input) as TurnRequest;

  try {
    new Intl.DateTimeFormat("zh-CN", { timeZone });
  } catch {
    return { error: "TIME_ZONE_INVALID" };
  }
  const model = configuredModel();
  if (model.startsWith("deepseek/") && !process.env.DEEPSEEK_API_KEY) {
    return { error: "AGENT_MODEL_FAILED" };
  }

  const turn = await runTurn(question, { web: true, "as-of": asOf, "time-zone": timeZone, model, reasoningEffort }, memory);
  const { failureKind } = turn.result;
  if (failureKind === "model") return { error: "AGENT_MODEL_FAILED" };
  if (failureKind === "infrastructure") return { error: "AGENT_UNAVAILABLE" };
  if (failureKind === "render") return { error: "AGENT_BAD_RESPONSE" };

  return {
    reply: {
      outcome: turn.outcome,
      asOf: turn.asOf,
      timeZone: turn.zone,
      ...(turn.presentation ?? {
        message: "现有查询记录不足以核实这个问题。可以补充对象、单号或业务时点后重试。",
        evidence: [],
      }),
    },
    version: turn.version,
    modelId: turn.model,
    reasoningEffort: turn.reasoningEffort,
    responseModel: turn.result.responseModel,
    ...(process.env.ONTOLOGY_AGENT_RUNS_DIR && { reads: turn.calls.filter(call => !call.setup)
      .map(({ id, tool, requestId, arguments: args, implementation, total, rows, error }) =>
        ({ id, tool, requestId, arguments: args, implementation, total: total ?? rows.length, ...(error && { error }),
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

if (import.meta.main) {
  // stdout is the platform's JSON transport; a second line would invalidate the response.
  try {
    process.stdout.write(JSON.stringify(await main()));
  } catch {
    process.stdout.write(JSON.stringify({ error: "AGENT_UNAVAILABLE" }));
  }
}
