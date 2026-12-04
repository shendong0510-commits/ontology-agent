export default ({ fauxAssistantMessage, fauxToolCall }) => [
  fauxAssistantMessage(fauxToolCall("get_object", { objectType: "Sample", primaryKey: "EX-1" }), { stopReason: "toolUse" }),
  fauxAssistantMessage(fauxToolCall("submit_answer", {
    mode: "clarify", reason: "需补充业务条件", sources: [],
  }), { stopReason: "toolUse" }),
];