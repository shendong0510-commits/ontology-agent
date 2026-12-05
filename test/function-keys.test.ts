import assert from "node:assert/strict";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test, { type TestContext } from "node:test";
import { fileURLToPath } from "node:url";
import { writeTurn } from "../src/web-turn.ts";
import type { TurnEvent } from "../src/worker-protocol.ts";

const asOf = "2030-07-01T11:00:00.000Z";
const readContext = { profileId: "fixture", ontologyVersion: 2, scopeFingerprint: "reader" };
const hit = { primaryKey: "A-1", title: "记录甲", match: "exact", matchedProperty: "code", matchedText: "A-1" };
const field = (apiName: string, base = "string") => ({ apiName, dataType: { base } });
const catalog = [
  { kind: "objectType", apiName: "Sample", displayName: "Sample", primaryKey: "code",
    properties: [field("code"), field("occurredAt", "timestamp")] },
  { kind: "objectType", apiName: "Entry", primaryKey: "code", properties: [field("code"), field("relatedId")] },
  { kind: "objectType", apiName: "Counter", primaryKey: "number", properties: [field("number", "integer")] },
];

type Input = { name: string; arguments: Record<string, unknown> };
async function run(t: TestContext, question: string, { items, truncated, scope, trace, cutoff = asOf }: {
  items: readonly unknown[]; truncated?: boolean; scope?: string; trace?: boolean; cutoff?: string;
}) {
  const generic = /^(?:整数主键|通用函数)/u.test(question);
  const folder = trace ? await mkdtemp(join(tmpdir(), "function-key-trace-")) : undefined;
  if (folder) t.after(() => rm(folder, { recursive: true, force: true }));
  const settings = {
    ONTOLOGY_MCP_ORIGIN: "http://function-keys.invalid",
    ONTOLOGY_MCP_PROFILE: readContext.profileId,
    ONTOLOGY_CONSUMER_TOKEN: "function-key-test-token",
    ONTOLOGY_AGENT_MODEL: "fake/" + fileURLToPath(new URL("./fixtures/function-keys.mjs", import.meta.url)),
    ONTOLOGY_AGENT_ABLATE: "prefetch",
    ONTOLOGY_AGENT_RUNS_DIR: tmpdir(),
    ...(folder && { ONTOLOGY_TRACE_DIR: folder }),
  };
  for (const [key, value] of Object.entries(settings)) {
    const old = process.env[key];
    process.env[key] = value;
    t.after(() => { if (old === undefined) delete process.env[key]; else process.env[key] = old; });
  }
  const inputs: Input[] = [];
  t.mock.method(globalThis, "fetch", async (url: URL, init: RequestInit) => {
    assert.equal(String(url), "http://function-keys.invalid/mcp/consume");
    if (init.method === "DELETE") return new Response(null, { status: 204 });
    const { id, method, params } = JSON.parse(String(init.body));
    const reply = (result: unknown) => Response.json({ jsonrpc: "2.0", id, result });
    if (method === "initialize") return reply({ protocolVersion: "2025-11-25", serverInfo: { name: "mock", version: "1" }, capabilities: { tools: {} } });
    if (method === "notifications/initialized") return new Response(null, { status: 202 });
    if (method === "tools/list") return reply({
      tools: ["describe_ontology", "find_objects", "search_objects", generic ? "run_function" : "fn_Calculate"].map(name => ({
        name, annotations: { readOnlyHint: true },
        inputSchema: { type: "object", properties: name === "fn_Calculate" ? {
          focus: { type: "string", description: "Sample 主键" }, asOf: { type: "string" },
          startDate: { type: "string", format: "date" }, endDate: { type: "string", format: "date" },
        } : name === "run_function" ? {
          apiName: { type: "string" }, implementationVersion: { type: "string" }, parameters: { type: "object" }, knownAt: { type: "string" },
        } : {} },
      })),
    });
    assert.equal(method, "tools/call");
    const { name, arguments: args } = params as Input;
    inputs.push({ name, arguments: args });
    let data: Record<string, unknown>;
    let context: typeof readContext & { knownAt?: unknown } = readContext;
    if (name === "describe_ontology") {
      data = args.kind === "functionSignature" ? { items: [{
        kind: "functionSignature", apiName: "Calculate", implementationVersion: "2.0.0", parameters: [],
        releases: [{ implementationVersion: "1.0.0", parameters: [
          { apiName: "asOf", required: true, dataType: { base: "timestamp", array: false } },
          { apiName: "focus", required: false, dataType: { base: "objectRef", objectType: "Counter", array: false } },
        ] }],
      }] } : { items: catalog };
    } else if (name === "search_objects") {
      // Exercise a function queued before the preceding query is done.
      await new Promise<void>(done => setImmediate(done));
      const entry = args.objectType === "Entry";
      const primaryKey = entry ? "E-1" : "A-1";
      data = { items: [{ objectType: args.objectType, primaryKey, properties: { code: primaryKey, ...(entry && { relatedId: "A-1" }) } }], total: 1 };
    } else if (name === "find_objects") {
      data = { items: args.text === "A-2" ? [{ ...hit, primaryKey: "A-2", matchedText: "A-2" }] : items, exhaustive: true, truncated };
      if (scope) context = { ...context, scopeFingerprint: scope };
    } else {
      assert.ok(name === "fn_Calculate" || name === "run_function");
      if (args.knownAt) context = { ...context, knownAt: args.knownAt };
      data = { rows: [{ quantity: "7", ...(/^(?:这周|今天)/u.test(question) && {
        subject: { objectType: "Sample", primaryKey: "A-1" },
      }) }], total: 1 };
    }
    return reply({ content: [], structuredContent: { data, requestId: "read-" + id, readContext: context } });
  });
  const frames: TurnEvent[] = [];
  await writeTurn({ protocol: 2, question, asOf: cutoff, timeZone: "UTC", memory: null }, line => frames.push(JSON.parse(line)));
  assert.notDeepEqual(frames.at(-1), { type: "failure", error: "AGENT_MODEL_FAILED" });
  const [file] = folder ? await readdir(folder) : [];
  const spans = folder && file ? (await readFile(join(folder, file), "utf8")).trim().split("\n").map(line => JSON.parse(line)) : [];
  return { inputs: inputs.slice(1), progress: frames.slice(0, -1), result: frames.at(-1), spans };
}

