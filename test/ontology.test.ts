import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { McpTimeoutError } from "@earendil-works/pi-mcp";
import { verifySubmission } from "../src/turn/verify.ts";
import { openOntology, orderedOntologyTools } from "../src/ontology.ts";
import { validateEvidence } from "../src/evidence.ts";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { Ajv2020 } from "ajv/dist/2020.js";
import { handleTurn, writeTurn } from "../src/web-turn.ts";
import type { TurnEvent } from "../src/worker-protocol.ts";

async function mockOntology(t: TestContext, discovery = false, scopedCatalog = false, actionPreview = false,
  beforeReply?: (args: Record<string, unknown>) => Promise<void>) {
  const token = "consumer-fixture-credential";
  const time = "2030-07-01T11:00:00.000Z";
  const dataTime = { objectType: "Snapshot", property: "observedAt" };
  const settings = {
    ONTOLOGY_MCP_ORIGIN: "http://example.invalid:10000/",
    ONTOLOGY_MCP_PROFILE: "sample-profile",
    ONTOLOGY_CONSUMER_TOKEN: token,
  };
  for (const [key, value] of Object.entries(settings)) {
    const old = process.env[key];
    process.env[key] = value;
    t.after(() => {
      if (old === undefined) delete process.env[key];
      else process.env[key] = old;
    });
  }
  const inputs: unknown[] = [];
  const rawObject = {
    objectType: "Sample",
    primaryKey: "EX-1",
    title: "Example",
    properties: { code: "EX-1" },
    readContext: { version: 1 },
    sourceState: { status: "ready" },
  };
  const tools = ["search_objects", "search_interface_objects", "get_object", "aggregate_objects", "traverse_link", "fn_Calculate", "fn_Hidden", "describe_ontology", ...(actionPreview ? ["preview_action"] : [])].map(name => ({
    name, annotations: { readOnlyHint: true },
    inputSchema: { type: "object", properties: name.startsWith("fn_") ? {
      asOf: { type: "string" }, ...(discovery && { columns: { type: "array", items: { type: "string" } } }),
    } : {} },
    ...(discovery && { outputSchema: { type: "object", properties: { data: { properties: { nextCursor: { type: "string" } } } } } }),
  }));
  let busyOnce = 0;
  t.mock.method(globalThis, "fetch", async (url: URL, init: RequestInit) => {
    assert.equal(String(url), "http://example.invalid:10000/mcp/consume");
    const headers = new Headers(init.headers);
    assert.equal(headers.get("authorization"), `Bearer ${token}`);
    assert.equal(headers.get("x-profile-id"), "sample-profile");
    if (init.method === "DELETE") return new Response(null, { status: 204 });
    const { method, id, params } = JSON.parse(String(init.body));
    const respond = (result: unknown) => Response.json({ jsonrpc: "2.0", id, result });
    if (method === "initialize") return Response.json({
      jsonrpc: "2.0", id, result: {
        protocolVersion: "2025-11-25", serverInfo: { name: "mock", version: "1" }, capabilities: { tools: {} },
      },
    }, { headers: { "Mcp-Session-Id": "mock-session" } });
    assert.equal(headers.get("mcp-session-id"), "mock-session");
    if (method === "notifications/initialized") return new Response(null, { status: 202 });
    if (method === "tools/list") return respond({ tools });
    assert.equal(method, "tools/call");
    inputs.push(params);
    if (beforeReply) await beforeReply(params.arguments);
    if (params.arguments.offline) throw new TypeError("fetch failed");
    if (params.arguments.timeout) throw new McpTimeoutError(500);
    if (params.arguments.auth) return respond({
      isError: true,
      structuredContent: { error: { code: "TOKEN_INVALID", recovery: { retryable: false } } },
    });
    const pages: Record<string, unknown> = {
      search_objects: params.arguments.objectType === "Sample"
        ? { items: [rawObject], total: 2, nextCursor: "object-page-2" }
        : { items: [{ properties: { [dataTime.property]: time } }], total: 1, nextCursor: null },
      get_object: rawObject,
      search_interface_objects: { items: [rawObject], total: 1 },
      preview_action: { actionType: "AdjustUnits", displayName: "调整数量", parameters: { quantity: 8 },
        expectedEdits: [], warnings: [], submitHref: "/p/sample-profile/actions?action=AdjustUnits&p.quantity=8", unprefilledParameters: [] },
      aggregate_objects: { groups: [], matchedCount: 0 },
      traverse_link: { items: [], total: 0 },
      describe_ontology: { items: [{ kind: "objectType", apiName: "Sample",
        ...(scopedCatalog && { properties: [
          { apiName: "code" }, { apiName: "origin", semanticRole: "sourceSystem" },
          { apiName: "voucher", semanticRole: "sourceRecordId" }, { apiName: "loggedAt", semanticRole: "knowledgeTime" },
          { apiName: "n", displayName: "校准数量" }, { apiName: "scale", displayName: "校准单位" },
          { apiName: "u", displayName: "计量单位" },
        ] }),
      }], total: 1 },
    };
    if (params.arguments.applyCutoff && params.arguments.knownAt &&
        Date.parse((rawObject.properties as { loggedAt?: string }).loggedAt ?? "") > Date.parse(params.arguments.knownAt)) {
      if (params.name === "get_object") return respond({ content: [], isError: true,
        structuredContent: { error: { code: "OBJECT_NOT_KNOWN_AT" } } });
      pages.search_objects = pages.search_interface_objects = pages.traverse_link = { items: [], total: 0 };
    }
    const data = pages[params.name] ?? { rows: [{ quantity: "7", ...(discovery && !params.arguments.columns && { voucher: "V1" }) }], total: 1, nextCursor: "page-2" };
    const busy = params.arguments.busy;
    if (params.arguments.fail || busy === "always" || (busy === "once" && busyOnce++ === 0)) {
      const code = params.arguments.fail ? "TEST_ERROR" : "DATABASE_BUSY";
      return respond({
        isError: true,
        content: [{ type: "text", text: token }],
        structuredContent: { error: { code, recovery: { retryable: !params.arguments.fail } } },
      });
    }
    const readContext = {
      profileId: settings.ONTOLOGY_MCP_PROFILE, ontologyVersion: 1,
      ...(params.arguments.objectType === "Other" && params.arguments.knownAt && { knownAtUnapplied: ["Other"] }),
      ...(params.name === "search_interface_objects" && !params.arguments.noReceiptTime && {
        knownAt: params.arguments.wrongReceiptTime ? "2040-01-01T00:00:00Z" : String(params.arguments.knownAt).replace(".000Z", "Z"),
      }),
      scopeFingerprint: params.name === "describe_ontology" && !scopedCatalog ? undefined
        : params.arguments.changedScope ? "changed" : "reader",
    };
    return respond({ content: [{ type: "text", text: "raw" }], structuredContent: { data, readContext, ...(actionPreview && { requestId: "preview-fixture" }) } });
  });

  const summaries: string[] = [];
  const fatalErrors: string[] = [];
  const ontology = await openOntology(discovery ? "discover" : ["search_objects", "get_object", "fn_Calculate"], discovery ? { asOf: time } : dataTime, (_, timing, summary) => {
    summaries.push(summary);
    if (timing.fatal && timing.error) fatalErrors.push(timing.error);
  });
  return { ontology, inputs, summaries, fatalErrors, rawObject, time, token, dataTime };
}

