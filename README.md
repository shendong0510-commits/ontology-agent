# Ontology Agent

基于 Pi Agent Core 的只读业务 Agent。它通过 MCP 发现当前账号可以查询的对象、关系和业务函数，查询实际记录，再生成带行号引用的回答。这个仓库独立提供命令行、网页问答入口和评测工具。业务模型、函数实现和示例数据由 Ontology Platform 的档案提供。

## 开始使用

需要 Node.js 24。首次克隆后在仓库根目录运行以下命令，只需在安装依赖时联网。

```sh
npm ci
node src/cli.ts models
npm run check
```

`models` 显示当前配置和实际模型 ID，`check` 执行类型检查及本地测试。要先看一次回答如何核对到原始记录，可阅读[凭证测试](test/web-receipts.test.ts)。

## 向自己的本体提问

先在 Ontology Platform 发布包含目标类型和字段的消费范围，签发消费令牌。给 Agent 进程提供 `ONTOLOGY_MCP_ORIGIN`（平台地址）、`ONTOLOGY_MCP_PROFILE`（档案名）、`ONTOLOGY_CONSUMER_TOKEN`，使用 DeepSeek 时另需 `DEEPSEEK_API_KEY`。`node src/cli.ts ask "问句"` 查询一次，`node src/cli.ts chat` 开始多轮对话。

将本仓库以 `ontology-agent` 为目录名放在平台仓库旁边，即可按平台说明接入网页问答。其他安装位置通过平台进程的 `ONTOLOGY_AGENT_ENTRY` 指定本仓库的 `src/web-turn.ts`。网页回答里的引用能打开原始记录和业务时点；命令行通过 `--as-of` 复查历史状态。需要可运行的案例时，使用平台仓库中的 `examples/inbound-logistics/`。 [命令行问答](docs/cli.md#对已发布的本体提问)

进行重复测试时，可以给测试档案单独签发消费令牌，把 `ONTOLOGY_AGENT_RUNS_DIR` 设为仓库外的绝对路径。每次运行分别保存回答、工具返回行和评测报告。 [测试记录的位置](docs/cli.md#批量评测)

## 选择模型

网页在平台的「接入 Agent → 问答模型」配置提供方，业务用户可以在同一对话的输入框中为下一问选择模型。平台把本轮模型和凭据交给单轮工作进程。命令行的 `ask` 和 `chat` 读取 `ONTOLOGY_AGENT_MODEL`，单次可用 `--model` 覆盖。用 `models` 查看本地 Pi 的 DeepSeek 目录与实际模型 ID。

```powershell
$env:ONTOLOGY_AGENT_MODEL = 'deepseek/deepseek-v4-pro'
node src/cli.ts models
```

DeepSeek 使用 `DEEPSEEK_API_KEY`。兼容网关使用 `openaiCompatible/<模型 ID>` 及 `ONTOLOGY_AGENT_GATEWAY_URL`、`ONTOLOGY_AGENT_GATEWAY_KEY`，需支持流式 Chat Completions 与工具调用。网页由平台注入这些值。每条提问绑定登录者的消费范围，辅助建模的提供方单独配置。 [模型适配器](src/model.ts)

## 文档

- [问答如何得到凭证](docs/architecture.md) · 对象定位、关联查询、会话和证据核验。
- [命令行与评测](docs/cli.md) · 运行记录、作业配置、无模型定位、批测和费用。
- [贡献指南](CONTRIBUTING.md) · 源码位置和本地检查。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
