import assert from "node:assert/strict";
import { test } from "node:test";
import type { AgentTool } from "@earendil-works/pi-agent-core";
import { createModels, fauxAssistantMessage, fauxProvider, fauxToolCall, getCurrentTools, type FauxResponseStep } from "@earendil-works/pi-ai";
import { ask, type AnswerRenderer } from "../src/agent.ts";
import { validateEvidence } from "../src/evidence.ts";
import type { CallRecord } from "../src/ontology.ts";

const answerSchema = {
  type: "object",
  required: ["entry"],
  additionalProperties: false,
  properties: {
    entry: {
      type: "object",
      required: ["count", "evidence"],
      properties: {
        count: { type: "integer" },
        evidence: {
          type: "object",
          required: ["call", "row"],
          properties: { call: { type: "string" }, row: { type: "integer" } },
        },
      },
    },
  },
};
const asOf = "2030-01-01T00:00:00Z";
const calls: CallRecord[] = [{ id: "c1", tool: "lookup", arguments: {}, rows: [{ count: 4 }] }];
const submit = (count: number, call = "c1") => fauxAssistantMessage(fauxToolCall("submit_answer", {
  entry: { count, evidence: { call, row: 0 } },
}), { stopReason: "toolUse" });

async function run(responses: FauxResponseStep[], tools: AgentTool[] = [], {
  renderer, stopRequested, callRecords = calls, verify,
}: { renderer?: AnswerRenderer; stopRequested?: () => string | undefined; callRecords?: CallRecord[]; verify?: typeof validateEvidence } = {}) {
  const faux = fauxProvider();
  faux.setResponses(responses);
  const models = createModels();
  models.setProvider(faux.provider);
  return ask({
    question: "有多少？", instructions: "查证后回答。", answerSchema, asOf, tools, calls: callRecords, renderer, stopRequested, verify,
    model: faux.getModel(), streamFn: models.streamSimple.bind(models),
  });
}

test("submission evidence fails once and can be corrected", async () => {
  const result = await run([submit(999), (context) => {
    assert.match(JSON.stringify(context.messages.at(-1)), /entry.count.*与所引行不符/);
    return submit(4);
  }], [], {
    async renderer(answer, context) {
      assert.deepEqual(answer, { entry: { count: 4, evidence: { call: "c1", row: 0 } } });
      assert.equal(context.asOf, asOf);
      assert.equal(context.calls, calls);
      return "是 4";
    },
  });
  assert.equal(result.message, "是 4");
  assert.equal(Object.hasOwn(result.answer!, "message"), false);
  assert.equal(result.steps.length, 2);
  assert.equal(result.steps[0].tools[0].isError, true);
  assert.ok(result.totalInputChars > result.systemChars + result.toolDefinitionChars);
});

test("discovery mode reserves a final submission turn when the model keeps reading", async () => {
  const lookup: AgentTool = { name: "lookup", label: "查", description: "查证", parameters: { type: "object", properties: {} },
    async execute() { return { content: [{ type: "text", text: "已有 c1" }], details: {} }; } };
  const next: FauxResponseStep = (context) => getCurrentTools(context.messages).some((tool) => tool.name === "lookup")
    ? fauxAssistantMessage(fauxToolCall("lookup", {}), { stopReason: "toolUse" }) : submit(4);
  const result = await run(Array.from({ length: 12 }, () => next), [lookup], { verify: validateEvidence });
  assert.ok(result.answer);
  assert.ok(result.steps.length <= 12);
  assert.equal(result.steps.at(-1)?.tools[0].tool, "submit_answer");
});

test("a second bad submission ends the run", async () => {
  const result = await run([submit(999), submit(998), submit(4)]);
  assert.equal(result.answer, undefined);
  assert.equal(result.steps.length, 2);
  assert.match(result.failure ?? "", /两次/);
});

