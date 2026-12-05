import { normalizeEndOfDay } from "./tool-time.ts";
import type { DayPeriod } from "./day-period.ts";
import type { AgentTool } from "@earendil-works/pi-agent-core";
import { earlierToolResults, type openOntology } from "./ontology.ts";
import { ToolRejection } from "./rejections.ts";

type Fields = Record<string, unknown>;
type Session = Awaited<ReturnType<typeof openOntology>>;
type Edge = { to: string; side: string; role: string };
type Condition = { type?: string; property: string; op?: string; value: unknown; via?: string[] };
type Branch = { type: string; predicates: Fields[]; children: Map<string, Branch> };
const dict = (v: unknown): Fields | undefined => v !== null && typeof v === "object" && !Array.isArray(v) ? v as Fields : undefined;
const operators = ["eq", "ne", "lt", "lte", "gt", "gte", "in", "contains", "startsWith", "isNull"];

function fields(type: Fields) {
  return new Map<string, Fields>((Array.isArray(type.properties) ? type.properties : []).map(p => [p.apiName, p]));
}
export function directionIndex(links: Fields[]) {
  const edges = new Map<string, Edge[]>();
  for (const link of links) {
    for (const [from, to, direction] of [[link.source, link.target, link.sourceToTarget], [link.target, link.source, link.targetToSource]]) {
      const d = dict(direction);
      if (typeof from !== "string" || typeof to !== "string" || typeof d?.apiName !== "string") continue;
      const list = edges.get(from) ?? [];
      list.push({ to, side: d.apiName, role: String(d.displayName ?? link.displayName ?? link.apiName) });
      edges.set(from, list);
    }
  }
  return edges;
}

function route(edges: Map<string, Edge[]>, from: string, to: string, via?: string[]) {
  if (via?.length) {
    if (via.length > 2) throw new ToolRejection("INVALID_RELATION_PATH", "单次查询支持两跳，更远请先读取中间对象，再用它的主键继续。");
    const path: Edge[] = [];
    for (const side of via) {
      const type = path.at(-1)?.to ?? from;
      const edge = edges.get(type)?.find(e => e.side === side);
      if (!edge) throw new ToolRejection("INVALID_RELATION_PATH", `${type} 可选的出边：${JSON.stringify(edges.get(type) ?? [])}`);
      path.push(edge);
    }
    if (path.at(-1)?.to !== to) throw new ToolRejection("INVALID_RELATION_PATH", `所选关系未到达 ${to}。`);
    return path;
  }
  if (from === to) return [];
  const first = edges.get(from) ?? [];
  const direct = first.filter(e => e.to === to).map(e => [e]);
  const paths = direct.length ? direct : first.flatMap(e => (edges.get(e.to) ?? []).filter(f => f.to === to).map(f => [e, f]));
  if (paths.length === 1) return paths[0];
  if (paths.length) throw new ToolRejection("INVALID_RELATION_PATH",
    `存在多个关系角色。按业务含义在 via 填从 ${from} 出发的方向名：${JSON.stringify(paths.map(p => p.map(e => [e.side, e.role])))}`);
  throw new ToolRejection("INVALID_RELATION_PATH", `${from} 到 ${to} 两跳内没有可见路径，请先查中间对象。可选出边 ${JSON.stringify(first)}`);
}

