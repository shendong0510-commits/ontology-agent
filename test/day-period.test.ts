import assert from "node:assert/strict";
import test from "node:test";
import { validateToolCall } from "@earendil-works/pi-ai";
import { normalizeEndOfDay, normalizeToolTimes } from "../src/tool-time.ts";
import { answerSchema, verifySubmission } from "../src/turn/verify.ts";
import { answerContext } from "../src/answer-context.ts";
import { resolveCalendar, resolveDayPeriod } from "../src/day-period.ts";
import { dedicatedFunctionParameters } from "../src/function-signature.ts";
import { createQueryTool } from "../src/planner.ts";
import type { CallRecord, openOntology } from "../src/ontology.ts";
import { checkWindow, inferredPeriodWindow } from "../src/window.ts";

const rules = "日内时段（Asia/Shanghai）：上午/早上/一早/今早=00:00-12:00；下午=12:00-24:00。时段字段：应到=Job.due；发现=Job.synced。";
const guide = { text: rules, scope: "support", scopeVersion: 2 };
const job = { apiName: "Job", properties: [
  { apiName: "due", dataType: { base: "timestamp" } },
  { apiName: "synced", semanticRole: "knowledgeTime", dataType: { base: "timestamp" } },
] };
const types = new Map([["Job", job]]);
const asOf = "2030-06-20T17:00:00Z";
const resolve = (q: string, text = rules) => resolveDayPeriod(q, asOf, "UTC", { ...guide, text }, [job]);

test("published day periods follow the business date and the field visible in this scope", () => {
  for (const term of ["上午", "早上", "一早", "今早"]) {
    const window = resolve(term + "应到 A2-1")!;
    assert.equal(window.date, "2030-06-21");
    assert.equal(window.gte, "2030-06-20T16:00:00.000Z");
    assert.equal(window.lt, "2030-06-21T04:00:00.000Z");
    assert.deepEqual(window.field, { objectType: "Job", property: "due" });
  }
  const afternoon = resolve("昨天下午发现的工单")!;
  assert.equal(afternoon.gte, "2030-06-20T04:00:00.000Z");
  assert.equal(afternoon.lt, "2030-06-20T16:00:00.000Z");
  assert.equal(afternoon.field, undefined);
  assert.equal(resolve("上午应到", rules.replace("Job.due", "Private.due"))?.field, undefined);
  for (const q of ["上午和下午", "上周一上午", "上午九点左右", "明天上午 09:15", "6月2日下午"]) assert.equal(resolve(q), undefined);
  assert.equal(resolve("上午应到", "参考当班排班表。"), undefined);
  assert.equal(resolve("上午应到", rules.replace("Asia/Shanghai", "bad/zone")), undefined);
  const dst = resolveDayPeriod("早班", "2026-03-08T14:00:00Z", "UTC",
    { ...guide, text: "日内时段（America/New_York）：早班=00:00-12:00。" }, [])!;
  assert.equal(Date.parse(dst.lt) - Date.parse(dst.gte), 11 * 3600_000);
});

test("planner applies the published field and verifies the same instant, including the noon boundary", async () => {
  const period = resolve("上午应到哪些工单")!;
  const captures: Record<string, any>[] = [];
  const session = { catalog: [job], lookup: async (_tool: string, args: Record<string, any>) => {
    captures.push(args); return { entry: { rows: [] }, total: 0, result: { details: {}, content: [] } };
  } } as unknown as Awaited<ReturnType<typeof openOntology>>;
  const planner = createQueryTool(session, () => {}, period);
  await planner.execute("id", { type: "Job", where: [{ property: "due", op: "gte", value: "2030-06-21T00:00:00+08:00" }] });
  assert.deepEqual(captures[0].query.filter.all, [
    { property: "due", op: "gte", value: period.gte }, { property: "due", op: "lt", value: period.lt },
  ]);
  const lookup = (id: string, key: string, due: string): CallRecord => ({
    id, tool: "get_object", arguments: { objectType: "Job", primaryKey: key },
    rows: [{ objectType: "Job", primaryKey: key, properties: { due } }],
  });
  const calls = [lookup("c1", "J1", period.gte), lookup("c2", "J2", period.lt)];
  const answer = { mode: "records" as const, sources: [{ call: "c1" }] };
  const window = inferredPeriodWindow(answer, calls, types, period)!;
  assert.equal(window.property, "due");
  assert.deepEqual(checkWindow({ ...answer, window }, calls, types, period), []);
  assert.match(answerContext({ ...answer, window }, calls, [], period, "UTC").message, /上午.*00:00 至 12:00.*\[c1\]/);
  assert.match(checkWindow({ ...answer, window, sources: [{ call: "c2" }] }, calls, types, period)[0], /时段之外/);
});