test("exhausted submissions can return a checked clarification but never promote a fallback to a factual answer", async () => {
  for (const mode of ["clarify", "records"]) {
    const faux = fauxProvider();
    const draft = () => fauxAssistantMessage(fauxToolCall("submit_answer", { mode: "records" }), { stopReason: "toolUse" });
    faux.setResponses([draft(), draft()]);
    const models = createModels();
    models.setProvider(faux.provider);
    const answer = await ask({
      question: "Which batch?", instructions: "", asOf, tools: [], calls: [],
      answerSchema: { type: "object", properties: { mode: { type: "string" } }, required: ["mode"] },
      verify: input => (input as { mode: string }).mode === "clarify" ? [] : ["Missing evidence"],
      pendingClarification: input => input === undefined ? { mode } : undefined,
      model: faux.getModel(), streamFn: models.streamSimple.bind(models), renderer: () => "Which time window?",
    });
    assert.deepEqual(answer.answer, mode === "clarify" ? { mode } : undefined);
  }
});

test("even a schema rejection reserves the submission for that turn", async () => {
  const doubleSubmission = fauxAssistantMessage([
    fauxToolCall("submit_answer", {}),
    fauxToolCall("submit_answer", { entry: { count: 4, evidence: { call: "c1", row: 0 } } }),
  ], { stopReason: "toolUse" });
  const result = await run([doubleSubmission, (context) => {
    assert.match(JSON.stringify(context.messages.at(-1)), /请先看本轮交卷结果/);
    return submit(4);
  }]);
  assert.deepEqual(result.steps.map(step => step.tools.map(tool => tool.isError)), [[true, true], [false]]);
});

test("the model can use local find_objects results to call a function and cite its evidence", async () => {
  const trace: CallRecord[] = [];
  const locator: AgentTool = {
    name: "find_objects", label: "定位", description: "定位需求",
    parameters: { type: "object", properties: {} },
    async execute() {
      const candidate = { primaryKey: "RQ-FIXTURE", title: "示例需求" };
      trace.push({ id: "c1", tool: "search_objects", arguments: {}, rows: [candidate] });
      return { content: [{ type: "text", text: JSON.stringify(candidate) }], details: {} };
    },
  };
  const project: AgentTool = {
    name: "fn_ProjectShortage", label: "缺料", description: "查询缺料",
    parameters: { type: "object", required: ["requirement"], properties: { requirement: { type: "string" } } },
    async execute(_id, params) {
      assert.deepEqual(params, { requirement: "RQ-FIXTURE" });
      trace.push({ id: "c2", tool: "fn_ProjectShortage", arguments: params, rows: [{ count: 4 }] });
      return { content: [{ type: "text", text: '{"call":"c2","count":4}' }], details: { call: "c2" } };
    },
  };
  const result = await run([
    fauxAssistantMessage(fauxToolCall("find_objects", {}), { stopReason: "toolUse" }),
    (context) => {
      assert.match(JSON.stringify(context.messages.at(-1)), /RQ-FIXTURE/);
      return fauxAssistantMessage(fauxToolCall("fn_ProjectShortage", { requirement: "RQ-FIXTURE" }), { stopReason: "toolUse" });
    },
    (context) => {
      assert.match(JSON.stringify(context.messages.at(-1)), /c2.*count/);
      return submit(4, "c2");
    },
  ], [locator, project], { callRecords: trace });
  assert.deepEqual(result.steps.flatMap(step => step.tools.map(tool => tool.tool)), [
    "find_objects", "fn_ProjectShortage", "submit_answer",
  ]);
  assert.deepEqual(result.answer?.entry, { count: 4, evidence: { call: "c2", row: 0 } });
});

test("renderer failure while handling a verified claim retains metrics and withholds output", async () => {
  const result = await run([submit(4)], [], {
    renderer() { throw new Error("缺少版式"); },
  });
  assert.equal(result.answer, undefined);
  assert.equal(result.message, undefined);
  assert.equal(result.failureKind, "render");
  assert.match(result.failure ?? "", /缺少版式/);
  assert.equal(result.steps.length, 1);
});

