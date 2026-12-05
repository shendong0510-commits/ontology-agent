type Definition = { name: string; title?: string; inputSchema: Record<string, unknown> };

function grams(text: string) {
  const tokens = new Set<string>();
  for (const [word] of text.normalize("NFKC").toLowerCase().matchAll(/[\p{L}\p{N}]+/gu)) {
    if (!/\p{Script=Han}/u.test(word)) tokens.add(word);
    for (const size of [2, 3]) {
      for (let index = 0; index <= word.length - size; index++) tokens.add(word.slice(index, index + size));
    }
  }
  return tokens;
}

/** Rank published questions by shared phrases. Common phrases contribute less than distinctive ones. */
export function rankedFunctions(question: string, tools: Definition[]) {
  const needle = grams(question);
  const docs = tools.flatMap(tool => {
    const phrases = tool.inputSchema["x-exampleQuestions"];
    if (!tool.name.startsWith("fn_") || !Array.isArray(phrases)) return [];
    const examples = phrases.filter((s): s is string => typeof s === "string").map(text => ({ text, tokens: grams(text) }));
    return examples.length ? [{ tool, examples, unique: new Set(examples.flatMap(e => [...e.tokens])) }] : [];
  });
  const weight = (term: string) => Math.log1p(docs.length / (1 + docs.filter(d => d.unique.has(term)).length));
  return docs.flatMap(d => {
    const matches = d.examples.map(e => {
      const shared = [...e.tokens].filter(t => needle.has(t));
      const points = shared.reduce((n, term) => n + weight(term) * (term.length === 3 ? 1.5 : 1), 0);
      return { text: e.text, score: points / Math.sqrt(Math.max(1, e.tokens.size)) };
    }).sort((a, b) => b.score - a.score);
    return matches[0].score >= 0.45 ? [{ tool: d.tool.name, example: matches[0].text, score: matches[0].score }] : [];
  }).sort((a, b) => b.score - a.score || a.tool.localeCompare(b.tool)).slice(0, 3)
    .map(({ tool, example }) => ({ tool, example }));
}
