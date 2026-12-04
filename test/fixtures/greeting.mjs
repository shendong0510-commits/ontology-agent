export default ({ fauxAssistantMessage, fauxToolCall }) => [
  fauxAssistantMessage(fauxToolCall("submit_answer", {
    mode: "conversation", act: "greeting", language: "zh", sources: [],
  }), { stopReason: "toolUse" }),
];
