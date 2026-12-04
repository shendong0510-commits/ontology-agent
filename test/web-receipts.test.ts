import assert from "node:assert/strict";
import test from "node:test";
import type { CallRecord, openOntology } from "../src/ontology.ts";
import { checkSources } from "../src/receipts.ts";
import { checkHighlights, presentWeb, type WebSubmission } from "../src/web-receipts.ts";

type Session = Awaited<ReturnType<typeof openOntology>>;
const ctx = { profileId: "demo", ontologyVersion: 2, scopeFingerprint: "scope" };
function call(id: string, tool: string, rows: Record<string, unknown>[]): CallRecord {
  return { id, tool, arguments: {}, rows, total: rows.length, requestId: "request-" + id, readContext: ctx };
}
function makeSession(calls: CallRecord[]) {
  return { profile: "demo", calls, asOf: "2026-12-02T06:00:00Z",
    catalog: [{ apiName: "Visit", displayName: "签到", primaryKey: "eventId", properties: [
      { apiName: "origin", semanticRole: "sourceSystem" }, { apiName: "docNo", semanticRole: "sourceRecordId" },
      { apiName: "happenedAt", semanticRole: "occurredAt" }, { apiName: "loggedAt", semanticRole: "knowledgeTime" },
    ] }],
    definitions: [{ name: "fn_Timing", title: "偏差核实", outputSchema: { properties: { data: { properties: { rows: {
      items: { properties: { stage: { title: "晚点环节" }, difference: { title: "签到相对预约的分钟差" },
        quantity: { title: "已清点数量，含待检件" }, status: { title: "清点状态" } } },
    } } } } } }],
  } as unknown as Session;
}
test("social replies come from the selected act and cannot turn case data into an uncited answer", () => {
  const s = makeSession([]);
  const greeting: WebSubmission = { mode: "conversation", act: "greeting", language: "en", sources: [] };
  assert.deepEqual(checkSources(greeting, []), []);
  const reply = presentWeb(greeting, s, "UTC");
  assert.match(reply.message, /Hi!/);
  assert.deepEqual(reply.evidence, []);
  assert.deepEqual(reply.steps, []);
  assert.match(presentWeb({ ...greeting, act: "capabilities", language: "zh" }, s, "UTC").message, /偏差核实/);
  assert.ok(checkSources({ ...greeting, act: "made-up" }, []).length);
  assert.ok(checkSources({ ...greeting, sources: [{ call: "c1" }] }, []).length);
  assert.ok(checkSources(greeting, [call("c1", "search_objects", [])]).length);
  assert.ok(checkSources({ mode: "records", sources: [] }, []).length);
});
test("the web conclusion leads a context row and every highlighted value belongs to a selected row", () => {
  const s = makeSession([call("c3", "search_objects", [{ objectType: "Visit", primaryKey: "N/2", properties: { eventId: "N/2" } }]),
    call("c4", "fn_Timing", [{ stage: "提货", difference: 32, sourceRecords: ["APP | E1", "PLAN | P2"] }]),
    call("c5", "search_objects", [
      { objectType: "Visit", primaryKey: "wrong", properties: { origin: "APP", docNo: "E0" } },
      { objectType: "Visit", primaryKey: "N/2", properties: { origin: "APP", docNo: "E1", happenedAt: "2026-12-01T23:52:00Z", loggedAt: "2026-12-01T23:53:00Z" } },
    ])]);
  const answer: WebSubmission = { mode: "records", sources: [{ call: "c3" }, { call: "c4", fields: ["stage", "difference"] }, { call: "c5", rows: [1] }],
    highlights: [{ call: "c3", row: 0, fields: ["eventId"] }, { call: "c4", row: 0, fields: ["stage", "difference"] }] };
  assert.deepEqual(checkHighlights(answer, s.calls), []);
  const view = presentWeb(answer, s, "Asia/Shanghai");
  assert.match(view.message, /^晚点环节是提货，签到比预约晚 32 分钟 \[c4\/0\]/);
  const evidence = view.evidence.find(e => e.ref === "c4/0")!;
  assert.equal(evidence.tool, "fn_Timing");
  assert.equal(evidence.requestId, "request-c4");
  assert.equal(evidence.sources[0].ingestedAt, "2026-12-01T23:53:00Z");
  assert.equal(evidence.sources[1].occurredAt, undefined);
  const withVouchers = presentWeb({ mode: "records", sources: [{ call: "c4" }],
    highlights: [{ call: "c4", row: 0, fields: ["stage", "sourceRecords"] }] }, s, "UTC");
  assert.match(withVouchers.message, /^晚点环节是提货 \[c4\/0\]/);
  assert.deepEqual(withVouchers.evidence[0].sources.map(v => v.recordId), ["E1", "P2"]);
  assert.equal(view.evidence.some(e => e.ref === "c5/0"), false);
  assert.match(view.evidence.find(e => e.ref === "c5/1")!.object!.href, /pk=N%2F2/);
  for (const h of [{ call: "c4", row: 0, fields: ["sourceRecords"] }, { call: "c5", row: 0, fields: ["primaryKey"] }])
    assert.ok(checkHighlights({ ...answer, highlights: [h] }, s.calls).length);
});
test("a confirmed state leads the quantity without making its qualifier look like a count", () => {
  const s = makeSession([call("c2", "fn_Timing", [{ status: "已清点", quantity: "12.000", unit: "件" }])]);
  const answer: WebSubmission = { mode: "records", sources: [{ call: "c2" }],
    highlights: [{ call: "c2", row: 0, fields: ["status", "quantity", "unit"] }] };
  const view = presentWeb(answer, s, "UTC");
  assert.match(view.message, /^已清点，已清点数量 12 件（含待检件） \[c2\/0\]/u);
  assert.deepEqual(view.evidence[0].fields.find(f => f.label === "已清点数量，含待检件"), { label: "已清点数量，含待检件", value: "12" });
});

