import assert from "node:assert/strict";
import { mkdtempDisposable, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { runsRoot } from "../src/run-directory.ts";

test("run records default to temp and can share an external workspace", async () => {
  await using temp = await mkdtempDisposable(join(tmpdir(), "run-location-"));
  const previous = process.env.ONTOLOGY_AGENT_RUNS_DIR;
  try {
    delete process.env.ONTOLOGY_AGENT_RUNS_DIR;
    assert.equal(await runsRoot(), join(tmpdir(), "ontology-agent-runs"));

    process.env.ONTOLOGY_AGENT_RUNS_DIR = join(temp.path, "results");
    const external = await runsRoot();
    assert.equal(external, join(temp.path, "results"));
    assert.ok((await stat(external)).isDirectory());

    process.env.ONTOLOGY_AGENT_RUNS_DIR = "results";
    await assert.rejects(runsRoot, /绝对路径/);
  } finally {
    if (previous === undefined) delete process.env.ONTOLOGY_AGENT_RUNS_DIR;
    else process.env.ONTOLOGY_AGENT_RUNS_DIR = previous;
  }
});