const exactArgs = { objectType: "Sample", text: "A-1", primaryKeys: ["A-1"], properties: ["code"], limit: 2, knownAt: asOf };
const functionArgs = { focus: "A-1", asOf };

test("a key already resolved this turn needs no extra lookup", async t => {
  const { inputs, result } = await run(t, "已定位 A-1 后计算", { items: [hit] });
  assert.deepEqual(inputs, [
    { name: "find_objects", arguments: { objectType: "Sample", text: "A-1", limit: 8, knownAt: asOf } },
    { name: "fn_Calculate", arguments: functionArgs },
  ]);
  assert.ok(result?.type === "result" && result.reply.outcome === "verified");
  assert.deepEqual(result.reply.evidence.map(row => row.ref), ["c3/0"]);
});

test("a unique query in the same batch can confirm the key before the function reads", async t => {
  const { inputs, result } = await run(t, "同批查询 A-1 后计算", { items: [hit] });
  assert.deepEqual(inputs.map(input => input.name), ["search_objects", "fn_Calculate"]);
  assert.ok(result?.type === "result" && result.reply.outcome === "verified");
});

test("a key from a related record gets its own scoped, citable lookup", async t => {
  const { inputs, progress, result } = await run(t, "关联字段 E-1 指向哪条记录并计算", { items: [hit] });
  assert.deepEqual(inputs.map(input => input.name), ["search_objects", "find_objects", "fn_Calculate"]);
  assert.deepEqual(inputs[1].arguments, exactArgs);
  assert.deepEqual(inputs[2].arguments, functionArgs);
  assert.ok(result?.type === "result" && result.reply.outcome === "verified");
  assert.deepEqual(result.reads?.map(({ id, tool, total }) => [id, tool, total]), [
    ["c2", "search_objects", 1], ["c3", "find_objects", 1], ["c4", "fn_Calculate", 1],
  ]);
  assert.equal(progress.length, 3);
  assert.deepEqual(progress[1], { type: "progress", step: { label: "Sample", summary: "查到 1 条记录", failed: false } });
  assert.deepEqual(result.reply.evidence.map(row => row.ref), ["c3/0", "c4/0"]);
});

for (const [name, question, lookup, reason] of [
  ["missing key", "查不到 A-1 时报告原因", { items: [] }, "PRIMARY_KEY_NOT_FOUND"],
  ["non-unique key", "不唯一的 A-1 禁止计算", { items: [hit, hit] }, "PRIMARY_KEY_NOT_UNIQUE"],
  ["incomplete lookup", "结果截断时禁止计算", { items: [hit], truncated: true }, "PRIMARY_KEY_CHECK_INCOMPLETE"],
  ["title match", "只有名称匹配时禁止计算", { items: [{ ...hit, matchedProperty: "name" }] }, "PRIMARY_KEY_NOT_FOUND"],
  ["different key", "返回另一主键时禁止计算", { items: [{ ...hit, primaryKey: "A-2" }] }, "PRIMARY_KEY_NOT_FOUND"],
] as const) {
  test(`${name} returns the reason and skips the function`, async t => {
    const { inputs, result, spans } = await run(t, question, { ...lookup, trace: true });
    assert.deepEqual(inputs, [{ name: "find_objects", arguments: exactArgs }]);
    assert.equal(spans.find(s => s.name === "execute_tool fn_Calculate")?.attributes["ontology.tool.reasonCode"], reason);
    assert.doesNotMatch(JSON.stringify(spans), /A-1|function-key-test-token/);
    assert.ok(result?.type === "result");
    assert.deepEqual(result.reads?.map(({ id, tool }) => [id, tool]), [["c2", "find_objects"]]);
    assert.equal(result.reply.outcome, name === "missing key" ? "verified" : "clarification");
    assert.deepEqual(result.reply.evidence.map(row => row.ref), name === "missing key" ? ["c2"] : []);
  });
}

