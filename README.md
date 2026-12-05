# Ontology Agent

[![Checks](https://github.com/shendong0510-commits/ontology-agent/actions/workflows/check.yml/badge.svg)](https://github.com/shendong0510-commits/ontology-agent/actions/workflows/check.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Ontology Agent 是一个基于 Pi Agent Core 的本体问答 Agent。** 它通过 [Ontology Platform](https://github.com/shendong0510-commits/ontology-platform) 的只读 MCP 查询业务对象、关系和函数，用业务人员的问法回答问题。每条已核实的回答都带本轮查询的引用，点开引用就能核对返回行，以及该行的来源系统和原始记录号。

> 一厂上午那批车门线束到齐了没？

![Agent 回答车门线束已到齐，列出两次各 55 套的签收。右侧打开了第二次签收的 WMS 原始记录。](docs/images/inbound-agent-evidence.jpg)

这是平台仓库的入厂物流示例，查询时点设为 12 月 2 日下午 2 点。Agent 查到仓库分两次各签收 55 套，判断已经到齐。右侧打开的是第二次签收的凭证：仓库系统（WMS）记录的签收时间是 11:26，同步进平台的时间是 11:28。把时点改成上午 11 点再问，只能查到第一次签收。

## 主要功能

- **只引用本轮查到的记录**：Agent 交卷时，程序逐条核对引用的调用编号、行号和字段，记录时间不在问题所说的时段里也不算数。核对通过才标“已核实”。对象不明确时列出候选请你选，核对不通过时不给结论。
- **按查询时点取数**：每条记录分开业务发生时间和同步进平台的时间。按历史时点提问时，只能用到当时已经同步的记录。
- **权限跟随消费范围**：Agent 只通过只读 MCP 查询，能看哪些对象、属性、关系和函数，由平台管理员发布的消费范围决定。
- **常见问题走业务函数**：平台登记的业务函数各带几条业务问法。Agent 按问句挑出最相近的函数优先调用，没有合适的函数时再自己组合对象和关系查询。
- **每轮可以回放**：平台开启追踪后，按时间线查看模型请求、工具调用和平台查询。点回答里的引用号，会展开产生这条记录的那次查询。
- **给出处置入口**：问到怎么处理时，有行动预览权限的用户会拿到一条预填好的平台表单链接，在平台核对后自己提交。
- **接着上一问追问**：平台按提问人保存对话，追问沿用这段对话的对象和查询时点。
- **模型可以替换**：内置 DeepSeek，也可以连接支持流式工具调用的 OpenAI 兼容网关。

## 可以这样问

下面的问题都在入厂物流示例上、用同一个查询时点问过。前五个得到已核实的回答；最后一个的“卡扣”对应两种物料，Agent 能按厂分清时逐厂回答，分不清时先请你选。

| 业务人员会问 | 用到的能力 |
| --- | --- |
| 一厂上午那批车门线束到齐了没？ | 按查询时点把要货、运单和仓库签收对起来，引用原始签收记录 |
| 那车按时到了吗？晚在哪一环？ | 接着上一问的那批货追查，找到最早晚点的环节 |
| 安驰送一厂那车座椅为啥晚了？司机怎么说的？ | 业务函数算出各环节的晚点，带出同车次的运输异常和司机上报 |
| 恒固今早送的门板卡扣少了几件？供应商说啥时候补？ | 仓库少收时，查出少了几件，再找到供应商答应补发的数量和时间 |
| 瑞联这周到了几票，晚了几票？ | 按票汇总到厂情况，每票附签到记录 |
| 两个厂今天要的卡扣，仓库收到了吗？ | 能按厂分清物料时逐厂对照签收，分不清时列出候选请你选 |

## 快速开始

需要 Node.js 24。在仓库根目录安装依赖，查看命令行入口，然后运行本地测试。

```sh
npm ci
node src/cli.ts --help
npm run check
```

`check` 运行 TypeScript 类型检查和使用模拟模型、MCP 响应的测试，可以在配置 API Key 之前运行。

## 向自己的本体提问

**在网页中使用。** 将本仓库以 `ontology-agent` 为目录名放在平台仓库旁边，并在本仓库运行 `npm ci`。管理员在平台的「接入 Agent → 问答模型」配置模型服务和凭证，业务人员打开「Ontology Agent」即可在自己的消费范围内提问。其他安装位置通过平台环境变量 `ONTOLOGY_AGENT_ENTRY` 指定 `src/web-turn.ts` 的绝对路径。

**在命令行中使用。** 先从平台的已发布消费范围签发令牌，通过进程环境提供 `ONTOLOGY_CONSUMER_TOKEN` 和模型凭证。下面的命令对应平台仓库的 `examples/inbound-logistics/` 示例，初始化并启动示例档案后在本仓库运行。

```powershell
$env:ONTOLOGY_MCP_ORIGIN = 'http://127.0.0.1:8026'
$env:ONTOLOGY_MCP_PROFILE = 'inbound-test'
node src/cli.ts ask "一厂上午那批车门线束到齐了没？" --as-of 2026-12-02T11:00:00+08:00 --time-zone Asia/Shanghai
```

使用 `chat` 可以连续追问。命令行每轮把回答写入 `answer.txt`，把工具调用和返回行写入 `trace.json`，默认放在系统临时目录，也可以用 `ONTOLOGY_AGENT_RUNS_DIR` 指定目录。[命令行与运行记录](docs/cli.md#对已发布的本体提问)

## 回放

平台开启追踪后，网页回答下的「回放」按时间线列出预检索、模型请求、工具调用和提交答复。下图展开的是查出这笔收货记录的那次查询，能看到平台请求号、返回行数和读取时用的本体版本。

![问“恒固今早送的门板卡扣少了几件？”的回放。时间线列出模型请求和每次查询，展开的一行是查出这笔收货记录的那次查询，显示平台请求号、返回行数、本体版本和被回答引用的记录。](docs/images/agent-replay.jpg)

## 工作方式

平台提供网页和数据查询服务。Agent 从只读 MCP 获取当前身份可用的工具，先定位问题里的业务对象，再按需查询关系或调用函数，最后依据返回行核验回答里的每个引用。[从问句到原始凭证](docs/architecture.md)

![平台用 SQLite 保存本体定义和版本，用 DuckDB 读取业务数据。Agent 经过平台的只读 MCP 查询对象、关系和函数，并核验凭证。](docs/images/platform-agent-overview.webp)

## 选择模型

网页使用平台保存的配置。独立命令行读取 `ONTOLOGY_AGENT_MODEL`，单次调用可以用 `--model` 覆盖。用 `models` 查看安装的 Pi 版本支持的 DeepSeek 模型及当前配置对应的实际模型 ID。

```powershell
$env:ONTOLOGY_AGENT_MODEL = 'deepseek/deepseek-v4-pro'
node src/cli.ts models
```

命令行使用 DeepSeek 时从 `DEEPSEEK_API_KEY` 读取密钥。连接兼容网关时，模型名写作 `openaiCompatible/<模型 ID>`，服务地址和密钥分别由 `ONTOLOGY_AGENT_GATEWAY_URL`、`ONTOLOGY_AGENT_GATEWAY_KEY` 提供。网关需要支持流式 Chat Completions 和工具调用。[模型适配器](src/model.ts)

## 文档

- [问答如何得到凭证](docs/architecture.md) · `src/turn/` 中的对象定位、工具守卫、提示词、答卷核验和跨轮记忆。
- [命令行与评测](docs/cli.md) · 运行记录、作业配置、无模型定位、批测和费用。
- [贡献指南](CONTRIBUTING.md) · 源码位置和本地检查。

## 反馈与联系

欢迎在本仓库的 [GitHub Issues](https://github.com/shendong0510-commits/ontology-agent/issues) 提交问题和功能建议。项目交流可邮件联系作者 [shendong020510@163.com](mailto:shendong020510@163.com)。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