function valueFor(raw: unknown, base: unknown): unknown {
  if (raw === null) return null;
  if (base === "timestamp" && typeof raw === "string" && /(?:Z|[+-]\d\d:\d\d)$/.test(raw) && Number.isFinite(Date.parse(raw)))
    return new Date(normalizeEndOfDay(raw)).toISOString();
  if (base === "decimal" && (typeof raw === "string" || Number.isSafeInteger(raw)) && /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(String(raw))) return String(raw);
  if (base === "string" && typeof raw === "string" || base === "boolean" && typeof raw === "boolean" ||
      base === "integer" && Number.isSafeInteger(raw) || base === "double" && typeof raw === "number" && Number.isFinite(raw) ||
      base === "date" && typeof raw === "string" && /^\d{4}-\d\d-\d\d$/.test(raw) && Number.isFinite(Date.parse(raw)) &&
      new Date(raw).toISOString().slice(0, 10) === raw) return raw;
  throw new ToolRejection("INVALID_FILTER", `值与属性类型 ${base} 不符。`);
}
function leaf(p: Fields | undefined, condition: Condition) {
  const dt = dict(p?.dataType);
  if (!dt) throw new ToolRejection("INVALID_FIELD", `当前类型没有可见字段 ${condition.property}。`);
  const op = condition.op ?? "eq", raw = condition.value;
  const allowed = dt.array ? ["eq", "ne", "contains", "isNull"] : dt.base === "boolean" ? ["eq", "ne", "in", "isNull"]
    : dt.base === "string" ? operators : operators.filter(x => x !== "contains" && x !== "startsWith");
  if (!allowed.includes(op)) throw new ToolRejection("INVALID_FILTER", `${p!.apiName} 可用的操作：${allowed.join(", ")}`);
  let value: unknown;
  if (op === "isNull") value = valueFor(raw, "boolean");
  else if (op === "in" || (dt.array && op !== "contains" && raw !== null)) {
    if (!Array.isArray(raw) || raw.length > 200 || raw.includes(null)) throw new ToolRejection("INVALID_FILTER", "该操作需要最多 200 项的同型数组。");
    value = raw.map(v => valueFor(v, dt.base));
  } else value = valueFor(raw, dt.base);
  if (value === null && ["isNull", "contains", "startsWith"].includes(op)) throw new ToolRejection("INVALID_FILTER", "此条件需要非空值。");
  return { property: condition.property, op, value };
}

const branch = (type: string): Branch => ({ type, predicates: [], children: new Map() });
export function planFilter(types: Map<string, Fields>, edges: Map<string, Edge[]>, start: string, conditions: Condition[]) {
  if (!types.has(start)) throw new ToolRejection("INVALID_OBJECT_TYPE", "目标类型不在当前消费目录中。");
  const root = branch(start);
  for (const term of conditions) {
    const target = term.type ?? start, doc = types.get(target);
    if (!doc) throw new ToolRejection("INVALID_OBJECT_TYPE", `目录中没有对象类型 ${target}。`);
    let b = root;
    for (const { side, to } of route(edges, start, target, term.via)) {
      if (!b.children.has(side)) b.children.set(side, branch(to));
      b = b.children.get(side)!;
    }
    b.predicates.push(leaf(fields(doc).get(term.property), term));
  }
  function compile(b: Branch): Fields | undefined {
    const parts = [...b.predicates];
    for (const [side, child] of b.children) parts.push({ related: { side, quantifier: "any", filter: compile(child) } });
    return parts.length > 1 ? { all: parts } : parts[0];
  }
  return compile(root);
}

// The platform accepts five predicate levels. Materialize a deep intermediate
// set through the same scoped MCP session before joining its exact keys.
function depth(node: Fields): number {
  if (Array.isArray(node.all)) return 1 + Math.max(...node.all.map(depth));
  const related = dict(node.related);
  return related ? 1 + depth(related.filter as Fields) : 1;
}
async function fitFilter(session: Session, types: Map<string, Fields>, edges: Map<string, Edge[]>, type: string, filter: Fields, signal?: AbortSignal) {
  if (depth(filter) <= 5) return filter;
  const parts: Fields[] = Array.isArray(filter.all) ? filter.all : [filter];
  const result: Fields[] = [];
  for (const part of parts) {
    const related = dict(part.related);
    if (!related || depth(part) + Number(parts.length > 1) <= 5) { result.push(part); continue; }
    const target = edges.get(type)?.find(e => e.side === related.side)?.to;
    const pk = target && types.get(target)?.primaryKey;
    if (!target || typeof pk !== "string") throw new ToolRejection("INVALID_RELATION_PATH", "中间关系的目标或主键不在目录中。");
    const page = await session.lookup("search_objects", { objectType: target, query: { filter: related.filter, select: [pk], pageSize: 200 } }, signal, "preparation");
    if (page.nextCursor || page.total > 200) throw new ToolRejection("QUERY_SCOPE_TOO_LARGE", "中间对象超过 200 个，请缩小条件或分别查询。");
    result.push({ related: { ...related, filter: { property: pk, op: "in", value: page.entry.rows.map(row => row.primaryKey) } } });
  }
  return result.length === 1 ? result[0] : { all: result };
}

