import { normalizeEndOfDay, normalizeToolTimes } from "./tool-time.ts";
import { AsyncLocalStorage } from "node:async_hooks";
import { traceFetch, traceScope, withCallId } from "./tracing.ts";
import { groupDigest } from "./aggregate-receipts.ts";
import { quantityUnits } from "./field-display.ts";
import { isRowSources, rolesOf, voucherFields, type SourceRecord } from "./roles.ts";
import { dedicatedFunctionParameters, genericFunctionParameters, type FunctionParameters } from "./function-signature.ts";
import { ToolRejection, type ToolReason } from "./rejections.ts";
import type { AgentTool } from "@earendil-works/pi-agent-core";
import {
  McpClient, McpError, McpHttpError, McpTimeoutError, StreamableHttpTransport,
  normalizeMcpInputSchema,
} from "@earendil-works/pi-mcp";

export type ScopeGuidance = { text: string; scope: string; scopeVersion: number };

function readGuidance(value: unknown): ScopeGuidance | undefined {
  const guide = record(value);
  if (typeof guide?.text === "string" && guide.text.trim() && typeof guide.scope === "string" && guide.scope &&
      typeof guide.scopeVersion === "number" && Number.isSafeInteger(guide.scopeVersion) && guide.scopeVersion > 0)
    return { text: guide.text, scope: guide.scope, scopeVersion: guide.scopeVersion };
}

type Fields = Record<string, unknown>;

export interface CallRecord {
  id: string;
  tool: string;
  arguments: Fields;
  rows: Fields[];
  rowSources?: SourceRecord[][];
  readContext?: Fields;
  implementation?: Fields;
  functionParameters?: FunctionParameters;
  requestId?: string;
  aggregate?: { groupBy: Fields[]; metrics: Fields[]; digest: string };
  total?: number;
  truncated?: boolean;
  exhaustive?: boolean;
  nextCursor?: string;
  error?: string;
  reasonCode?: ToolReason;
  setup?: "catalog" | "scope";
  primaryKeyCheck?: "exact" | "missing";
}

export interface DataTime { objectType: string; property: string }
export type CallListener = (call: CallRecord, timing: CallTiming, summary: string) => void;

type CallTiming = { elapsedMs: number; error?: string; fatal?: boolean };
type LookupName = "describe_ontology" | "search_objects" | "find_objects";
export const lateRecordFailure = "平台返回了业务时点之后同步的记录";
const timedReads = new Set(["search_objects", "search_interface_objects", "find_objects", "aggregate_objects", "get_object", "traverse_link"]);
const authCodes = new Set(["TOKEN_INVALID", "OPERATION_FORBIDDEN", "MCP_ROLE_FORBIDDEN", "MCP_ORIGIN_INVALID"]);

// A composite tool may need metadata before issuing its evidence read. Wait for
// the preceding tool to dispatch that read, never for its response to arrive.
const receiptSlot = new AsyncLocalStorage<{ previous: Promise<void>; release: () => void; earlierResults: Promise<void> }>();
export function earlierToolResults() { return receiptSlot.getStore()?.earlierResults; }

export function orderedOntologyTools(tools: AgentTool[]): AgentTool[] {
  let tail = Promise.resolve();
  let results = Promise.resolve();
  return tools.map(tool => ({
    ...tool,
    execute(...args) {
      const previous = tail;
      const earlierResults = results;
      const dispatched = Promise.withResolvers<void>();
      const finished = Promise.withResolvers<void>();
      tail = previous.then(() => dispatched.promise);
      results = earlierResults.then(() => finished.promise);
      return receiptSlot.run({ previous, release: dispatched.resolve, earlierResults }, async () => {
        try { return await tool.execute(...args); }
        finally {
          dispatched.resolve(); // Local validation can finish without an MCP read.
          finished.resolve();
        }
      });
    },
  }));
}

const record = (value: unknown): Fields | undefined =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Fields : undefined;

function canonical(value: unknown): string {
  return JSON.stringify(value, (_, field: unknown) => {
    const object = record(field);
    return object ? Object.fromEntries(Object.keys(object).sort().map(key => [key, object[key]])) : field;
  });
}

