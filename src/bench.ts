import { spawnSync } from "node:child_process";
import { access, mkdir, mkdtemp, mkdtempDisposable, readdir, readFile, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { runsRoot } from "./run-directory.ts";

type Options = Record<"questions" | "model" | "python" | "evaluationDir", string>
  & { repeat: number; maxCost: number; output?: string; content?: string; platformDir?: string; live?: boolean; cli?: string };
type Question = { id: string; category?: string; scenario?: string; split: string; question: string; asOf?: string; timeZone?: string; followUps?: string[] };
type Attempt = {
  repeat: number; runDir: string; status: "passed" | "failed" | "stopped";
  turns?: { elapsedMs?: number; toolCalls: number }[];
  steps?: number; toolCalls?: number; mcpCalls?: number; estimatedCost?: number;
  invalidToolCalls?: number; mcpErrors?: number; totalTokens?: number; elapsedMs?: number; actualModel?: string;
  profile?: string; ontologyVersion?: number; effort?: string; asOf?: string;
  checks?: Grade["checks"];
  failures: { item: string; reason: string }[];
};
type AskMetrics = Awaited<ReturnType<typeof import("./agent.ts").ask>>;
type Metrics = Pick<AskMetrics, "steps" | "failure" | "failureKind"> & { model: string; outcome: string; mcpTimings: unknown[] };
type Grade = { passed: boolean; checks: { name: string; passed: boolean; detail: string }[] };
const amount = (value: number) => Number.isFinite(value) && value >= 0;
type ChildResult = { code: number | null; stdout: string; stderr?: string; signal?: string | null; error?: string };
async function invoke(exe: string, args: string[], capture?: boolean, input?: string, diagnostic = false): Promise<ChildResult> {
  const result = spawnSync(exe, args, { input, encoding: "utf8", maxBuffer: 4 * 1024 * 1024,
    env: diagnostic ? { ...process.env, ONTOLOGY_BENCH_DIAGNOSTICS: "1" } : process.env,
    stdio: [input ? "pipe" : "ignore", capture ? "pipe" : "ignore", diagnostic ? "pipe" : "inherit"] });
  return { code: result.status, stdout: result.stdout ?? "", stderr: result.stderr ?? "", signal: result.signal,
    error: result.error?.message };
}

function redactDiagnostic(message: string) {
  for (const [name, value] of Object.entries(process.env)) {
    if (value && /(?:_API_KEY|_TOKEN|_GATEWAY_KEY)$/i.test(name)) message = message.replaceAll(value, "[已隐藏]");
  }
  return message;
}

type Trace = Pick<Metrics, "steps" | "outcome" | "failure" | "failureKind"> & {
  requestedModel: string; model: string; responseModel?: string; question: string; asOf: string; zone: string; turn?: number; elapsedMs?: number;
  profile: string; version: number; effort: string; stamp: string; calls: { error?: string }[];
};
async function liveRun(run: typeof invoke, cli: string, question: Question, model: string, dir: string) {
  const prompts = [question.question, ...(question.followUps ?? [])];
  const chat = prompts.length > 1;
  const child = await run(process.execPath, [cli, "--model", model, "--as-of", question.asOf!, "--time-zone", question.timeZone!,
    "--run-dir", dir, "--", ...(chat ? ["chat"] : ["ask", prompts[0]])], false, chat ? [...prompts, "/exit", ""].join("\n") : undefined, true);
  const { code } = child;
  const logFile = dir + ".stderr.log";
  const exit = child.signal ? "signal=" + child.signal : "exit=" + (code ?? "unknown");
  await writeFile(logFile, redactDiagnostic([child.stderr, child.error, exit].filter(Boolean).join("\n")) + "\n", "utf8");
  if (child.error || (code !== 0 && code !== 1)) throw new Error(`问答进程异常退出（${exit}），详见 ${logFile}。`);
  // An early CLI exit can leave the run directory absent or empty.
  await mkdir(dir, { recursive: true });
  const answers = (await readdir(dir, { withFileTypes: true })).filter(d => d.isDirectory() && d.name.startsWith("answer-"));
  const traces: { path: string; trace: Trace }[] = [];
  for (const answer of answers) {
    const path = join(dir, answer.name);
    let trace: Trace;
    try { trace = JSON.parse(await readFile(join(path, "trace.json"), "utf8")); }
    catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") continue;
      throw error;
    }
    traces.push({ path, trace });
  }
  if (traces.length !== prompts.length) throw new Error(`问答进程留下 ${traces.length}/${prompts.length} 份答卷记录（${exit}），详见 ${logFile}。`);
  traces.sort((a, b) => (a.trace.turn ?? 1) - (b.trace.turn ?? 1));
  if (traces.some(({ trace: t }, i) =>
    (chat && t.turn !== i + 1) || t.question !== prompts[i] || t.requestedModel !== model || t.zone !== question.timeZone ||
    Date.parse(t.asOf) !== Date.parse(question.asOf!) || t.stamp !== traces[0].trace.stamp || t.model !== traces[0].trace.model ||
    (t.responseModel ?? t.model) !== (traces[0].trace.responseModel ?? traces[0].trace.model) ||
    !Array.isArray(t.calls))) throw new Error("问答记录与题目、业务时点或会话范围不一致。");
  const { trace: last, path } = traces.at(-1)!;
  const failed = traces.find(({ trace: t }) => t.outcome === "unverified")?.trace;
  const calls = traces.flatMap(({ trace }) => trace.calls);
  const turns = traces.map(({ trace }) => ({
    elapsedMs: trace.elapsedMs,
    toolCalls: trace.steps.reduce((sum, step) => sum + step.tools.length, 0),
  }));
  const metrics: Metrics = { ...last, ...(failed ?? {}), model, steps: traces.flatMap(({ trace }) => trace.steps), mcpTimings: calls };
  return { code, metrics, turns, actualModel: last.responseModel ?? last.model, profile: last.profile, ontologyVersion: last.version,
    effort: last.effort, asOf: last.asOf, mcpErrors: calls.filter(c => c.error).length,
    files: [join(path, "trace.json"), join(path, "answer.txt")] };
}
export async function runBenchmark(options: Options, run = invoke) {
  const { model, maxCost, repeat, content, platformDir } = options;
  if (!model.startsWith("fake/") && maxCost === 0) throw new Error("真实模型需要正数费用上限。");
  if (!Number.isSafeInteger(repeat) || repeat < 1 || !amount(maxCost)) throw new Error("重复次数或费用上限无效。");
  const questions: Question[] = JSON.parse(await readFile(join(options.questions, "questions.json"), "utf8"));
  if (!Array.isArray(questions) || !questions.length || questions.some(q => typeof q.id !== "string" || !q.id.trim() || /[\\/:]/.test(q.id))
    || new Set(questions.map(q => q.id.toLowerCase())).size !== questions.length) throw new Error("请检查题号。");
  if (options.live) {
    for (const q of questions) {
      if (!q.asOf || !/(Z|[+-]\d\d:\d\d)$/.test(q.asOf) || !Number.isFinite(Date.parse(q.asOf)) || !q.timeZone ||
          ![q.question, ...(q.followUps ?? [])].every(p => typeof p === "string" && p.trim() && p.trim() !== "/exit" && !/[\r\n]/.test(p)))
        throw new Error("真实入口题单需要有效的问句、asOf 和 timeZone。");
      new Intl.DateTimeFormat("en", { timeZone: q.timeZone });
    }
  } else if (!content || !platformDir || questions.some(q => !q.scenario)) throw new Error("作业模式需要场景、作业目录和平台目录。");
  const output = options.output ? resolve(options.output) : await mkdtemp(join(await runsRoot(), "bench-"));
  if (options.output) await mkdir(output);
  await using grading = await mkdtempDisposable(join(tmpdir(), "ontology-agent-grading-"));
  const oracle = join(grading.path, "oracle.json");
  const bank = ["--questions", options.questions];
  const python = (script: string, args: string[], capture = false) =>
    run(options.python, ["-X", "utf8", "-B", join(options.evaluationDir, script), ...args], capture);
  const results = questions.map(question => ({ question, attempts: [] as Attempt[] }));
  let active: Attempt | undefined;
  let estimatedCost = 0, worst = 0;
  let stage = "setup";
  let stopDetail: string | undefined;
  try {
    await access(join(options.evaluationDir, "grader.py"));
    if ((await python("oracle.py", [...bank, "--output", oracle])).code !== 0) throw new Error("标准答案准备失败。");
    for (const { question, attempts } of results) {
      for (let repetition = 1; repetition <= repeat; repetition++) {
        active = undefined;
        stage = "budget";
        if (estimatedCost + 2 * worst > maxCost) throw new Error("剩余额度不足最高单遍费用的两倍。");
        const runDir = join(output, question.id + "-" + repetition);
        active = { repeat: repetition, runDir, status: "stopped", failures: [] };
        attempts.push(active);
        stage = "infrastructure";
        const start = performance.now();
        const cli = options.cli ?? fileURLToPath(new URL("./cli.ts", import.meta.url));
        const live = options.live ? await liveRun(run, cli, question, model, runDir) : undefined;
        const { code } = live ?? await python("scenarios.py", [
          question.scenario!, "--platform-dir", platformDir!, ...bank, "--", process.execPath, cli,
          "--model", model, "--content", content!, "--run-dir", runDir, "--", "ask", question.question,
        ]);
        active.elapsedMs = Math.round(performance.now() - start);
        if (code !== 0 && code !== 1) throw new Error("场景或问答进程异常退出。");
        stage = "missing-metrics";
        const metrics: Metrics = live?.metrics ?? JSON.parse(await readFile(join(runDir, "metrics.json"), "utf8"));
        const costs = metrics.steps.map(step => step.usage.cost.total);
        const cost = costs.reduce((sum, value) => sum + value, 0);
        if (metrics.model !== model || !costs.length || !costs.every(amount) || !amount(estimatedCost + cost)
          || !Array.isArray(metrics.mcpTimings) || metrics.steps.some(step => !Array.isArray(step.tools)))
          throw new Error("费用或步数记录无效。");
        Object.assign(active, { steps: costs.length, mcpCalls: metrics.mcpTimings.length, estimatedCost: cost,
          toolCalls: metrics.steps.reduce((sum, step) => sum + step.tools.length, 0) });
        if (live) {
          const tokens = metrics.steps.map(step => step.usage.totalTokens);
          if (!tokens.every(n => Number.isSafeInteger(n) && n >= 0)) throw new Error("问答记录缺少有效的 token 用量。");
          Object.assign(active, { turns: live.turns, actualModel: live.actualModel, mcpErrors: live.mcpErrors, profile: live.profile,
            ontologyVersion: live.ontologyVersion, effort: live.effort, asOf: live.asOf,
            invalidToolCalls: metrics.steps.flatMap(step => step.tools).filter(t => t.isError).length,
            totalTokens: tokens.reduce((sum, n) => sum + n, 0) });
        }
        estimatedCost += cost;
        worst = Math.max(worst, cost);
        stage = estimatedCost > maxCost ? "budget" : "infrastructure";
        if (stage === "budget") throw new Error("记录的费用超出上限。");
        if (metrics.failureKind === "infrastructure" || metrics.failureKind === "model") throw new Error(metrics.failure ?? "平台或模型连接失败。");
        if (!(code === 0 ? ["verified", ...(live ? ["clarification", "conversation"] : [])] : ["unverified"]).includes(metrics.outcome))
          throw new Error("问答退出码和运行记录不一致。");
        if (code === 1) {
          active.status = "failed";
          active.failures.push({ item: metrics.failureKind ?? "unverified", reason: metrics.failure ?? "答卷未通过核对。" });
          continue;
        }
        stage = "grading";
        const files = live?.files ?? [join(runDir, "answer.json"), join(runDir, "calls.json")];
        const result = await python("grader.py", [question.id, ...files, ...bank, "--oracle", oracle], true);
        const grade: Grade = JSON.parse(result.stdout);
        if (result.code !== (grade.passed ? 0 : 1) || !Array.isArray(grade.checks)) throw new Error("判分内容和退出码不一致。");
        active.checks = grade.checks;
        active.failures = grade.checks.filter(check => !check.passed).map(({ name, detail }) => ({ item: name, reason: detail }));
        active.status = grade.passed ? "passed" : "failed";
      }
    }
  } catch (error) {
    stopDetail = error instanceof Error ? error.message : "评测失败。";
    active?.failures.push({ item: stage, reason: stopDetail });
  }
  const scored = results.map(({ question, attempts }) => ({
    id: question.id, category: question.category ?? "未分类", attempts, passed: attempts.length === repeat && attempts.every(item => item.status === "passed"),
  }));
  const report = {
    outcome: stopDetail === undefined ? "completed" : "stopped", stopReason: stopDetail === undefined ? null : stage, stopDetail,
    ablations: (process.env.ONTOLOGY_AGENT_ABLATE ?? "").split(",").map(s => s.trim()).filter(s => s === "prefetch"),
    mode: options.live ? "live" : "content", model, split: questions[0].split, repeat, maxCost, estimatedCost, passedQuestions: scored.filter(result => result.passed).length, questions: scored,
  };
  const reportFile = join(output, "report.json");
  await writeFile(reportFile, JSON.stringify(report, null, 2) + "\n", "utf8");
  const all = scored.flatMap(q => q.attempts);
  const timings = all.flatMap(a => a.elapsedMs === undefined ? [] : [a.elapsedMs]).sort((a, b) => a - b);
  const timed = (p: number) => timings.length ? timings[Math.ceil(timings.length * p) - 1] + " ms" : "未测量";
  const counted = all.filter(a => a.toolCalls !== undefined);
  const lines = ["# Agent 问答评测", "", `题集 ${report.split}，模型 ${model}，通过 ${report.passedQuestions}/${scored.length} 题。`,
    "", "| 题型 | 通过 / 总数 |", "| --- | ---: |"];
  for (const category of new Set(scored.map(q => q.category))) {
    const group = scored.filter(q => q.category === category);
    lines.push(`| ${category} | ${group.filter(q => q.passed).length}/${group.length} |`);
  }
  lines.push("", "| 评分项 | 通过 / 已判分轮次 |", "| --- | ---: |");
  const checks = all.flatMap(a => a.checks ?? []);
  for (const name of new Set(checks.map(c => c.name))) {
    const group = checks.filter(c => c.name === name);
    lines.push(`| ${name} | ${group.filter(c => c.passed).length}/${group.length} |`);
  }
  lines.push("", `平均工具调用次数 ${counted.length ? (counted.reduce((n, a) => n + a.toolCalls!, 0) / counted.length).toFixed(2) : "未测量"}。`,
    `端到端耗时 p50 ${timed(.50)}，p95 ${timed(.95)}。已记录的估算费用为 ${estimatedCost} 美元。`,
    options.live ? `预检索${report.ablations.includes("prefetch") ? "关闭" : "开启"}。离线篡改和调用轨迹见同一题集的 tamper 报告。` : "固定作业按其自身工具契约运行。");
  if (stopDetail) lines.push("", "停止原因：" + stopDetail);
  await writeFile(join(output, "report.md"), lines.join("\n") + "\n", "utf8");
  return { report, reportFile };
}
if (import.meta.main) try {
  const str = { type: "string" } as const;
  const { values } = parseArgs({ options: { questions: str, repeat: str, model: str, content: str, "platform-dir": str,
    "max-cost": str, python: str, "evaluation-dir": str, output: str, cli: str, live: { type: "boolean" } } });
  const { questions, repeat, model, content, "platform-dir": platform, "max-cost": cost } = values;
  if (!questions || !repeat || !model || !cost || !/^\d+(\.\d+)?$/.test(cost) ||
    (values.live ? !values["evaluation-dir"] || !values.python || content : !content || !platform))
    throw new Error("需要 --questions --repeat --model --max-cost。真实入口加 --live --evaluation-dir --python，作业模式加 --content --platform-dir。");
  const python = process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python";
  const { report, reportFile } = await runBenchmark({
    questions: resolve(questions), repeat: Number(repeat), model, live: !!values.live, cli: values.cli && resolve(values.cli),
    content: content && resolve(content), platformDir: platform && resolve(platform), maxCost: Number(cost),
    python: resolve(values.python ?? join(platform!, python)), evaluationDir: resolve(values["evaluation-dir"] ?? join(content!, "evaluation")),
    output: values.output,
  });
  console.log(JSON.stringify({ reportFile, outcome: report.outcome, stopReason: report.stopReason }));
  if (report.stopReason || (values.live && report.passedQuestions !== report.questions.length)) process.exitCode = 1;
} catch (error) {
  console.error(error instanceof Error ? error.message : "批测启动失败。");
  process.exitCode = 1;
}
