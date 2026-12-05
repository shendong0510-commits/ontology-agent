import { AsyncLocalStorage } from "node:async_hooks";
import type { Span } from "@opentelemetry/api";
import type { AgentTool } from "@earendil-works/pi-agent-core";
import type { TurnSpans } from "./trace-export.ts";
import { ToolRejection } from "./rejections.ts";

type Scope = { turn: TurnSpans; span: Span; call?: string };
export const traceScope = new AsyncLocalStorage<Scope>();

export function withAgentTrace<T>(read: () => Promise<T>): Promise<T> {
  if (traceScope.getStore() || (!process.env.ONTOLOGY_TRACE_DIR && !process.env.OTEL_EXPORTER_OTLP_ENDPOINT)) return read();
  return import("./trace-export.ts").then(({ recordTurn }) => recordTurn(read));
}

export function withToolSpans(tools: AgentTool[]): AgentTool[] {
  const scope = traceScope.getStore();
  if (!scope) return tools;
  return tools.map(tool => ({
    ...tool,
    ...(tool.prepareArguments && {
      prepareArguments(input: unknown) {
        try { return tool.prepareArguments!(input); }
        catch (error) {
          if (error instanceof ToolRejection) scope.turn.rejectToolPreparation(input, error.reasonCode);
          throw error;
        }
      },
    }),
    execute(id, ...args) {
      const span = scope.turn.tools.get(id) ?? scope.span;
      return traceScope.run({ turn: scope.turn, span }, async () => {
        try { return await tool.execute(id, ...args); }
        catch (error) {
          if (error instanceof ToolRejection) scope.turn.rejectTool(id, error.reasonCode);
          throw error;
        }
      });
    },
  }));
}

export function withCallId<T>(id: string, read: () => Promise<T>): Promise<T> {
  const scope = traceScope.getStore();
  return scope ? traceScope.run({ ...scope, call: id }, read) : read();
}

export function traceFetch(input: string | URL, init?: RequestInit) {
  const scope = traceScope.getStore();
  if (!scope) return fetch(input, init);
  const headers = new Headers(init?.headers);
  const { traceId, spanId, traceFlags } = scope.span.spanContext();
  headers.set("traceparent", ["00", traceId, spanId, (traceFlags & 1) ? "01" : "00"].join("-"));
  headers.set("x-ontology-receipt-id", scope.turn.receipt);
  if (scope.call) headers.set("x-ontology-call-id", scope.call);
  return fetch(input, { ...init, headers });
}
