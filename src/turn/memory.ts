import { identifierEvidence } from "../grounding.ts";
import { clarificationCandidates, references, type Entity, type Submission } from "../receipts.ts";
import { selectedSubjects } from "../subjects.ts";
import { comparisonClock } from "../time-grounding.ts";
import { rec, type Session } from "./guards.ts";

export interface WorkingMemory {
  stamp: string;
  entities: Entity[];
  subjects?: Pick<Entity, "type" | "key">[];
  candidates?: Entity[];
  asOf: string;
  lastQueryAt?: string;
  pendingQuestion?: string;
  lastQuestion?: string;
}

function stamp(s: Session): string {
  return JSON.stringify([
    s.profile,
    s.readContext?.ontologyVersion,
    s.readContext?.scopeFingerprint,
    s.definitions.map((d) => d.name),
  ]);
}

export function prepareTurn(session: Session, question: string, memory?: WorkingMemory) {
  const signature = stamp(session);
  const currentMemory = memory?.stamp === signature && memory.asOf === session.asOf ? memory : undefined;
  const prior = [...(currentMemory?.entities ?? [])];
  const candidates = currentMemory?.candidates ?? [];
  const task = currentMemory?.pendingQuestion
    ? currentMemory.pendingQuestion + "\n用户对这次澄清的回复：" + question
    : question;
  const clock = comparisonClock(task);
  const choice = question
    .trim()
    .match(/^(?:选|第)?\s*(\d+|[一二三四五六七八九十])\s*(?:个|项|条|号)?(?:[，,。\s]|$)/);
  const ordinal = choice && (Number(choice[1]) || "一二三四五六七八九十".indexOf(choice[1]) + 1);
  const chosen = ordinal ? candidates[ordinal - 1] : undefined;
  if (chosen) prior.push(chosen);
  const typeDocs = new Map(session.catalog.map(d => [String(d.apiName), d]));
  return { signature, question, currentMemory, prior, candidates, task, clock, chosen, typeDocs };
}

export type TurnContext = ReturnType<typeof prepareTurn>;

export function nextMemory(
  submission: Submission | undefined, session: Session, turn: TurnContext,
  resolvedObjects: ReadonlyMap<string, Entity>, hasPending: (type: string) => boolean,
) {
  const { question, task, prior, signature, currentMemory, typeDocs } = turn;
  const resolved = new Map(resolvedObjects);
  const sourceIds = new Set(submission?.sources.map((source) => source.call));
  const cited = session.calls.filter((c) => sourceIds.has(c.id));
  const usedTimes = new Set(
    cited
      .map((c) => c.arguments.asOf ?? rec(c.arguments.parameters)?.asOf)
      .filter((x): x is string => typeof x === "string"),
  );
  const lastQueryAt = usedTimes.size === 1 ? [...usedTimes][0] : undefined;
  for (const entity of cited.filter((c) => c.tool === "get_object").flatMap(references)) {
    if (
      question.includes(entity.key) ||
      prior.some((e) => e.type === entity.type && e.key === entity.key)
    ) {
      resolved.set(entity.type + "/" + entity.key, entity);
    }
  }
  const pending = clarificationCandidates(submission, session.calls);
  const outcomes = { records: "verified", clarify: "clarification", conversation: "conversation" } as const;
  const outcome: (typeof outcomes)[keyof typeof outcomes] | "unverified" = submission ? outcomes[submission.mode] : "unverified";
  // A social aside does not advance the business discussion. A failed lookup can supply
  // the user's question for a follow-up, but its rows must never become confirmed objects.
  let updated = currentMemory;
  if (outcome !== "conversation") {
    const emptyIdentity = outcome === "verified" && cited.every(c => !c.rows.length) && identifierEvidence(session.calls, typeDocs, task).missing.length > 0;
    // After a confirmed miss, "that one" must not refer to an earlier subject or
    // to rows inspected while searching for the missing identifier.
    const confirmed = new Map((emptyIdentity ? [] : currentMemory?.entities ?? []).map(e => [e.type + "/" + e.key, e]));
    if (submission && !emptyIdentity) for (const [key, entity] of resolved) {
      if (!hasPending(entity.type)) confirmed.set(key, entity);
    }
    updated = {
      stamp: signature, asOf: session.asOf, entities: [...confirmed.values()].slice(-32),
      subjects: submission ? selectedSubjects(submission, session.calls).slice(-32) : [],
      lastQuestion: question, lastQueryAt: lastQueryAt ?? currentMemory?.lastQueryAt,
      candidates: submission ? pending : currentMemory?.candidates,
      pendingQuestion: submission?.mode === "clarify" ? (currentMemory?.pendingQuestion ?? question) : undefined,
    };
  }
  return {
    outcome, nextMemory: updated, lastQueryAt, candidates: pending, entities: [...resolved.values()],
    pendingQuestion: submission?.mode === "clarify" ? (currentMemory?.pendingQuestion ?? question) : undefined,
  };
}