test("an empty scoped query has a real call reference; candidates keep the submitted order", () => {
  const s = makeSession([call("c3", "search_objects", []), call("c4", "search_objects", [
    { objectType: "Visit", primaryKey: "A", title: "第一批" }, { objectType: "Visit", primaryKey: "B", title: "第二批" },
  ])]);
  const empty = presentWeb({ mode: "records", sources: [{ call: "c3" }] }, s, "UTC");
  assert.deepEqual(empty.evidence.map(e => e.ref), ["c3"]);
  assert.match(empty.message, /0 条 \[c3\]/);
  const choices = presentWeb({ mode: "clarify", reason: "需要明确对象", sources: [{ call: "c4" }] }, s, "UTC");
  assert.equal(choices.candidates?.[1].label, "第二批");
  assert.equal(choices.candidates?.[1].index, 2);
  const answer: WebSubmission = { mode: "clarify", reason: "需要明确对象", sources: [{ call: "c4", rows: [1] }] };
  assert.deepEqual(checkSources(answer, s.calls), []);
  const narrowed = presentWeb(answer, s, "UTC");
  assert.deepEqual(narrowed.candidates?.map(c => c.label), ["第二批"]);
  assert.deepEqual(narrowed.evidence.map(e => e.ref), ["c4/1"]);
  assert.doesNotMatch(narrowed.message, /\[c\d/);
});

test("a follow-up chooses from matching objects, even when a clarification also cites supporting records", () => {
  const s = makeSession([call("c2", "search_objects", [
    { objectType: "Visit", primaryKey: "A", title: "上午", properties: { quantity: 50 } },
    { objectType: "Visit", primaryKey: "B", title: "下午", properties: { quantity: 90 } },
    { objectType: "Visit", primaryKey: "C", title: "其他", properties: { quantity: 30 } },
  ]), call("c3", "search_objects", [{ objectType: "Receipt", primaryKey: "R1" }])]);
  const answer: WebSubmission = { mode: "clarify", reason: "需补充业务条件",
    sources: [{ call: "c2", rows: [1, 0], fields: ["quantity"] }, { call: "c3" }] };
  assert.deepEqual(checkSources(answer, s.calls), []);
  const view = presentWeb(answer, s, "UTC");
  assert.match(view.message, /选择候选/);
  assert.deepEqual(view.candidates, [
    { index: 1, label: "下午", detail: "quantity 90" }, { index: 2, label: "上午", detail: "quantity 50" },
  ]);
  const mixed = { ...answer, sources: [{ call: "c2" }, { call: "c3" }] };
  assert.ok(checkSources(mixed, s.calls).length);
  assert.deepEqual(presentWeb({ ...answer, reason: "需要明确业务时点" }, s, "UTC").candidates, []);
});
