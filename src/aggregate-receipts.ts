import { createHash } from "node:crypto";
import { shown } from "./field-display.ts";
import type { CallRecord } from "./ontology.ts";
import type { SourceRecord } from "./roles.ts";

type Fields = Record<string, unknown>;
export function groupDigest(groups: readonly Fields[]): string {
  return createHash("sha256").update(JSON.stringify(groups)).digest("hex");
}

export function groupReceipt(call: CallRecord, row: Fields, tz = "UTC") {
  if (call.tool !== "aggregate_objects" || !Array.isArray(row.key) || !Array.isArray(row.values)) return;
  const spec = call.aggregate;
  const key = row.key.map((value, i) => (spec?.groupBy[i]?.property ?? i + 1) + "=" + shown(value, tz)).join("，") || "全部";
  const values = row.values.map((value, i) => {
    const metric = spec?.metrics[i];
    return String(metric?.op ?? "指标") + (metric?.property ? "(" + metric.property + ")" : "") + "=" + shown(value, tz);
  }).join("，");
  const details: Fields[] = Array.isArray(row.sampleSources) ? row.sampleSources : [];
  const sources: SourceRecord[] = [], withoutOriginal: string[] = [];
  for (const primary of Array.isArray(row.sample) ? row.sample : []) {
    const detail = details.find(d => d.primaryKey === primary);
    if (typeof detail?.system !== "string" || !detail.system || typeof detail.recordId !== "string" || !detail.recordId) {
      withoutOriginal.push("主键 " + shown(primary, tz) + "（无原始凭证）");
      continue;
    }
    sources.push({ system: detail.system, recordId: detail.recordId,
      ...(typeof detail?.occurredAt === "string" && { occurredAt: detail.occurredAt }),
      ...(typeof detail?.ingestedAt === "string" && { ingestedAt: detail.ingestedAt }) });
  }
  const qualifier = row.sampleComplete === false ? "样本，非全部" : row.sampleComplete === true ? "全部成员" : "";
  return { key, values, sources, qualifier, withoutOriginal };
}
