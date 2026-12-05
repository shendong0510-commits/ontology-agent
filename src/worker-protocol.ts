import type { ThinkingLevel } from "@earendil-works/pi-agent-core";
import type { WorkingMemory } from "./live.ts";
import type { ChatAction } from "./action-preview.ts";
import type { CallRecord } from "./ontology.ts";
import type { presentWeb } from "./web-receipts.ts";

export interface TurnRequest {
  protocol?: 1 | 2;
  question: string;
  asOf: string;
  timeZone: string;
  memory: WorkingMemory | null;
  conversationText?: string;
  reasoningEffort?: ThinkingLevel;
}

export type ProgressStep = { label: string; summary: string; failed: boolean };
export type TurnEvent = { type: "progress"; step: ProgressStep } | ({ type: "result" } & TurnResponse) | ({ type: "failure" } & TurnFailure);

export interface TurnResponse {
  reply: {
    action?: ChatAction;
    usedFunctions?: string[];
    message: string;
    basis?: string;
    details?: string;
    evidence: ReturnType<typeof presentWeb>["evidence"];
    steps?: ReturnType<typeof presentWeb>["steps"];
    candidates?: { index: number; label: string; detail?: string }[];
    outcome: "verified" | "clarification" | "unverified" | "conversation";
    asOf: string;
    timeZone: string;
  };
  version: number;
  modelId: string;
  scopeFingerprint: string;
  memory: WorkingMemory | null;
  responseModel?: string;
  reasoningEffort?: ThinkingLevel;
  reads?: (Pick<CallRecord, "id" | "tool" | "requestId" | "arguments" | "implementation" | "error"> & {
    total: number;
    grounding?: unknown[];
    knownAtUnapplied?: string[];
  })[];
}

export interface TurnFailure {
  error: "TIME_ZONE_INVALID" | "AGENT_MODEL_FAILED" | "AGENT_UNAVAILABLE" | "AGENT_BAD_RESPONSE" | "AGENT_KNOWLEDGE_TIME_VIOLATION";
}