test("parallel reads keep model-order references when planning and responses finish out of order", async t => {
  const release = Promise.withResolvers<void>();
  const { ontology, summaries } = await mockOntology(t, true, true, false, async args => {
    if (args.slow) await release.promise;
  });
  try {
    const get = ontology.tools.find(tool => tool.name === "get_object")!;
    const calculate = ontology.tools.find(tool => tool.name === "fn_Calculate")!;
    const [slow, broken, fast] = orderedOntologyTools([{
      ...get,
      async execute(...args) {
        await new Promise<void>(done => setImmediate(done)); // Planning before the first read.
        return get.execute(...args);
      },
    }, get, calculate]);
    const first = slow.execute("first", { slow: true });
    const [failed, last] = await Promise.all([broken.execute("broken", { fail: true }), fast.execute("last", {})]);
    release.resolve();
    await first;
    assert.deepEqual(ontology.calls.slice(1).map(c => [c.id, c.tool, c.error]), [
      ["c2", "get_object", undefined], ["c3", "get_object", "TEST_ERROR"], ["c4", "fn_Calculate", undefined],
    ]);
    assert.deepEqual([failed.details, last.details], [{ call: "c3" }, { call: "c4" }]);
    assert.equal(JSON.parse(summaries.at(-1)!).call, "c2");
    const claim = (call: string) => ({ entry: { quantity: "7", evidence: { call, row: 0 } } });
    assert.deepEqual(validateEvidence(claim("c4"), ontology.calls), []);
    assert.ok(validateEvidence(claim("c2"), ontology.calls).length);
    const args = { objectType: "Sample", query: { pageSize: 3 } };
    const [a, b] = await Promise.all([ontology.lookup("search_objects", args), ontology.lookup("search_objects", args)]);
    assert.equal(a.entry, b.entry);
    assert.equal(ontology.calls.length, 5);
  } finally { release.resolve(); await ontology.close(); }
});

