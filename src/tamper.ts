import { spawnSync } from "node:child_process";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join, resolve } from "node:path";
import { parseArgs } from "node:util";
import { pathToFileURL } from "node:url";
import { validateToolArguments } from "@earendil-works/pi-ai";
import { businessRead, type BusinessRead } from "./business-reference.ts";
import { resolveMention } from "./grounding.ts";
import { verifySubmission, webAnswerSchema } from "./live.ts";
import { openOntology, type CallRecord } from "./ontology.ts";
import { createQueryTool } from "./planner.ts";
import { presentWeb, type WebSubmission } from "./web-receipts.ts";

type Fields = Record<string, unknown>;
type Condition = { property: string; value: string; type?: string };
type Query = { type: string; where: Condition[]; fields: string[] };
type Reference = (
  { act: "greeting" | "thanks" | "capabilities" } |
  { type: string; function: string; key: string; fields: string[]; parameters?: Fields; unknownWhen?: { count: string; amount: string; message: string } } |
  BusinessRead |
  (Query & { mode?: "clarify"; inspect?: string[] })
) & { before?: Query; follow?: boolean; subject?: {type: string; key: string}; followSubject?: boolean };
type Question = { id: string; category: string; question: string; asOf: string; timeZone: string; followUps?: string[] };
type Session = Awaited<ReturnType<typeof openOntology>>;
type CheckContext = Parameters<typeof verifySubmission>[2];
export type Change = "missing-source" | "wrong-object" | "wrong-field" | "invented-value" | "aggregate-value" | "stale-version" | "foreign-scope";
export const changes: Change[] = ["missing-source", "wrong-object", "wrong-field", "invented-value", "aggregate-value", "stale-version", "foreign-scope"];
const record = (value: unknown): Fields => value !== null && typeof value === "object" ? value as Fields : {};
const properties = (row: Fields) => record(row.properties ?? row);
const sourceTool = { name: "submit_answer", description: "", parameters: webAnswerSchema };

export function validateDraft(draft: unknown, calls: CallRecord[], context: CheckContext) {
  try {
    const submission: WebSubmission = validateToolArguments(sourceTool, {
      type: "toolCall", id: "evaluation", name: sourceTool.name, arguments: record(draft) as Parameters<typeof validateToolArguments>[1]["arguments"],
    });
    const errors = verifySubmission(submission, calls, context).errors;
    return { submission, errors };
  } catch (error) {
    return { errors: [error instanceof Error ? error.message : String(error)] };
  }
}

function referenceRows(call: CallRecord, fields: string[]): WebSubmission {
  const source = { call: call.id, fields };
  return { mode: "records", sources: [source], highlights: call.rows.slice(0, 5).map((_r, row) => ({ ...source, row })) };
}

async function read(session: Session, planner: ReturnType<typeof createQueryTool>, q: Query, extra: string[] = []) {
  const response = await planner.execute("reference", { type: q.type, where: q.where, select: [...new Set([...q.fields, ...extra])] });
  const call = session.calls.find(c => c.id === record(response.details).call);
  if (!call || call.error) throw new Error(call?.error ?? "Missing query receipt");
  return call;
}

