import assert from "node:assert/strict";
import test from "node:test";
import type { CallRecord, openOntology } from "../src/ontology.ts";
import { checkSources, renderReceipts } from "../src/receipts.ts";

const readContext = { profileId: "sample", ontologyVersion: 3, scopeFingerprint: "scope-a" };

function receipt(id: string, extra: Partial<CallRecord> = {}): CallRecord {
  return {
    id,
    tool: "fn_Compute",
    requestId: id,
    readContext,
    arguments: {},
    rows: [{ amount: 4 }],
    ...extra,
  };
}

const submission = (...calls: string[]) => ({
  mode: "records" as const,
  sources: calls.map((call) => ({ call })),
});

test("business answers require actual receipts from the current version and scope", () => {
  const first = receipt("c1");
  assert.deepEqual(checkSources(submission("c1"), [first]), []);
  assert.ok(checkSources(submission("c1"), [receipt("c1", { setup: "scope" })]).length);
  assert.ok(checkSources(submission("c7"), [first]).length);
  for (const change of [{ ontologyVersion: 4 }, { scopeFingerprint: "scope-b" }]) {
    const later = receipt("c2", { readContext: { ...readContext, ...change } });
    assert.ok(checkSources(submission("c1"), [first, later]).length);
  }
  assert.deepEqual(checkSources(submission("c1"), [receipt("c1", { rows: [], total: 0 })]), []);
});

test("a paged answer cites the entire cursor chain including its empty final page", () => {
  const first = receipt("c1", { nextCursor: "page-two" });
  const last = receipt("c2", { arguments: { cursor: "page-two" }, rows: [] });
  assert.ok(checkSources(submission("c1"), [first, last]).length);
  assert.ok(checkSources(submission("c2"), [first, last]).length);
  assert.deepEqual(checkSources(submission("c1", "c2"), [first, last]), []);
});

test("the rendered time comes from the cited historical function call", () => {
  const session = {
    asOf: "2030-01-02T14:00:00Z",
    catalog: [],
    definitions: [],
    calls: [receipt("c1", { arguments: { asOf: "2030-01-01T09:00:00Z" } })],
  } as unknown as Awaited<ReturnType<typeof openOntology>>;
  const message = renderReceipts(submission("c1"), session, "UTC");
  assert.match(message, /2030\/01\/01 09:00:00/);
  assert.doesNotMatch(message, /14:00:00/);
});

test("older tool definitions take display labels from the same published function version", () => {
  const impl = { apiName: "Compute", signatureVersion: "2.0.0", implementationVersion: "2.1.0" };
  const doc = {
    kind: "functionSignature",
    ...impl,
    returns: { fields: [{ apiName: "amount", displayName: "数量" }] },
  };
  const call = receipt("c1", { implementation: impl });
  const meta = receipt("c2", { tool: "describe_ontology", rows: [doc] });
  const definitions = [
    {
      name: "fn_Compute",
      outputSchema: {
        properties: {
          data: { properties: { rows: { items: { properties: { amount: { type: "number" } } } } } },
        },
      },
    },
  ];
  const session = { catalog: [], definitions, calls: [call, meta] } as unknown as Awaited<
    ReturnType<typeof openOntology>
  >;
  assert.match(renderReceipts(submission("c1"), session, "UTC"), /数量 4/);
  doc.implementationVersion = "3.0.0";
  assert.doesNotMatch(renderReceipts(submission("c1"), session, "UTC"), /数量 4/);
});

test("distinct items spanning rows and pages are counted from the cited records", () => {
  const first = receipt("c1", { rows: [{ slips: ["A", "B"] }], nextCursor: "p2" });
  const last = receipt("c2", { rows: [{ slips: ["A", "C", null] }], arguments: { cursor: "p2" } });
  const calls = [first, last];
  const answer = {
    mode: "records" as const,
    sources: [{ call: "c1", countDistinct: "slips" }, { call: "c2" }],
  };
  const session = { catalog: [], definitions: [], calls } as unknown as Awaited<
    ReturnType<typeof openOntology>
  >;
  assert.deepEqual(checkSources(answer, calls), []);
  assert.match(renderReceipts(answer, session, "UTC"), /3 个不同值 \[c1、c2\]/u);
  assert.ok(checkSources(answer, [first]).length);
  assert.ok(
    checkSources({ ...answer, sources: [{ call: "c1", countDistinct: "unseen" }, { call: "c2" }] }, calls)
      .length,
  );
});

test("a narrowed subject keeps the original row number and excludes the other candidate", () => {
  const rows = ["X", "Y"].map(primaryKey => ({ objectType: "Order", primaryKey, properties: { units: 2 } }));
  const search = { objectType: "Order" };
  const candidates = receipt("c1", { tool: "search_objects", arguments: search, rows, total: 2 });
  const unique = receipt("c2", { tool: "search_objects", arguments: search, rows: rows.slice(1), total: 1 });
  const computed = receipt("c3", { arguments: { focus: "Y" } });
  const calls = [candidates, unique, computed];
  assert.match(checkSources(submission("c1", "c3"), calls)[0], /其他候选/);
  const answer = { mode: "records" as const, sources: [{ call: "c1", rows: [1], fields: ["units"] }, { call: "c3" }] };
  assert.deepEqual(checkSources(answer, calls), []);
  const session = { calls, catalog: [], definitions: [] } as unknown as Awaited<ReturnType<typeof openOntology>>;
  const text = renderReceipts(answer, session, "UTC");
  assert.match(text, /主键 Y.*\[c1\/1\]/);
  assert.doesNotMatch(text, /主键 X/);
  for (const bad of [[2], [-1], [1, 1], []])
    assert.ok(checkSources({ mode: "records", sources: [{ call: "c1", rows: bad }] }, calls).length);
  assert.ok(checkSources({ mode: "records", sources: [{ call: "c1", rows: [1], countDistinct: "units" }] }, calls).length);
});

test("an explicit whole-group count requires a verified counting field when citing several records", () => {
  const calls = [receipt("c1", { rows: [{ slips: ["X", "Y"] }, { slips: ["X"] }] })];
  assert.match(checkSources(submission("c1"), calls, "发了几张凭单？")[0], /countDistinct/);
  assert.deepEqual(checkSources(submission("c1"), calls, "各晚几分钟？"), []);
  const counted = { mode: "records", sources: [{ call: "c1", countDistinct: "slips" }] };
  assert.deepEqual(checkSources(counted, calls, "一共发了几张凭单？"), []);
});