test("a scoped catalog starts a conversation without sampling a business object", async t => {
  const { ontology, inputs } = await mockOntology(t, true, true);
  try {
    assert.equal(ontology.readContext?.scopeFingerprint, "reader");
    assert.equal(inputs.length, 1);
    assert.deepEqual(ontology.calls.map(c => c.tool), ["describe_ontology"]);
    await assert.rejects(ontology.lookup("find_objects", { objectType: "Sample", text: "设备" }), /平台不支持对象检索，请升级平台/);
    await assert.rejects(ontology.lookup("search_objects", { objectType: "Sample", changedScope: true }), /消费范围已改变/);
  } finally {
    await ontology.close();
  }
});

test("a presentation field choice cannot remove a source voucher from the platform receipt", async t => {
  const { ontology, inputs, time } = await mockOntology(t, true);
  try {
    const calculate = ontology.tools.find((tool) => tool.name === "fn_Calculate")!;
    const schema = calculate.parameters as { properties: Record<string, unknown> };
    assert.equal(Object.hasOwn(schema.properties, "columns"), false);
    await calculate.execute("check", calculate.prepareArguments!({ columns: ["quantity"] }));
    assert.deepEqual(inputs.at(-1), { name: "fn_Calculate", arguments: { asOf: time } });
    assert.deepEqual(ontology.calls.at(-1)?.rows, [{ quantity: "7", voucher: "V1" }]);
  } finally {
    await ontology.close();
  }
});

test("a projected object lookup carries only the original-record fields published for its type", async t => {
  const { ontology, inputs } = await mockOntology(t, true, true);
  try {
    await ontology.lookup("search_objects", { objectType: "Sample", query: { select: ["code", "origin"] } });
    assert.deepEqual(inputs.at(-1), { name: "search_objects", arguments: {
      objectType: "Sample", knownAt: ontology.asOf, query: { select: ["code", "origin", "voucher", "loggedAt"] },
    } });
    await ontology.lookup("search_objects", { objectType: "Sample", query: { select: ["n"] } });
    assert.deepEqual(inputs.at(-1), { name: "search_objects", arguments: {
      objectType: "Sample", knownAt: ontology.asOf, query: { select: ["n", "origin", "voucher", "loggedAt", "scale"] },
    } });
    await ontology.lookup("search_objects", { objectType: "Other", query: { select: ["code"] } });
    assert.deepEqual(inputs.at(-1), { name: "search_objects", arguments: { objectType: "Other", knownAt: ontology.asOf, query: { select: ["code"] } } });
  } finally { await ontology.close(); }
});


test("all object reads use the session cutoff and keep unapplied types in the call log", async t => {
  const { ontology, inputs, rawObject, time } = await mockOntology(t, true, true);
  try {
    Object.assign(rawObject.properties, { loggedAt: "2030-07-01T11:01:00.000Z", note: "future-detail" });
    for (const [name, args] of [
      ["search_objects", { objectType: "Sample", query: {} }],
      ["search_interface_objects", { interfaceType: "Recorded", query: {} }],
      ["aggregate_objects", { objectType: "Sample", query: { metrics: [{ op: "count" }] } }],
      ["get_object", { objectType: "Sample", primaryKey: "EX-1" }],
      ["traverse_link", { object: { objectType: "Sample", primaryKey: "EX-1" }, side: "related" }],
    ] as const) {
      const tool = ontology.tools.find(t => t.name === name)!;
      const response = await tool.execute("read", { ...args, knownAt: "2040-01-01T00:00:00Z", applyCutoff: true });
      assert.equal((inputs.at(-1) as { arguments: { knownAt: string } }).arguments.knownAt, time);
      assert.doesNotMatch(JSON.stringify(response.content), /future-detail|knownAtUnapplied/);
      if (name === "get_object") assert.match(ontology.calls.at(-1)?.error ?? "", /OBJECT_NOT_KNOWN_AT/);
      else assert.deepEqual(ontology.calls.at(-1)?.rows, []);
    }
    await ontology.lookup("search_objects", { objectType: "Other", query: {} });
    assert.deepEqual(ontology.calls.at(-1)?.readContext?.knownAtUnapplied, ["Other"]);
    assert.equal(ontology.failure(), undefined);
  } finally { await ontology.close(); }
});