function rowsOf(name: string, data: Fields): Fields[] | undefined {
  if (["get_object", "get_type", "get_saved_object_set", "preview_action"].includes(name)) return [data];
  if (name.startsWith("fn_") || name === "run_function") {
    if (!Array.isArray(data.rows)) {
      if (!Object.hasOwn(data, "result")) return;
      const value = data.result;
      return Array.isArray(value) ? value.map(item => record(item) ?? { value: item }) : [record(value) ?? { value }];
    }
    return data.rows.every(record) ? data.rows as Fields[] : undefined;
  }
  const rows = name === "aggregate_objects" ? data.groups : data.items;
  return Array.isArray(rows) && rows.every(record) ? rows : undefined;
}

function modelRow(name: string, data: Fields, row: number): Fields {
  if (name === "preview_action") return { row, actionType: data.actionType, displayName: data.displayName,
    expectedEdits: data.expectedEdits, warnings: data.warnings, unprefilledParameters: data.unprefilledParameters };
  if (name === "find_objects") return { ...data, row };
  if (name.startsWith("fn_") || ["run_function", "aggregate_objects", "list_saved_object_sets", "get_saved_object_set"].includes(name)) {
    return { ...data, row };
  }
  if (name === "describe_ontology" || name === "get_type") {
    const definition = record(data.definition ?? data.type) ?? data;
    const summary: Fields = {
      row,
      kind: definition.kind,
      apiName: definition.apiName,
      displayName: definition.displayName,
      primaryKey: definition.primaryKey,
      titleProperty: definition.titleProperty,
    };
    // The catalog can span many types. Send field details only for a type the agent opens.
    if (name === "get_type") {
      summary.properties = Array.isArray(definition.properties)
        ? definition.properties.map(value => {
          const property = record(value);
          if (!property) return undefined;
          const fields = [property.apiName, property.displayName, record(property.dataType)?.base];
          if (Array.isArray(property.aliases) && property.aliases.length) fields.push(property.aliases);
          return fields;
        })
        : undefined;
      summary.description = definition.description;
      summary.aliases = definition.aliases;
    }
    if (definition.kind === "actionType" && Array.isArray(definition.parameters)) {
      summary.parameters = definition.parameters.map(({ apiName, displayName, dataType, required }) =>
        ({ apiName, displayName, dataType, required }));
    }
    if (typeof definition.source === "string") {
      summary.source = definition.source;
      summary.target = definition.target;
      summary.sourceToTarget = definition.sourceToTarget;
      summary.targetToSource = definition.targetToSource;
    }
    return summary;
  }
  const { objectType, primaryKey, title, properties } = data;
  return { row, objectType, primaryKey, title, properties };
}

function transportError(error: unknown): string {
  if (error instanceof McpHttpError) return `MCP HTTP ${error.status}`;
  if (error instanceof McpError) return `MCP JSON-RPC ${error.code}`;
  if (error instanceof McpTimeoutError) return "MCP 请求超时";
  return "MCP 连接或响应异常";
}

