import assert from "node:assert/strict";
import test from "node:test";
import { changes, mutate, validateDraft } from "../src/tamper.ts";
import type { CallRecord } from "../src/ontology.ts";
import type { WebSubmission } from "../src/web-receipts.ts";

const receipt: CallRecord = {
  id: "c2", tool: "search_objects", requestId: "first", arguments: { objectType: "Item" },
  total: 1, readContext: { profileId: "example", ontologyVersion: 3, scopeFingerprint: "items" },
  rows: [{ objectType: "Item", primaryKey: "A", properties: { amount: 7 } }],
};
const other: CallRecord = { ...receipt, id: "c3", requestId: "second", rows: [
  { objectType: "Item", primaryKey: "B", properties: { amount: 9 } },
] };
const draft: WebSubmission = { mode: "records", sources: [{ call: "c2", fields: ["amount"] }],
  highlights: [{ call: "c2", row: 0, fields: ["amount"] }] };
const context = { question: "实际数量是多少？", types: new Map(), zone: "UTC", ambiguousReads: new Set<string>(), web: true };

test("six controlled receipt changes exercise the same submission check as a web turn", () => {
  assert.deepEqual(validateDraft(draft, [receipt], context).errors, []);
  for (const kind of changes) {
    const changed = mutate(kind, draft, [receipt], { call: other, row: 0 });
    if (kind === "aggregate-value") { assert.equal(changed, undefined); continue; }
    assert.ok(changed, kind);
    const actual = validateDraft(changed.draft, changed.calls, context);
    if (kind === "wrong-object") {
      const ref = changed.draft.sources[0];
      assert.equal(changed.calls.find(c => c.id === ref.call)?.rows[ref.rows![0]].primaryKey, "B");
    } else if (kind === "invented-value") {
      assert.ok(actual.errors.length || !Object.hasOwn(actual.submission!.highlights![0], "value"));
    } else assert.ok(actual.errors.length, kind);
  }
  assert.equal(receipt.readContext?.ontologyVersion, 3);
  assert.equal(receipt.rows[0].primaryKey, "A");
  assert.equal(draft.sources[0].fields?.[0], "amount");
});

test("social turns and absent alternative objects do not pad the tamper denominator", () => {
  for (const kind of changes) assert.equal(mutate(kind, { mode: "conversation", act: "thanks", sources: [] }, []), undefined);
  assert.equal(mutate("wrong-object", draft, [receipt]), undefined);
});
