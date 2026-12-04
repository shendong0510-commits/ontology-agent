export default ({ fauxAssistantMessage, fauxToolCall }) => [
  fauxAssistantMessage(fauxToolCall("get_object", { objectType: "Sample", primaryKey: "EX-1" }), { stopReason: "toolUse" }),
];