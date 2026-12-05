import { mkdir, mkdtemp, readFile, realpath, writeFile } from "node:fs/promises";
import { isAbsolute, join, relative, resolve, sep } from "node:path";
import { parseArgs } from "node:util";
import { pathToFileURL } from "node:url";
import { ask, type AnswerRenderer } from "./agent.ts";
import { configuredModel, installedModels, selectModel } from "./model.ts";
import { openOntology, type DataTime } from "./ontology.ts";
import { createFinder, type LocationSpec } from "./locate.ts";
import { runLiveCli } from "./live.ts";
import { runsRoot } from "./run-directory.ts";
import { withAgentTrace } from "./tracing.ts";

interface Content {
  tools: string[];
  answerSchema: string;
  instructions: string;
  renderer?: string;
  dataTime: DataTime;
  timeZone?: string;
  defaultUnit?: string;
  location?: LocationSpec;
}

async function loadRenderer(contentDir: string, name?: string): Promise<AnswerRenderer | undefined> {
  if (name === undefined) return;
  if (typeof name !== "string" || !name.trim() || isAbsolute(name)) {
    throw new Error("renderer 必须是作业目录内的相对文件路径。");
  }
  const file = await realpath(resolve(contentDir, name));
  const pathFromContent = relative(await realpath(contentDir), file);
  if (!pathFromContent || pathFromContent === ".." || pathFromContent.startsWith(`..${sep}`) || isAbsolute(pathFromContent)) {
    throw new Error("renderer 必须位于作业目录内。");
  }
  const { default: render } = await import(pathToFileURL(file).href);
  if (typeof render !== "function") throw new Error("renderer 应默认导出一个函数。");
  return render;
}

async function main() {
  const { values, positionals } = parseArgs({
    allowPositionals: true,
    options: { help: { type: "boolean", short: "h" }, content: { type: "string" }, model: { type: "string" }, "run-dir": { type: "string" },
      "as-of": { type: "string" }, "time-zone": { type: "string" } },
  });
  if (values.help) {
    console.log([
      "node src/cli.ts models [--model 提供方/模型]",
      "node src/cli.ts ask 问题 [--model 提供方/模型] [--as-of 时点] [--time-zone 时区]",
      "node src/cli.ts chat [--model 提供方/模型] [--as-of 时点] [--time-zone 时区]",
      "node src/cli.ts ask 问题 --content 作业目录 --model 提供方/模型",
      "node src/cli.ts locate 抽词JSON --content 作业目录",
    ].join("\n"));
    return;
  }
  const [command, question] = positionals;
  if (command === "models") {
    if (positionals.length !== 1 || Object.keys(values).some(key => key !== "model")) {
      throw new Error("models 只接受可选参数 --model。");
    }
    const requested = configuredModel(values.model);
    const available = installedModels();
    console.log(available.map(model => `${model.id}\t${model.name}`).join("\n"));
    if (requested.startsWith("fake/") && requested.length > "fake/".length) {
      console.log("当前配置为本地脚本模型。");
      return;
    }
    const { model } = await selectModel(requested);
    console.log(`当前配置 ${requested}\n实际模型 ${model.provider}/${model.id}\n服务地址 ${model.baseUrl}`);
    return;
  }
  if (!values.content && (command === "ask" || command === "chat")) {
    if (positionals.length !== (command === "chat" ? 1 : 2)) throw new Error("ask 需要一条问题，chat 进入多轮问答。");
    await runLiveCli(command, question, values);
    return;
  }
  if (!question?.trim() || positionals.length !== 2 || !values.content || !["ask", "locate"].includes(command)) {
    throw new Error('用法：node src/cli.ts <ask 问句|locate 抽词JSON> --content <作业目录>。ask 需加 --model。');
  }
  const requestedRunDir = values["run-dir"];
  if (requestedRunDir !== undefined && !isAbsolute(requestedRunDir)) {
    throw new Error("--run-dir 必须是尚未创建的绝对路径。");
  }

  const dir = resolve(values.content);
  const locating = command === "locate";
  const run = () => runContent(dir, question, locating, values.model, requestedRunDir);
  return locating ? run() : withAgentTrace(run);
}

