import assert from "node:assert/strict";
import test from "node:test";
import { checkRequestedIds, clarificationFor, resolveMention, resolveType, vocabularyMatches } from "../src/grounding.ts";
import { orderedOntologyTools, type CallRecord } from "../src/ontology.ts";
import { checkSources, type Submission } from "../src/receipts.ts";
import { presentWeb } from "../src/web-receipts.ts";
import { answerContext } from "../src/answer-context.ts";
import { checkWindow } from "../src/window.ts";
import { prepareTurn } from "../src/turn/memory.ts";
import { createResolver } from "../src/turn/resolver.ts";
import { turnVerification } from "../src/turn/verify.ts";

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
type Match = "exact" | "prefix" | "contains" | "fuzzy";
function hit(key: string, title: string, match: Match) {
  return { objectType: "Asset", primaryKey: key, title, matchedText: title, matchedProperty: "name", match, score: 1 };
}
function page(rows: CallRecord["rows"], flags = { exhaustive: true, truncated: false }) {
  const calls: CallRecord[] = [];
  const session = { lookup: async (tool: string, args: Record<string, unknown>) => {
    assert.equal(tool, "find_objects");
    const entry = { ...query("c1", {}, rows), tool, arguments: args, ...flags };
    calls.push(entry);
    return { entry };
  } } as unknown as Parameters<typeof resolveMention>[0];
  return { session, calls };
}

test("name resolution preserves ranked candidates and receipts for clarification", async () => {
  const { session, calls } = page([hit("X1", "维修南区泵", "fuzzy"), hit("X2", "维修北区泵", "fuzzy")]);
  const match = await resolveMention(session, asset, "维修区泵");
  assert.equal(match.status, "similar");
  assert.deepEqual(match.candidates.map(c => [c.key, c.row]), [["X1", 0], ["X2", 1]]);
  assert.deepEqual(calls.map(c => c.arguments), [{ objectType: "Asset", text: "维修区泵", limit: 8 }]);
  const pick = clarificationFor([match])!;
  assert.deepEqual(pick.sources, [{ call: "c1", rows: [0, 1] }]);
  assert.deepEqual(checkSources(pick, calls), []);
  assert.ok(checkSources(records("c1"), calls).length);
  const view = { calls, catalog: [asset], definitions: [], profile: "test" } as unknown as Parameters<typeof presentWeb>[1];
  const web = presentWeb(pick, view, "UTC", [match]);
  assert.match(web.message, /维修区泵.*确认/);
  assert.deepEqual(web.candidates?.map(c => c.label), ["维修南区泵", "维修北区泵"]);
  assert.deepEqual(web.evidence.map(e => e.ref), ["c1/0", "c1/1"]);
});

test("unique names resolve on exact, prefix and contains while competing names require a choice", async () => {
  const lookup = (...rows: CallRecord["rows"]) => page(rows).session;
  const normalized = await resolveMention(lookup(hit("A", "园区A", "exact"), hit("B", "园区A东门", "prefix")), asset, "园区 Ａ");
  assert.equal(normalized.status, "similar");
  assert.deepEqual(normalized.candidates.map(c => c.key), ["A", "B"]);
  const variants = await resolveMention(lookup(hit("L", "冷却水泵左侧", "prefix"), hit("R", "冷却水泵右侧", "prefix")), asset, "冷却水泵");
  assert.equal(variants.status, "similar");
  const duplicates = await resolveMention(lookup(hit("A", "园区A", "exact"), hit("B", "园区Ａ", "exact")), asset, "园区 A");
  assert.deepEqual(duplicates.candidates.map(c => c.key), ["A", "B"]);
  for (const [term, title, rank, status] of [
    ["水泵总成", "高压水泵总成", "contains", "contains"], ["温控X1", "温控X10", "prefix", "prefix"],
    ["Pump", "Pumpkin", "prefix", "prefix"], ["Pump", "Pump Station", "prefix", "prefix"],
    ["温控X1", "温控X1-总成", "prefix", "prefix"], ["冷却水泵", "冷却水泵总成", "prefix", "prefix"],
  ] as const) {
    const result = await resolveMention(lookup(hit("P", title, rank)), asset, term);
    assert.equal(result.status, status);
    assert.deepEqual(result.candidates.map(c => [c.key, c.row]), [["P", 0]]);
  }
});

