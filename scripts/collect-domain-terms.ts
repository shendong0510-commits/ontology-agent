import { spawnSync } from "node:child_process";
import { writeFile } from "node:fs/promises";
import { join, resolve } from "node:path";

const repository = process.argv[2];
if (!repository) throw new Error("Usage: node scripts/collect-domain-terms.ts <platform-repository>");
const platform = resolve(repository);
const executable = join(platform, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
const collect = `
import ast, inspect, json
from pathlib import Path
import yaml
from tests.fixtures import bindings, functions
ontology = yaml.safe_load(Path("examples/inbound-logistics/ontology.yaml").read_text("utf-8"))["ontology"]
# The fixture factory selects resources by name. Read its own names to include new definitions.
names = {n.value for module in (bindings, functions) for n in ast.walk(ast.parse(inspect.getsource(module)))
         if isinstance(n, ast.Constant) and isinstance(n.value, str)}
docs = [d for group in ("objectTypes", "linkTypes", "functionSignatures") for d in ontology.get(group, [])]
docs.extend(functions.library_documents(*names))
terms = set()
for doc in docs:
    if doc["kind"] in ("objectType", "linkType", "functionSignature"):
        for item in [doc, *doc.get("properties", [])]:
            terms.update(item[key] for key in ("apiName", "displayName"))
print(json.dumps(sorted(terms), ensure_ascii=True))
`;
const result = spawnSync(executable, ["-B", "-X", "utf8", "-c", collect], { cwd: platform, encoding: "utf8" });
if (result.error || result.status !== 0) throw result.error ?? new Error(result.stderr);
const terms = new Set<string>(JSON.parse(result.stdout));
for (const word of ["批次", "班次", "线束", "运单", "签收", "要货", "供应商", "车辆", "图书", "借阅", "分馆", "约定时间", "交付时段"]) terms.add(word);

const allowed = {
  description: "JSON Schema 和工具说明", category: "评测题型", "行号": "查询结果的行选择",
  "原始记录号": "跨域凭证标签", "单位": "跨域度量字段", "同步时间": "凭证可见时点",
  code: "协议错误码和标识符", id: "请求与工具调用通用标识", name: "工具和属性通用名称", status: "通用状态",
  unit: "计量单位", sourceSystem: "平台凭证语义角色", sourceRecordId: "平台凭证语义角色",
  ingestedAt: "旧平台凭证角色兼容", occurredAt: "旧平台凭证角色兼容",
  "来源系统": "跨域凭证标签", "数量": "通用计量", "名称": "对象名称",
};
const file = { terms: [...terms].sort(), allowed };
await writeFile(new URL("../test/fixtures/domain-terms.json", import.meta.url), JSON.stringify(file, null, 2) + "\n");