export function createQueryTool(session: Session, onUnique: (type: string, row: Fields) => void, period?: DayPeriod): AgentTool {
  const types = new Map(session.catalog.map(t => [String(t.apiName), t]));
  let edges: Map<string, Edge[]> | undefined;
  const condition = { type: "object", required: ["property", "value"], additionalProperties: false, properties: {
    type: { type: "string", description: "条件所在对象类型，默认是要返回的类型。" }, property: { type: "string" }, op: { enum: operators },
    value: { description: "与属性同型的值。日期时间带时区。in 使用数组。" },
    via: { type: "array", maxItems: 2, items: { type: "string" }, description: "从结果对象指向条件对象的已发布方向名。唯一路径可省，同端点不同角色按业务选择。" },
  } };
  return {
    name: "query_ontology", label: "按本体关系查对象",
    description: "查对象、原始凭证、跨对象条件或沿关系追查。填要返回的类型和 where 条件；程序选唯一路径、合并同一关系上的条件并校验字段类型。平台按会话时点读取。关系有多个角色时会列出方向名。返回完整平台回执，可直接引用。也可用已读对象的类型、主键作为关联条件。",
    parameters: { type: "object", required: ["type", "where"], additionalProperties: false, properties: {
      type: { type: "string" }, where: { type: "array", maxItems: 12, items: condition },
      select: { type: "array", items: { type: "string" }, minItems: 1, uniqueItems: true }, cursor: { type: "string" },
    } },
    async execute(_id, value, signal) {
      const args = value as { type: string; where: Condition[]; select?: string[]; cursor?: string };
      if (!edges && args.where.some(c => c.via?.length || (c.type && c.type !== args.type))) {
        const links: Fields[] = [];
        let cursor: string | undefined;
        do {
          const page = await session.lookup("describe_ontology", { kind: "linkType", pageSize: 100, ...(cursor && { cursor }) }, signal, "preparation");
          links.push(...page.entry.rows);
          cursor = page.nextCursor;
        } while (cursor);
        edges = directionIndex(links);
      }
      const doc = types.get(args.type);
      if (args.select?.some(p => !doc || !fields(doc).has(p))) throw new ToolRejection("INVALID_FIELD", "投影字段须来自目标类型。");
      const index = edges ?? new Map<string, Edge[]>();
      const where = [...args.where];
      if (period?.field?.objectType === args.type) {
        const property = period.field.property;
        for (const [op, value] of [["gte", period.gte], ["lt", period.lt]]) {
          if (!where.some(c => (!c.type || c.type === args.type) && !c.via?.length && c.property === property &&
              c.op === op && typeof c.value === "string" && Date.parse(c.value) === Date.parse(value)))
            where.push({ property, op, value });
        }
      }
      const planned = planFilter(types, index, args.type, where);
      const filter = planned && await fitFilter(session, types, index, args.type, planned, signal);
      const query = { ...(filter && { filter }), ...(args.select && { select: args.select }), ...(args.cursor && { cursor: args.cursor }), pageSize: 50 };
      const found = await session.lookup("search_objects", { objectType: args.type, query }, signal);
      if (found.total === 1 && found.entry.rows.length === 1 && !found.nextCursor) {
        await earlierToolResults();
        onUnique(args.type, found.entry.rows[0]);
      }
      return found.result;
    },
  };
}
