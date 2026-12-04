import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { vocabularyMatches } from "../src/grounding.ts";
import { comparisonClock } from "../src/time-grounding.ts";
import { buildInstructions } from "../src/turn/prompt.ts";

const catalog = [
  { apiName: "Asset", displayName: "设备", primaryKey: "code", titleProperty: "name", properties: [{ apiName: "code" }, { apiName: "name" }] },
  { apiName: "Zone", displayName: "区位", primaryKey: "id", titleProperty: "label", properties: [{ apiName: "id" }, { apiName: "label" }] },
];
const asOf = "2030-08-01T02:30:00Z";
const tz = "Asia/Shanghai";
const question = "选2，比较上午九点左右的设备。";
const candidates = [{ type: "Asset", key: "A1", title: "泵一" }, { type: "Asset", key: "A2", title: "泵二" }];
const memory = {
  stamp: JSON.stringify(["sample", 7, "scope-x", []]), asOf,
  entities: [{ type: "Zone", key: "Z1", title: "西库" }], candidates,
  lastQueryAt: asOf, lastQuestion: "请核对上一批", pendingQuestion: "哪一件已验收？",
};

for (const web of [false, true]) {
  const mode = web ? "web" : "cli";
  test(`the ${mode} turn matches its original prompt byte for byte`, async () => {
    const task = memory.pendingQuestion + "\n用户对这次澄清的回复：" + question;
    const chosen = candidates[1];
    const actual = buildInstructions({
      catalog, asOf, tz, web, clock: comparisonClock(task), vocabulary: vocabularyMatches(catalog, task),
      currentMemory: memory, prior: [...memory.entities, chosen], candidates, chosen,
    });
    const expected = await readFile(new URL(`./fixtures/prompt-${mode}.txt`, import.meta.url));
    assert.deepEqual(Buffer.from(actual, "utf8"), expected);
  });
}
