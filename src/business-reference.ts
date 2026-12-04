import type { openOntology } from "./ontology.ts";
import type { WebSubmission } from "./web-receipts.ts";

type Session = Awaited<ReturnType<typeof openOntology>>;
export type BusinessRead = {
  lookupRows: { type: string; keys: string[]; fields: string[] }[];
  mode: "records" | "clarify";
  deliveryPerformance?: boolean;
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
  if (plan.deliveryPerformance) {
    const checkIns = new Map<string, number>();
    for (const [id, event] of values) {
      if (!id.startsWith("StopEvent/")) continue;
      const time = Date.parse(String(event.occurredAt));
      const stop = String(event.stopId);
      if (!Number.isFinite(time)) throw new Error("Missing delivery check-in");
      checkIns.set(stop, Math.min(time, checkIns.get(stop) ?? Infinity));
    }
    let total = 0, punctual = 0;
    for (const [id, line] of values) {
      if (!id.startsWith("WaybillLine/")) continue;
      const request = values.get("InboundRequestLine/" + line.requestLineId);
      const deadline = Date.parse(String(request?.arrivalWindowEnd));
      const arrived = checkIns.get(String(line.deliveryStopId));
      if (!Number.isFinite(deadline) || arrived == null) throw new Error("Incomplete link between order and delivery");
      total++;
      if (arrived <= deadline) punctual++;
    }
    summary = "已到 " + total + " 票，准时 " + punctual + " 票，晚到 " + (total - punctual) + " 票。";
  }
  return { submission, summary };
}