test("matched fields distinguish a published alias from a code, and the displayed name has a real receipt", async () => {
  const alias = { ...asset, properties: [...asset.properties, { apiName: "nickname", semanticRole: "name", dataType: { base: "string" } }] };
  const { session, calls } = page([{ ...hit("K1", "华源设备有限公司", "contains"), matchedProperty: "nickname", matchedText: "东部华源" }]);
  const match = await resolveMention(session, alias, "华源");
  const body = records("c2");
  calls.push(query("c2", { property: "code", op: "eq", value: "K1" }, [row("K1", "华源设备有限公司")]));
  assert.equal(match.status, "contains");
  const context = answerContext(body, calls, [match], undefined, "UTC");
  const view = { calls, catalog: [alias], definitions: [], profile: "test" } as unknown as Parameters<typeof presentWeb>[1];
  const web = presentWeb(body, view, "UTC", [match], false, context);
  assert.doesNotMatch(web.message, /按华源设备有限公司查|查询明细/);
  assert.match(web.basis!, /按华源设备有限公司查 \[c1\/0\]/);
  assert.match(web.details!, /查询明细.*\[c2\]/);
  assert.equal(web.evidence.find(e => e.ref === "c1/0")?.object?.primaryKey, "K1");
  assert.equal(answerContext(body, calls, [{ ...match, candidates: [{ ...match.candidates[0], key: "K2" }] }], undefined, "UTC").names.length, 0);
  for (const [text, term, kind, status] of [
    ["AA-100", "AA-10", "prefix", "similar"], ["ABC-20", "ABC", "prefix", "prefix"],
    ["AA-100", "A-10", "contains", "similar"],
  ] as const) {
    const code = { ...hit(text, "机具", kind), matchedProperty: "code", matchedText: text };
    const resolved = await resolveMention(page([code]).session, asset, term);
    assert.equal(resolved.status, status);
    assert.equal(resolved.nameMatch, undefined);
  }
});

test("a shared trigram is still a suggestion and incomplete searches require narrowing", async () => {
  const single = await resolveMention(page([hit("X1", "高压泵组", "fuzzy")]).session, asset, "高压泵祖");
  assert.equal(single.status, "similar");
  assert.equal(clarificationFor([single])?.mode, "clarify");
  for (const flags of [{ truncated: true, exhaustive: true }, { truncated: false, exhaustive: false }]) {
    const broad = await resolveMention(page([hit("X1", "高压泵组", "prefix")], flags).session, asset, "高压");
    assert.equal(broad.status, "narrow");
    assert.deepEqual(clarificationFor([broad])?.sources, []);
  }
});

test("a leading exact code survives a truncated tail, but tied or weaker results never auto-select", async () => {
  const code = (key: string, kind: Match) => ({ ...hit(key, key, kind), matchedProperty: "code" });
  const lookup = (...rows: CallRecord["rows"]) => resolveMention(page(rows, { exhaustive: true, truncated: true }).session, asset, "T-10");
  const first = code("T-10", "exact"), weaker = code("T-101", "prefix");
  const unique = await lookup(first, weaker);
  assert.equal(unique.status, "exact");
  assert.deepEqual(unique.candidates.map(c => [c.key, c.row]), [["T-10", 0]]);
  assert.equal((await lookup(first, { ...first, primaryKey: "other" }, weaker)).status, "similar");
  assert.equal((await lookup(weaker, first)).status, "similar");
  assert.equal((await lookup(weaker)).status, "narrow");
});