test("an interface page without the session cutoff never enters the response or receipt", async t => {
  for (const args of [{ noReceiptTime: true }, { wrongReceiptTime: true }]) {
    await t.test(Object.keys(args)[0], async sub => {
      const { ontology, rawObject } = await mockOntology(sub, true, true);
      try {
        Object.assign(rawObject.properties, { caption: "unverified-interface-row" });
        const tool = ontology.tools.find(tool => tool.name === "search_interface_objects")!;
        const response = await tool.execute("interface", { interfaceType: "Recorded", query: {}, ...args });
        assert.equal(response.isError, true);
        assert.doesNotMatch(JSON.stringify(response.content), /unverified-interface-row/);
        assert.equal(ontology.calls.at(-1)?.reasonCode, "AS_OF_MISMATCH");
        assert.deepEqual(ontology.calls.at(-1)?.rows, []);
      } finally { await ontology.close(); }
    });
  }
});

test("interface receipts also reject later concrete record times when projected", async t => {
  const { ontology, rawObject } = await mockOntology(t, true, true);
  try {
    Object.assign(rawObject.properties, { loggedAt: "2030-07-01T11:01:00Z", caption: "future-interface-row" });
    const tool = ontology.tools.find(tool => tool.name === "search_interface_objects")!;
    const response = await tool.execute("interface", { interfaceType: "Recorded" });
    assert.equal(response.isError, true);
    assert.doesNotMatch(JSON.stringify(response.content), /future-interface-row/);
    assert.deepEqual(ontology.calls.at(-1)?.rows, []);
  } finally { await ontology.close(); }
});

test("raw detail ingested after a historical cutoff never enters the model response or a receipt", async t => {
  const { ontology, rawObject } = await mockOntology(t, true, true);
  try {
    Object.assign(rawObject.properties, { loggedAt: "2030-07-01T11:01:00.000Z", note: "future-detail" });
    const detail = ontology.tools.find(tool => tool.name === "get_object")!;
    const response = await detail.execute("q", { objectType: "Sample", primaryKey: "EX-1" });
    assert.doesNotMatch(JSON.stringify(response.content), /future-detail/);
    assert.equal(ontology.failure(), "平台返回了业务时点之后同步的记录");
    assert.equal(ontology.calls.at(-1)?.error, ontology.failure());
    assert.deepEqual(ontology.calls.at(-1)?.rows, []);
  } finally { await ontology.close(); }
});

test("a web turn stops with a safe infrastructure error when the platform returns a later row", async t => {
  const { ontology, rawObject, time } = await mockOntology(t, true, true);
  try {
    Object.assign(rawObject.properties, { loggedAt: "2030-07-01T11:01:00.000Z", note: "future-detail" });
    const previous = process.env.ONTOLOGY_AGENT_MODEL;
    t.after(() => {
      if (previous === undefined) delete process.env.ONTOLOGY_AGENT_MODEL;
      else process.env.ONTOLOGY_AGENT_MODEL = previous;
    });
    process.env.ONTOLOGY_AGENT_MODEL = "fake/" + fileURLToPath(new URL("./fixtures/read-object.mjs", import.meta.url));
    const result = await handleTurn({ question: "EX-1 的原始记录是什么？", asOf: time, timeZone: "UTC", memory: null });
    assert.deepEqual(result, { error: "AGENT_KNOWLEDGE_TIME_VIOLATION" });
  } finally { await ontology.close(); }
});

