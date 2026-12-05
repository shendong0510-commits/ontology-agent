type Fields = Record<string, unknown>;
type Parameter = { base: "date" | "timestamp"; array: boolean } |
  { base: "objectRef"; array: boolean; objectType: string };
export type FunctionParameters = { grouped: boolean; fields: Readonly<Record<string, Parameter>> };

const record = (value: unknown): Fields | undefined =>
  value !== null && typeof value === "object" && !Array.isArray(value) ? value as Fields : undefined;

export function dedicatedFunctionParameters(schema: Fields): FunctionParameters {
  const properties = record(schema.properties) ?? {};
  const grouped = record(record(properties.parameters)?.properties);
  const fields: [string, Parameter][] = [];
  for (const [name, input] of Object.entries(grouped ?? properties)) {
    const schema = record(input);
    const options = Array.isArray(schema?.anyOf) ? schema.anyOf : [schema];
    for (const option of options) {
      const field = record(option);
      const item = record(field?.items);
      const scalar = item ?? field;
      // Dedicated MCP tools publish an object parameter as a primary-key string.
      const match = String(scalar?.description ?? "").match(/^([A-Z][A-Za-z0-9]*) 主键/);
      if (match) fields.push([name, { base: "objectRef", objectType: match[1], array: !!item }]);
      else if (scalar?.type === "string" && (scalar.format === "date" || scalar.format === "date-time"))
        fields.push([name, { base: scalar.format === "date" ? "date" : "timestamp", array: !!item }]);
      else continue;
      break;
    }
  }
  return { grouped: !!grouped, fields: Object.fromEntries(fields) };
}

export function genericFunctionParameters(definition: Fields, version: string): FunctionParameters | undefined {
  const releases: unknown[] = Array.isArray(definition.releases) ? definition.releases : [];
  const release = [definition, ...releases.map(record)].find(item => item?.implementationVersion === version);
  if (!Array.isArray(release?.parameters)) return;
  const fields: [string, Parameter][] = [];
  for (const param of release.parameters) {
    const { apiName, dataType } = record(param) ?? {};
    const { base, array, objectType } = record(dataType) ?? {};
    if (typeof apiName !== "string" || typeof array !== "boolean") continue;
    if (base === "date" || base === "timestamp") fields.push([apiName, { base, array }]);
    if (base === "objectRef" && typeof objectType === "string") fields.push([apiName, { base, array, objectType }]);
  }
  return { grouped: true, fields: Object.fromEntries(fields) };
}

export function functionValues(args: Fields, parameters: FunctionParameters): Fields {
  return parameters.grouped ? record(args.parameters) ?? {} : args;
}
