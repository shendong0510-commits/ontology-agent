const quantitySuffix = /(?:数量|金额|量|(?:^|\s)(?:quantity|qty|amount))$/u;
const unitSuffix = /(?:(?:计量|度量|测量)?单位|(?:^|\s)(?:units?(?: of measure(?:ment)?)?|uom))$/u;

function heading(text: string) {
  return text.split(/[，,（(]/u, 1)[0].replace(/([a-z\d])([A-Z])/g, "$1 $2").replace(/[_-]/g, " ").trim().toLowerCase();
}

// A measure can be identified even when its unit is ambiguous or missing.
export function quantityUnits(labels: ReadonlyMap<string, string>): Map<string, string | undefined> {
  const columns = [...labels].map(([key, label]) => ({ key, names: [heading(label), heading(key)] }));
  const units = columns.flatMap(({ key, names }) => {
    const scopes = names.filter(name => unitSuffix.test(name)).map(name => name.replace(unitSuffix, "").trim());
    return scopes.length ? [{ key, scopes, general: scopes[0] === "" }] : [];
  });
  const result = new Map<string, string | undefined>();
  const pending: string[] = [];
  for (const { key, names } of columns) {
    if (units.some(u => u.key === key)) continue;
    const subjects = names.map(name => name.replace(quantitySuffix, "").trim());
    const matching = units.filter(u => u.scopes.some(scope => scope && subjects.includes(scope)));
    // A qualified unit belongs to the matching measure. Two plausible units stay separate.
    if (matching.length === 1) result.set(key, matching[0].key);
    else if (names.some(name => quantitySuffix.test(name))) {
      result.set(key, undefined);
      if (!matching.length) pending.push(key);
    }
  }
  const assigned = new Set(result.values());
  const remaining = units.filter(u => u.general || !assigned.has(u.key));
  if (remaining.length === 1 && remaining[0].general)
    for (const key of pending) result.set(key, remaining[0].key);
  return result;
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
