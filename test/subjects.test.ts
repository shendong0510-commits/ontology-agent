import assert from "node:assert/strict";
import test from "node:test";
import type { CallRecord } from "../src/ontology.ts";
import { dedicatedFunctionParameters, genericFunctionParameters } from "../src/function-signature.ts";
import { checkAnswerSubjects } from "../src/subjects.ts";

const types = new Map([["Ticket", { primaryKey: "key", titleProperty: "name" }]]);
const ticket = (key: string, title = key) => ({ objectType: "Ticket", primaryKey: key, title });
function lookup(id: string, keys: string[], filter?: object): CallRecord {
  return { id, tool: "search_objects", arguments: { objectType: "Ticket", query: { filter } }, rows: keys.map(k => ticket(k)) };
}
const answer = (call: string, rows?: number[]) => ({ mode: "records" as const, sources: [{ call, rows }] });
test("a valid row for another key cannot answer an explicit ID, even without a correct lookup", () => {
  const wrong = lookup("c2", ["T-200"], { property: "key", op: "eq", value: "T-200" });
  assert.equal(checkAnswerSubjects(answer("c2"), [wrong], types, "请查 T-100。").length, 1);
  assert.deepEqual(checkAnswerSubjects(answer("c2"), [wrong], types, "请查 T-200。"), []);
});
test("a primary-key lookup made from a business description binds the cited identity", () => {
  const first = lookup("c1", ["T-100"], { all: [{ property: "key", op: "in", value: ["T-100"] }] });
  const browse = lookup("c2", ["T-100", "T-200"]);
  const question = "昨天开出的那张单现在到哪了？";
  assert.deepEqual(checkAnswerSubjects(answer("c2", [0]), [first, browse], types, question), []);
  assert.equal(checkAnswerSubjects(answer("c2", [1]), [first, browse], types, question).length, 1);
  const deadline = lookup("c3", ["T-100"], { property: "deadline", op: "lt", value: "2030-02-01" });
  assert.equal(checkAnswerSubjects(answer("c2", [1]), [deadline, browse], types, question).length, 1);
  assert.deepEqual(checkAnswerSubjects(answer("c2", [0]), [deadline, browse], types, question), []);
  assert.equal(checkAnswerSubjects(answer("c2"), [browse], types, "查华源", [], [{ type: "Ticket", key: "T-100" }]).length, 1);
});
test("compare, follow up, and traverse a same-type relationship without losing the subject", () => {
  const page = lookup("c2", ["T-100","T-200"]);
  assert.deepEqual(checkAnswerSubjects(answer("c2"), [page], types, "比较 T-100 和 T-200"), []);
  const prior = [{type:"Ticket",key:"T-100"}];
  assert.equal(checkAnswerSubjects(answer("c2", [1]), [page], types, "这一笔是什么时候？", prior).length, 1);
  assert.deepEqual(checkAnswerSubjects(answer("c2", [0]), [page], types, "这一笔是什么时候？", prior), []);
  const next = { ...lookup("c3",["T-200"]), tool:"traverse_link", arguments:{object:{objectType:"Ticket",primaryKey:"T-100"},side:"parent"} };
  assert.deepEqual(checkAnswerSubjects(answer("c3"), [page,next], types, "查 T-100 的上一级", prior), []);
  assert.deepEqual(checkAnswerSubjects(answer("c2"), [page], types, "列出全部记录", prior), []);
});

const focus = { type: "string", description: "Ticket 主键" };
const located = [{ type: "Ticket", key: "T-100" }];
const fn: CallRecord = { id: "c2", tool: "fn_Report", arguments: { inputs: "T-100", parameters: { focus: "T-200" } },
  functionParameters: dedicatedFunctionParameters({ properties: {
    parameters: { properties: { focus: { anyOf: [focus, { type: "null" }] } } },
  } }), rows: [{ related: { objectType: "Record", primaryKey: "R-1" }, status: "complete" }] };
const verify = (calls: CallRecord[], question = "查 T-100 的状态", prior: typeof located = [], current = located) =>
  checkAnswerSubjects(answer("c2"), calls, types, question, prior, current);

test("rejects a cited function with a different confirmed subject according to its published object parameter", () => {
  assert.match(verify([fn])[0], /本题定位到的对象不一致/);
  assert.deepEqual(verify([{ ...fn, functionParameters: undefined }]), []);
  assert.deepEqual(verify([{ ...fn, arguments: { parameters: { focus: "T-100" } } }]), []);
  assert.deepEqual(verify([{ ...fn, arguments: { inputs: "T-200", parameters: { focus: "T-100" } } }]), []);
  const generic = { ...fn, tool: "run_function", arguments: { apiName: "Report", implementationVersion: "1.0.0",
    parameters: { focus: ticket("T-200") } }, functionParameters: genericFunctionParameters({
    implementationVersion: "1.0.0", parameters: [{ apiName: "focus", dataType: { base: "objectRef", objectType: "Ticket", array: false } }],
  }, "1.0.0") };
  assert.match(verify([generic])[0], /本题定位到的对象不一致/);
  const otherType = dedicatedFunctionParameters({ properties: { parameters: { properties: {
    focus: { type: "string", description: "Record 主键" },
  } } } });
  assert.deepEqual(verify([{ ...fn, functionParameters: otherType }]), []);
});

test("function evidence still works for comparisons, prior objects and confirmed related objects", () => {
  assert.deepEqual(verify([fn], "两个工厂的到货情况如何？"), []);
  assert.deepEqual(verify([fn], "查这组的情况", [], [...located, { type: "Ticket", key: "T-300" }]), []);
  assert.deepEqual(verify([fn], "查 T-100 和 T-200 的情况"), []);
  assert.deepEqual(verify([fn], "接着看看那笔的状态", [{ type: "Ticket", key: "T-200" }]), []);
  assert.deepEqual(verify([fn], "那车按时到了吗？", [{ type: "Ticket", key: "T-200" }], []), []);
  const connected: CallRecord = { id: "c3", tool: "traverse_link", arguments: { object: ticket("T-200") },
    rows: [{ objectType: "Record", primaryKey: "R-1" }] };
  const next: CallRecord = { id: "c4", tool: "traverse_link", arguments: { object: ticket("T-100") }, rows: connected.rows };
  assert.deepEqual(verify([fn, connected, next]), []);
  assert.match(verify([fn, connected, { ...next, error: "INVALID_RELATION_PATH" }])[0], /本题定位到的对象不一致/);
  const link: CallRecord = { id: "c5", tool: "describe_ontology", arguments: {}, rows: [
    { source: "Ticket", target: "Ticket", sourceToTarget: { apiName: "previous" } },
  ] };
  const related = lookup("c6", ["T-200"], { related: { side: "previous", quantifier: "any", filter: { property: "key", op: "eq", value: "T-100" } } });
  assert.deepEqual(verify([fn, link, related]), []);
});