export async function openOntology(allowedTools: readonly string[] | "discover", dataTime: DataTime | { asOf?: string }, onCall?: CallListener) {
  const {
    ONTOLOGY_MCP_ORIGIN: origin, ONTOLOGY_MCP_PROFILE: profile, ONTOLOGY_CONSUMER_TOKEN: token,
  } = process.env;
  if (!origin || !profile || !token) throw new Error("请设置 MCP 地址、档案和消费令牌的环境变量。");
  const redact = (text: string) => text.replaceAll(token, "[已遮盖]");
  const client = new McpClient({ name: "ontology-agent", version: "0.1.0", requestTimeoutMs: 15_000 });
  const calls: CallRecord[] = [];
  let infrastructureFailure: string | undefined;
  let infrastructureReason: ToolReason | undefined;
  let baseline: Fields | undefined;
  const dynamic = allowedTools === "discover";
  let roles = rolesOf([]);
  let catalog: Fields[] = [];
  let asOf = "";

  const request = async (entry: CallRecord, signal?: AbortSignal) => {
    const { tool: name, arguments: args, id } = entry;
    const start = performance.now();
    let envelope: Fields | undefined;
    let error: string | undefined;
    let retryable = false;
    try {
      const result = await withCallId(id, () => client.callTool(name, args, { signal }));
      envelope = record(result.structuredContent);
      if (result.isError || envelope?.error) {
        const problem = record(envelope?.error);
        const code = problem?.code;
        const note = problem?.message;
        const message = typeof note === "string" && note ? `：${redact(note).slice(0, 200)}` : "";
        error = typeof code === "string" && /^[A-Z][A-Z0-9_]{0,63}$/.test(code)
          ? redact(code + message) : "MCP 工具返回错误";
        if (typeof code === "string" && authCodes.has(code)) infrastructureFailure = error;
        retryable = !infrastructureFailure && record(problem?.recovery)?.retryable === true;
      } else {
        const raw = record(envelope?.data);
        const rows = raw && rowsOf(name, raw);
        const cutoff = record(raw?.readContext ?? envelope?.readContext)?.knownAt;
        const requiresCutoff = name === "search_interface_objects" || (name === "run_function" && args.knownAt != null);
        if (asOf && requiresCutoff &&
            (typeof cutoff !== "string" || Date.parse(cutoff) !== Date.parse(asOf))) {
          // Interface aliases and function results can omit the concrete type's time field.
          infrastructureReason = entry.reasonCode = "AS_OF_MISMATCH";
          infrastructureFailure = error = "平台回执的查询时点与会话不符";
        } else if (asOf && timedReads.has(name) && rows?.some(row => {
          const field = roles.get(String(row.objectType ?? args.objectType))?.knowledgeTime;
          const ingested = field && record(row.properties)?.[field];
          return typeof ingested === "string" && Date.parse(ingested) > Date.parse(asOf);
        })) {
          infrastructureReason = entry.reasonCode = "AS_OF_MISMATCH";
          infrastructureFailure = error = lateRecordFailure;
        } else if (rows && !JSON.stringify(envelope).includes(token)) {
          entry.rows = name === "find_objects" ? rows.map(row => ({ ...row, objectType: args.objectType })) : rows;
        }
        else error = "MCP 工具结果格式无效或含凭证";
      }
    } catch (cause) {
      error = transportError(cause);
      retryable = cause instanceof McpTimeoutError;
      if (!retryable && !signal?.aborted && !(cause instanceof McpError)) infrastructureFailure = error;
    }
    const data = error ? undefined : record(envelope?.data);
    const nextCursor = typeof data?.nextCursor === "string" ? data.nextCursor : undefined;
    const context = data && record(data.readContext ?? envelope?.readContext);
    if (context) entry.readContext = context;
    if (data && record(data.implementation)) entry.implementation = record(data.implementation);
    if (data && (name.startsWith("fn_") || name === "run_function") && isRowSources(data.rowSources, entry.rows.length))
      entry.rowSources = data.rowSources;
    if (typeof envelope?.requestId === "string") entry.requestId = envelope.requestId;
    if (typeof data?.total === "number") entry.total = data.total;
    if (name === "aggregate_objects" && data) entry.aggregate = {
      groupBy: Array.isArray(data.groupBy) ? data.groupBy : [], metrics: Array.isArray(data.metrics) ? data.metrics : [],
      digest: groupDigest(entry.rows),
    };
    if (name === "find_objects" && data) {
      entry.truncated = data.truncated === true;
      entry.exhaustive = data.exhaustive === true;
    }
    if (nextCursor) entry.nextCursor = nextCursor;
    if (dynamic && baseline && context && ["profileId", "ontologyVersion", "scopeFingerprint"].some(
      key => baseline![key] !== undefined && context[key] !== undefined && baseline![key] !== context[key])) {
      infrastructureReason = entry.reasonCode = "READ_CONTEXT_CHANGED";
      infrastructureFailure = error = "本体版本或消费范围已改变，请重新查询。";
      entry.rows = [];
    }
    if (dynamic && baseline && !error && typeof context?.scopeFingerprint === "string") {
      baseline.scopeFingerprint ??= context.scopeFingerprint;
    }
    if (error) entry.error = error;
    const summary = redact(JSON.stringify(error ? { call: id, error } : {
      call: id,
      rows: !dynamic && name === "describe_ontology" ? [] : (dynamic ? entry.rows.slice(0, 24) : entry.rows).map((row, index) => modelRow(name, row, index)),
      ...(dynamic && entry.rows.length > 24 && { displayed: 24, receiptRows: entry.rows.length }),
      total: data?.total, nextCursor,
      ...(name === "find_objects" && { truncated: entry.truncated, exhaustive: entry.exhaustive, mode: data?.mode }),
    }));
    onCall?.(entry, { elapsedMs: performance.now() - start, error, fatal: !!infrastructureFailure }, summary);
    return {
      entry, error, retryable, nextCursor, guidance: readGuidance(data?.guidance),
      readContext: data && record(data.readContext ?? envelope?.readContext),
      total: typeof data?.total === "number" ? data.total : entry.rows.length,
      result: { content: [{ type: "text" as const, text: summary }], details: { call: id }, isError: !!error },
    };
  };

  type Read = Awaited<ReturnType<typeof request>>;
  type Attempt = { id: string; count: number; pending: Promise<Read>; response?: Read };
  const attempts = new Map<string, Attempt>();
  const call = async (name: string, args: Fields, signal?: AbortSignal, reuse = false, purpose?: "preparation",
    functionParameters?: FunctionParameters) => {
    const slot = !purpose && receiptSlot.getStore();
    if (slot) {
      await slot.previous;
      slot.release(); // The ledger entry is allocated synchronously below before the next tool resumes.
    }
    if (infrastructureFailure) {
      if (infrastructureReason) throw new ToolRejection(infrastructureReason, infrastructureFailure);
      throw new Error(infrastructureFailure);
    }
    signal?.throwIfAborted();
    if (asOf && (timedReads.has(name) || (name === "run_function" && args.knownAt != null)))
      args = { ...args, knownAt: asOf };
    const query = name === "search_objects" ? record(args.query) : undefined;
    const provenance = voucherFields(roles.get(String(args.objectType)));
    if (Array.isArray(query?.select) && query.select.length) {
      const properties = catalog.find(t => t.apiName === args.objectType)?.properties;
      const labels = new Map<string, string>(Array.isArray(properties) ? properties.map(p => [p.apiName, p.displayName ?? p.apiName]) : []);
      const pairs = quantityUnits(labels);
      const units = query.select.flatMap(k => pairs.get(k) ?? []);
      const select = [...new Set([...query.select, ...provenance, ...units])];
      if (select.length <= 200) args = { ...args, query: { ...query, select } };
    }
    const key = canonical([name, args]);
    if (key.includes(token)) throw new ToolRejection("CREDENTIAL_IN_ARGUMENTS", "工具参数含凭证，请改用业务字段。");
    const previous = attempts.get(key);
    if (previous) {
      const { id, response, count } = previous;
      if (!response) {
        if (reuse) return previous.pending;
        throw new ToolRejection("CALL_PENDING", `调用 ${id} 尚未返回。`);
      }
      if (!response.error && reuse) return response;
      if (!response.error) throw new ToolRejection("DUPLICATE_CALL", `重复调用已拦截，请查看 ${id} 的结果。`);
      if (!response.retryable) throw new ToolRejection("CALL_NOT_RETRYABLE", `调用 ${id} 失败，原参数不可重试。请按报错修正：${response.error}`);
      if (count >= 2) throw new ToolRejection("CALL_RETRY_LIMIT", "同一工具和参数已尝试两次。");
    }
    const entry: CallRecord = { id: `c${calls.length + 1}`, tool: name, arguments: args, rows: [],
      ...(functionParameters && { functionParameters }) };
    calls.push(entry);
    const attempt: Attempt = { id: entry.id, count: (previous?.count ?? 0) + 1, pending: request(entry, signal) };
    attempts.set(key, attempt);
    attempt.response = await attempt.pending;
    return attempt.response;
  };

  const discover = async () => {
    await client.connect(new StreamableHttpTransport({
      url: new URL("/mcp/consume", origin),
      headers: { Authorization: `Bearer ${token}`, "X-Profile-Id": profile },
      ...(traceScope.getStore() && { fetch: traceFetch }),
      openGetStream: false,
    }));
    return client.listTools();
  };
  try {
    const available = await discover().catch(cause => { throw new Error(transportError(cause)); });
    if (canonical(available).includes(token)) throw new Error("MCP 工具定义含凭证。");
    function readable(name: string) {
      const definition = available.find(tool => tool.name === name);
      if (name === "find_objects" && !definition) throw new Error("平台不支持对象检索，请升级平台");
      if (!definition) throw new Error(`MCP 未提供工具 ${redact(name)}。`);
      if (definition.annotations?.readOnlyHint === false) throw new Error(`工具 ${redact(name)} 需要写权限。`);
      return definition;
    }
    const definitions = dynamic ? available.filter(t => t.annotations?.readOnlyHint === true) : [...new Set(allowedTools)].map(readable);
    let guidance: ScopeGuidance | undefined;
    if ("objectType" in dataTime) {
      const { objectType, property } = dataTime;
      const read = await call("search_objects", { objectType, query: { pageSize: 2, select: [property] } });
      const value = record(read.entry.rows[0]?.properties)?.[property];
      if (read.error) throw new Error(`读取数据时刻失败（${read.error}）。`);
      if (read.entry.rows.length !== 1 || typeof value !== "string" || !Number.isFinite(Date.parse(value))) {
        throw new Error("数据时刻查询应返回唯一有效的时刻。");
      }
      asOf = value;
      baseline = read.readContext;
    } else {
      const read = await call("describe_ontology", { kind: "objectType", pageSize: 32 });
      if (read.error || !read.readContext || !Number.isInteger(read.readContext.ontologyVersion)) throw new Error(read.error ?? "本体目录缺少版本。");
      read.entry.setup = "catalog";
      catalog = [...read.entry.rows];
      guidance = read.guidance;
      baseline = { ...read.readContext };
      let cursor = read.nextCursor;
      while (cursor) {
        const page = await call("describe_ontology", { kind: "objectType", pageSize: 32, cursor });
        if (page.error) throw new Error(page.error);
        page.entry.setup = "catalog";
        catalog.push(...page.entry.rows);
        cursor = page.nextCursor;
      }
      asOf = normalizeEndOfDay(dataTime.asOf ?? (typeof baseline.asOf === "string" ? baseline.asOf : ""));
      roles = rolesOf(catalog);
      const first = catalog[0];
      // Older platforms report the scope fingerprint only on instance reads.
      if (first && !baseline.scopeFingerprint && definitions.some(def => def.name === "search_objects")) {
        const probe = await call("search_objects", {
          objectType: first.apiName, query: { select: [first.primaryKey], pageSize: 1 },
        });
        if (probe.error) throw new Error(probe.error);
        probe.entry.setup = "scope";
      }
      if (asOf && (!/(Z|[+-]\d{2}:\d{2})$/.test(asOf) || !Number.isFinite(Date.parse(asOf)))) throw new Error("业务时点须包含日期、时间和时区。");
    }
    const readContext = baseline;
    const tools: AgentTool[] = definitions.map(({ name, title, description, inputSchema, outputSchema }) => {
      const properties = record(inputSchema.properties);
      const output = record(record(record(outputSchema?.properties)?.data)?.properties);
      const fullReceipt = dynamic && name.startsWith("fn_") && properties?.columns !== undefined && output?.nextCursor !== undefined;
      const modelSchema = { ...inputSchema };
      delete modelSchema["x-exampleQuestions"];
      const agentProperties = { ...properties };
      if (fullReceipt) delete agentProperties.columns;
      const grouped = record(record(properties?.parameters)?.properties)?.asOf !== undefined;
      const hasTime = name.startsWith("fn_") && (grouped || properties?.asOf !== undefined);
      const parameters = name.startsWith("fn_") ? dedicatedFunctionParameters(inputSchema) : undefined;
      return {
        name, label: title ?? name,
        description: description ?? title ?? name,
        parameters: normalizeMcpInputSchema(fullReceipt ? { ...modelSchema, properties: agentProperties } : modelSchema),
        prepareArguments(value) {
          const args = { ...record(normalizeToolTimes(inputSchema, value)) };
          if (fullReceipt) delete args.columns;
          if (!hasTime || !asOf) return args;
          const inputs = grouped ? record(args.parameters) ?? {} : args;
          const withTime = { ...inputs, asOf: inputs.asOf ?? asOf };
          return grouped ? { ...args, parameters: withTime } : withTime;
        },
        async execute(_id, input, signal) {
          const args = input as Fields;
          const prepared = name === "run_function" ? await prepareGenericFunction(args, signal) : { args, parameters };
          return (await call(name, prepared.args, signal, false, undefined, prepared.parameters)).result;
        },
      };
    });
    async function lookup(name: LookupName, args: Fields, signal?: AbortSignal, purpose?: "preparation") {
      readable(name);
      const result = await call(name, args, signal, true, purpose);
      if (result.error) {
        if (result.entry.reasonCode) throw new ToolRejection(result.entry.reasonCode, result.error);
        throw new Error(result.error);
      }
      const keys = ["profileId", "ontologyVersion", ...(name === "describe_ontology" ? [] : ["scopeFingerprint"])];
      if (readContext && keys.some(key => readContext[key] !== result.readContext?.[key])) {
        infrastructureReason = "READ_CONTEXT_CHANGED";
        infrastructureFailure = "定位期间档案版本或权限发生变化，请重新查询。";
        throw new ToolRejection(infrastructureReason, infrastructureFailure);
      }
      return result;
    }
    // Optional hints never enter the evidence ledger or the normal read retry cache.
    const readHintPage = async (name: LookupName, args: Fields, signal?: AbortSignal) => {
      readable(name);
      if (JSON.stringify(args).includes(token)) return;
      const input = name === "find_objects" && asOf ? { ...args, knownAt: asOf } : args;
      const reply = await client.callTool(name, input, { signal });
      const envelope = record(reply.structuredContent), data = record(envelope?.data);
      const context = record(data?.readContext ?? envelope?.readContext);
      if (reply.isError || !data || !context || context.profileId !== readContext?.profileId ||
          context.ontologyVersion !== readContext?.ontologyVersion ||
          ((name === "find_objects" || context.scopeFingerprint != null) && context.scopeFingerprint !== readContext?.scopeFingerprint) ||
          JSON.stringify(data).includes(token)) return;
      return { rows: rowsOf(name, data) ?? [], nextCursor: typeof data.nextCursor === "string" ? data.nextCursor : undefined };
    };
    const hintPage = async (name: "describe_ontology" | "find_objects", args: Fields, signal: AbortSignal) =>
      (await readHintPage(name, args, signal))?.rows ?? [];

    const functionDefinitions = new Map<string, Promise<Fields | undefined>>();
    async function findFunction(name: string, signal?: AbortSignal) {
      const cursors = new Set<string>();
      let cursor: string | undefined;
      do {
        const page = await readHintPage("describe_ontology", { kind: "functionSignature", q: name, pageSize: 100,
          ...(cursor && { cursor }) }, signal);
        const match = page?.rows.find(row => row.kind === "functionSignature" && row.apiName === name);
        if (match) return match;
        cursor = page?.nextCursor;
        if (cursor && cursors.has(cursor)) return;
        if (cursor) cursors.add(cursor);
      } while (cursor);
    }

    async function prepareGenericFunction(args: Fields, signal?: AbortSignal) {
      const { apiName, implementationVersion } = args;
      if (typeof apiName !== "string" || !apiName || typeof implementationVersion !== "string") return { args };
      let pending = functionDefinitions.get(apiName);
      if (!pending) {
        // Keep the contract lookup in the same read scope, outside the business receipt order.
        pending = findFunction(apiName, signal).catch(() => undefined);
        functionDefinitions.set(apiName, pending);
      }
      const definition = await pending;
      if (!definition && functionDefinitions.get(apiName) === pending) functionDefinitions.delete(apiName);
      signal?.throwIfAborted();
      const parameters = definition && genericFunctionParameters(definition, implementationVersion);
      const time = parameters?.fields.asOf;
      if (time?.base !== "timestamp" || time.array || !asOf) return { args, parameters };
      const values = record(args.parameters) ?? {};
      const point = values.asOf ?? asOf;
      return { args: { ...args, parameters: { ...values, asOf: typeof point === "string" ? normalizeEndOfDay(point) : point } }, parameters };
    }

    return { tools, calls, asOf, lookup, hintPage, prepareGenericFunction, redact, catalog, guidance, definitions, readContext,
      failure: () => infrastructureFailure, profile, close: () => client.close() };
  } catch (error) {
    await client.close();
    throw error;
  }
}
