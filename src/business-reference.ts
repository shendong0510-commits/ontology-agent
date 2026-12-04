import type { openOntology } from "./ontology.ts";
import type { WebSubmission } from "./web-receipts.ts";

type Session = Awaited<ReturnType<typeof openOntology>>;
export type BusinessRead = {
  lookupRows: { type: string; keys: string[]; fields: string[] }[];
  mode: "records" | "clarify";
  comparison?: {
    link: { type: string; thresholdKey: string; eventKey: string };
    threshold: { type: string; time: string };
    event: { type: string; key: string; time: string };
    format: string;
  };
};

// Only identities, field names and pairings come from the SQL locator. Read each
// requested value again under the consumer's scope and business time.
export async function businessRead(session: Session, plan: BusinessRead) {
  const sources: WebSubmission["sources"] = [];
  const highlights: NonNullable<WebSubmission["highlights"]> = [];
  const values = new Map<string, Record<string, unknown>>();
  for (const group of plan.lookupRows) {
    const doc = session.catalog.find(type => type.apiName === group.type);
    if (!doc || !group.keys.length) throw new Error("Missing scoped business lookup");
    const { entry } = await session.lookup("search_objects", {
      objectType: group.type,
      query: { filter: { property: doc.primaryKey, op: "in", value: group.keys },
        select: group.fields, pageSize: group.keys.length },
    });
    for (const row of entry.rows) values.set(group.type + "/" + row.primaryKey, row.properties as Record<string, unknown>);
    const rows = group.keys.map(key => entry.rows.findIndex(row => row.primaryKey === key));
    if (entry.rows.length !== group.keys.length || rows.includes(-1)) throw new Error("Incomplete reference records");
    sources.push({ call: entry.id, rows, fields: group.fields });
    for (const row of rows) highlights.push({ call: entry.id, row, fields: group.fields });
  }
  const submission: WebSubmission = plan.mode === "clarify"
    ? { mode: "clarify", reason: "需要明确对象", sources }
    : { mode: "records", sources, highlights: highlights.slice(0, 5) };
  let summary = "";
  if (plan.comparison) {
    const { link, threshold, event: eventSpec, format } = plan.comparison;
    const checkIns = new Map<string, number>();
    for (const [id, event] of values) {
      if (!id.startsWith(eventSpec.type + "/")) continue;
      const time = Date.parse(String(event[eventSpec.time]));
      const stop = String(event[eventSpec.key]);
      if (!Number.isFinite(time)) throw new Error("Missing event time");
      checkIns.set(stop, Math.min(time, checkIns.get(stop) ?? Infinity));
    }
    let total = 0, punctual = 0;
    for (const [id, line] of values) {
      if (!id.startsWith(link.type + "/")) continue;
      const request = values.get(threshold.type + "/" + line[link.thresholdKey]);
      const deadline = Date.parse(String(request?.[threshold.time]));
      const arrived = checkIns.get(String(line[link.eventKey]));
      if (!Number.isFinite(deadline) || arrived == null) throw new Error("Incomplete comparison records");
      total++;
      if (arrived <= deadline) punctual++;
    }
    summary = format.replace("{total}", String(total)).replace("{within}", String(punctual)).replace("{over}", String(total - punctual));
  }
  return { submission, summary };
}