test("MCP snapshot, projection, trace and duplicate protection work without a server", async t => {
  const { ontology, inputs, summaries, rawObject, time, token, dataTime } = await mockOntology(t);
  try {
    assert.equal(ontology.asOf, time);
    assert.deepEqual(inputs[0], {
      name: "search_objects",
      arguments: { objectType: dataTime.objectType, query: { pageSize: 2, select: [dataTime.property] } },
    });
    assert.deepEqual(ontology.tools.map(tool => tool.name), ["search_objects", "get_object", "fn_Calculate"]);
    const get = ontology.tools[1];
    const result = await get.execute("get", { objectType: "Sample", primaryKey: "EX-1" });
    assert.deepEqual(result.details, { call: "c2" });
    assert.deepEqual(JSON.parse(result.content[0].type === "text" ? result.content[0].text : ""), {
      call: "c2", rows: [{ row: 0, objectType: "Sample", primaryKey: "EX-1", title: "Example", properties: { code: "EX-1" } }],
    });
    assert.deepEqual(ontology.calls[1].rows, [rawObject]);

    const calculate = ontology.tools[2];
    const prepared = calculate.prepareArguments!({ nested: { a: 1, b: 2 } });
    await calculate.execute("calculate", prepared);
    assert.deepEqual(ontology.calls[2].arguments, { nested: { a: 1, b: 2 }, asOf: time });
    assert.deepEqual(JSON.parse(summaries[2]), { call: "c3", rows: [{ row: 0, quantity: "7" }], total: 1, nextCursor: "page-2" });
    await assert.rejects(calculate.execute("again", calculate.prepareArguments!({ asOf: time, nested: { b: 2, a: 1 } })), /重复调用.*c3/);
    assert.equal(inputs.length, 3);

    const failed = await calculate.execute("error", calculate.prepareArguments!({ fail: true }));
    assert.equal(failed.isError, true);
    assert.deepEqual(JSON.parse(summaries[3]), { call: "c4", error: "TEST_ERROR" });
    assert.deepEqual(ontology.calls[3].rows, []);
    await assert.rejects(calculate.execute("same error", calculate.prepareArguments!({ fail: true })), /c4.*TEST_ERROR/);
    assert.equal(inputs.length, 4);
    assert.equal(JSON.stringify({ summaries, calls: ontology.calls }).includes(token), false);
  } finally {
    await ontology.close();
  }
});

test("Internal lookup keeps full evidence and paging while direct tools still reject duplicates", async t => {
  const { ontology, inputs, summaries, rawObject } = await mockOntology(t);
  try {
    const catalog = await ontology.lookup("describe_ontology", {});
    assert.deepEqual(catalog.entry.rows, [{ kind: "objectType", apiName: "Sample" }]);
    const query = { pageSize: 2 };
    const first = await ontology.lookup("search_objects", { objectType: "Sample", query });
    assert.deepEqual(first.entry.rows, [rawObject]);
    assert.equal(first.entry.id, "c3");
    assert.equal(first.total, 2);
    assert.equal(first.nextCursor, "object-page-2");
    assert.equal(await ontology.lookup("search_objects", { query, objectType: "Sample" }), first);
    assert.equal(ontology.tools.some(tool => tool.name === "describe_ontology"), false);
    const args = { objectType: "Sample", query: { pageSize: 1 } };
    const search = await ontology.lookup("search_objects", args);
    await assert.rejects(ontology.tools[0].execute("again", args), new RegExp(`重复调用.*${search.entry.id}`));
    const abort = AbortSignal.abort();
    await assert.rejects(ontology.lookup("search_objects", args, abort), { name: "AbortError" });
    assert.equal(inputs.length, 4);
    assert.equal(summaries.length, 4);
    assert.equal(ontology.calls.length, 4);
  } finally {
    await ontology.close();
  }
});

test("Internal object lookup invalidates the session after an observed scope change", async t => {
  const { ontology, inputs } = await mockOntology(t);
  try {
    const args = { objectType: "Sample" };
    await ontology.lookup("search_objects", args);
    await assert.rejects(ontology.lookup("search_objects", { ...args, changedScope: true }), /权限发生变化/);
    await assert.rejects(ontology.lookup("search_objects", args), /权限发生变化/);
    assert.equal(inputs.length, 3);
  } finally {
    await ontology.close();
  }
});

