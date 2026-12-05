import { createHash, randomUUID } from "node:crypto";
import { mkdir, rename, rm, writeFile } from "node:fs/promises";
import { isAbsolute, join, relative, sep } from "node:path";
import { ROOT_CONTEXT, SpanKind, SpanStatusCode, trace, type Span, type Tracer } from "@opentelemetry/api";
import { AlwaysOnSampler, BasicTracerProvider, BatchSpanProcessor, InMemorySpanExporter, SimpleSpanProcessor,
  type ReadableSpan, type SpanProcessor } from "@opentelemetry/sdk-trace-base";
import type { AssistantMessage } from "@earendil-works/pi-ai";
import type { CallRecord } from "./ontology.ts";
import type { ToolReason, VerificationReason } from "./rejections.ts";
import { traceScope } from "./tracing.ts";

const schemaUrl = "https://opentelemetry.io/schemas/1.40.0";

function remoteParent(value = "") {
  const parts = /^00-([a-f\d]{32})-([a-f\d]{16})-([a-f\d]{2})$/.exec(value);
  if (!parts || /^0+$/.test(parts[1]) || /^0+$/.test(parts[2])) return ROOT_CONTEXT;
  return trace.setSpanContext(ROOT_CONTEXT, { traceId: parts[1], spanId: parts[2],
    traceFlags: parseInt(parts[3], 16) & 1, isRemote: true });
}

function identifier(value: string) {
  return /^[a-zA-Z0-9._:/|-]{1,200}$/.test(value) ? value
    : "id-" + createHash("sha256").update(value).digest("hex").slice(0, 24);
}

function failed(span: Span, code: string) {
  span.setStatus({ code: SpanStatusCode.ERROR });
  span.setAttribute("error.type", code);
}

export class TurnSpans {
  readonly tools = new Map<string, Span>();
  private model?: Span;
  private submissionChecked = new Set<string>();
  private preparingTools = new WeakMap<object, string>();
  readonly tracer: Tracer;
  readonly root: Span;
  readonly receipt: string;

  constructor(tracer: Tracer, root: Span, receipt: string) {
    this.tracer = tracer;
    this.root = root;
    this.receipt = receipt;
  }

  startModel(id: string) {
    this.model = this.tracer.startSpan("chat " + identifier(id), { kind: SpanKind.CLIENT,
      attributes: { "gen_ai.operation.name": "chat", "gen_ai.request.model": identifier(id) } },
      trace.setSpan(ROOT_CONTEXT, this.root));
  }

  endModel(message: AssistantMessage) {
    if (!this.model) return;
    const { input, output, cacheRead, cacheWrite } = message.usage;
    this.model.setAttributes({
      "gen_ai.response.model": identifier(message.responseModel ?? message.model),
      "gen_ai.usage.input_tokens": input + cacheRead + cacheWrite,
      "gen_ai.usage.output_tokens": output,
      "gen_ai.usage.cache_read.input_tokens": cacheRead,
      "gen_ai.usage.cache_creation.input_tokens": cacheWrite,
    });
    if (message.stopReason === "error" || message.stopReason === "aborted") failed(this.model, "MODEL_FAILED");
    this.model.end();
    this.model = undefined;
  }

  startTool(id: string, name: string, args: unknown) {
    if (args !== null && typeof args === "object") this.preparingTools.set(args, id);
    this.tools.set(id, this.tracer.startSpan("execute_tool " + name, { kind: SpanKind.INTERNAL,
      attributes: { "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name,
        "gen_ai.tool.call.id": identifier(id) } }, trace.setSpan(ROOT_CONTEXT, this.root)));
  }

  rejectTool(id: string, reason: ToolReason) {
    this.tools.get(id)?.setAttribute("ontology.tool.reasonCode", reason);
  }

  rejectToolPreparation(args: unknown, reason: ToolReason) {
    const id = args !== null && typeof args === "object" ? this.preparingTools.get(args) : undefined;
    if (id !== undefined) this.rejectTool(id, reason);
  }

  verify(id: string, rejected: boolean, reasonCodes: VerificationReason[]) {
    const span = this.tools.get(id);
    if (!span) return;
    this.submissionChecked.add(id);
    span.setAttribute("ontology.verification.result", rejected ? "rejected" : "accepted");
    if (!rejected) span.setAttribute("ontology.verification.reasonCodes", []);
    else span.setAttribute("ontology.verification.reasonCodes", reasonCodes.length ? reasonCodes : ["VERIFICATION_FAILED"]);
  }

