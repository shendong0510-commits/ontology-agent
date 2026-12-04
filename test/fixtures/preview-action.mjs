export default function ({ fauxAssistantMessage, fauxToolCall }) {
  const use = (name, args) => fauxAssistantMessage(fauxToolCall(name, args), { stopReason: "toolUse" });
  return [
    use("preview_action", { actionType: "AdjustUnits", parameters: { quantity: 8 } }),
    context => {
      const output = context.messages.findLast(message => message.role === "toolResult");
      const { call } = JSON.parse(output.content[0].text);
      return use("submit_answer", { mode: "records", sources: [{ call, fields: ["displayName"] }], action: { call } });
    },
  ];
}
