import assert from "node:assert/strict";
import test from "node:test";
import { vocabularyMatches } from "../src/grounding.ts";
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
  test(`the ${mode} turn includes the authorized guidance after its common rules`, async () => {
    const task = memory.pendingQuestion + "\n用户对这次澄清的回复：" + question;
    const chosen = candidates[1];
    const input = {
      catalog, asOf, tz, web, vocabulary: vocabularyMatches(catalog, task),
      currentMemory: memory, prior: [...memory.entities, chosen], candidates, chosen,
    };
    const general = buildInstructions(input);
    assert.match(general, /填写 window/);
    assert.ok(general.includes(memory.pendingQuestion));
    assert.equal(general.includes("领域口径"), false);
    const guide = { text: "以登记时点为准。", scope: "LocalRead", scopeVersion: 6 };
    assert.equal(buildInstructions({ ...input, guidance: guide }),
      general + "\n\n以下是平台为当前消费范围发布的领域口径（范围 LocalRead，版本 6）。与上面的通用规则冲突时，以通用规则为准。\n" + guide.text);
  });
}