test("only the question or its pending clarification can make a lookup block a verified fact", async () => {
  for (const [question, pendingQuestion, required] of [
    ["检查 R-1", undefined, true],
    ["查昨天的", "检查 R-1", true],
    ["查 R-10 的记录", undefined, false],
    ["检查关联的设备", undefined, false],
  ] as const) {
    const { session, calls } = page([hit("A", "甲泵", "fuzzy"), hit("B", "乙泵", "fuzzy")]);
    const fact = query("c2", {}, [{ ...row("M-3", "泵站"), properties: { orderNo: "R-1" } }]);
    calls.push(fact);
    const live = { ...session, calls, catalog: [asset], definitions: [], profile: "test", asOf } as unknown as Parameters<typeof createResolver>[0];
    const memory = { stamp: prepareTurn(live, question).signature, entities: [], asOf, pendingQuestion };
    const turn = prepareTurn(live, question, memory);
    const resolution = createResolver(live, turn);
    const lookup = await resolution.resolver.execute("read", { type: "Asset", term: "R-1" });
    const content = lookup.content[0];
    assert.ok(content.type === "text");
    assert.equal(JSON.parse(content.text).requiresChoice, required);
    const verifier = turnVerification(live, turn, resolution, "UTC");
    assert.equal(resolution.hasPending("Asset"), required);
    assert.equal(verifier.pendingClarification(records("c2"))?.mode, required ? "clarify" : undefined);
    if (!required) {
      assert.deepEqual(verifier.verify(records("c2"), calls), []);
      const choice = { mode: "clarify", reason: "需要明确对象", sources: [{ call: "c1", rows: [0, 1] }] };
      assert.match(verifier.verify(choice, calls).join(""), /来自查询结果/);
    }
  }
});

test("a later exact identification settles an earlier ambiguity even when its reply arrives first", async () => {
  const bothStarted = Promise.withResolvers<void>();
  const question = "查维修区泵，具体是维修南区泵。";
  const live = { calls: [], catalog: [asset], definitions: [], profile: "test", asOf,
    async lookup(_tool: string, args: { text: string }) {
      const first = args.text === "维修区泵";
      if (first) await bothStarted.promise;
      else setImmediate(bothStarted.resolve);
      const rows = first ? [hit("S", "维修南区泵", "fuzzy"), hit("N", "维修北区泵", "fuzzy")]
        : [hit("S", "维修南区泵", "exact")];
      return { entry: { id: first ? "c1" : "c2", rows, exhaustive: true } };
    },
  } as unknown as Parameters<typeof createResolver>[0];
  const resolution = createResolver(live, prepareTurn(live, question));
  const [lookup] = orderedOntologyTools([resolution.resolver]);
  await Promise.all(["维修区泵", "维修南区泵"].map(term => lookup.execute(term, { type: "Asset", term })));
  assert.deepEqual([...resolution.mentions.values()].map(m => m.call), ["c1", "c2"]);
  assert.equal(resolution.hasPending("Asset"), false);
  assert.ok(resolution.resolved.has("Asset/S"));
});

test("exact identifiers resolve and a complete empty search is missing", async () => {
  const exact = await resolveMention(page([hit("X1", "高压泵组", "exact")]).session, asset, "X1");
  assert.equal(exact.status, "exact");
  for (const term of ["X90", "001", "EQ-Z", "Ｘ９０"]) {
    const miss = await resolveMention(page([]).session, asset, term);
    assert.equal(miss.status, "missing");
    assert.equal(miss.candidateCall, undefined);
  }
  const dup = await resolveMention(page([hit("X1", "高压泵组", "exact"), hit("X2", "高压泵组", "exact")]).session, asset, "高压泵组");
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
  const window = { objectType: "Asset", property: "due", gte: "2030-06-20T08:45:00+08:00", lt: "2030-06-20T09:15:00+08:00" };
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
  const brief = (rows: number[]): Submission => ({ mode: "records", window, sources: [{ call: "c2", rows }] });
  const check = (s: Submission, ...calls: CallRecord[]) => checkWindow(s, calls, typed);
  assert.deepEqual(check(brief([0]), early, list), []);
  const utc = query("c1", { all: [
    { property: "due", op: "gte", value: "2030-06-20T00:45:00Z" },
    { property: "due", op: "lt", value: "2030-06-20T01:15:00Z" },
  ] }, early.rows);
  assert.deepEqual(check(brief([0]), utc, list), []);
  assert.match(check(brief([0, 1]), early, list)[0], /c2\/1/);
  assert.ok(check(brief([0]), query("c1", bounds("ingestedAt", "2030-06-20T09:15:00+08:00"), early.rows), list).length);
  assert.ok(check(brief([0]), query("c1", bounds("due", "2030-06-20T13:15:00+08:00"), early.rows), list).length);
  assert.ok(check(brief([0]), { ...early, nextCursor: "incomplete" }, list).length);
  for (const invalid of [{ ...window, lte: window.lt }, { ...window, gte: "2030-06-20T08:45:00" }]) {
    assert.ok(check({ mode: "records", window: invalid, sources: [{ call: "c1" }] }, early).length);
  }
});
