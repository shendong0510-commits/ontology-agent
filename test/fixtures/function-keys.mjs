import assert from "node:assert/strict";

export default ({ fauxAssistantMessage, fauxToolCall }) => {
  const invoke = (name, args) => fauxAssistantMessage(fauxToolCall(name, args), { stopReason: "toolUse" });
  const calculate = key => invoke("fn_Calculate", { focus: key });
  const resultOf = (ctx, name) => ctx.messages.findLast(m => m.role === "toolResult" && m.toolName === name);
  let question;
  function submit(ctx) {
    const result = resultOf(ctx, "fn_Calculate") ?? resultOf(ctx, "run_function");
    assert.ok(result);
    const text = result.content[0].text;
    if (question.startsWith("通用函数错时点")) {
      assert.equal(result.isError, true);
      assert.equal(text, "请按页面选定的业务时点查询。");
      return invoke("submit_answer", { mode: "clarify", reason: "需补充业务条件", sources: [] });
    }
    const reason = [
      ["查不到", /查不到完全匹配的主键/u],
      ["不唯一", /查到多条记录/u],
      ["结果截断", /核对结果不完整/u],
      ["只有名称匹配", /查不到完全匹配的主键/u],
      ["返回另一主键", /查不到完全匹配的主键/u],
    ].find(([prefix]) => question.startsWith(prefix));
    if (reason) {
      assert.equal(result.isError, true);
      assert.match(text, reason[1]);
      const call = text.match(/\[(c\d+)\]/)?.[1];
      assert.ok(call);
      if (question.startsWith("查不到")) return invoke("submit_answer", { mode: "records", sources: [{ call }] });
      return invoke("submit_answer", { mode: "clarify", reason: "需补充业务条件", sources: [] });
    }
    assert.equal(result.isError, false);
    const sources = [{ call: JSON.parse(text).call }];
    if (/^(?:这周|今天)/u.test(question))
      return invoke("submit_answer", { mode: "records", sources, window: {
        objectType: "Sample", property: "occurredAt", gte: (question.startsWith("这周") ? "2030-07-01" : "2030-07-03") + "T00:00:00Z",
        lt: "2030-07-04T00:00:00Z",
      } });
    if (question.includes("误查")) return invoke("submit_answer", { mode: "records", sources });
    const check = result.content.find(block => block.text?.startsWith('{"keyChecks":'));
    if (check) {
      const [{ call, key }] = JSON.parse(check.text).keyChecks;
      assert.equal(key, question.startsWith("整数主键") ? "17" : "A-1");
      sources.unshift({ call, rows: [0], fields: ["primaryKey"] });
    }
    return invoke("submit_answer", { mode: "records", sources });
  }
  return [
    ctx => {
      const content = ctx.messages.find(m => m.role === "user").content;
      question = typeof content === "string" ? content : content.find(block => block.type === "text").text;
      if (question.startsWith("已定位")) return invoke("resolve_object", { type: "Sample", term: "A-1" });
      if (question.startsWith("关联字段")) return invoke("query_ontology", {
        type: "Entry", where: [{ property: "code", value: "E-1" }],
      });
      if (question.startsWith("同批查询")) return fauxAssistantMessage([
        fauxToolCall("query_ontology", { type: "Sample", where: [{ property: "code", value: "A-1" }] }),
        fauxToolCall("fn_Calculate", { focus: "A-1" }),
      ], { stopReason: "toolUse" });
      if (question.startsWith("整数主键")) return invoke("run_function", {
        apiName: "Calculate", implementationVersion: "1.0.0", parameters: { focus: { objectType: "Counter", primaryKey: 17 } },
      });
      if (question.startsWith("通用函数")) return invoke("run_function", {
        apiName: "Calculate",
        implementationVersion: question.includes("不需要时点") ? "2.0.0" : "1.0.0",
        ...(question.includes("知识时点") && { knownAt: "2030-07-02T11:00:00Z" }),
        parameters: question.includes("错时点") ? { asOf: "2030-07-01T10:00:00Z" }
          : question.includes("等价时点") ? { asOf: "2030-07-01T19:00:00+08:00" } : {},
      });
      if (/^(?:这周|今天)/u.test(question)) return invoke("fn_Calculate", {
        focus: "A-1", startDate: question.startsWith("这周") ? "2030-07-01" : "2030-07-03", endDate: "2030-07-03",
      });
      return calculate("A-1");
    },
    ctx => {
      if (question.startsWith("已定位")) return calculate(question.includes("误查") ? "A-2"
        : JSON.parse(resultOf(ctx, "resolve_object").content[0].text).candidates[0].key);
      if (question.startsWith("关联字段")) return calculate(JSON.parse(resultOf(ctx, "query_ontology").content[0].text).rows[0].properties.relatedId);
      return submit(ctx);
    },
    submit,
    ctx => {
      assert.match(resultOf(ctx, "submit_answer").content[0].text, /本题定位到的对象不一致/);
      return calculate("A-1");
    },
    submit,
  ];
};
