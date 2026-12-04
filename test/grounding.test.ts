import assert from "node:assert/strict";
import test from "node:test";
import { checkRequestedIds, clarificationFor, resolveMention, resolveType, vocabularyMatches } from "../src/grounding.ts";
import type { CallRecord } from "../src/ontology.ts";
import { checkSources, type Submission } from "../src/receipts.ts";
import { presentWeb } from "../src/web-receipts.ts";
import { checkComparisonClock, comparisonClock } from "../src/time-grounding.ts";

const asset = {
  apiName: "Asset", displayName: "设备", aliases: ["机具"], primaryKey: "code", titleProperty: "name",
  properties: [
    { apiName: "code", displayName: "编号", dataType: { base: "string" } },
    { apiName: "name", displayName: "名称", dataType: { base: "string" } },
    { apiName: "room", displayName: "所在区域", aliases: ["库区"], dataType: { base: "string" } },
    { apiName: "ingestedAt", semanticRole: "knowledgeTime", dataType: { base: "timestamp" } },
  ],
};
const types = new Map([[asset.apiName, asset]]);
const asOf = "2030-06-20T03:00:00.000Z";
const context = { profileId: "test", ontologyVersion: 3, scopeFingerprint: "team" };
const row = (key: string, title: string) => ({ objectType: "Asset", primaryKey: key, title, properties: { code: key, name: title } });
const records = (...ids: string[]): Submission => ({ mode: "records", sources: ids.map(call => ({ call })) });

function query(id: string, filter: object, rows: CallRecord["rows"] = []): CallRecord {
  return { id, tool: "search_objects", arguments: { objectType: "Asset", query: { filter } }, rows,
    total: rows.length, readContext: context, requestId: "request-" + id };
}
type Page = { rows: CallRecord["rows"]; total?: number; nextCursor?: string };
function fromPages(...pages: Page[]) {
  const calls: CallRecord[] = [];
  const session = { asOf, lookup: async (tool: string, args: Record<string, unknown>) => {
    assert.equal(tool, "search_objects");
    const page = pages[calls.length];
    assert.ok(page, "unexpected extra lookup");
    const entry = { ...query("c" + (calls.length + 1), {}, page.rows), arguments: args,
      total: page.total ?? page.rows.length, nextCursor: page.nextCursor };
    calls.push(entry);
    return { entry, total: entry.total, nextCursor: entry.nextCursor };
  } } as unknown as Parameters<typeof resolveMention>[0];
  return { session, calls };
}

test("names nominate real candidate rows, preserving their order and the historical cutoff", async () => {
  const { session, calls } = fromPages({ rows: [] }, { rows: [
    row("X0", "维修间照明"), row("X1", "维修南区泵"), row("X2", "维修北区泵"),
  ] });
  const match = await resolveMention(session, asset, "维修区泵");
  assert.equal(match.status, "similar");
  assert.deepEqual(match.candidates.map(c => [c.key, c.row]), [["X1", 1], ["X2", 2]]);
  for (const call of calls) {
    const q = call.arguments.query as { select: string[]; filter: { all: object[] } };
    assert.deepEqual(q.select, ["code", "name"]);
    assert.deepEqual(q.filter.all[1], { property: "ingestedAt", op: "lte", value: asOf });
  }
  const pick = clarificationFor([match])!;
  assert.deepEqual(pick.sources, [{ call: "c2", rows: [1, 2] }]);
  assert.deepEqual(checkSources(pick, calls), []);
  const view = { calls, catalog: [asset], definitions: [], profile: "test" } as unknown as Parameters<typeof presentWeb>[1];
  const web = presentWeb(pick, view, "UTC", [match]);
  assert.match(web.message, /维修区泵.*确认/);
  assert.deepEqual(web.candidates?.map(c => c.label), ["维修南区泵", "维修北区泵"]);
  assert.deepEqual(web.evidence.map(e => e.ref), ["c2/1", "c2/2"]);
});

test("display formatting and an unambiguous name prefix resolve to the scoped object", async () => {
  const lookup = (...rows: CallRecord["rows"]) => fromPages({ rows: [] }, { rows }).session;
  const normalized = await resolveMention(lookup(row("A", "园区A"), row("B", "园区A东门")), asset, "园区 Ａ");
  assert.equal(normalized.status, "exact");
  assert.deepEqual(normalized.candidates.map(c => c.key), ["A"]);
  const prefix = await resolveMention(lookup(row("P", "冷却水泵总成")), asset, "冷却水泵");
  assert.equal(prefix.status, "prefix");
  assert.equal(prefix.call, "c2");
  assert.deepEqual(prefix.candidates.map(c => [c.key, c.row]), [["P", 0]]);
  const variants = await resolveMention(lookup(row("L", "冷却水泵左侧"), row("R", "冷却水泵右侧")), asset, "冷却水泵");
  assert.equal(variants.status, "similar");
  const duplicates = await resolveMention(lookup(row("A", "园区A"), row("B", "园区Ａ")), asset, "园区 A");
  assert.deepEqual(duplicates.candidates.map(c => c.key), ["A", "B"]);
  for (const [term, title] of [["水泵总成", "高压水泵总成"], ["温控X1", "温控X10"], ["Pump", "Pumpkin"]]) {
    assert.equal((await resolveMention(lookup(row("P", title)), asset, term)).status, "similar");
  }
});

