export function quantityUnit(field: string, available: (name: string) => boolean): string | undefined {
  if (!/quantity|amount/i.test(field)) return;
  if (field === "committedQuantity" && available("commitmentUnit")) return "commitmentUnit";
  if (available("unit")) return "unit";
}

export function shown(value: unknown, tz: string): string {
  if (value === null || value === undefined) return "未记录";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (Array.isArray(value)) return value.length ? value.map((v) => shown(v, tz)).join("、") : "无";
  if (typeof value === "object") {
    const v = value as Record<string, unknown>;
    if (v.primaryKey !== undefined)
      return v.title && v.title !== v.primaryKey ? `${v.title}（${v.primaryKey}）` : String(v.primaryKey);
    return JSON.stringify(value);
  }
  if (typeof value === "string" && /^\d{4}-\d\d-\d\dT/.test(value) && Number.isFinite(Date.parse(value))) {
    const instant = new Date(value);
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: tz,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: instant.getUTCSeconds() || instant.getUTCMilliseconds() ? "2-digit" : undefined,
      hourCycle: "h23",
    }).format(instant);
  }
  return String(value);
}
