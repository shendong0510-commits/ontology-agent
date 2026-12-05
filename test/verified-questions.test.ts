import assert from "node:assert/strict";
import test from "node:test";
import { resolveCalendar, resolveDayPeriod } from "../src/day-period.ts";
import { candidateKeys, candidateRule } from "../src/turn/candidate-scope.ts";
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
  assert.deepEqual((queries[1].query as { filter: unknown }).filter, { all: [
    { property: "due", op: "gte", value: date.gte }, { property: "due", op: "lt", value: date.lt },
    { any: [{ property: "siteId", op: "eq", value: "north" }] },
  ] });
});