test("tool times accept zoned end-of-day and normalize it before evidence checks", () => {
  const window = { objectType: "Job", property: "due", gte: "2028-02-28T24:00:00Z", lt: "2028-02-29T24:00:00.000+05:30" };
  const args = { mode: "records", sources: [{ call: "c1" }], window };
  const expected = { ...args, window: { ...window, gte: "2028-02-29T00:00:00Z", lt: "2028-03-01T00:00:00+05:30" } };
  const tools = [{ name: "submit_answer", description: "", parameters: answerSchema }];
  for (const candidate of [args, expected]) {
    validateToolCall(tools, { type: "toolCall", name: "submit_answer", id: "t", arguments: candidate });
    assert.deepEqual(normalizeToolTimes(answerSchema, candidate), expected);
  }
  const end = "2026-12-31T24:00:00-04:00";
  const typed = { properties: { at: { anyOf: [{ type: "null" }, { format: "date-time" }] }, id: { type: "string" } } };
  assert.deepEqual(normalizeToolTimes(typed, { at: end, id: end }), { at: "2027-01-01T00:00:00-04:00", id: end });
  for (const value of ["2027-02-29T24:00:00Z", "2028-02-29T24:00:01Z", "2028-02-29T24:00:00.01Z", "2028-02-29T24:00:00"])
    assert.throws(() => normalizeEndOfDay(value));
});

test("verifies function references against original timestamps from a whole-day projection", () => {
  const period = resolve("下午的工单")!;
  const projection: CallRecord = { id: "c1", tool: "search_objects", arguments: { objectType: "Job", query: {
    select: ["item", "due"], filter: { all: [
      { property: "due", op: "gte", value: "2030-06-21T00:00:00+08:00" },
      { property: "due", op: "lt", value: "2030-06-22T00:00:00+08:00" },
    ] },
  } }, rows: [{ primaryKey: "J", properties: { due: period.gte } }] };
  const fn: CallRecord = { id: "c2", tool: "fn_Report", arguments: {}, rows: [{ job: { objectType: "Job", primaryKey: "J" } }] };
  const answer = { mode: "records" as const, sources: [{ call: "c2" }] };
  const calls = [projection, fn];
  const window = inferredPeriodWindow(answer, calls, types, period)!;
  assert.equal(window.property, "due");
  assert.deepEqual(checkWindow({ ...answer, window }, calls, types, period), []);
  for (const properties of [{ due: period.lt }, {}]) {
    projection.rows[0].properties = properties;
    assert.equal(inferredPeriodWindow(answer, calls, types, period), undefined);
    assert.match(checkWindow({ ...answer, window }, calls, types, period)[0], /时段之外/);
  }
});

const context = { types, question: "", zone: "Asia/Shanghai", ambiguousReads: new Set<string>(), web: true };
const readContext = { profileId: "sample", ontologyVersion: 1, scopeFingerprint: "reader" };
const receipt = (id: string, tool: string, args: CallRecord["arguments"], rows: CallRecord["rows"]): CallRecord =>
  ({ id, tool, arguments: args, rows, requestId: "request-" + id, readContext });
const date = { type: "string", format: "date" };
const instant = { type: "string", format: "date-time" };
const range = dedicatedFunctionParameters({ properties: { startDate: date, endDate: date, asOf: instant } });
const subject = { objectType: "Job", primaryKey: "J1" };
const fnRow = { result: [{ subject }], total: 7 };