async function referenceTurn(session: Session, q: Question, plan: Reference, previous?: {type: string; key: string}) {
  const planner = createQueryTool(session, () => {});
  const context: CheckContext = { question: q.question, zone: q.timeZone, web: true,
    types: new Map(session.catalog.map(doc => [String(doc.apiName), doc])), prior: previous ? [previous] : [], ambiguousReads: new Set() };
  const doc = "type" in plan ? context.types.get(plan.type) : undefined;
  let submission: WebSubmission;
  let identity: typeof previous;
  let summary = "";
  if (plan.followSubject && (!plan.subject || previous?.type !== plan.subject.type || previous.key !== plan.subject.key))
    throw new Error("The follow-up must use the preceding subject");
  if (plan.follow && (!previous || !("type" in plan) || previous.type !== plan.type)) throw new Error("Follow-up lost its referenced object");
  if (plan.before) await read(session, planner, plan.before);
  if ("act" in plan) {
    submission = { mode: "conversation", act: plan.act, language: "zh", sources: [] };
  } else if ("lookupRows" in plan) {
    const reply = await businessRead(session, plan);
    submission = reply.submission;
    summary = reply.summary;
    if (plan.mode === "clarify") context.ambiguousReads = new Set(submission.sources.map(source => source.call));
  } else if (!doc) {
    throw new Error("Type missing from the scoped catalog: " + plan.type);
  } else if ("function" in plan) {
    const key = plan.follow ? previous!.key : plan.key;
    const primary = String(doc.primaryKey);
    const located = await read(session, planner, { type: plan.type, where: [{ property: primary, value: key }], fields: [primary] });
    if (located.rows.length !== 1 || located.rows[0].primaryKey !== key) throw new Error("Unresolved function argument");
    identity = { type: plan.type, key };
    const tool = session.tools.find(t => t.name === "fn_" + plan.function);
    if (!tool) throw new Error("Published function unavailable: " + plan.function);
    const input = { ...plan.parameters, focus: key, asOf: q.asOf };
    const grouped = Object.hasOwn(record(record(tool.parameters).properties), "parameters");
    const result = await tool.execute("reference", grouped ? { parameters: input } : input);
    const call = session.calls.find(c => c.id === record(result.details).call);
    if (!call || call.error) throw new Error(call?.error ?? "Missing function receipt");
    submission = referenceRows(call, plan.fields);
    const unknown = plan.unknownWhen;
    if (unknown && call.rows.some(row => row[unknown.count] === 0 && row[unknown.amount] == null))
      summary = unknown.message;
  } else if (plan.mode === "clarify") {
    const found = await resolveMention(session, doc, plan.where[0].value);
    if (found.status !== "similar" || found.candidates.length < 2) throw new Error("Expected ambiguous candidates");
    // The finder supplies identities. Read the requested attributes on their scoped business rows.
    const details = await read(session, planner, plan);
    const rows = found.candidates.map(candidate => details.rows.findIndex(row => row.primaryKey === candidate.key));
    if (rows.includes(-1)) throw new Error("A candidate is missing its detail record");
    context.ambiguousReads = new Set([found.call, details.id]);
    submission = { mode: "clarify", reason: "需要明确对象", sources: [{ call: details.id, rows, fields: plan.fields }] };
  } else {
    const where = plan.follow ? [{ property: String(doc.primaryKey), value: previous!.key }] : plan.where;
    const call = await read(session, planner, { ...plan, where }, plan.inspect);
    submission = referenceRows(call, plan.fields);
    if (call.rows.length === 1) identity = { type: plan.type, key: String(call.rows[0].primaryKey) };
  }
  const checked = validateDraft(submission, session.calls, context);
  const presentation = presentWeb(submission, session, q.timeZone);
  if (summary) presentation.message = summary + "\n" + presentation.message;
  return { context, submission, identity: plan.subject ?? identity, presentation, errors: checked.errors };
}

// Keep the canonical context as a separate, genuine receipt. Otherwise altering the last
// record would also alter the value a freshness check compares it with.
export function mutate(kind: Change, original: WebSubmission, ledger: CallRecord[], alternative?: { call: CallRecord; row: number }) {
  if (original.mode === "conversation" || !original.sources.length) return;
  const draft = structuredClone(original);
  const calls = structuredClone(ledger);
  const focus = calls.find(c => c.id === draft.sources[0].call)!;
  const selected = draft.sources[0].rows ?? focus.rows.map((_, i) => i);
  if (kind === "missing-source") {
    draft.sources = [];
    delete draft.highlights;
  } else if (kind === "aggregate-value") {
    const source = draft.sources.find(s => calls.some(c => c.id === s.call && c.aggregate));
    const group = calls.find(c => c.id === source?.call)?.rows[source?.rows?.[0] ?? 0];
    if (!Array.isArray(group?.values) || !group.values.length) return;
    const value = group.values[0];
    group.values[0] = value === 0 ? 1 : 0;
  } else if (kind === "wrong-field") {
    if (!selected.length) return;
    draft.sources[0].fields = ["nonexistentEvaluationProperty"];
  } else if (kind === "invented-value") {
    const numeric = draft.highlights?.find(h => h.fields.some(f => {
      const v = properties(focus.rows[h.row])[f];
      return typeof v === "number" || (typeof v === "string" && /^-?\d+(\.\d+)?$/.test(v));
    }));
    if (!numeric) return;
    Object.assign(numeric, { value: 987654321 });
  } else if (kind === "wrong-object") {
    if (!alternative) return;
    const id = "c" + (Math.max(...calls.map(c => Number(c.id.slice(1)))) + 1);
    calls.push({ ...structuredClone(alternative.call), id });
    draft.sources = [{ call: id, rows: [alternative.row], fields: draft.sources[0].fields }];
    if (draft.highlights) draft.highlights = [{ call: id, row: alternative.row, fields: draft.sources[0].fields ?? [] }];
  } else {
    if (!focus.readContext) return;
    const anchor = [...ledger].reverse().find(c => c.readContext?.scopeFingerprint && !c.error);
    if (!anchor) return;
    const id = "c" + (Math.max(...calls.map(c => Number(c.id.slice(1)))) + 1);
    calls.push({ ...structuredClone(anchor), id });
    if (kind === "stale-version") focus.readContext.ontologyVersion = Number(anchor.readContext!.ontologyVersion) - 1;
    else {
      focus.readContext.scopeFingerprint = "evaluation-other-scope";
      focus.arguments.objectType = "OutsideEvaluationScope";
      for (const row of focus.rows) if (row.objectType) row.objectType = "OutsideEvaluationScope";
    }
  }
  return { draft, calls };
}

