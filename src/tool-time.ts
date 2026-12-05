import { ToolRejection } from "./rejections.ts";

type Schema = Record<string, unknown>;
const object = (v: unknown): v is Schema => v !== null && typeof v === "object" && !Array.isArray(v);

export const dayEndPattern = /^(\d{4}-\d{2}-\d{2})T24:00:00(?:\.0+)?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/i;

export function normalizeEndOfDay(value: string): string {
  if (!/^[0-9]{4}-[0-9]{2}-[0-9]{2}T24:/i.test(value)) return value;
  const parts = dayEndPattern.exec(value);
  if (!parts) throw new ToolRejection("INVALID_TIME_ARGUMENT", "日终须为带时区的 24:00:00，分、秒和小数部分均须为零。");
  const day = new Date(parts[1] + "T00:00:00Z");
  if (!Number.isFinite(day.getTime()) || day.toISOString().slice(0, 10) !== parts[1])
    throw new ToolRejection("INVALID_TIME_ARGUMENT", "日终时间需要有效的日历日期。");
  // Advance the local calendar day and retain the supplied offset.
  day.setUTCDate(day.getUTCDate() + 1);
  return day.toISOString().split("T")[0] + "T00:00:00" + parts[2];
}

// Normalize only declared date-time parameters. Identifiers and free-text filters can look like timestamps.
export function normalizeToolTimes(schema: unknown, value: unknown): unknown {
  if (!object(schema) || value == null) return value;
  if (schema.format === "date-time" && typeof value === "string") return normalizeEndOfDay(value);
  if (object(schema.properties) && object(value)) {
    let result = value;
    for (const [key, child] of Object.entries(schema.properties)) {
      if (!Object.hasOwn(value, key)) continue;
      const normalized = normalizeToolTimes(child, value[key]);
      if (normalized === value[key]) continue;
      if (result === value) result = { ...value };
      result[key] = normalized;
    }
    return result;
  }
  if (schema.items && Array.isArray(value)) {
    const items = value.map(item => normalizeToolTimes(schema.items, item));
    return items.some((v, i) => v !== value[i]) ? items : value;
  }
  for (const choice of [schema.anyOf, schema.oneOf]) {
    if (Array.isArray(choice)) for (const option of choice) {
      const result = normalizeToolTimes(option, value);
      if (result !== value) return result;
    }
  }
  return value;
}
