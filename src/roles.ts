export type Role = "sourceSystem" | "sourceRecordId" | "occurredAt" | "knowledgeTime" | "plannedAt";
export type PropertyRoles = Partial<Record<Role, string>>;
type Fields = Record<string, unknown>;
const roles = new Set<Role>(["sourceSystem", "sourceRecordId", "occurredAt", "knowledgeTime", "plannedAt"]);

export function propertyRoles(type?: Fields): PropertyRoles {
  const assigned: PropertyRoles = {};
  for (const prop of Array.isArray(type?.properties) ? type.properties : []) {
    if (typeof prop?.apiName === "string" && roles.has(prop.semanticRole)) assigned[prop.semanticRole as Role] = prop.apiName;
  }
  return assigned;
}

export function rolesOf(catalog: readonly Fields[]) {
  return new Map(catalog.map(type => [String(type.apiName), propertyRoles(type)]));
}

export function voucherFields(roles?: PropertyRoles): string[] {
  if (!roles) return [];
  return [roles.sourceSystem, roles.sourceRecordId, roles.knowledgeTime, roles.occurredAt].filter((f): f is string => !!f);
}

export function provenance(values: Fields, roles?: PropertyRoles) {
  if (!roles?.sourceSystem || !roles.sourceRecordId) return [];
  const system = values[roles.sourceSystem], recordId = values[roles.sourceRecordId];
  if (typeof system !== "string" || typeof recordId !== "string") return [];
  const occurred = roles.occurredAt && values[roles.occurredAt], known = roles.knowledgeTime && values[roles.knowledgeTime];
  return [{ system, recordId, ...(typeof occurred === "string" && { occurredAt: occurred }),
    ...(typeof known === "string" && { ingestedAt: known }) }];
}