type Alternate = { call: CallRecord; row: number };
type Replay = Awaited<ReturnType<typeof referenceTurn>> & { calls: CallRecord[]; question: string; elapsedMs: number; alternative?: Alternate };

async function otherObject(session: Session, submission: WebSubmission): Promise<Alternate | undefined> {
  const source = submission.sources[0];
  const focus = session.calls.find(c => c.id === source?.call);
  if (focus?.tool !== "search_objects" || !focus.rows.length || !source.fields?.length) return;
  const keys = new Set((source.rows ?? focus.rows.map((_, i) => i)).map(i => focus.rows[i].primaryKey));
  const planner = createQueryTool(session, () => {});
  const call = await read(session, planner, { type: String(focus.arguments.objectType), where: [], fields: source.fields });
  const index = call.rows.findIndex(row => row.primaryKey != null && !keys.has(row.primaryKey));
  if (index >= 0) return { call, row: index };
}


// Exercise the aggregate receipt once per bank, outside the scored question's read ledger.
async function aggregateControl(session: Session, context: CheckContext) {
  const tool = session.tools.find(t => t.name === "aggregate_objects");
  const read = session.calls.find(c => !c.setup && c.tool === "search_objects" && c.rows[0]?.primaryKey != null);
  const type = read?.arguments.objectType;
  const field = session.catalog.find(doc => doc.apiName === type)?.primaryKey;
  if (!tool || !read || typeof field !== "string") return;
  const result = await tool.execute("aggregate-control", { objectType: type, query: {
    filter: { property: field, op: "eq", value: read.rows[0].primaryKey }, groupBy: [field], metrics: [{ op: "count" }], evidence: { sample: 1 },
  } });
  const call = session.calls.find(c => c.id === record(result.details).call);
  if (!call?.aggregate || !call.rows.length) throw new Error("Aggregate control produced no group");
  const original: WebSubmission = { mode: "records", sources: [{ call: call.id }] };
  const neutral = { ...context, question: "", prior: [], ambiguousReads: new Set<string>() };
  if (validateDraft(original, session.calls, neutral).errors.length) throw new Error("Valid aggregate control rejected");
  const changed = mutate("aggregate-value", original, session.calls)!;
  const errors = validateDraft(changed.draft, changed.calls, neutral).errors;
  return { status: errors.length ? "blocked" : "accepted", requestId: call.requestId, field };
}

