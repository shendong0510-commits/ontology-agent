import assert from "node:assert/strict";
import test from "node:test";
import { createFinder } from "../src/locate.ts";

function fixture() {
  const names = ["Ticket", "Item", "Site", "Route", "Vehicle"];
  const catalog = names.map(apiName => ({ kind: "objectType", apiName, primaryKey: "id", titleProperty: "name" }));
  const row = (primaryKey: string, title: string, fields: object = {}) => ({
    primaryKey, title, properties: { name: title, ...fields },
  });
  const rows = new Map([
    ["Item", [row("I1", "Blue panel 0081", { code: "0081" }), row("I2", "Blue panel 0082", { code: "0082" })]],
    ["Site", [row("S1", "North campus")]],
    ["Route", [row("L1", "Blue corridor")]],
    ["Vehicle", [row("V1", "Express 0413-35"), row("V2", "Express 0413-34")]],
    ["Ticket", Array.from({ length: 5 }, (_, i) => row(`T${i}`, `Open ${i}`, { due: `2030-06-01T1${i}:25:00Z` }))],
  ]);
  let counter = 0;
  async function lookup(tool: string, args: { objectType?: string; text?: string; properties?: string[];
    query?: { cursor?: string; filter?: { property: string; op: string; value: string[] } } }) {
    const id = `c${++counter}`;
    if (tool === "describe_ontology") return { entry: { id, rows: catalog } };
    const all = rows.get(args.objectType!) ?? [];
    if (tool === "find_objects") {
      const field = args.properties?.[0] ?? "name";
      const term = args.text!.toLowerCase();
      const hits = all.flatMap(r => {
        const value = field === "id" ? r.primaryKey : (r.properties as Record<string, string>)[field];
        const text = value?.toLowerCase();
        const match = text === term ? "exact" : text?.startsWith(term) ? "prefix" : text?.includes(term) ? "contains" : undefined;
        return match ? [{ primaryKey: r.primaryKey, title: r.title, match, matchedText: value, matchedProperty: field }] : [];
      });
      return { entry: { id, rows: hits, truncated: false, exhaustive: true } };
    }
    assert.equal(tool, "search_objects");
    const filter = args.query!.filter!;
    assert.deepEqual([filter.property, filter.op], ["id", "in"]);
    const page = all.filter(r => filter.value.includes(r.primaryKey));
    if (page.length > 3) {
      return args.query?.cursor ? { entry: { id, rows: page.slice(3) } }
        : { entry: { id, rows: page.slice(0, 3) }, nextCursor: "page-2" };
    }
    return { entry: { id, rows: page } };
  }
  const session = { lookup, redact: (value: string) => value } as unknown as Parameters<typeof createFinder>[0];
  return createFinder(session, {
    startTypes: names.slice(1), centerType: "Ticket", identifier: "Item.code", time: "Ticket.due",
  });
}

test("an unmatched explicit code, site or route cannot be replaced by a matching item title", async () => {
  const { find } = await fixture();
  const name = { type: "Item", kind: "title", text: "Blue panel" } as const;
  for (const term of [
    { type: "Item", kind: "code", text: "0083" },
    { type: "Site", kind: "title", text: "South campus" },
    { type: "Route", kind: "title", text: "Green corridor" },
  ] as const) {
    for (const terms of [[term, name], [name, term]]) {
      assert.deepEqual(await find({ terms }), { unmatched: [term.text], uncertain: [], candidates: {} });
    }
  }
});

test("uncertain time stays a hint and the distinction includes values beyond the displayed page", async () => {
  const { find } = await fixture();
  const found = await find({
    terms: [{ type: "Ticket", kind: "title", text: "Open" }],
    time: { text: "六点几分", utc: "2030-06-01T18:00:00Z", certain: false },
  });
  assert.deepEqual(found.uncertain, ["六点几分"]);
  assert.equal(found.candidates.Ticket.total, 5);
  assert.equal(found.candidates.Ticket.items.length, 3);
  assert.equal(found.candidates.Ticket.distinct?.due.length, 5);
  assert.equal(found.candidates.Ticket.items[0].evidence.row, 0);
});

test("supports exact primary keys from later pages and a supplied numeric serial", async () => {
  const { find } = await fixture();
  const found = await find({ terms: [
    { type: "Ticket", kind: "key", text: "T4" },
    { type: "Vehicle", kind: "serial", text: "三十五号车", value: "35" },
  ] });
  assert.equal(found.candidates.Ticket.items[0].primaryKey, "T4");
  assert.equal(found.candidates.Ticket.items[0].evidence.row, 0);
  assert.equal(found.candidates.Vehicle.items[0].primaryKey, "V1");
});
