import { spawnSync } from "node:child_process";
import assert from "node:assert/strict";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import { test, type TestContext } from "node:test";
import { runBenchmark } from "../src/bench.ts";

async function fixture(t: TestContext) {
  const root = await mkdtemp(join(tmpdir(), "ontology-bench-test-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const questions = [
    { id: "A01", scenario: "S01", split: "development", question: "- 试制件够不够？" },
    { id: "A02", scenario: "S02", split: "development", question: "车来得及吗？" },
  ];
  await writeFile(join(root, "questions.json"), JSON.stringify(questions));
  await Promise.all(["oracle.py", "scenarios.py", "grader.py", "agent.json"].map(file => writeFile(join(root, file), "")));
  const options = {
    questions: root, repeat: 2, model: "fake/sample.mjs", content: root, platformDir: root,
    maxCost: 0, python: process.execPath, evaluationDir: root, output: join(root, "report"),
  };
  const invocations: string[] = [];
  const passed = { code: 0, stdout: '{"passed":true,"checks":[{"name":"demand","passed":true,"detail":""}]}' };
  const failed = { code: 1, stdout: '{"passed":false,"checks":[{"name":"demand","passed":false,"detail":"需求不对"}]}' };
  const metrics = (cost: unknown = 0, failureKind?: "infrastructure" | "unverified" | "model") => ({
    model: options.model,
    outcome: failureKind ? "unverified" : "verified",
    failureKind,
    failure: failureKind === "infrastructure" ? "MCP HTTP 401" : undefined,
    steps: [{ tools: [{ tool: "get_object" }, { tool: "submit_answer" }], usage: { cost: { total: cost } } }],
    mcpTimings: [{ call: "c1" }, { call: "c2" }],
  });
  const run = (select: (id: string) => unknown = () => metrics(), grade = (_id: string) => passed) =>
    async (_exe: string, args: string[], capture?: boolean) => {
      const script = basename(args[3]);
      const questionsIndex = args.indexOf("--questions");
      assert.equal(args[questionsIndex + 1], options.questions);
      if (script === "oracle.py") {
        invocations.push("oracle");
        await writeFile(args[args.indexOf("--output") + 1], '{"A01":{},"A02":{}}');
        return { code: 0, stdout: "" };
      }
      if (script === "scenarios.py") {
        const dir = args[args.indexOf("--run-dir") + 1];
        invocations.push(basename(dir));
        assert.equal(args[args.indexOf("--model") + 1], options.model);
        assert.deepEqual(args.slice(-3), ["--", "ask", questions.find(question => question.scenario === args[4])?.question]);
        const data = select(basename(dir));
        if (data !== undefined) {
          await mkdir(dir);
          await writeFile(join(dir, "metrics.json"), JSON.stringify(data));
        }
        return { code: (data as { outcome?: string })?.outcome === "verified" ? 0 : 1, stdout: "" };
      }
      assert.equal(script, "grader.py");
      assert.equal(capture, true);
      const dir = basename(join(args[5], ".."));
      invocations.push(`grade:${dir}`);
      return grade(dir);
    };
  return { options, run, invocations, metrics, passed, failed };
}

test("runs repeats serially with separate CLI records and continues after a wrong answer", async t => {
  const { options, run, invocations, metrics, passed, failed } = await fixture(t);
  const { report, reportFile } = await runBenchmark(options, run(
    id => id === "A02-1" ? metrics(0, "unverified") : metrics(),
    id => id === "A01-1" ? failed : passed,
  ));
  assert.deepEqual(invocations, ["oracle", "A01-1", "grade:A01-1", "A01-2", "grade:A01-2", "A02-1", "A02-2", "grade:A02-2"]);
  assert.equal(report.stopReason, null);
  assert.equal(report.estimatedCost, 0);
  assert.equal(report.passedQuestions, 0);
  assert.deepEqual(report.questions[0].attempts[0].failures, [{ item: "demand", reason: "需求不对" }]);
  assert.equal(report.questions[1].attempts[0].status, "failed");
  assert.equal(report.questions[1].attempts[1].status, "passed");
  assert.equal(report.questions[1].attempts[1].toolCalls, 2);
  assert.equal(report.questions[1].attempts[1].mcpCalls, 2);
  assert.equal(report.questions[1].attempts[1].steps, 1);
  assert.equal(JSON.parse(await readFile(reportFile, "utf8")).outcome, "completed");
});

test("live benchmarks run the normal CLI, grade the final reply and charge every conversation turn", async t => {
  const { options, passed } = await fixture(t);
  const asOf = "2030-01-01T14:00:00+08:00", zone = "Asia/Shanghai";
  const question = "先定位这批物料", followUp = "它在哪一站延误？";
  await writeFile(join(options.questions, "questions.json"), JSON.stringify([{ id: "one", split: "holdout", asOf, timeZone: zone, question, followUps: [followUp] }]));
  let graded = false;
  const { report } = await runBenchmark({ ...options, live: true, repeat: 1, cli: "normal-cli.ts" }, async (_exe, args, capture, input) => {
    if (args[0] === "normal-cli.ts") {
      assert.deepEqual(args.slice(-2), ["--", "chat"]);
      assert.equal(args.includes("--content"), false);
      assert.equal(input, [question, followUp, "/exit", ""].join("\n"));
      const dir = args[args.indexOf("--run-dir") + 1];
      for (const [i, prompt] of [question, followUp].entries()) {
        const path = join(dir, i ? "answer-a" : "answer-z");
        await mkdir(path, { recursive: true });
        await writeFile(join(path, "trace.json"), JSON.stringify({ turn: i + 1, elapsedMs: 90 + i, question: prompt, zone, asOf, stamp: "v1",
          calls: [{}], model: "sample", responseModel: "sample-version", requestedModel: options.model, outcome: "verified", steps: [
            { tools: [{ tool: "find", isError: i === 0 }], usage: { cost: { total: 0 }, totalTokens: 7 } },
          ] }));
        await writeFile(join(path, "answer.txt"), prompt);
      }
      return { code: 0, stdout: "" };
    }
    if (basename(args[3]) === "oracle.py") return { code: 0, stdout: "" };
    assert.equal(basename(args[3]), "grader.py");
    assert.equal(capture, true);
    assert.equal(await readFile(args[6], "utf8"), followUp);
    assert.equal(basename(args[5]), "trace.json");
    graded = true;
    return passed;
  });
  assert.ok(graded);
  assert.equal(report.passedQuestions, 1);
  const [attempt] = report.questions[0].attempts;
  assert.equal(attempt.totalTokens, 14);
  assert.equal(attempt.steps, 2);
  assert.equal(attempt.mcpCalls, 2);
  assert.equal(attempt.invalidToolCalls, 1);
  assert.equal(attempt.actualModel, "sample-version");
  assert.deepEqual(attempt.turns, [{ elapsedMs: 90, toolCalls: 1 }, { elapsedMs: 91, toolCalls: 1 }]);
});

test("a child that exits before writing a trace keeps its stderr and reports the missing turn", async t => {
  const { options } = await fixture(t);
  const asOf = "2030-01-01T14:00:00Z";
  await writeFile(join(options.questions, "questions.json"), JSON.stringify([
    { id: "one", split: "development", question: "到货了吗？", timeZone: "UTC", asOf },
  ]));
  const cli = join(options.questions, "fail.mjs");
  await writeFile(cli, 'console.error("synthetic failure", process.env.BENCH_TEST_API_KEY); process.exitCode = 1;');
  const old = process.env.BENCH_TEST_API_KEY;
  process.env.BENCH_TEST_API_KEY = "synthetic-bench-secret";
  t.after(() => {
    if (old === undefined) delete process.env.BENCH_TEST_API_KEY;
    else process.env.BENCH_TEST_API_KEY = old;
  });
  const { report } = await runBenchmark({ ...options, live: true, repeat: 1, cli }, async (exe, args) => {
    if (args[0] !== cli) return { code: 0, stdout: "" };
    const child = spawnSync(exe, args, { encoding: "utf8" });
    return { code: child.status, stdout: child.stdout, stderr: child.stderr };
  });
  assert.equal(report.stopReason, "infrastructure");
  assert.ok(report.stopDetail?.includes("0/1 份答卷记录（exit=1）"));
  const log = await readFile(join(options.output, "one-1.stderr.log"), "utf8");
  assert.ok(log.includes("synthetic failure [已隐藏]"));
  assert.match(log, /exit=1/);
});

test("cost gate stops before another attempt and retains completed results", async t => {
  const { options, run, invocations, metrics } = await fixture(t);
  const { report } = await runBenchmark({ ...options, maxCost: 0.02 }, run(() => metrics(0.02)));
  assert.equal(report.stopReason, "budget");
  assert.equal(report.estimatedCost, 0.02);
  assert.equal(report.questions[0].attempts[0].status, "passed");
  assert.deepEqual(invocations, ["oracle", "A01-1", "grade:A01-1"]);
});

test("missing or invalid costs stop the run", async t => {
  for (const mode of ["missing", "nonfinite"]) {
    await t.test(mode, async current => {
      const { options, run, invocations, metrics } = await fixture(current);
      const invalid = mode === "missing" ? undefined : metrics(Infinity);
      const { report } = await runBenchmark(options, run(() => invalid));
      assert.equal(report.stopReason, "missing-metrics");
      assert.equal(report.questions[0].attempts[0].status, "stopped");
      assert.deepEqual(invocations, ["oracle", "A01-1"]);
    });
  }
});

test("transport and authorization failures stop before grading or another attempt", async t => {
  for (const kind of ["infrastructure", "model"] as const) {
    await t.test(kind, async current => {
      const { options, run, invocations, metrics } = await fixture(current);
      const { report } = await runBenchmark(options, run(() => metrics(0, kind)));
      assert.equal(report.stopReason, "infrastructure");
      assert.equal(report.questions[0].attempts[0].status, "stopped");
      assert.deepEqual(invocations, ["oracle", "A01-1"]);
    });
  }
});

test("grader process error is distinct from a parsed grade with failing checks", async t => {
  const { options, run, invocations } = await fixture(t);
  const { report } = await runBenchmark(options, run(undefined, () => ({ code: 1, stdout: "" })));
  assert.equal(report.stopReason, "grading");
  assert.deepEqual(invocations, ["oracle", "A01-1", "grade:A01-1"]);
});

test("the real model route requires a positive cap and reserves twice the worst observed attempt", async t => {
  const { options, run, invocations, metrics } = await fixture(t);
  options.model = "deepseek/deepseek-v4-pro";
  await assert.rejects(runBenchmark(options, run()), /真实模型需要正数费用上限/);
  assert.deepEqual(invocations, []);
  const { report } = await runBenchmark({ ...options, maxCost: 0.10 }, run(id => metrics(id === "A01-1" ? 0.03 : 0.02)));
  assert.equal(report.stopReason, "budget");
  assert.equal(report.estimatedCost, 0.05);
  assert.deepEqual(invocations, ["oracle", "A01-1", "grade:A01-1", "A01-2", "grade:A01-2"]);
});

test("first attempt can exceed the cap and records the observed charge before stopping", async t => {
  const { options, run, invocations, metrics } = await fixture(t);
  options.model = "deepseek/deepseek-v4-pro";
  const { report } = await runBenchmark({ ...options, maxCost: 0.02 }, run(() => metrics(0.03)));
  assert.equal(report.stopReason, "budget");
  assert.equal(report.estimatedCost, 0.03);
  assert.equal(report.questions[0].attempts[0].estimatedCost, 0.03);
  assert.deepEqual(invocations, ["oracle", "A01-1"]);
});
