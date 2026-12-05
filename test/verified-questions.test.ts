import assert from "node:assert/strict";
import test from "node:test";
import { resolveCalendar, resolveDayPeriod } from "../src/day-period.ts";
import { candidateKeys, candidateRule } from "../src/turn/candidate-scope.ts";
import { guardTools, type Session } from "../src/turn/guards.ts";
import { verifySubmission } from "../src/turn/verify.ts";
import type { CallRecord } from "../src/ontology.ts";
import { rankedFunctions } from "../src/turn/verified-questions.ts";

test("ranks only published function examples and skips unrelated text", () => {
  const doc = (name: string, questions: string[]) => ({ name, inputSchema: { "x-exampleQuestions": questions } });
  const catalog = [doc("fn_arrivals", ["本周供应商已签到几票，几票准时？"]), doc("fn_receipts", ["破损多少？"]),
    doc("search_objects", ["已签到几票，几票准时？"])];
  assert.equal(rankedFunctions("供应商一共签到几票，准时几票？", catalog)[0].tool, "fn_arrivals");
  assert.deepEqual(rankedFunctions("你好", catalog), []);
});

test("resolves the local Monday and noon relative to the business clock", () => {
  const asOf = "2026-11-29T18:20:00Z", zone = "Asia/Shanghai";
  const week = resolveCalendar("这周一共准时几票", asOf, zone);
  assert.equal(week?.startDate, "2026-11-30");
  assert.equal(week?.endDate, "2026-11-30");
  const today = resolveCalendar("今天中午的货", asOf, zone);
  assert.equal(today?.gte, "2026-11-29T16:00:00.000Z");
  const guide = { text: "日内时段（Asia/Shanghai）：中午=11:00-13:00。", scope: "S", scopeVersion: 1 };
  const noon = resolveDayPeriod("今天中午的货", asOf, zone, guide, []);
  assert.equal(noon?.gte, "2026-11-30T03:00:00.000Z");
  assert.equal(noon?.lt, "2026-11-30T05:00:00.000Z");
});

test("restricts candidates using the published plant and demand day, keeping all material keys", async () => {
  const rule = candidateRule({ text: "候选范围：Item=Demand.itemId@due；Site.label=siteId。", scope: "S", scopeVersion: 1 })!;
  const date = resolveCalendar("今天", "2026-12-01T02:00:00Z", "Asia/Shanghai")!;
  const queries: Record<string, unknown>[] = [];
  const session = { async lookup(_name: string, args: Record<string, unknown>) {
    queries.push(args);
    const rows = args.objectType === "Site" ? [{ title: "北厂", primaryKey: "north" }, { title: "南厂", primaryKey: "south" }]
      : [{ properties: { itemId: "A" } }, { properties: { itemId: "A" } }, { properties: { itemId: "B" } }];
    return { entry: { rows } };
  } } as unknown as Parameters<typeof candidateKeys>[0];
  assert.deepEqual(await candidateKeys(session, rule, "北厂今天要的物料", date), ["A", "B"]);
  assert.deepEqual((queries[1].query as { select: string[] }).select, ["itemId", "due"]);
  assert.deepEqual((queries[1].query as { filter: unknown }).filter, { all: [
    { property: "due", op: "gte", value: date.gte }, { property: "due", op: "lt", value: date.lt },
    { any: [{ property: "siteId", op: "eq", value: "north" }] },
  ] });
});

test("scopes direct candidate reads and rejects choices taken from an unrelated catalog page", async () => {
  let argumentsSeen: unknown;
  const session = { tools: [{ name: "find_objects", async execute(_id: string, args: unknown) {
    argumentsSeen = args; return { content: [], details: {} };
  } }] } as unknown as Session;
  const [find] = guardTools(session, false, {
    resolved: new Map(), hasPending: () => false, keysForFind: async () => ["A", "B"],
    verifyKey: async () => assert.fail("candidate scoping should not verify a function key"),
  });
  await find.execute("lookup", { objectType: "Item", text: "配件" });
  assert.deepEqual(argumentsSeen, { objectType: "Item", text: "配件", primaryKeys: ["A", "B"] });
  const page = { id: "c1", tool: "search_objects", arguments: { objectType: "Item" },
    requestId: "r1", readContext: { ontologyVersion: 1 },
    rows: ["A", "B", "Z"].map(key => ({ objectType: "Item", primaryKey: key, title: key, properties: {} })),
  } as CallRecord;
  const context = { question: "今天选哪个配件", zone: "UTC", types: new Map(), ambiguousReads: new Set<string>(),
    allowsChoice: (entity: { key: string }) => ["A","B"].includes(entity.key) };
  const answer = (rows: number[]) => ({ mode: "clarify", reason: "需要明确对象", sources: [{ call: "c1", rows }] });
  assert.deepEqual(verifySubmission(answer([0,1]), [page], context).errors, []);
  assert.match(verifySubmission(answer([0,2]), [page], context).errors.join(" "), /范围内/u);
});
