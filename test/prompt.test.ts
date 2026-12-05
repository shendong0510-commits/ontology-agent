import assert from "node:assert/strict";
import test from "node:test";
import { buildInstructions, catalogLayout, promptLayers } from "../src/turn/prompt.ts";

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
      catalog, asOf, tz, web, question: task, layout: catalogLayout(catalog),
      currentMemory: memory, prior: [...memory.entities, chosen], candidates, chosen,
    };
    const general = buildInstructions(input);
    assert.match(general, /填写 window/);
    assert.ok(general.includes(memory.pendingQuestion));
    assert.equal(general.includes("领域口径"), false);
    const guide = { text: "以登记时点为准。", scope: "LocalRead", scopeVersion: 6 };
    const layers = promptLayers({ ...input, guidance: guide });
    assert.match(layers[2], /范围 LocalRead，版本 6.*通用规则为准。\n以登记时点为准。/s);
    const next = promptLayers({ ...input, guidance: guide, question: "另一个问题", asOf: "2031-01-01T00:00:00Z", prior: [] });
    assert.deepEqual(layers.slice(0,3), next.slice(0,3));
    assert.notEqual(layers[3], next[3]);
    const resumed = promptLayers({ ...input, guidance: guide, conversationText: "过去的问答文字" });
    assert.deepEqual(resumed.slice(0,4), layers.slice(0,4));
    assert.match(resumed[4], /当前权限和业务时点重新查询事实。\n过去的问答文字/);
  });
}
