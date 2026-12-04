import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { runTurn } from "../src/live.ts";

test("book lookup, linked loans and a confirmed namesake use scoped library receipts", async t => {
  const asOf = "2030-07-01T12:00:00Z";
  const settings = { ONTOLOGY_MCP_ORIGIN: "http://library.invalid", ONTOLOGY_MCP_PROFILE: "library", ONTOLOGY_CONSUMER_TOKEN: "library-reader-for-test" };
  for (const [key, value] of Object.entries(settings)) {
    const old = process.env[key];
    process.env[key] = value;
    t.after(() => { if (old === undefined) delete process.env[key]; else process.env[key] = old; });
  }
  const opts = { web: true, model: "fake/" + fileURLToPath(new URL("./fixtures/library.mjs", import.meta.url)), "as-of": asOf };
  const property = (apiName: string, semanticRole?: string) => ({ apiName, displayName: apiName, dataType: { base: "string" }, semanticRole });
  const catalog = [["BookItem","图书"], ["LibraryBranch","分馆"], ["LoanRecord","借阅记录"]].map(([apiName,displayName]) => ({
    kind: "objectType", apiName, displayName, primaryKey: "id", titleProperty: "name",
    properties: [property("id"), property("name"), property("catalogSource","sourceSystem"), property("entryNo","sourceRecordId"), property("filedTime","knowledgeTime")],
  }));
  const row = (objectType: string, primaryKey: string, title: string) => ({
    objectType, primaryKey, title, properties: { id: primaryKey, name: title, catalogSource: "LIB", entryNo: "ENTRY/" + primaryKey, filedTime: asOf },
  });
  const books = [row("BookItem","BK1","山径"), row("BookItem","BK2","潮汐"), row("BookItem","BK3","潮汐")];
  const branch = row("LibraryBranch","BR1","江湾");
  const loans = [row("LoanRecord","LN1","借阅登记")];
  const link = { kind: "linkType", apiName: "BranchLoans", source: "LibraryBranch", target: "LoanRecord", sourceToTarget: { apiName: "loans" }, targetToSource: { apiName: "branch" } };
  const names = ["describe_ontology","search_objects","find_objects"];
  let related = 0;
  t.mock.method(globalThis, "fetch", async (url: URL, init: RequestInit) => {
    assert.equal(new URL(url).host, "library.invalid");
    if (init.method === "DELETE") return new Response(null, { status: 204 });
    const { id, method, params } = JSON.parse(String(init.body));
    const reply = (result: unknown) => Response.json({jsonrpc: "2.0", id, result});
    if (method === "initialize") return reply({ protocolVersion: "2025-11-25", serverInfo: { name: "library", version: "1" }, capabilities: { tools: {} } });
    if (method === "notifications/initialized") return new Response(null, { status: 202 });
    if (method === "tools/list") return reply({ tools: names.map(name => ({ name, inputSchema: { type: "object", properties: {} }, annotations: { readOnlyHint: true } })) });
    assert.equal(method, "tools/call");
    const args = params.arguments;
    const data: Record<string, unknown> = {};
    if (params.name === "describe_ontology") {
      data.items = args.kind === "linkType" ? [link] : catalog;
      data.guidance = { scope: "PublicShelves", scopeVersion: 1, text: "以登记簿为准。" };
    } else if (params.name === "find_objects") {
      data.items = books.filter(b => b.title === args.text).map(b => ({ primaryKey: b.primaryKey, title: b.title, match: "exact", matchedText: b.title }));
      data.exhaustive = true;
    } else {
      assert.equal(params.name, "search_objects");
      const filter = args.query.filter;
      if (args.objectType === "LoanRecord") {
        assert.deepEqual(filter, { related: { side: "branch", quantifier: "any", filter: { property: "name", op: "eq", value: branch.title } } });
        data.items = loans;
        related++;
      } else {
        assert.equal(args.objectType, "BookItem");
        assert.equal(filter.property, "id");
        data.items = books.filter(b => b.primaryKey === filter.value);
      }
    }
    data.total = (data.items as unknown[]).length;
    return reply({ content: [], structuredContent: { data, requestId: "library-" + id, readContext: { profileId: "library", ontologyVersion: 1, scopeFingerprint: "library-scope" } } });
  });
  const proof = (result: Awaited<ReturnType<typeof runTurn>>, key: string) => {
    assert.equal(result.outcome, "verified", JSON.stringify(result.result));
    assert.deepEqual(result.presentation?.evidence.flatMap(e => e.sources), [{ system: "LIB", recordId: "ENTRY/" + key, ingestedAt: asOf }]);
  };
  proof(await runTurn("查山径的馆藏记录", opts), "BK1");
  proof(await runTurn("查江湾分馆的借阅记录", opts), "LN1");
  assert.equal(related, 1);
  const clarify = await runTurn("查潮汐的馆藏记录", opts);
  assert.equal(clarify.outcome, "clarification");
  assert.deepEqual(clarify.candidates?.map(c => c.key), ["BK2", "BK3"]);
  proof(await runTurn("第2个", opts, clarify.nextMemory), "BK3");
});
