# 贡献指南

每份需求从 `main` 新建 `req/<编号>-<短名>` 分支，并在该分支提交改动。
需求规定的检查通过后，将分支合并回 `main`，再把 `main` 推送到 `origin/main`。
推送成功后，删除已合并的本地需求分支。

使用 Node.js 24，在仓库根目录运行 `npm ci`。`npm run check` 执行 TypeScript 类型检查和 Node 测试，使用本地模型响应和测试 MCP。只改凭证渲染时，可先运行 `node --test test/web-receipts.test.ts`。

| 改动 | 源码 | 回归测试 |
| --- | --- | --- |
| 模型和命令参数 | [模型适配器](src/model.ts)、[CLI](src/cli.ts) | [模型用例](test/model.test.ts) |
| 工具循环和结构化答案 | [工具循环](src/agent.ts)、[答卷核验](src/evidence.ts) | [Agent](test/agent.test.ts)、[核验](test/evidence.test.ts) |
| 消费范围、对象定位、关联查询 | [消费会话](src/ontology.ts)、[定位](src/locate.ts)、[查询规划](src/planner.ts) | [MCP](test/ontology.test.ts)、[定位](test/locate.test.ts)、[规划](test/planner.test.ts) |
| 业务问答和凭证 | [在线问答](src/live.ts)、[网页答复](src/web-receipts.ts) | [问答](test/live.test.ts)、[凭证](test/web-receipts.test.ts) |
| 评测、费用与中断 | [批测入口](src/bench.ts) | [批测用例](test/bench.test.ts) |

沿用相邻 TypeScript 模块的双引号、两个空格缩进和显式 `.ts` 导入。程序由 Node 直接运行，使用可擦除的类型语法。涉及分页、历史时点或模型别名时，注释说明代码需要保留的约束。单测用足以重现差异的一两条记录，原始账号、令牌和查数记录由部署环境管理。

修改消费协议时，在平台仓库运行相应的 REST 或 MCP 契约测试。提交说明写清可观察的行为变化、验证命令，以及现有调用方需要调整的地方。

Pi MCP 1.7.0 将 `cross-spawn` 固定在 7.0.6。根包的 `overrides` 让它使用包含 Windows 修复的 7.1.2。升级 Pi MCP 后，用 `npm ls cross-spawn` 和 `npm audit` 检查上游实际解析到的版本，再决定是否移除这项覆盖。 [GitHub 安全公告](https://github.com/advisories/GHSA-ghv9-86vm-4v8m)
