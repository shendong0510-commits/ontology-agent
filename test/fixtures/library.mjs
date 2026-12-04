export default ({ fauxAssistantMessage, fauxToolCall }) => {
  const invoke = (name, args) => fauxAssistantMessage(fauxToolCall(name, args), { stopReason: "toolUse" });
  const read = key => invoke("query_ontology", { type: "BookItem", where: [{ property: "id", value: key }] });
  const last = ctx => JSON.parse(ctx.messages.findLast(m => m.role === "toolResult").content[0].text);
  const submit = ctx => invoke("submit_answer", { mode: "records", sources: [{ call: last(ctx).call }] });
  let exact, ambiguous;
  return [
    ctx => {
      const question = JSON.stringify(ctx.messages.find(m => m.role === "user").content);
      if (question.includes("按分馆汇总")) return invoke("aggregate_objects", { objectType: "LoanRecord", query: {
        groupBy: [{ via: ["branch"], property: "name" }], metrics: [{ op: "sum", property: "pagesRead" }], evidence: { sample: 1 },
      } });
      exact = question.includes("山径");
      ambiguous = question.includes("潮汐");
      if (exact || ambiguous) return invoke("resolve_object", { type: "BookItem", term: exact ? "山径" : "潮汐" });
      if (question.includes("分馆")) return invoke("query_ontology", { type: "LoanRecord", where: [{ type: "LibraryBranch", property: "name", value: "江湾" }] });
      return read("BK3");
    },
    ctx => {
      if (exact) return read(last(ctx).candidates[0].key);
      if (ambiguous) {
        const found = last(ctx);
        return invoke("submit_answer", { mode: "clarify", reason: "需要明确对象", sources: [{ call: found.call, rows: found.candidates.map(c => c.row) }] });
      }
      return submit(ctx);
    },
    submit,
  ];
};
