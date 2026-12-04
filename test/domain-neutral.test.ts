import assert from "node:assert/strict";
import { readdir, readFile } from "node:fs/promises";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

test("agent sources contain only domain-neutral terms", async () => {
  const { terms, allowed } = JSON.parse(await readFile(new URL("./fixtures/domain-terms.json", import.meta.url), "utf8")) as {
    terms: string[]; allowed: Record<string, string>;
  };
  assert.ok(terms.includes("LoanRecord") && terms.includes("TraceInboundDelay"));
  const patterns = terms.filter(term => !Object.hasOwn(allowed, term)).map(term => {
    const literal = term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return [term, new RegExp(/^[A-Za-z0-9_]+$/.test(term) ? `(?<![A-Za-z0-9_])${literal}(?![A-Za-z0-9_])` : literal)] as const;
  });
  const src = fileURLToPath(new URL("../src/", import.meta.url));
  const hits: string[] = [];
  for (const entry of await readdir(src, { recursive: true, withFileTypes: true })) {
    if (!entry.isFile() || !entry.name.endsWith(".ts")) continue;
    const path = join(entry.parentPath, entry.name);
    (await readFile(path, "utf8")).split(/\r?\n/).forEach((line, index) => {
      for (const [term, pattern] of patterns) if (pattern.test(line)) hits.push(`${relative(src, path)}:${index + 1} ${term}`);
    });
  }
  assert.equal(hits.length, 0, hits.join("\n"));
});
