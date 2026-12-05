import assert from "node:assert/strict";
import { tmpdir } from "node:os";
import test, { type TestContext } from "node:test";
import { fileURLToPath } from "node:url";
import { writeTurn } from "../src/web-turn.ts";
import type { TurnEvent } from "../src/worker-protocol.ts";

const asOf = "2030-07-01T11:00:00.000Z";
const readContext = { profileId: "fixture", ontologyVersion: 2, scopeFingerprint: "reader" };
const hit = { primaryKey: "A-1", title: "记录甲", match: "exact", matchedProperty: "code", matchedText: "A-1" };
const field = (apiName: string, base = "string") => ({ apiName, dataType: { base } });
const catalog = [
  { kind: "objectType", apiName: "Sample", displayName: "Sample", primaryKey: "code", properties: [field("code")] },
  { kind: "objectType", apiName: "Entry", primaryKey: "code", properties: [field("code"), field("relatedId")] },
  { kind: "objectType", apiName: "Counter", primaryKey: "number", properties: [field("number", "integer")] },
];

type Input = { name: string; arguments: Record<string, unknown> };
async function run(t: TestContext, question: string, { items, truncated, scope }: {
  items: readonly unknown[]; truncated?: boolean; scope?: string;
}) {
  const settings = {
    ONTOLOGY_MCP_ORIGIN: "http://function-keys.invalid",
    ONTOLOGY_MCP_PROFILE: readContext.profileId,
    ONTOLOGY_CONSUMER_TOKEN: "function-key-test-token",
    ONTOLOGY_AGENT_MODEL: "fake/" + fileURLToPath(new URL("./fixtures/function-keys.mjs", import.meta.url)),
    ONTOLOGY_AGENT_ABLATE: "prefetch",
    ONTOLOGY_AGENT_RUNS_DIR: tmpdir(),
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
      tools: ["describe_ontology", "find_objects", "search_objects", "fn_Calculate", "run_function"].map(name => ({
        name, annotations: { readOnlyHint: true },
        inputSchema: { type: "object", properties: name === "fn_Calculate" ? {
          focus: { type: "string", description: "Sample 主键" }, asOf: { type: "string" },
        } : {} },
      })),
    });
    assert.equal(method, "tools/call");
    const { name, arguments: args } = params as Input;
    inputs.push({ name, arguments: args });
    let data: Record<string, unknown>;
    let context = readContext;
    if (name === "describe_ontology") {
      data = { items: catalog };
    } else if (name === "search_objects") {
      // Exercise a function queued before the preceding query is done.
      await new Promise<void>(done => setImmediate(done));
      const entry = args.objectType === "Entry";
      const primaryKey = entry ? "E-1" : "A-1";
      data = { items: [{ objectType: args.objectType, primaryKey, properties: { code: primaryKey, ...(entry && { relatedId: "A-1" }) } }], total: 1 };
    } else if (name === "find_objects") {
      data = { items, exhaustive: true, truncated };
      if (scope) context = { ...context, scopeFingerprint: scope };
    } else {
      assert.ok(name === "fn_Calculate" || name === "run_function");
      data = { rows: [{ quantity: "7" }], total: 1 };
    }
    return reply({ content: [], structuredContent: { data, requestId: "read-" + id, readContext: context } });
  });
  const frames: TurnEvent[] = [];
  await writeTurn({ protocol: 2, question, asOf, timeZone: "UTC", memory: null }, line => frames.push(JSON.parse(line)));
  assert.notDeepEqual(frames.at(-1), { type: "failure", error: "AGENT_MODEL_FAILED" });
  return { inputs: inputs.slice(1), progress: frames.slice(0, -1), result: frames.at(-1) };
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

for (const [name, question, lookup] of [
  ["missing key", "查不到 A-1 时报告原因", { items: [] }],
  ["non-unique key", "不唯一的 A-1 禁止计算", { items: [hit, hit] }],
  ["incomplete lookup", "结果截断时禁止计算", { items: [hit], truncated: true }],
  ["title match", "只有名称匹配时禁止计算", { items: [{ ...hit, matchedProperty: "name" }] }],
  ["different key", "返回另一主键时禁止计算", { items: [{ ...hit, primaryKey: "A-2" }] }],
] as const) {
  test(`${name} returns the reason and skips the function`, async t => {
    const { inputs, result } = await run(t, question, lookup);
    assert.deepEqual(inputs, [{ name: "find_objects", arguments: exactArgs }]);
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

test("the generic function tool checks integer primary keys with their catalog type", async t => {
  const { inputs, result } = await run(t, "整数主键 17 后计算", { items: [
    { ...hit, primaryKey: 17, matchedProperty: "number", matchedText: "17" },
  ] });
  assert.deepEqual(inputs[0], { name: "find_objects", arguments: {
    ...exactArgs, objectType: "Counter", text: "17", primaryKeys: [17], properties: ["number"],
  } });
  assert.deepEqual(inputs.map(input => input.name), ["find_objects", "run_function"]);
  assert.ok(result?.type === "result" && result.reply.outcome === "verified");
  assert.deepEqual(result.reply.evidence.map(row => row.ref), ["c2/0", "c3/0"]);
});
