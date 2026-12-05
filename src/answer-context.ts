import type { DayPeriod } from "./day-period.ts";
import type { Resolution } from "./grounding.ts";
import type { CallRecord } from "./ontology.ts";
import { entityReference, shown, type Entity, type Submission } from "./receipts.ts";

type NameReceipt = { ref: string; call: CallRecord; entity: Entity };

export function answerContext(answer: Submission, calls: readonly CallRecord[], mentions: Resolution[], period: DayPeriod | undefined, zone: string) {
  const names: NameReceipt[] = [];
  const notes: string[] = [];
  if (answer.mode === "records") {
    for (const match of mentions) {
      if (!match.nameMatch || match.candidates.length !== 1 || !["exact", "prefix", "contains"].includes(match.status)) continue;
      const candidate = match.candidates[0];
      const call = calls.find(c => c.id === match.call && c.tool === "find_objects" && !c.error);
      const row = call?.rows[candidate.row];
      const entity = row && entityReference({ ...row, objectType: call?.arguments.objectType });
      if (!call || !entity || entity.type !== match.type || entity.key !== candidate.key ||
          names.some(n => n.entity.type === entity.type && n.entity.key === entity.key)) continue;
      const ref = call.id + "/" + candidate.row;
      names.push({ ref, call, entity });
      notes.push("按" + entity.title + "查 [" + ref + "]。");
    }
    const citations = answer.sources.length ? " [" + answer.sources.map(s => s.call).join("、") + "]" : "";
    if (answer.window) {
      const w = answer.window, end = w.lt ?? w.lte;
      if (period && w.lt && Date.parse(w.gte) === Date.parse(period.gte) && Date.parse(w.lt) === Date.parse(period.lt))
        notes.push(`“${period.term}”按 ${period.date} ${period.start} 至 ${period.end}（${period.timeZone}，含起不含止）查询${citations}。`);
      else if (end) notes.push(`查询时段为 ${shown(w.gte, zone)} 至 ${shown(end, zone)}（${zone}，${w.lt ? "含起不含止" : "含起止"}）${citations}。`);
    } else if (period) {
      notes.push(`本轮“${period.term}”指 ${period.date} ${period.start} 至 ${period.end}（${period.timeZone}，含起不含止）${citations}。`);
    }
  }
  return { names, message: notes.join("\n") };
}