test("week and day receipts prove an explicitly submitted matching date window", () => {
  for (const question of ["这周应到多少？", "今天应到多少？"]) {
    const calendar = resolveCalendar(question, asOf, context.zone)!;
    assert.ok(calendar);
    const answer = { mode: "records", window: { objectType: "Job", property: "due", gte: calendar.gte, lt: calendar.lt },
      sources: [{ call: "c1" }] };
    const args = { startDate: calendar.startDate, endDate: calendar.endDate, asOf };
    const fn = { ...receipt("c1", "fn_Report", args, [fnRow]), functionParameters: range };
    const check = (...calls: CallRecord[]) => verifySubmission(answer, calls, { ...context, question, calendar });
    assert.deepEqual(check(fn).errors, []);
    if (calendar.startDate === calendar.endDate) {
      const daily = { ...fn, arguments: { serviceDate: calendar.startDate },
        functionParameters: dedicatedFunctionParameters({ properties: { serviceDate: date } }) };
      assert.deepEqual(check(daily).errors, []);
      assert.deepEqual(check({ ...daily, functionParameters: dedicatedFunctionParameters({ properties: { serviceDate: date, otherDate: date } }) }).reasonCodes,
        ["TIME_CONSTRAINT", "EVIDENCE_INSUFFICIENT"]);
    }
    assert.deepEqual(check({ ...fn, arguments: { ...args, endDate: "2030-06-23" } }).reasonCodes,
      ["TIME_CONSTRAINT", "EVIDENCE_INSUFFICIENT"]);
    assert.deepEqual(check({ ...fn, functionParameters: dedicatedFunctionParameters({ properties: { asOf: instant,
      startDate: { type: "string" }, endDate: { type: "string" } } }) }).reasonCodes,
      ["TIME_CONSTRAINT", "EVIDENCE_INSUFFICIENT"]);
    const outside = receipt("c2", "get_object", subject, [{ ...subject, properties: { due: calendar.lt } }]);
    assert.deepEqual(check(fn, outside).reasonCodes, ["TIME_CONSTRAINT", "OUTSIDE_WINDOW"]);
  }
});

test("a matching timestamp filter can prove a shift and a calendar date cannot", () => {
  const period = resolve("上午应到哪些工单")!;
  const calendar = resolveCalendar("上午应到哪些工单", asOf, context.zone)!;
  const window = { ...period.field!, gte: period.gte, lt: period.lt };
  const fn = receipt("c1", "fn_Report", { parameters: { gte: period.gte, lt: "2030-06-21T12:00:00+08:00" } }, [fnRow]);
  fn.functionParameters = dedicatedFunctionParameters({ properties: { parameters: { properties: { gte: instant, lt: instant } } } });
  const answer = { mode: "records" as const, sources: [{ call: "c1" }] };
  const check = (call: CallRecord, declared = window) =>
    verifySubmission({ ...answer, window: declared }, [call], { ...context, period, calendar });
  assert.deepEqual(check(fn).errors, []);
  assert.deepEqual(check(fn, { ...window, property: "synced" }).reasonCodes, ["TIME_CONSTRAINT", "INVALID_FIELD"]);
  assert.deepEqual(check(fn, { ...window, lt: calendar.lt }).reasonCodes, ["TIME_CONSTRAINT", "WINDOW_MISMATCH"]);
  const wholeDay = { ...fn, arguments: { startDate: period.date, endDate: period.date }, functionParameters: range };
  assert.deepEqual(check(wholeDay).reasonCodes, ["TIME_CONSTRAINT", "EVIDENCE_INSUFFICIENT"]);
  assert.equal(inferredPeriodWindow(answer, [fn], types, period), undefined);
  assert.deepEqual(verifySubmission(answer, [fn], { ...context, period, calendar }).errors, []);
  assert.match(answerContext(answer, [fn], [], period, "UTC").message, /^本轮“上午”指 /);
});

test("omitting a window rejects only cited dates proven to be outside the published field", () => {
  const period = resolve("上午应到哪些工单")!;
  const answer = (call: string, rows?: number[]) => ({ mode: "records", sources: [{ call, rows }] });
  const verify = (call: string, reads: CallRecord[], rows?: number[]) => verifySubmission(answer(call, rows), reads, { ...context, period });
  const read = (due: unknown, objectType = subject.objectType) => receipt("c2", "get_object",
    { ...subject, objectType }, [{ ...subject, objectType, properties: { due } }]);
  const fn = receipt("c1", "fn_Report", {}, [fnRow, { total: 11 }]);
  const outside = read(period.lt);
  assert.deepEqual(verify("c2", [outside]).errors, ["c2/0 引用了所声明时段之外的对象。"]);
  assert.deepEqual(verify("c1", [fn, outside]).reasonCodes, ["TIME_CONSTRAINT", "OUTSIDE_WINDOW"]);
  assert.deepEqual(verify("c1", [fn, outside], [1]).errors, []);
  for (const uncertain of [read(undefined), read("2030-06-21"), read("2030-02-30T12:15:00+08:00"),
    read(period.gte), read(period.lt, "Other")]) {
    assert.deepEqual(verify("c2", [uncertain]).errors, []);
    assert.deepEqual(verify("c1", [fn, uncertain]).errors, []);
  }
  assert.deepEqual(verify("c1", [fn, outside, { ...read(period.gte), id: "c3" }]).errors, []);
  assert.deepEqual(verifySubmission(answer("c2"), [outside], { ...context, period: { ...period, field: undefined } }).errors, []);
});