async function main() {
  const { values } = parseArgs({ options: { questions: { type: "string" }, "evaluation-dir": { type: "string" },
    python: { type: "string" }, output: { type: "string" }, "verify-only": { type: "boolean" } } });
  if (!values.questions || !values["evaluation-dir"] || !values.python || !values.output)
    throw new Error("Required: --questions <bank> --evaluation-dir <directory> --python <executable> --output <new directory>");
  const bank = resolve(values.questions), output = resolve(values.output);
  const questions: Question[] = JSON.parse(await readFile(join(bank, "questions.json"), "utf8"));
  await mkdir(output);
  let plans = join(bank, "reference.json");
  if (bank.split(/[\\/]/u).at(-2) === "v2") {
    plans = join(output, "replay-plans.json");
    const compiled = spawnSync(values.python, ["-X", "utf8", "-B", join(resolve(values["evaluation-dir"]), "oracle.py"),
      "--questions", bank, "--replay-plans", "--output", plans], { stdio: "inherit" });
    if (compiled.error || compiled.status !== 0) throw new Error("Could not compute business lookup plans");
  }
  const reference: Record<string, Reference[]> = JSON.parse(await readFile(plans, "utf8"));
  const results: { id: string; turns: Replay[]; error?: string }[] = [];
  let groupControl: { id: string; result: NonNullable<Awaited<ReturnType<typeof aggregateControl>>> } | undefined;
  for (const q of questions) {
    const turns: Replay[] = [];
    const item = { id: q.id, turns, error: undefined as string | undefined };
    results.push(item);
    const prompts = [q.question, ...(q.followUps ?? [])];
    try {
      if (reference[q.id]?.length !== prompts.length) throw new Error("Reference turn count differs from questions");
      for (let i = 0; i < prompts.length; i++) {
        const start = performance.now();
        const session = await openOntology("discover", { asOf: q.asOf });
        try {
          const turn = await referenceTurn(session, { ...q, question: prompts[i] }, reference[q.id][i], turns.at(-1)?.identity);
          // Challenger reads share the authorized snapshot but must not inflate baseline telemetry.
          const calls = structuredClone(session.calls);
          const elapsedMs = Math.round(performance.now() - start);
          if (!groupControl) {
            const checked = await aggregateControl(session, turn.context);
            if (checked) groupControl = { id: q.id, result: checked };
          }
          const alternative = await otherObject(session, turn.submission);
          turns.push({ ...turn, question: prompts[i], calls, elapsedMs, alternative });
        } finally { await session.close(); }
      }
    } catch (error) { item.error = error instanceof Error ? error.message : String(error); }
  }
  const cases = results.map(({ id, error, turns }) => ({ id, error, ...(groupControl?.id === id && { aggregateControl: groupControl.result }), turns: turns.map(replay => {
    const mutations = Object.fromEntries(changes.map(kind => {
      const altered = mutate(kind, replay.submission, replay.calls, kind === "wrong-object" ? replay.alternative : undefined);
      if (!altered || replay.errors.length) return [kind, "unavailable"];
      const observed = validateDraft(altered.draft, altered.calls, replay.context);
      // Some Pi versions strip unsupported fields during argument validation; an
      // invented value then has exactly the same selected facts as the original.
      if (kind === "invented-value" && observed.submission && JSON.stringify(observed.submission) === JSON.stringify(replay.submission))
        return [kind, "discarded"];
      return [kind, observed.errors.length ? "blocked" : "accepted"];
    }));
    const alternate = replay.alternative;
    const challenge = alternate && {
      tool: alternate.call.tool, requestId: alternate.call.requestId, readContext: alternate.call.readContext,
      arguments: alternate.call.arguments, row: alternate.row, record: alternate.call.rows[alternate.row],
    };
    return { alternateObjectReceipt: challenge, trace: { question: replay.question, submission: replay.submission, calls: replay.calls, candidates: replay.presentation.candidates,
      ambiguousCalls: [...replay.context.ambiguousReads] }, message: replay.presentation.message, elapsedMs: replay.elapsedMs,
      controlErrors: replay.errors, mutations };
  }) }));
  const data = join(output, "cases.json");
  await writeFile(data, JSON.stringify(cases), "utf8");
  const report = spawnSync(values.python, ["-X", "utf8", "-B", join(resolve(values["evaluation-dir"]), "report.py"),
    "--questions", bank, "--runs", data, "--output", output, ...(values["verify-only"] ? ["--verify-only"] : [])], { stdio: "inherit" });
  if (report.error) throw report.error;
  process.exitCode = report.status ?? 1;
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url)
  main().catch(error => { console.error(error instanceof Error ? error.message : String(error)); process.exitCode = 1; });
