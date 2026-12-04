import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { runTurn } from "../src/live.ts";
import { catalogLayout, promptLayers } from "../src/turn/prompt.ts";

test("a medium scoped catalog supplies bounded hints and the model reads the chosen type and record", async t => {
  const time = "2030-07-01T12:00:00Z";
  const settings = { ONTOLOGY_MCP_ORIGIN: "http://catalog.invalid", ONTOLOGY_MCP_PROFILE: "scale", ONTOLOGY_CONSUMER_TOKEN: "catalog-test-secret", ONTOLOGY_AGENT_CATALOG_CHARS: "6000", ONTOLOGY_AGENT_ABLATE: "" };
  for (const [key,value] of Object.entries(settings)) {
    const previous = process.env[key];
    process.env[key] = value;
    t.after(() => { if (previous === undefined) delete process.env[key]; else process.env[key] = previous; });
  }
  const property = (apiName: string) => ({ apiName, displayName: apiName, dataType: { base: "string" } });
  const catalog = Array.from({ length: 120 }, (_, i) => ({
    apiName: "Gauge" + i, displayName: "仪表" + i, aliases: ["表" + i], kind: "objectType", primaryKey: "uid", titleProperty: "label",
    properties: ["uid","label",...Array.from({ length: 10 }, (_, j) => `measurementChannel${j}RecordedValue`)].map(property),
  }));
  const question = "请查仪表75中“A-75”的记录";
  const input = { catalog, question, guidance: { scope: "scale", scopeVersion: 1, text: "按登记顺序。" }, asOf: time, tz: "UTC", prior: [], chosen: undefined, currentMemory: undefined, candidates: [] };
  const layout = catalogLayout(catalog);
  assert.equal(layout.tier, "compact");
  assert.ok(!layout.text.includes("measurementChannel"));
  const slim = promptLayers({ ...input, layout }), full = promptLayers({ ...input, layout: catalogLayout(catalog, 1000000) });
  assert.ok(slim.join("\n").length < full.join("\n").length * .2);
  const object = { objectType: "Gauge75", primaryKey: "A-75", title: "甲表", properties: { uid: "A-75", label: "甲表" } };
  const hints: string[] = [];
  const names = ["describe_ontology","get_type","find_objects","search_objects"];
  t.mock.method(globalThis, "fetch", async (url: URL, init: RequestInit) => {
    assert.equal(new URL(url).host, "catalog.invalid");
    if (init.method === "DELETE") return new Response(null, { status: 204 });
    const { method,id,params } = JSON.parse(String(init.body));
    const respond = (result: unknown) => Response.json({ jsonrpc: "2.0", id, result });
    if (method === "initialize") return respond({ protocolVersion: "2025-11-25", serverInfo: { name: "catalog", version: "1" }, capabilities: { tools: {} } });
    if (method === "notifications/initialized") return new Response(null, { status: 202 });
    if (method === "tools/list") return respond({ tools: names.map(name => ({ name, annotations: { readOnlyHint: true }, inputSchema: {
      type: "object", properties: name === "describe_ontology" ? { rankForQuestion: { type: "boolean" }, q: {type:"string"}, kind: {type:"string"} } : {},
    } })) });
    assert.equal(method, "tools/call");
    const args = params.arguments;
    let data: unknown;
    if (params.name === "describe_ontology") {
      if (args.rankForQuestion) {
        assert.equal(args.q, question);
        hints.push(params.name);
        data = { items: catalog.slice(74,77) };
      } else if (args.q) data = { items: [catalog[75]] };
      else {
        const from = Number(args.cursor ?? 0), until = from + args.pageSize;
        data = { items: catalog.slice(from,until), nextCursor: until < catalog.length ? String(until) : null, guidance: input.guidance };
      }
    } else if (params.name === "find_objects") {
      assert.equal(args.text, "A-75");
      assert.equal(args.limit, 3);
      assert.equal(args.knownAt, time);
      hints.push(params.name);
      data = { items: args.objectType === object.objectType ? [{ ...object, matchedProperty: "uid" }] : [] };
    } else if (params.name === "get_type") {
      assert.equal(args.apiName, "Gauge75");
      data = catalog[75];
    } else {
      assert.equal(params.name, "search_objects");
      assert.equal(args.query.filter.value, object.primaryKey);
      data = { items: [object], total: 1 };
    }
    return respond({ content: [], structuredContent: { data, requestId: "scale-" + id, readContext: { profileId: "scale", ontologyVersion: 1, scopeFingerprint: "scaleScope" } } });
  });
  const result = await runTurn(question, { model: "fake/" + fileURLToPath(new URL("./fixtures/catalog-search.mjs", import.meta.url)), "as-of": time });
  assert.equal(result.outcome, "verified", JSON.stringify(result.result));
  assert.equal(result.catalogTier, "compact");
  assert.equal(result.prefetch.calls, 4);
  assert.equal(hints.length, 4);
  assert.deepEqual(result.calls.filter(c => !c.setup).map(c => c.tool), ["describe_ontology","get_type","search_objects"]);
});
