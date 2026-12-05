# Ontology Agent

Ontology Agent 基于 Pi Agent Core，通过 [Ontology Platform](https://github.com/shendong0510-commits/ontology-platform) 的只读 MCP 查询业务对象、关系和函数。每条已核实的回答都带本轮查询的引用。打开网页里的引用，就能核对返回行，以及该行提供的来源系统和原始记录号。

按关联对象汇总时，回答可展示该组的原始记录样本和完整性。消费范围可发布领域指引。可见目录较大时，Agent 先按关键词找类型，再读取属性。每轮的预检索结果供定位，回答继续引用正式查询。[问答流程](docs/architecture.md)

> 一厂上午那批车门线束到齐了没？

这批料要了 110 套。在标注了同步时间的入厂物流评测档案里问这句话，上午 11 点只能查到仓库签了 55 套。下午 2 点再查，第二笔 55 套也有了。图中点开的是第二笔的凭证，仓库系统（WMS）记录的签收时间为 11:26，同步时间为 11:28。可以用平台仓库的 `examples/inbound-logistics-evaluation/prepare.py` 重建这份档案。

![Agent 回答车门线束已到齐，列出两次各 55 套的签收。右侧打开了第二次签收的 WMS 原始记录。](docs/images/inbound-agent-evidence.jpg)

接着问“那车按时到了吗？晚在哪一环？”，Agent 沿着同一批料找到运输记录。约定最晚 10:00 到厂，车辆 10:06 签到。再往前看，最早记录到的晚点发生在供应商提货签到，比预约截止晚了 32 分钟。

## 开始使用

需要 Node.js 24。在仓库根目录安装依赖，查看命令行入口，然后运行本地测试。

```sh
npm ci
node src/cli.ts --help
npm run check
```

`check` 运行 TypeScript 类型检查和使用模拟模型、MCP 响应的测试，可以在配置 API Key 之前运行。[凭证测试](test/web-receipts.test.ts)

## 向自己的本体提问

**在网页中使用。** 将本仓库以 `ontology-agent` 为目录名放在平台仓库旁边，并在本仓库运行 `npm ci`。管理员在平台的「接入 Agent → 问答模型」配置提供方。打开「Ontology Agent」即可在登录身份的消费范围内提问，也可以在同一会话中给下一问选模型。平台按提问人保存对话，左侧对话栏可以打开旧对话接着问。其他安装位置通过平台环境变量 `ONTOLOGY_AGENT_ENTRY` 指定 `src/web-turn.ts` 的绝对路径。

**在命令行中使用。** 先从平台的已发布消费范围签发令牌，通过进程环境提供 `ONTOLOGY_CONSUMER_TOKEN` 和模型凭证。下面的命令对应平台仓库的 `examples/inbound-logistics/` 示例。初始化并启动示例档案后，在 Agent 仓库运行。

```powershell
$env:ONTOLOGY_MCP_ORIGIN = 'http://127.0.0.1:8026'
$env:ONTOLOGY_MCP_PROFILE = 'inbound-test'
node src/cli.ts ask "一厂上午那批车门线束到齐了没？" --as-of 2026-12-02T11:00:00+08:00 --time-zone Asia/Shanghai
```

使用 `chat` 可以连续追问。在线命令行每轮把回答写入 `answer.txt`，把工具调用和返回行写入 `trace.json`。默认位置在系统临时目录，也可用 `ONTOLOGY_AGENT_RUNS_DIR` 指向独立的测试目录。[命令行与运行记录](docs/cli.md#对已发布的本体提问)

平台问答可逐步显示每次查询的结果条数。询问怎么处理时，有行动预览权限的用户还能得到一条预填表单链接，打开平台核对后即可提交。[查询进度与行动预览](docs/architecture.md)

### 常见问题走业务函数

平台发布的业务函数各带几条业务问法，比如晚点追查函数登记了“这批货晚到是什么原因？司机上报过什么？”。每轮 Agent 按问句做词法匹配，最多挑三个函数放在提示最前面，模型优先调用它们；没有合适的函数时，再自己组合对象和关系查询。答复的 `usedFunctions` 列出实际引用的函数。[问法推荐](src/turn/verified-questions.ts)

### 每轮可以回放

平台开启追踪后，网页回答下的「回放」按时间线列出预检索、模型请求、工具调用和提交答复。点回答里的引用号，会展开产生这条记录的那次查询，能看到平台请求号、返回行数和读取时用的发布版本。

![问“恒固今早送的门板卡扣少了几件？”的回放。时间线列出模型请求和每次查询，展开的一行是查出这笔收货记录的那次查询，显示平台请求号、返回行数、本体版本和被回答引用的记录。](docs/images/agent-replay.jpg)

### Agent 从哪里取数

网页和数据查询服务由 Ontology Platform 提供。Agent 从只读 MCP 获取当前身份可用的工具，定位业务对象，按需查询关系或调用函数，再依据返回行核验回答里的引用。[从问句到原始凭证](docs/architecture.md)

![平台用 SQLite 保存本体定义和版本，用 DuckDB 读取业务数据。Agent 经过平台的只读 MCP 查询对象、关系和函数，并核验凭证。](docs/images/platform-agent-overview.webp)

按名称或编码定位对象需要平台只读工具 `find_objects`。名称或标题的精确、前缀、包含匹配只有一个候选时，会按其完整名称继续查。多个名称候选、模糊纠错和不完整的编号仍须确认。答复中标出实际采用的名称和范围指引约定的时段。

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