test("a lookup with a changed consumption scope never releases the function", async t => {
  const { inputs, result } = await run(t, "核对 A-1 后计算", { items: [hit], scope: "other-reader" });
  assert.deepEqual(inputs, [{ name: "find_objects", arguments: exactArgs }]);
  assert.deepEqual(result, { type: "failure", error: "AGENT_UNAVAILABLE" });
});

test("the generic tool checks integer keys and injects the cutoff declared by the exact function version", async t => {
  const { inputs, result } = await run(t, "整数主键 17 后计算", { items: [
    { ...hit, primaryKey: 17, matchedProperty: "number", matchedText: "17" },
  ] });
  assert.deepEqual(inputs[0], { name: "find_objects", arguments: {
    ...exactArgs, objectType: "Counter", text: "17", primaryKeys: [17], properties: ["number"],
  } });
  assert.deepEqual(inputs.slice(1), [{ name: "describe_ontology", arguments: { kind: "functionSignature", q: "Calculate", pageSize: 100 } },
    { name: "run_function", arguments: { apiName: "Calculate", implementationVersion: "1.0.0",
      parameters: { focus: { objectType: "Counter", primaryKey: 17 }, asOf } } }]);
  assert.ok(result?.type === "result" && result.reply.outcome === "verified");
  assert.deepEqual(result.reply.evidence.map(row => row.ref), ["c2/0", "c3/0"]);
});

test("run_function accepts an explicitly equivalent cutoff and leaves an undeclared one absent", async t => {
  await t.test("equivalent offset", async t => {
    const { inputs, result } = await run(t, "通用函数等价时点", { items: [] });
    assert.deepEqual(inputs.map(input => input.name), ["describe_ontology", "run_function"]);
    assert.deepEqual(inputs[1].arguments.parameters, { asOf: "2030-07-01T19:00:00+08:00" });
    assert.ok(result?.type === "result" && result.reply.outcome === "verified");
  });
  await t.test("version without asOf", async t => {
    const { inputs, result } = await run(t, "通用函数不需要时点的版本", { items: [] });
    assert.deepEqual(inputs.map(input => input.name), ["describe_ontology", "run_function"]);
    assert.deepEqual(inputs[1].arguments.parameters, {});
    assert.ok(result?.type === "result" && result.reply.outcome === "verified");
  });
});

test("an explicit knowledge cutoff on run_function uses the session instant", async t => {
  const { inputs, result } = await run(t, "通用函数知识时点", { items: [] });
  assert.deepEqual(inputs.at(-1), { name: "run_function", arguments: {
    apiName: "Calculate", implementationVersion: "1.0.0", parameters: { asOf }, knownAt: asOf,
  } });
  assert.ok(result?.type === "result" && result.reply.outcome === "verified");
});

test("run_function refuses a conflicting cutoff with the same model feedback as a dedicated tool", async t => {
  const { inputs, result, spans } = await run(t, "通用函数错时点 TRACE_PRIVATE", { items: [], trace: true });
  assert.deepEqual(inputs.map(input => input.name), ["describe_ontology"]);
  assert.equal(spans.find(s => s.name === "execute_tool run_function")?.attributes["ontology.tool.reasonCode"], "AS_OF_MISMATCH");
  assert.doesNotMatch(JSON.stringify(spans), /TRACE_PRIVATE|2030-07-01T10:00:00|请按页面/);
  assert.ok(result?.type === "result" && result.reply.outcome === "clarification");
});

test("the web turn accepts correctly scoped day and week function receipts on the first submission", async t => {
  const cutoff = "2030-07-03T11:00:00.000Z";
  for (const [term, startDate] of [["今天", "2030-07-03"], ["这周", "2030-07-01"]]) {
    await t.test(term, async t => {
      const { result, inputs, spans } = await run(t, term + "计算 A-1 的结果", { items: [hit], trace: true, cutoff });
      assert.deepEqual(inputs.at(-1)?.arguments, { ...functionArgs, asOf: cutoff, startDate, endDate: "2030-07-03" });
      assert.ok(result?.type === "result" && result.reply.outcome === "verified");
      assert.deepEqual(spans.filter(s => s.name === "execute_tool submit_answer").map(s =>
        s.attributes["ontology.verification.result"]), ["accepted"]);
    });
  }
});

test("a function on another key cannot pass after the exact question subject was resolved", async t => {
  const { result, inputs, spans } = await run(t, "已定位 A-1 后误查另一条", { items: [hit], trace: true });
  assert.deepEqual(inputs.map(input => input.name), ["find_objects", "find_objects", "fn_Calculate", "fn_Calculate"]);
  assert.deepEqual(spans.filter(s => s.name === "execute_tool submit_answer").map(s =>
    s.attributes["ontology.verification.reasonCodes"]), [["OBJECT_MISMATCH"], []]);
  assert.ok(result?.type === "result" && result.reply.outcome === "verified");
});
