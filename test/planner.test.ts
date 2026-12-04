import assert from "node:assert/strict";
import test from "node:test";
import { createQueryTool, directionIndex, planFilter } from "../src/planner.ts";
import type { openOntology } from "../src/ontology.ts";

const prop = (apiName: string, base = "string") => ({ apiName, dataType: { base, array: false } });
const types = new Map(["Transfer", "Location", "Region"].map(apiName => [apiName, { apiName, primaryKey: "code",
  properties: [prop("code"), prop("name"), { ...prop("ingestedAt", "timestamp"), semanticRole: "knowledgeTime" }, prop("amount", "decimal")] }]));
const link = (source: string, target: string, side: string, reverse: string) => ({
  source, target, sourceToTarget: { apiName: side }, targetToSource: { apiName: reverse },
});
const links = [link("Transfer", "Location", "origin", "outbound"), link("Transfer", "Location", "destination", "inbound"),
  link("Location", "Region", "region", "locations")];
const edges = directionIndex(links);
const asOf = "2030-08-02T09:45:00+08:00";
test("two roles between the same endpoint types require a direction chosen from the scope", () => {
  const match = { type: "Transfer", property: "code", value: "A" };
  assert.throws(() => planFilter(types, edges, "Location", [match]), /outbound.*inbound/);
  assert.deepEqual(planFilter(types, edges, "Location", [{ ...match, via: ["inbound"] }]),
    { related: { side: "inbound", quantifier: "any", filter: { property: "code", op: "eq", value: "A" } } });
  assert.throws(() => planFilter(types, edges, "Location", [{ ...match, via: ["invisible"] }]), /可选的出边/);
});
test("conditions on one related object stay together without adding timestamp predicates", () => {
  const terms = [{ type: "Region", property: "code", value: "N" }, { type: "Region", property: "amount", op: "gt", value: 2 }];
  assert.deepEqual(planFilter(types, edges, "Location", terms), { related: { side: "region", quantifier: "any",
    filter: { all: [{ property: "code", op: "eq", value: "N" }, { property: "amount", op: "gt", value: "2" }] } } });
  assert.throws(() => planFilter(types, edges, "Region", [{ property: "amount", op: "contains", value: "0" }]), /可用的操作/);
  assert.throws(() => planFilter(types, edges, "Region", [{ property: "ingestedAt", value: "2030-08-02" }]), /timestamp/);
});
test("deep joins use scoped intermediate keys, and never silently truncate their set", async () => {
  const calls: Record<string, any>[] = [];
  let total = 2;
  const session = { asOf, catalog: [...types.values()], lookup: async (tool: string, args: Record<string, any>) => {
    calls.push({ tool, ...args });
    if (tool === "describe_ontology") return { entry: { rows: links } };
    if (args.objectType === "Location") return { total, entry: { rows: [{ primaryKey: "L1" }, { primaryKey: "L2" }] } };
    return { total: 0, entry: { rows: [] }, result: { details: { call: "c4" }, content: [] } };
  } } as unknown as Awaited<ReturnType<typeof openOntology>>;
  const tool = createQueryTool(session, () => assert.fail());
  const input = { type: "Transfer", where: [
    { property: "code", value: "T1" }, { type: "Location", property: "code", value: "L1", via: ["destination"] },
    { type: "Region", property: "code", value: "N", via: ["destination", "region"] },
    { type: "Region", property: "amount", op: "gt", value: 0, via: ["destination", "region"] },
  ] };
  const answer = await tool.execute("q", input);
  assert.deepEqual(answer.details, { call: "c4" });
  assert.deepEqual(calls.map(c => c.objectType ?? c.kind), ["linkType", "Location", "Transfer"]);
  assert.deepEqual(calls.at(-1)!.query.filter.all[1].related.filter, { property: "code", op: "in", value: ["L1", "L2"] });
  total = 201;
  await assert.rejects(tool.execute("q", input), /缩小条件/);
});
