import assert from "node:assert/strict";
import test from "node:test";
import type { CallRecord } from "../src/ontology.ts";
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
