import assert from "node:assert/strict";
import test from "node:test";
import type { CallRecord, openOntology } from "../src/ontology.ts";
import { checkSources, renderReceipts } from "../src/receipts.ts";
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
        quantity: { title: "已清点数量，含待检件" }, status: { title: "清点状态" },
        valueA: { title: "校准数量" }, scaleA: { title: "校准单位" }, scaleB: { title: "计量单位" },
        onTime: { title: "是否准时" }, description: { title: "上报原文" }, reportedBy: { title: "上报人" } } },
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
  assert.equal(reply.basis, undefined);
  assert.equal(reply.details, undefined);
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
  s.calls[1].rowSources = [[{ system: "APP", recordId: "E1" }]];
  const answer: WebSubmission = { mode: "records", sources: [{ call: "c3" }, { call: "c4", fields: ["stage", "difference"] }, { call: "c5", rows: [1] }],
    highlights: [{ call: "c3", row: 0, fields: ["eventId"] }, { call: "c4", row: 0, fields: ["stage", "difference"] }] };
  assert.deepEqual(checkHighlights(answer, s.calls), []);
  const view = presentWeb(answer, s, "Asia/Shanghai");
  assert.match(view.message, /^晚点环节是提货，签到比预约晚 32 分钟 \[c4\/0\]/);
  const evidence = view.evidence.find(e => e.ref === "c4/0")!;
  assert.equal(evidence.tool, "fn_Timing");
  assert.equal(evidence.requestId, "request-c4");
  assert.equal(evidence.sources[0].ingestedAt, "2026-12-01T23:53:00Z");
  assert.equal(evidence.sources.length, 1);
  const withVouchers = presentWeb({ mode: "records", sources: [{ call: "c4" }],
    highlights: [{ call: "c4", row: 0, fields: ["stage", "sourceRecords"] }] }, s, "UTC");
  assert.match(withVouchers.message, /^晚点环节是提货 \[c4\/0\]/);
  assert.deepEqual(withVouchers.evidence[0].sources.map(v => v.recordId), ["E1"]);
  assert.doesNotMatch(JSON.stringify(withVouchers.evidence[0]), /P2/);
  delete s.calls[1].rowSources;
  const unverified = presentWeb({ mode: "records", sources: [{ call: "c4" }] }, s, "UTC");
  assert.deepEqual(unverified.evidence[0].sources, []);
  assert.doesNotMatch(JSON.stringify(unverified.evidence[0]), /E1|P2/);
  assert.equal(view.evidence.some(e => e.ref === "c5/0"), false);
  assert.match(view.evidence.find(e => e.ref === "c5/1")!.object!.href, /pk=N%2F2/);
  for (const h of [{ call: "c4", row: 0, fields: ["sourceRecords"] }, { call: "c5", row: 0, fields: ["primaryKey"] }])
    assert.ok(checkHighlights({ ...answer, highlights: [h] }, s.calls).length);
});
test("a confirmed state leads the quantity without making its qualifier look like a count", () => {
  const s = makeSession([call("c2", "fn_Timing", [{ status: "已清点", quantity: "12.000", scaleB: "件" }])]);
  const answer: WebSubmission = { mode: "records", sources: [{ call: "c2" }],
    highlights: [{ call: "c2", row: 0, fields: ["status", "quantity", "scaleB"] }] };
  const view = presentWeb(answer, s, "UTC");
  assert.match(view.message, /^已清点，已清点 12 件（含待检件） \[c2\/0\]/u);
  assert.deepEqual(view.evidence[0].fields.find(f => f.label === "已清点数量，含待检件"), { label: "已清点数量，含待检件", value: "12" });
});

test("function vouchers keep each source's own timestamps even without other object reads", () => {
  const lookup = call("c7", "fn_Timing", [{ receipt: "第一笔" }, { receipt: "第二笔" }]);
  const slip = { system: "WMS", recordId: "GR/20261202/0002/01",
    occurredAt: "2026-12-02T03:26:00Z", ingestedAt: "2026-12-02T03:28:00Z" };
  lookup.rowSources = [[{ system: "WMS", recordId: "first" }], [{ system: "ERP", recordId: "order" }, slip]];
  const view = presentWeb({ mode: "records", sources: [{ call: "c7", rows: [1] }] }, makeSession([lookup]), "Asia/Shanghai");
  assert.deepEqual(view.evidence.map(e => [e.ref, e.sources]), [["c7/1", lookup.rowSources[1]]]);
});

