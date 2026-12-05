import assert from "node:assert/strict";
import { mkdtemp, readdir, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { ROOT_CONTEXT, SpanKind } from "@opentelemetry/api";
import { BasicTracerProvider, InMemorySpanExporter, SimpleSpanProcessor } from "@opentelemetry/sdk-trace-base";
import { createModels, fauxProvider, fauxAssistantMessage, fauxToolCall } from "@earendil-works/pi-ai";
import { ask } from "../src/agent.ts";
import { TurnSpans } from "../src/trace-export.ts";
import { traceScope, withAgentTrace } from "../src/tracing.ts";

test("standalone turns create a root or continue TRACEPARENT and publish one JSONL per turn", async t => {
  const folder = await mkdtemp(join(tmpdir(), "ontology-agent-trace-"));
  t.after(() => rm(folder, { recursive: true, force: true }));
  for (const key of ["ONTOLOGY_TRACE_DIR", "OTEL_EXPORTER_OTLP_ENDPOINT", "ONTOLOGY_TRACE_AGENT_FILE",
    "ONTOLOGY_TRACE_RECEIPT_ID", "TRACEPARENT"]) {
    const old = process.env[key];
    delete process.env[key];
    t.after(() => { if (old === undefined) delete process.env[key]; else process.env[key] = old; });
  }
  process.env.ONTOLOGY_TRACE_DIR = folder;
  const next = () => withAgentTrace(async () => traceScope.getStore()!.turn.receipt);
  const first = await next();
  const parentTrace = "1".repeat(32), parentSpan = "2".repeat(16);
  process.env.TRACEPARENT = ["00", parentTrace, parentSpan, "01"].join("-");
  const second = await next();
  assert.deepEqual((await readdir(folder)).sort(), [first + ".jsonl", second + ".jsonl"].sort());
  const read = async (id: string) => JSON.parse(await readFile(join(folder, id + ".jsonl"), "utf8"));
  const root = await read(first), child = await read(second);
  assert.equal(root.parentSpanId, null);
  assert.notEqual(root.traceId, parentTrace);
  assert.equal(child.traceId, parentTrace);
  assert.equal(child.parentSpanId, parentSpan);
});

test("model, read and rejected submission spans contain only replay metadata", async () => {
  const memory = new InMemorySpanExporter();
  const provider = new BasicTracerProvider({ spanProcessors: [new SimpleSpanProcessor(memory)] });
  const tracer = provider.getTracer("test");
  const root = tracer.startSpan("invoke_agent ontology-agent", { kind: SpanKind.INTERNAL }, ROOT_CONTEXT);
  const turn = new TurnSpans(tracer, root, "local");
  const faux = fauxProvider(), models = createModels();
  models.setProvider(faux.provider);
  const message = (name: string, args: Parameters<typeof fauxToolCall>[1]) =>
    fauxAssistantMessage(fauxToolCall(name, args), { stopReason: "toolUse" });
  const privateValue = "TRACE_PRIVATE_RETURN_VALUE";
  faux.setResponses([message("read", { query: "TRACE_PRIVATE_ARGUMENT" }),
    message("submit_answer", { ok: false }), message("submit_answer", { ok: true })]);
  const calls = [{ id: "c1", tool: "read", arguments: {}, rows: [{ value: privateValue }],
    requestId: "test-request", readContext: { ontologyVersion: 2 } }];
  try {
    const result = await traceScope.run({ turn, span: root }, () => ask({
      question: "TRACE_PRIVATE_QUESTION", instructions: "TRACE_PRIVATE_PROMPT", asOf: "", calls,
      model: faux.getModel(), streamFn: models.streamSimple.bind(models),
      tools: [{ name: "read", label: "Read", description: "Read", parameters: { type: "object", properties: { query: { type: "string" } } },
        async execute() { return { content: [{ type: "text", text: privateValue }], details: { call: "c1" } }; } }],
      answerSchema: { type: "object", properties: { ok: { type: "boolean" } }, required: ["ok"] },
      verify: value => (value as { ok: boolean }).ok ? [] : ["时段 TRACE_PRIVATE_REASON"],
    }));
    assert.deepEqual(result.answer, { ok: true });
    turn.finish();
    await provider.forceFlush();
    const spans = memory.getFinishedSpans();
    assert.equal(spans.length, 7);
    const chats = spans.filter(s => s.name.startsWith("chat "));
    assert.equal(chats.length, 3);
    for (const s of chats) {
      assert.equal(s.parentSpanContext?.spanId, root.spanContext().spanId);
      for (const key of ["input_tokens", "output_tokens", "cache_read.input_tokens", "cache_creation.input_tokens"])
        assert.equal(typeof s.attributes["gen_ai.usage." + key], "number");
    }
    const read = spans.find(s => s.name === "execute_tool read")!;
    assert.ok(read.attributes["gen_ai.tool.call.id"]);
    assert.equal(read.attributes["ontology.callId"], "c1");
    assert.equal(read.attributes["ontology.rowCount"], 1);
    const checks = spans.filter(s => s.name === "execute_tool submit_answer");
    assert.deepEqual(checks.map(s => s.attributes["ontology.verification.result"]), ["rejected", "accepted"]);
    assert.deepEqual(checks[0].attributes["ontology.verification.reasonCodes"], ["TIME_CONSTRAINT"]);
    assert.equal(checks[0].attributes["error.type"], "VERIFICATION_FAILED");
    assert.doesNotMatch(JSON.stringify(spans.map(s => [s.name, s.attributes, s.events, s.status])), /TRACE_PRIVATE/);
  } finally { await provider.shutdown(); }
});
