import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createServer } from "node:http";
import { once } from "node:events";
import test from "node:test";
import { ask } from "../src/agent.ts";
import { selectModel } from "../src/model.ts";
import type { ThinkingLevel } from "@earendil-works/pi-agent-core";

function inspect(args: string[], configured?: string) {
  const env = { ...process.env };
  delete env.DEEPSEEK_API_KEY;
  delete env.ONTOLOGY_CONSUMER_TOKEN;
  delete env.ONTOLOGY_AGENT_MODEL;
  if (configured) env.ONTOLOGY_AGENT_MODEL = configured;
  return spawnSync(process.execPath, ["src/cli.ts", "models", ...args], { encoding: "utf8", env });
}

test("model discovery works offline and reports the registry ID for the default alias", () => {
  const result = inspect([]);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /当前配置 deepseek\/deepseek-v4-flash/);
  assert.match(result.stdout, /实际模型 deepseek\/deepseek-flash/);
  assert.match(result.stdout, /deepseek\/deepseek-v4-pro/);
});

test("an explicit model overrides the environment and an unknown ID fails locally", () => {
  const configured = inspect([], "deepseek/deepseek-v4-pro");
  assert.equal(configured.status, 0, configured.stderr);
  assert.match(configured.stdout, /实际模型 deepseek\/deepseek-v4-pro/);
  const explicit = inspect(["--model", "deepseek/deepseek-flash"], "deepseek/unknown");
  assert.equal(explicit.status, 0, explicit.stderr);
  assert.match(explicit.stdout, /实际模型 deepseek\/deepseek-flash/);
  assert.notEqual(inspect(["--model", "deepseek/unknown"]).status, 0);
});

test("inspecting a fake provider never loads its script", () => {
  const result = inspect([], "fake/script-that-does-not-exist.mjs");
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /本地脚本模型/);
});

test("the adapter sends the selected reasoning level in the provider's wire format", async t => {
  for (const [key, value] of Object.entries({
    DEEPSEEK_API_KEY: "local-fixture", ONTOLOGY_AGENT_GATEWAY_KEY: "local-fixture",
    ONTOLOGY_AGENT_GATEWAY_URL: "http://localhost:8080/v1",
  })) {
    const before = process.env[key];
    process.env[key] = value;
    t.after(() => { if (before === undefined) delete process.env[key]; else process.env[key] = before; });
  }
  const cases: [string, ThinkingLevel[]][] = [
    ["deepseek/deepseek-flash", ["off", "low", "high", "max"]],
    ["deepseek/deepseek-v4-pro", ["off", "low", "high", "max"]],
    ["openaiCompatible/custom", ["off", "medium", "xhigh", "max"]],
  ];
  for (const [spec, levels] of cases) for (const level of levels) {
    const { model, streamFn } = await selectModel(spec, level);
    const bodies: Record<string, unknown>[] = [];
    const reply: typeof fetch = async (url, init) => {
      bodies.push(await new Request(url, init).json() as Record<string, unknown>);
      const delta = { role: "assistant", tool_calls: [{ index: 0, id: "call_test", type: "function",
        function: { name: "submit_answer", arguments: "{}" } }] };
      const chunk = { id: "test", object: "chat.completion.chunk", model: model.id, choices: [{ index: 0, delta, finish_reason: "tool_calls" }] };
      return new Response("data: " + JSON.stringify(chunk) + "\n\ndata: [DONE]\n\n", { headers: { "Content-Type": "text/event-stream" } });
    };
    const answer = await ask({ model, streamFn: (m, context, opts) => streamFn(m, context, { ...opts, fetch: reply }),
      thinkingLevel: level, calls: [], asOf: "2030-01-01T00:00:00Z", tools: [], question: "Check.", instructions: "",
      answerSchema: { type: "object", properties: {} }, verify: () => [] });
    assert.deepEqual(answer.answer, {});
    assert.equal(bodies.length, 1);
    const deepseek = model.provider === "deepseek";
    assert.deepEqual(bodies[0].thinking, deepseek ? { type: level === "off" ? "disabled" : "enabled" } : undefined);
    assert.equal(bodies[0].reasoning_effort, level === "off" ? (deepseek ? undefined : "none") : level, spec + "/" + level);
  }
});

test("a compatible gateway receives the selected model and key and streams a tool call back to Pi", async t => {
  const requests: { url?: string; auth?: string; model: string; tools: string[] }[] = [];
  const gateway = createServer(async (req, res) => {
    let input = "";
    for await (const chunk of req) input += chunk;
    const body = JSON.parse(input);
    requests.push({ url: req.url, auth: req.headers.authorization, model: body.model,
      tools: body.tools.map((tool: { function: { name: string } }) => tool.function.name) });
    res.writeHead(200, { "content-type": "text/event-stream" });
    for (const [delta, reason] of [
      [{ role: "assistant", tool_calls: [{ index: 0, id: "call_test", type: "function", function: { name: "submit_answer", arguments: "{}" } }] }, null],
      [{}, "tool_calls"],
    ]) res.write("data: " + JSON.stringify({ id: "chat-test", object: "chat.completion.chunk", model: "team/model-b-2026",
      choices: [{ index: 0, delta, finish_reason: reason }] }) + "\n\n");
    res.end("data: [DONE]\n\n");
  });
  gateway.listen(0, "127.0.0.1");
  await once(gateway, "listening");
  const address = gateway.address();
  assert.ok(address && typeof address !== "string");
  const before = { url: process.env.ONTOLOGY_AGENT_GATEWAY_URL, key: process.env.ONTOLOGY_AGENT_GATEWAY_KEY };
  t.after(async () => {
    if (before.url === undefined) delete process.env.ONTOLOGY_AGENT_GATEWAY_URL;
    else process.env.ONTOLOGY_AGENT_GATEWAY_URL = before.url;
    if (before.key === undefined) delete process.env.ONTOLOGY_AGENT_GATEWAY_KEY;
    else process.env.ONTOLOGY_AGENT_GATEWAY_KEY = before.key;
    await new Promise<void>(done => gateway.close(() => done()));
  });
  process.env.ONTOLOGY_AGENT_GATEWAY_URL = `http://127.0.0.1:${address.port}/v1`;
  process.env.ONTOLOGY_AGENT_GATEWAY_KEY = "local-gateway-test";
  const selected = await selectModel("openaiCompatible/team/model-b");
  const result = await ask({ ...selected, calls: [], asOf: "2030-01-01T00:00:00Z", tools: [],
    question: "Run the protocol check.", instructions: "", answerSchema: { type: "object", properties: {} }, verify: () => [] });
  assert.deepEqual(result.answer, {});
  assert.equal(result.responseModel, "team/model-b-2026");
  assert.deepEqual(requests, [{ url: "/v1/chat/completions", auth: "Bearer local-gateway-test",
    model: "team/model-b", tools: ["submit_answer"] }]);
});
