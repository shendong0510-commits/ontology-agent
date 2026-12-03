import { mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { isAbsolute, join } from "node:path";

export async function runsRoot(): Promise<string> {
  const root = process.env.ONTOLOGY_AGENT_RUNS_DIR ?? join(tmpdir(), "ontology-agent-runs");
  if (!isAbsolute(root)) throw new Error("ONTOLOGY_AGENT_RUNS_DIR 需要绝对路径。");
  await mkdir(root, { recursive: true });
  return root;
}