test("An explicit transport timeout permits one retry", async t => {
  const { ontology, inputs, fatalErrors } = await mockOntology(t);
  try {
    const calculate = ontology.tools[2];
    const args = calculate.prepareArguments!({ timeout: true });
    assert.equal((await calculate.execute("first", args)).isError, true);
    assert.equal((await calculate.execute("retry", args)).isError, true);
    await assert.rejects(calculate.execute("third", args), /已尝试两次/);
    assert.equal(inputs.length, 3);
    assert.deepEqual(fatalErrors, []);
  } finally {
    await ontology.close();
  }
});

for (const [name, error] of [["offline", "MCP 连接或响应异常"], ["auth", "TOKEN_INVALID"]]) {
  test(`MCP ${name} stops later calls in the session`, async t => {
    const { ontology, inputs, fatalErrors } = await mockOntology(t);
    try {
      const calculate = ontology.tools[2];
      assert.equal((await calculate.execute("failure", { [name]: true })).isError, true);
      await assert.rejects(calculate.execute("later", { changed: true }), new RegExp(error));
      assert.equal(inputs.length, 2);
      assert.deepEqual(fatalErrors, [error]);
    } finally {
      await ontology.close();
    }
  });
}

test("MCP DATABASE_BUSY allows one retry and keeps both attempts in the trace", async t => {
  const { ontology, inputs, summaries } = await mockOntology(t);
  try {
    const calculate = ontology.tools[2];
    const execute = (busy: string) => calculate.execute(busy, calculate.prepareArguments!({ busy }));

    assert.equal((await execute("once")).isError, true);
    assert.deepEqual(JSON.parse(summaries[1]), { call: "c2", error: "DATABASE_BUSY" });
    assert.equal((await execute("once")).isError, false);
    assert.deepEqual(ontology.calls[1].rows, []);
    assert.deepEqual(ontology.calls[2].rows, [{ quantity: "7" }]);
    assert.deepEqual(inputs[1], inputs[2]);
    await assert.rejects(execute("once"), /重复调用.*c3/);

    assert.equal((await execute("always")).isError, true);
    assert.equal((await execute("always")).isError, true);
    await assert.rejects(execute("always"), /已尝试两次/);
    assert.equal(inputs.length, 5);
    assert.deepEqual(ontology.calls.slice(3).map(call => [call.id, call.rows]), [["c4", []], ["c5", []]]);
  } finally {
    await ontology.close();
  }
});

test("处置问题引用本轮行动预览，只有平台提供的表单进入答复", async t => {
  const { ontology, time } = await mockOntology(t, true, true, true);
  try {
    const old = process.env.ONTOLOGY_AGENT_MODEL;
    t.after(() => {
      if (old === undefined) delete process.env.ONTOLOGY_AGENT_MODEL;
      else process.env.ONTOLOGY_AGENT_MODEL = old;
    });
    process.env.ONTOLOGY_AGENT_MODEL = "fake/" + fileURLToPath(new URL("./fixtures/preview-action.mjs", import.meta.url));
    const result = await handleTurn({ question: "要不要补料？", asOf: time, timeZone: "UTC", memory: null });
    assert.ok("reply" in result, JSON.stringify(result));
    assert.equal(result.reply.outcome, "verified");
    assert.match(result.reply.message, /尚未执行，需要在平台核对后提交/);
    assert.deepEqual(result.reply.action, { label: "调整数量", actionType: "AdjustUnits",
      href: "/p/sample-profile/actions?action=AdjustUnits&p.quantity=8", unprefilled: [] });
    const receipt = ontology.tools.find(tool => tool.name === "preview_action")!;
    await receipt.execute("preview", { actionType: "AdjustUnits", parameters: { quantity: 8 } });
    const success = ontology.calls.at(-1)!;
    for (const ref of [ontology.calls[0].id, "c99", "c30"]) {
      const candidate = { mode: "records", sources: [{ call: success.id }], action: { call: ref } };
      const checked = verifySubmission(candidate, [...ontology.calls, { ...success, id: "c30", error: "ACTION_TYPE_NOT_FOUND" }], {
        question: "要不要补料？", types: new Map(), zone: "UTC", ambiguousReads: new Set(), web: true,
      });
      assert.match(checked.errors[0], /preview_action/);
    }
  } finally { await ontology.close(); }
});