test("a fatal tool failure blocks same-turn calls and ends the run", async () => {
  let failure: string | undefined;
  const fatal: AgentTool = {
    name: "fatal", label: "故障", description: "故障", parameters: { type: "object", properties: {} },
    async execute() {
      failure = "MCP 拒绝授权";
      return { content: [{ type: "text", text: failure }], details: {}, isError: true };
    },
  };
  const response = fauxAssistantMessage([
    fauxToolCall("fatal", {}), fauxToolCall("submit_answer", { entry: { count: 4, evidence: { call: "c1", row: 0 } } }),
  ], { stopReason: "toolUse" });
  const result = await run([response, submit(4)], [fatal], { stopRequested: () => failure });
  assert.equal(result.answer, undefined);
  assert.equal(result.failureKind, "infrastructure");
  assert.equal(result.failure, failure);
  assert.equal(result.steps.length, 1);
  assert.equal(result.steps[0].tools.at(-1)?.isError, true);
});

test("plain model text cannot bypass submission or the turn limit", async () => {
  const result = await run(Array.from({ length: 13 }, () => fauxAssistantMessage("是 4")));
  assert.equal(result.answer, undefined);
  assert.equal(result.steps.length, 12);
});

test("a text-only reply receives a reminder and can submit on the next turn", async () => {
  const result = await run([fauxAssistantMessage("是 4"), (context) => {
    const reminder = context.messages.at(-1);
    assert.equal(reminder?.role, "user");
    assert.match(String(reminder?.content), /submit_answer/);
    return submit(4);
  }]);
  assert.equal(result.steps.length, 2);
  assert.deepEqual(result.answer?.entry, { count: 4, evidence: { call: "c1", row: 0 } });
});

test("independent reads overlap, isolate failures and return results to the model in call order", async () => {
  const log: string[] = [];
  const later = Promise.withResolvers<void>();
  const tools: AgentTool[] = ["first", "broken", "last"].map(name => ({
    name, label: name, description: name,
    parameters: { type: "object", properties: {} },
    async execute() {
      log.push(`start ${name}`);
      if (name === "first") await later.promise;
      if (name === "broken") throw new Error("read failed");
      if (name === "last") setImmediate(later.resolve);
      log.push(`finish ${name}`);
      return { content: [{ type: "text", text: name }], details: {} };
    },
  }));
  const result = await run([
    fauxAssistantMessage(tools.map(tool => fauxToolCall(tool.name, {})), { stopReason: "toolUse" }),
    context => {
      const results = context.messages.filter(message => message.role === "toolResult");
      assert.deepEqual(results.map(message => [message.toolName, message.isError]), [
        ["first", false], ["broken", true], ["last", false],
      ]);
      return submit(4);
    },
  ], tools);
  assert.deepEqual(log, ["start first", "start broken", "start last", "finish last", "finish first"]);
  assert.equal(result.steps[0].tools.at(-1)?.tool, "first");
  assert.deepEqual(result.answer?.entry, { count: 4, evidence: { call: "c1", row: 0 } });
});

test("one model response cannot execute more than twenty-four tool calls", async () => {
  const executed: number[] = [];
  const lookup: AgentTool = {
    name: "lookup", label: "查", description: "查询",
    parameters: { type: "object", properties: { n: { type: "integer" } } },
    async execute(_id, args) {
      executed.push((args as { n: number }).n);
      return { content: [{ type: "text", text: "查到" }], details: {} };
    },
  };
  const reply = fauxAssistantMessage(
    Array.from({ length: 25 }, (_, n) => fauxToolCall("lookup", { n })), { stopReason: "toolUse" },
  );
  const result = await run([reply], [lookup]);
  assert.deepEqual(executed, Array.from({ length: 24 }, (_, n) => n));
  assert.equal(result.steps.length, 1);
  assert.equal(result.steps[0].tools.filter(tool => tool.isError).length, 1);
});
