import type { ScopeGuidance } from "./ontology.ts";

type Fields = Record<string, unknown>;
export type DayPeriod = {
  term: string; date: string; timeZone: string; start: string; end: string; gte: string; lt: string;
  field?: { objectType: string; property: string };
};

function localTime(format: Intl.DateTimeFormat, instant: number) {
  const p = Object.fromEntries(format.formatToParts(instant).map(part => [part.type, Number(part.value)]));
  return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute);
}

// Convert each endpoint independently, including local days containing a UTC offset change.
function utcTime(format: Intl.DateTimeFormat, wall: number) {
  let guess = wall;
  for (let i = 0; i < 4; i++) {
    const difference = wall - localTime(format, guess);
    if (!difference) return new Date(guess).toISOString();
    guess += difference;
  }
}

function minute(clock: string) {
  const [h, m] = clock.split(":").map(Number);
  return (h < 24 && m < 60) || (h === 24 && !m) ? h * 60 + m : NaN;
}

const dayOffsets: Record<string, number> = { 前天: -2, 昨天: -1, 今天: 0, 今早: 0, 明天: 1, 后天: 2 };
const clauses = (text: string, marker: RegExp) => text.match(marker)?.[1]?.split(/[；;]/u) ?? [];

export function resolveDayPeriod(question: string, asOf: string, zone: string, guide: ScopeGuidance | undefined, catalog: Fields[]): DayPeriod | undefined {
  const rule = guide?.text.match(/日内时段(?:[（(]([^()（）]+)[）)])?\s*[：:]\s*([^。\n]+)/u);
  if (!guide || !rule || !Number.isFinite(Date.parse(asOf))) return;
  // A narrower clock time, another named day, or a range needs its own interpretation.
  if (/周[一二三四五六日天]|星期|上周|下周|本周|[零一二三四五六七八九十\d]+[年月日号]|[点时]半|[〇零一二两三四五六七八九十\d]+\s*[点时]|\d:\d{2}|\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b/u.test(question)) return;
  const offsets = [...new Set([...question.matchAll(/前天|昨天|今天|今早|明天|后天/gu)]
    .map(([s]) => dayOffsets[s]))];
  if (offsets.length > 1) return;
  const matches = rule[2].split(/[；;]/u).flatMap(clause => {
    const spec = clause.trim().match(/^([^=]+?)\s*=\s*(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})$/u);
    const term = spec?.[1].split("/").map(s => s.trim()).filter(s => s && question.includes(s)).sort((a,b) => b.length - a.length)[0];
    return spec && term ? [{ term, start: spec[2], end: spec[3] }] : [];
  });
  if (matches.length !== 1) return;
  const { term, start, end } = matches[0];
  const from = minute(start), to = minute(end);
  if (!(from < to)) return;
  const timeZone = rule[1]?.trim() ?? zone;
  let format;
  try {
    format = new Intl.DateTimeFormat("en-GB", { timeZone, year: "numeric", month: "2-digit",
      day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  } catch { return; }
  const day = 86_400_000, midnight = (Math.floor(localTime(format, Date.parse(asOf)) / day) + (offsets[0] ?? 0)) * day;
  const gte = utcTime(format, midnight + from * 60_000), lt = utcTime(format, midnight + to * 60_000);
  if (!gte || !lt) return;
  const fields = clauses(guide.text, /时段字段\s*[：:]\s*([^。\n]+)/u).flatMap(clause => {
    const spec = clause.trim().match(/^([^=]+?)\s*=\s*([A-Za-z]\w*)\.([A-Za-z]\w*)$/u);
    if (!spec || !spec[1].split("/").some(s => s.trim() && question.includes(s.trim()))) return [];
    const doc = catalog.find(d => d.apiName === spec[2]);
    return Array.isArray(doc?.properties) && doc.properties.some(p =>
      p.apiName === spec[3] && p.dataType?.base === "timestamp" && p.semanticRole !== "knowledgeTime")
      ? [{ objectType: spec[2], property: spec[3] }] : [];
  });
  return { term, start, end, date: new Date(midnight).toISOString().slice(0, 10), timeZone, gte, lt,
    ...(fields.length === 1 && { field: fields[0] }) };
}

export type CalendarRange = { term: string; startDate: string; endDate: string; gte: string; lt: string };

export function resolveCalendar(question: string, asOf: string, zone: string, implicitDay = false): CalendarRange | undefined {
  const instant = Date.parse(asOf);
  if (!Number.isFinite(instant)) return;
  let formatter: Intl.DateTimeFormat;
  try {
    formatter = new Intl.DateTimeFormat("en-GB", { timeZone: zone, year: "numeric", month: "2-digit",
      day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  } catch { return; }
  const unit = 86_400_000;
  const today = Math.floor(localTime(formatter, instant) / unit) * unit;
  let start = today, end = today, term = "";
  const explicit = [...new Set(question.match(/\b\d{4}-\d\d-\d\d\b/g) ?? [])];
  const relative = [...new Set([...question.matchAll(/前天|昨天|今天|今早|明天|后天/gu)].map(m => dayOffsets[m[0]]))];
  const week = question.match(/本周|这周|这个星期|本星期/u)?.[0];
  if (explicit.length + relative.length + Number(!!week) > 1) return;
  if (explicit.length) {
    term = explicit[0]; start = end = Date.parse(term + "T00:00:00Z");
    if (!Number.isFinite(start) || new Date(start).toISOString().slice(0,10) !== term) return;
  } else if (week) {
    term = week;
    start -= ((new Date(today).getUTCDay() + 6) % 7) * unit;
  } else if (relative.length) {
    term = question.match(/前天|昨天|今天|今早|明天|后天/u)![0]; start = end = today + relative[0] * unit;
  } else if (/上周|下周|星期|周[一二三四五六日天]|[年月日号]/u.test(question.replace(/单号|编号|型号|日期/gu, ""))) return;
  else if (implicitDay || /上午|下午|一早|早上|中午/u.test(question)) term = "业务当日";
  else return;
  const gte = utcTime(formatter, start), lt = utcTime(formatter, end + unit);
  if (!gte || !lt) return;
  return { term, startDate: new Date(start).toISOString().slice(0, 10), endDate: new Date(end).toISOString().slice(0, 10), gte, lt };
}
