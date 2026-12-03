import assert from "node:assert/strict";
import { test } from "node:test";
import { validateEvidence } from "../src/evidence.ts";
import type { CallRecord } from "../src/ontology.ts";

const ref = { objectType: "Source", primaryKey: "SRC-08" };
const row = { ref, sourceCode: "0513-71", foundAt: "2032-04-13T10:25:00.000Z", itemQuantity: "8.00", waitMinutes: 34 };
const calls: CallRecord[] = [{ id: "c1", tool: "lookup", arguments: { target: "OBJ-05" }, rows: [row] }];
const evidence = { call: "c1", row: 0 };
const claim = {
  ...row,
  target: { objectType: "Source", primaryKey: "OBJ-05" },
  foundAt: "2032-04-13T18:25:00+08:00",
  itemQuantity: "8",
  evidence,
};

test("verifies same-row decimals, instants and references", () => {
  assert.deepEqual(validateEvidence({ entries: [claim] }, calls), []);
});

test("flags changed claims and cross-row borrowing", () => {
  const wrong = { ...claim, ref: { ...ref, primaryKey: "SRC-8" }, itemQuantity: "9", target: { ...ref, primaryKey: "OBJ-06" } };
  const fullCalls = [{ ...calls[0], rows: [row, { ...row, itemQuantity: "9" }] }];
  const issues = validateEvidence({ entries: [wrong] }, fullCalls);
  for (const expected of ["entries.0.ref", "entries.0.itemQuantity", "entries.0.target"]) {
    assert.ok(issues.some(issue => issue.includes(expected)), expected);
  }
});

test("compares remaining shortage as a decimal and numeric-looking codes as literal strings", () => {
  const trace = [{ ...calls[0], rows: [{ remainingShortage: "5.000", sourceCode: "005" }, { remainingShortage: "4.000" }] }];
  const choice = { remainingShortage: "5", sourceCode: "005", evidence };
  assert.deepEqual(validateEvidence({ options: [choice] }, trace), []);
  assert.match(validateEvidence({ options: [{ ...choice, remainingShortage: "4" }] }, trace)[0], /remainingShortage/);
  assert.match(validateEvidence({ options: [{ ...choice, sourceCode: "5" }] }, trace)[0], /sourceCode/);
});

test("requires each candidate to match the row cited for it", () => {
  const other = { ...ref, primaryKey: "SRC-09" };
  const fullCalls = [{ ...calls[0], rows: [ref, other] }];
  const candidateRows = { candidates: [ref, other], evidence: [evidence, { ...evidence, row: 1 }] };
  assert.deepEqual(validateEvidence({ candidateRows }, fullCalls), []);
  assert.match(validateEvidence({ candidateRows: { ...candidateRows, evidence: [evidence, evidence] } }, fullCalls)[0], /candidates.1/);
});

test("withholds uncertain quantities when the source reports insufficient information", () => {
  const uncertain = [{ ...calls[0], rows: [{ ...row, status: "insufficient" }] }];
  const entry = { itemQuantity: null, evidence };
  assert.deepEqual(validateEvidence({ verdict: "insufficient", entry }, uncertain), []);
  assert.match(validateEvidence({ verdict: "insufficient", entry }, calls)[0], /itemQuantity/);
});

test("checks the verdict against the status of the cited top-level claim", () => {
  const matching = [{ ...calls[0], rows: [{ ...row, status: "ready" }] }];
  const answer = { entry: claim, verdict: "unknown" };
  assert.match(validateEvidence(answer, matching)[0], /verdict/);
  assert.deepEqual(validateEvidence({ ...answer, verdict: "ready" }, matching), []);
});

test("requires the recommendation to match a cited option", () => {
  const trace = [{ ...calls[0], rows: [{ optionKind: "wait", remainingShortage: "5.000" }] }];
  const options = [{ optionKind: "wait", remainingShortage: "5", evidence }];
  assert.deepEqual(validateEvidence({ options, recommendation: { optionKind: "wait" } }, trace), []);
  assert.match(validateEvidence({ options, recommendation: { optionKind: "escalate" } }, trace)[0], /recommendation/);
});