test("one edit is still a suggestion, a broad or truncated pool must be narrowed", async () => {
  const single = await resolveMention(fromPages({ rows: [] }, { rows: [row("X1", "高压泵组")] }).session, asset, "高压泵祖");
  assert.equal(single.status, "similar");
  assert.equal(clarificationFor([single])?.mode, "clarify");
  const broad = await resolveMention(fromPages({ rows: [] }, { rows: [row("X1", "高压泵组")], nextCursor: "page-2", total: 60 }).session, asset, "高压");
  assert.equal(broad.status, "narrow");
  assert.deepEqual(clarificationFor([broad])?.sources, []);
});

test("exact identifiers and names take one scoped lookup, missing identifiers never become spelling suggestions", async () => {
  const hit = await resolveMention(fromPages({ rows: [row("X1", "高压泵组")] }).session, asset, "X1");
  assert.equal(hit.status, "exact");
  for (const term of ["X90", "001", "EQ-Z", "Ｘ９０"]) {
    const miss = await resolveMention(fromPages({ rows: [] }).session, asset, term);
    assert.equal(miss.status, "missing");
    assert.equal(miss.candidateCall, undefined);
  }
  const dup = await resolveMention(fromPages({ rows: [row("X1", "高压泵组"), row("X2", "高压泵组")] }).session, asset, "高压泵组");
  assert.deepEqual(dup.candidates.map(c => c.key), ["X1", "X2"]);
});

test("a missing requested identifier cannot be answered with other identifiers from a wider read", () => {
  const filter = { any: ["code", "name"].map(property => ({ property, op: "eq", value: "X90" })) };
  const miss = query("c1", { all: [filter, { property: "ingestedAt", op: "lte", value: asOf }] });
  const sameMiss = query("c2", { property: "code", op: "eq", value: "X90" });
  const other = query("c3", { property: "code", op: "startsWith", value: "X" }, [row("X1", "泵组")]);
  const calls = [miss, sameMiss, other];
  assert.ok(checkRequestedIds(records("c1", "c3"), calls, types, "设备编号：X90。").length);
  assert.deepEqual(checkRequestedIds(records("c1"), calls, types, "设备编号 X90"), []);
  assert.deepEqual(checkRequestedIds(records("c2"), calls, types, "设备编号 X90"), []);
  assert.deepEqual(checkRequestedIds(records("c3"), calls, types, "设备 X901"), []);
  const scoped = query("c4", { all: [filter, { property: "room", op: "eq", value: "一区" }] });
  assert.deepEqual(checkRequestedIds(records("c3"), [scoped, other], types, "设备 X90"), []);
  const externalId = query("c5", { property: "externalCode", op: "eq", value: "X90" }, [row("X1", "泵组")]);
  assert.deepEqual(checkRequestedIds(records("c5"), [...calls, externalId], types, "设备 X90"), []);
  const second = query("c6", { property: "code", op: "eq", value: "X1" }, [row("X1", "泵组")]);
  assert.deepEqual(checkRequestedIds(records("c1", "c6"), [...calls, second], types, "设备 X90 和 X1"), []);
});

test("schema matches retain the owning type for published property aliases and do not invent synonyms", () => {
  const second = { ...asset, apiName: "RoomLog", displayName: "记录", aliases: [] };
  const hints = vocabularyMatches([asset, second], "这台机具在哪个库区？");
  assert.deepEqual(hints.map(item => item.field), ["Asset", "Asset.room", "RoomLog.room"]);
  assert.deepEqual(vocabularyMatches([asset], "电钻的厂家"), []);
  assert.equal(resolveType(types, "机具"), asset);
  assert.equal(resolveType(types, "设备"), asset);
  assert.equal(resolveType(types, "别的部门"), undefined);
  assert.throws(() => resolveType(new Map([...types, ["RoomLog", { ...second, aliases: ["机具"] }]]), "机具"), /Asset、RoomLog/);
});

test("a time-bound comparison accepts only function rows linked to the selected business window", () => {
  const clock = comparisonClock("上午9:00左右的两批设备，各还差多少？")!;
  assert.equal(clock.minute, 540);
  assert.equal(comparisonClock("下午两点半前后的两个批次，优先哪个？")?.minute, 870);
  assert.equal(comparisonClock("昨天谁签的字？"), undefined);
  const typed = new Map([["Asset", { ...asset, properties: [...asset.properties, { apiName: "due", dataType: { base: "timestamp" } }] }]]);
  const bounds = (field: string, until: string) => ({ all: [
    { property: field, op: "gte", value: "2030-06-20T08:45:00+08:00" },
    { property: field, op: "lt", value: until },
  ] });
  const early = query("c1", bounds("due", "2030-06-20T09:15:00+08:00"), [row("X1", "泵组")]);
  const list: CallRecord = { ...query("c2", {}), tool: "fn_Status", rows: [
    { subject: { objectType: "Asset", primaryKey: "X1" } },
    { subject: { objectType: "Asset", primaryKey: "X2" } },
  ] };
  const brief = (rows: number[]): Submission => ({ mode: "records", sources: [{ call: "c2", rows }] });
  const check = (s: Submission, ...calls: CallRecord[]) => checkComparisonClock(s, calls, typed, clock, "Asia/Shanghai");
  assert.deepEqual(check(brief([0]), early, list), []);
  assert.match(check(brief([0, 1]), early, list)[0], /c2\/1/);
  assert.ok(check(brief([0]), query("c1", bounds("ingestedAt", "2030-06-20T09:15:00+08:00"), early.rows), list).length);
  assert.ok(check(brief([0]), query("c1", bounds("due", "2030-06-20T13:15:00+08:00"), early.rows), list).length);
  assert.ok(check(brief([0]), { ...early, nextCursor: "incomplete" }, list).length);
});
