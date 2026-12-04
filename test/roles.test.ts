import assert from "node:assert/strict";
import test from "node:test";
import { propertyRoles, rolesOf, provenance, voucherFields } from "../src/roles.ts";

test("unassigned names grant no provenance, and roles follow the scoped property, not its spelling", () => {
  const values = { sourceSystem: "old", sourceRecordId: "old", origin: "ERP", number: "R2", seen: "2030-06-01T00:00:00Z" };
  const legacy = propertyRoles({ properties: Object.keys(values).map(apiName => ({apiName})) });
  assert.deepEqual(voucherFields(legacy), []);
  assert.deepEqual(provenance(values, legacy), []);
  const roles = rolesOf([{apiName:"Sample",properties:[
    {apiName:"origin",semanticRole:"sourceSystem"},{apiName:"number",semanticRole:"sourceRecordId"},
    {apiName:"seen",semanticRole:"knowledgeTime"},
  ]}]).get("Sample");
  assert.deepEqual(provenance(values, roles), [{system:"ERP",recordId:"R2",ingestedAt:values.seen}]);
});