test("aggregate samples identify objects without treating their keys as original records", () => {
  const group = call("c1", "aggregate_objects", [{
    key: [], values: [3], objectCount: 3, sample: ["L0", "L1", "L2"], sampleComplete: true,
    sampleSources: [{ primaryKey: "L0", system: "LIB", recordId: "ENTRY/L0" }, { primaryKey: "L1" }],
  }]);
  group.arguments = { objectType: "LoanRecord" };
  const s = makeSession([group]);
  const answer: WebSubmission = { mode: "records", sources: [{ call: "c1" }] };
  const [evidence] = presentWeb(answer, s, "UTC").evidence;
  assert.deepEqual(evidence.sources, [{ system: "LIB", recordId: "ENTRY/L0" }]);
  assert.match(evidence.record, /主键 L1（无原始凭证）.*主键 L2（无原始凭证）/);
  const cli = renderReceipts(answer, s, "UTC");
  assert.match(cli, /LIB \/ ENTRY\/L0.*主键 L1（无原始凭证）.*主键 L2（无原始凭证）/);
  assert.doesNotMatch(cli, /LoanRecord \/ L[12]/);
});

test("highlights and fallback prose use business units, Chinese booleans and the source's time precision", () => {
  const fields = { valueA: "4.00", scaleA: "片", scaleB: "盒", onTime: false,
    description: "已调整接车顺序。", reportedBy: "何峰", checked: true,
    firstAt: "2026-12-02T03:26:00Z", secondAt: "2026-12-02T03:26:07Z" };
  const s = makeSession([call("c3", "fn_Timing", [fields])]);
  const render = (keys: string[], highlight: boolean) => presentWeb({ mode: "records", sources: [{ call: "c3", fields: keys }],
    ...(highlight && { highlights: [{ call: "c3", row: 0, fields: keys }] }) }, s, "Asia/Shanghai");
  for (const highlight of [true, false]) {
    const qty = render(["valueA", "scaleA", "onTime", "checked"], highlight);
    assert.match(qty.message, /^校准 4 片，是否准时：否，checked：是 \[c3\/0\]。$/);
    assert.match(render(["valueA"], highlight).message, /校准 4 片/);
    const note = render(["description", "reportedBy", "firstAt", "secondAt"], highlight);
    assert.match(note.message, /接车顺序。上报人是何峰/);
    assert.match(note.message, /11:26，secondAt .*11:26:07 \[c3\/0\]/);
    assert.equal(note.evidence[0].fields[0].value, fields.description);
  }
});

test("units stay on their own row and ambiguous units remain independent evidence", () => {
  const s = makeSession([call("c3", "fn_Timing", [
    { valueA: 4, scaleA: null, scaleB: "盒" }, { valueA: 9, scaleA: "片", scaleB: "盒" },
  ]), call("c4", "fn_Other", [{ batchQty: "7.00", leftUnit: "克", rightUnit: "米" }]),
    call("c5", "fn_Other", [{ massQty: 2, angleUnit: "弧度" }])]);
  const view = presentWeb({ mode: "records", sources: [
    { call: "c3", rows: [0], fields: ["valueA"] }, { call: "c4", fields: ["batchQty", "leftUnit"] },
    { call: "c5", fields: ["massQty", "angleUnit"] },
  ] }, s, "UTC");
  assert.doesNotMatch(view.message, /4 (片|盒)|7 (克|米)|2 弧度/);
  assert.deepEqual(view.evidence[0].fields, [{ label: "校准数量", value: "4" }]);
  assert.deepEqual(view.evidence[1].fields, [{ label: "batchQty", value: "7" }, { label: "leftUnit", value: "克" }]);
  assert.match(view.message, /leftUnit是克/);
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
