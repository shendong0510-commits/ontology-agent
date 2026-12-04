export default ({ fauxAssistantMessage, fauxToolCall }) => {
  const call = (tool, args) => fauxAssistantMessage(fauxToolCall(tool, args), { stopReason: "toolUse" });
  return [
    ctx => {
      const prompt = ctx.messages.find(m => m.role === "system").content;
      if (!JSON.stringify(prompt).includes("预检索候选，未经确认") || !JSON.stringify(prompt).includes("A-75")) throw new Error("Missing scoped hints");
      return call("describe_ontology", { kind: "objectType", q: "仪表75" });
    },
    () => call("get_type", { apiName: "Gauge75" }),
    () => call("query_ontology", { type: "Gauge75", where: [{ property: "uid", value: "A-75" }] }),
    ctx => {
      const response = ctx.messages.findLast(m => m.role === "toolResult");
      const { call: receipt } = JSON.parse(response.content[0].text);
      return call("submit_answer", { mode: "records", sources: [{ call: receipt }] });
    },
  ];
};