async function runContent(dir: string, question: string, locating: boolean, modelSpec?: string, requestedRunDir?: string) {
  const content: Content = JSON.parse(await readFile(join(dir, "agent.json"), "utf8"));
  if (locating && !content.location) throw new Error("作业目录缺少 location 配置。");
  if (!locating && !modelSpec) throw new Error("ask 缺少 --model。");
  const preparation = !locating && modelSpec ? await Promise.all([
    readFile(resolve(dir, content.instructions), "utf8"),
    readFile(resolve(dir, content.answerSchema), "utf8"),
    selectModel(modelSpec),
    loadRenderer(dir, content.renderer),
  ]) : undefined;
  const mcpTimings: { call: string; elapsedMs: number }[] = [];
  let infrastructureFailure: string | undefined;
  const mcp = await openOntology(locating ? [] : content.tools, content.dataTime, locating ? undefined : (call, timing, summary) => {
    const elapsedMs = Math.round(timing.elapsedMs);
    mcpTimings.push({ call: call.id, elapsedMs });
    if (timing.fatal) infrastructureFailure ??= timing.error ?? "MCP 连接失败。";
    console.log(`${call.id} ${call.tool} ${JSON.stringify(call.arguments)} → ${summary} (${elapsedMs} ms)`);
  });
  try {
    const finder = content.location && await createFinder(mcp, content.location);
    if (!preparation) {
      console.log(mcp.redact(JSON.stringify(await finder!.find(JSON.parse(question)))));
      return;
    }
    const [instructions, schemaText, selection, renderer] = preparation;
    const run = requestedRunDir ?? await mkdtemp(join(await runsRoot(), "job-"));
    if (requestedRunDir) await mkdir(run);
    const { answer, message, failure, failureKind, ...metrics } = await ask({
      question,
      instructions: instructions.trim(),
      answerSchema: JSON.parse(schemaText),
      asOf: mcp.asOf,
      timeZone: content.timeZone,
      defaultUnit: content.defaultUnit,
      tools: finder ? [finder.tool, ...mcp.tools.filter(t => t.name !== finder.tool.name)] : mcp.tools,
      calls: mcp.calls,
      renderer,
      stopRequested: () => infrastructureFailure,
      ...selection,
      onTool: (tool, summary) => console.log(`${tool} → ${mcp.redact(summary).replace(/\s+/g, " ").slice(0, 400)}`),
    });
    const save = (name: string, data: unknown) => writeFile(
      join(run, name), mcp.redact(JSON.stringify(data, null, 2)) + "\n", "utf8",
    );
    await save("calls.json", { calls: mcp.calls });
    if (answer) {
      await save("answer.json", answer);
      if (message !== undefined) {
        await writeFile(join(run, "message.txt"), mcp.redact(message) + "\n", "utf8");
      }
    }
    await save("metrics.json", {
      model: modelSpec,
      outcome: answer ? "verified" : "unverified",
      ...(failure ? { failure, failureKind } : {}),
      mcpTimings,
      ...metrics,
    });
    if (!answer) process.exitCode = 1;
    console.log(answer ? mcp.redact(message ?? JSON.stringify(answer, null, 2)) : `未能核实答案。${failure}`);
    console.log(`记录目录：${run}`);
  } finally {
    await mcp.close();
  }
}

await main().catch((error: unknown) => {
  const message = error instanceof Error ? error.message : "运行出错。";
  const token = process.env.ONTOLOGY_CONSUMER_TOKEN;
  console.error(token ? message.replaceAll(token, "[已隐藏]") : message);
  process.exitCode = 1;
});