  endTool(id: string, name: string, error: boolean, call?: CallRecord) {
    const span = this.tools.get(id);
    if (!span) return;
    if (call) {
      span.setAttribute("ontology.callId", call.id);
      span.setAttribute("ontology.rowCount", call.rows.length);
      if (call.requestId) span.setAttribute("ontology.requestId", call.requestId);
      const version = call.readContext?.ontologyVersion;
      if (typeof version === "number") span.setAttribute("ontology.ontologyVersion", version);
    }
    if (error) {
      if (call?.reasonCode) this.rejectTool(id, call.reasonCode);
      const code = /^([A-Z][A-Z0-9_]{0,63})(?:：|$)/u.exec(call?.error ?? "")?.[1];
      failed(span, code ?? (name === "submit_answer" ? "VERIFICATION_FAILED" : "TOOL_FAILED"));
      if (name === "submit_answer" && !this.submissionChecked.has(id)) {
        span.setAttribute("ontology.verification.result", "rejected");
        span.setAttribute("ontology.verification.reasonCodes", ["SUBMISSION_REJECTED"]);
      }
    }
    span.end();
    this.tools.delete(id);
    this.submissionChecked.delete(id);
  }

  outcome(outcome: string, failure: string | undefined, version: unknown) {
    this.root.setAttribute("ontology.verification.result", outcome);
    if (typeof version === "number") this.root.setAttribute("ontology.ontologyVersion", version);
    if (failure) failed(this.root, "AGENT_" + failure.toUpperCase());
  }

  finish() {
    for (const span of [...this.tools.values(), ...(this.model ? [this.model] : [])]) {
      failed(span, "AGENT_INTERRUPTED");
      span.end();
    }
    this.root.end();
  }
}

function localSpan(span: ReadableSpan) {
  const { "error.type": errorCode = null, ...attributes } = span.attributes;
  const [s, ns] = span.startTime, [d, dn] = span.duration;
  return { traceId: span.spanContext().traceId, spanId: span.spanContext().spanId,
    parentSpanId: span.parentSpanContext?.spanId ?? null, name: span.name, kind: SpanKind[span.kind],
    startTimeMs: s * 1000 + Math.floor(ns / 1e6), durationMs: Math.round(d * 1000 + dn / 1e6),
    source: "agent", status: span.status.code === SpanStatusCode.ERROR ? "error" : "ok", errorCode, attributes };
}

export async function recordTurn<T>(read: () => Promise<T>): Promise<T> {
  const directory = process.env.ONTOLOGY_TRACE_DIR;
  if (directory && !isAbsolute(directory)) throw new Error("追踪目录需要使用绝对路径。");
  const memory = directory ? new InMemorySpanExporter() : undefined;
  const local = memory && new SimpleSpanProcessor(memory);
  const processors: SpanProcessor[] = local ? [local] : [];
  const endpoint = process.env.OTEL_EXPORTER_OTLP_ENDPOINT;
  if (endpoint) {
    const { OTLPTraceExporter } = await import("@opentelemetry/exporter-trace-otlp-http");
    processors.push(new BatchSpanProcessor(new OTLPTraceExporter({
      url: endpoint.replace(/\/+$/, "") + "/v1/traces", timeoutMillis: 2000,
    }), { exportTimeoutMillis: 2500 }));
  }
  const provider = new BasicTracerProvider({ spanProcessors: processors, sampler: new AlwaysOnSampler() });
  const tracer = provider.getTracer("ontology-agent", undefined, { schemaUrl });
  const root = tracer.startSpan("invoke_agent ontology-agent", { kind: SpanKind.INTERNAL,
    attributes: { "gen_ai.operation.name": "invoke_agent" } }, remoteParent(process.env.TRACEPARENT));
  const supplied = process.env.ONTOLOGY_TRACE_RECEIPT_ID;
  const receipt = supplied && /^[0-9a-f-]{36}$/.test(supplied) ? supplied : randomUUID();
  const turn = new TurnSpans(tracer, root, receipt);
  try {
    return await traceScope.run({ turn, span: root }, read);
  } catch (cause) {
    failed(root, "AGENT_FAILED");
    throw cause;
  } finally {
    turn.finish();
    try {
      if (directory && memory && local) {
        await local.forceFlush();
        await mkdir(directory, { recursive: true, mode: 0o700 });
        const file = process.env.ONTOLOGY_TRACE_AGENT_FILE ?? join(directory, receipt + ".jsonl");
        const path = relative(directory, file);
        if (!path || path === ".." || path.startsWith(".." + sep) || isAbsolute(path))
          throw new Error("追踪文件须位于配置的目录内。");
        const lines = memory.getFinishedSpans().map(span => JSON.stringify(localSpan(span)));
        const temporary = file + "." + randomUUID() + ".tmp";
        try {
          await writeFile(temporary, lines.join("\n") + "\n", { mode: 0o600, flag: "wx" });
          await rename(temporary, file);
        } finally { await rm(temporary, { force: true }); }
      }
    } finally {
      // Collector availability must not change the answer or its local trace.
      await provider.shutdown().catch(() => undefined);
    }
  }
}