test("protocol 2 emits one safe NDJSON step per business call before its result", async t => {
  const { ontology, time, token } = await mockOntology(t, true, true);
  await ontology.close();
  const runs = process.env.ONTOLOGY_AGENT_RUNS_DIR;
  process.env.ONTOLOGY_AGENT_RUNS_DIR = (await import("node:os")).tmpdir();
  t.after(() => {
    if (runs === undefined) delete process.env.ONTOLOGY_AGENT_RUNS_DIR;
    else process.env.ONTOLOGY_AGENT_RUNS_DIR = runs;
  });
  const old = process.env.ONTOLOGY_AGENT_MODEL;
  t.after(() => {
    if (old === undefined) delete process.env.ONTOLOGY_AGENT_MODEL;
    else process.env.ONTOLOGY_AGENT_MODEL = old;
  });
  process.env.ONTOLOGY_AGENT_MODEL = "fake/" + fileURLToPath(new URL("./fixtures/read-object.mjs", import.meta.url));
  const lines: string[] = [];
  const request = { protocol: 2 as const, question: "查询 EX-1 的记录", asOf: time, timeZone: "UTC", memory: null };
  await writeTurn(request, line => lines.push(line));
  const validate = new Ajv2020().compile(JSON.parse(await readFile(new URL("./fixtures/agent-worker-protocol.schema.json", import.meta.url), "utf8")));
  const frames = lines.map(line => {
    assert.ok(line.endsWith("\n"));
    const frame = JSON.parse(line);
    assert.ok(validate(frame), JSON.stringify(validate.errors));
    return frame as TurnEvent;
  });
  const last = frames.pop();
  assert.ok(last?.type === "result", last && JSON.stringify(last));
  assert.ok(frames.length > 0);
  assert.deepEqual(last.reads?.map(read => read.tool), ["get_object"]);
  assert.equal(frames.length, last.reads?.length);
  assert.ok(frames.every(frame => frame.type === "progress" && !JSON.stringify(frame).includes(token) && !JSON.stringify(frame).includes("EX-1")));
  assert.deepEqual(frames.map(frame => {
    assert.ok(frame.type === "progress");
    return frame.step;
  }), last.reply.steps);
  const failed: string[] = [];
  await writeTurn({ ...request, timeZone: "invalid/zone" }, line => failed.push(line));
  assert.deepEqual(failed.map(line => JSON.parse(line)), [{ type: "failure", error: "TIME_ZONE_INVALID" }]);
});

test("the worker returns schema-valid conversation and failure envelopes", async t => {
  const { ontology, time } = await mockOntology(t, true, true);
  await ontology.close();
  const schema = JSON.parse(await readFile(new URL("./fixtures/agent-worker-protocol.schema.json", import.meta.url), "utf8"));
  const validate = new Ajv2020().compile(schema);
  const request = { question: "你好", asOf: time, timeZone: "UTC", memory: null };
  assert.ok(validate(request), JSON.stringify(validate.errors));
  const previous = process.env.ONTOLOGY_AGENT_MODEL;
  const secret = process.env.DEEPSEEK_API_KEY;
  t.after(() => {
    if (previous === undefined) delete process.env.ONTOLOGY_AGENT_MODEL;
    else process.env.ONTOLOGY_AGENT_MODEL = previous;
    if (secret === undefined) delete process.env.DEEPSEEK_API_KEY;
    else process.env.DEEPSEEK_API_KEY = secret;
  });
  process.env.ONTOLOGY_AGENT_MODEL = "fake/" + fileURLToPath(new URL("./fixtures/greeting.mjs", import.meta.url));
  const success = await handleTurn(request);
  assert.ok(validate(JSON.parse(JSON.stringify(success))), JSON.stringify(validate.errors));
  assert.ok("reply" in success);
  assert.equal(success.reply.outcome, "conversation");
  assert.equal(success.reply.action, undefined);
  assert.equal(success.scopeFingerprint, "reader");
  process.env.ONTOLOGY_AGENT_MODEL = "deepseek/deepseek-flash";
  delete process.env.DEEPSEEK_API_KEY;
  for (const [zone, code] of [["UTC", "AGENT_MODEL_FAILED"], ["invalid/zone", "TIME_ZONE_INVALID"]]) {
    const failure = await handleTurn({ ...request, timeZone: zone });
    assert.deepEqual(failure, { error: code });
    assert.ok(validate(failure));
  }
});
