# 命令行与评测

`ONTOLOGY_AGENT_CATALOG_CHARS` 控制完整目录的字符上限，默认 6000。运行记录中 `catalogTier` 为 `full` 或 `compact`，`prefetch` 记录调用数和总毫秒数。CLI 或 09 评测可给 `ONTOLOGY_AGENT_ABLATE` 的逗号列表加入 `prefetch` 关闭预检索。网页服务固定使用正常配置。

在仓库根目录用 Node.js 24 运行 `npm ci`。`node src/cli.ts --help` 列出问答和定位命令。下面按运行时需要准备的东西区分入口。

| 目的 | 命令 | 需要准备 |
| --- | --- | --- |
| 确认模型配置 | `node src/cli.ts models` | 已安装的 Pi 模型目录，可离线查看 |
| 对已发布的本体提问、连续追问 | `node src/cli.ts ask "问句"` 或 `node src/cli.ts chat` | 运行中的平台、档案、消费令牌和所选模型的凭证 |
| 按固定工具、提示词和答卷契约跑作业 | `node src/cli.ts ask "问句" --content <目录> --model <模型>` | 平台连接，以及维护者提供的作业目录 |
| 只检查实体定位 | `node src/cli.ts locate <抽词JSON> --content <目录>` | 平台连接，以及配置了 `location` 的作业 |
| 批量对比结果和费用 | `node src/bench.ts` 加下文参数 | 题单、判分脚本、模型和费用上限 |

## 对已发布的本体提问

在平台发布消费范围，从目标档案签发令牌，向当前进程提供 `ONTOLOGY_CONSUMER_TOKEN`。调用 DeepSeek 时另提供 `DEEPSEEK_API_KEY`。将下面的地址、档案名、问题和时点换成自己的。平台仓库的 `examples/inbound-logistics/` 提供一套可直接运行的模拟数据及对应问句。

```powershell
$env:ONTOLOGY_MCP_ORIGIN = 'http://127.0.0.1:8015'
$env:ONTOLOGY_MCP_PROFILE = '<档案名>'
node src/cli.ts ask "<含对象名称或编号的业务问题>" --as-of 2026-12-02T14:00:00+08:00 --time-zone Asia/Shanghai
```

`--as-of` 指定带偏移或 `Z` 的业务时点。查询“当时知道什么”时填这个值，迟到入库的记录不会被当成已知事实。`--time-zone` 指定展示时区，命令行默认 UTC。在线 `ask` 和 `chat` 用 `--model` 覆盖 `ONTOLOGY_AGENT_MODEL`，再回退到内置默认值。`models` 同时输出当前配置名和实际调用的模型 ID。 [模型适配器](../src/model.ts)

要在同一时点追问，把上例的 `ask "问句"` 改为 `chat`，保留时点和时区，逐行输入问题，输入 `/exit` 结束。每轮在系统临时目录 `ontology-agent-runs/answer-*/` 下生成 `answer.txt` 和 `trace.json`。后者记载时点、发布版本、工具参数、请求编号与返回行。`--run-dir` 接受尚未创建的绝对路径，程序在其中为每轮创建一个 `answer-*` 子目录。 [在线入口](../src/live.ts) · [跨轮记忆](../src/turn/memory.ts)

询问处置方案时，`ask` 和 `chat` 也可返回供人工核对的相对表单地址。使用方须为相应行动配置消费范围并授予 `actions:preview`。链接以平台站点为基址，打开后可核对参数并提交。

通过平台接入网页时，`src/web-turn.ts` 从标准输入读取请求。省略 `protocol` 或传 `1` 返回一个 JSON。传 `2` 返回逐行 JSON，依次处理 `progress.step`，以 `result` 或 `failure` 结束。命令行 `ask` 和 `chat` 继续输出本轮最终回答。[子进程类型](../src/worker-protocol.ts)

## 按作业目录运行

作业使用显式的 `--model`，可选 `deepseek/<模型ID>` 或 `fake/<受信任的本地脚本路径>`。本地脚本模拟模型回复，工具查询仍连接真实的消费 MCP。脚本相对路径从运行命令的当前目录解析。

```powershell
node src/cli.ts ask "问题" --content "<作业目录>" --model "fake/<本地脚本路径>" --run-dir "<新的绝对路径>"
```

作业目录中的 `agent.json` 声明 `tools`、`instructions`、`answerSchema` 和 `dataTime`。`instructions` 指向提示文件，`answerSchema` 指向答卷的 JSON Schema，两个路径相对于作业目录。`dataTime.objectType` 和 `dataTime.property` 指明从平台哪个对象属性读取作业时点。可选字段有 `timeZone`、`defaultUnit` 和 `renderer`。渲染器是作业目录内受信任的 ES 模块，默认导出接收 `answer` 和渲染上下文的函数。 [命令入口](../src/cli.ts)

模型使用允许的工具查数，再通过 `submit_answer` 提交结构化答卷。程序按工具调用、行号及字段核验。一次核验失败还有一次修正机会。每次问答最多 12 轮模型请求、24 次模型工具调用。 [工具循环](../src/agent.ts) · [答卷核验](../src/evidence.ts)

| 输出 | 何时生成 |
| --- | --- |
| `calls.json`、`metrics.json` | 作业问答结束后，记录工具调用、运行结果、耗时和用量 |
| `answer.json` | 答卷通过核验时 |
| `message.txt` | 答卷通过且产生渲染正文时 |

未指定 `--run-dir` 时，作业在系统临时目录的 `ontology-agent-runs/job-*/` 写入结果。未能核实的问答返回非零退出码。

## 无模型定位

定位先调用平台 `find_objects` 查找原词，再按候选主键读取业务字段。若平台缺少该工具，命令提示“平台不支持对象检索，请升级平台”。

用 `locate` 可以单独排查“模型选错对象”还是“平台返回了多个同名对象”。作业的 `location` 指定 `startTypes`、`centerType`，以及标识和时间对应的属性。传入的 JSON 含 `terms`，可按需要附上 `time`。在 PowerShell 中把 JSON 文件读成一个参数即可。

```powershell
$terms = Get-Content -Raw -LiteralPath './terms.json'
node src/cli.ts locate $terms --content "<作业目录>"
```

`terms` 各项填 `type`、`kind` 和问句原词 `text`。`title` 匹配名称片段，`key` 匹配对象主键，`code` 匹配业务编码。`serial` 可用 `value` 指定规范化编号。时间已确定时在 `time.utc` 填带 `Z` 的 UTC 时刻。不确定的条件标为 `certain: false`。检查输出的 `candidates`、`unmatched` 和 `uncertain`，即可区分候选、未匹配条件和待确认信息。 [定位实现](../src/locate.ts) · [定位用例](../test/locate.test.ts)

## 批量评测

单次问答、连续对话、固定作业和批测共用环境变量 `ONTOLOGY_AGENT_RUNS_DIR`。把它设为测试工作区内的绝对路径，程序会分别创建 `answer-*`、`job-*` 或 `bench-*` 子目录。显式的 `--run-dir` 或 `--output` 优先。在线查询时将 `ONTOLOGY_MCP_ORIGIN`、`ONTOLOGY_MCP_PROFILE` 和消费令牌一并指向测试档案。

### 评测在线问答

准备一个包含 `questions.json` 的题目目录，以及包含 `oracle.py`、`grader.py` 的判分目录。每题填写 `id`、`split`、`question`、`asOf` 和 `timeZone`。多轮问题把后续问句按顺序放在 `followUps`。跑同一 `chat` 会话，费用累计、末轮判分。需要与另一版本比较时，可用 `--cli` 指定该版本的入口。

```powershell
node src/bench.ts --live --questions "<题目目录>" --evaluation-dir "<判分目录>" --python "<Python 路径>" --model deepseek/deepseek-v4-flash --repeat 1 --max-cost 1 --output "<新报告目录>"
```

### 评测固定作业

每题另填 `scenario`。场景脚本 `scenarios.py` 和判分脚本默认取自作业的 `evaluation/`，解释器默认取平台项目虚拟环境。可用 `--evaluation-dir` 和 `--python` 覆盖。题库、业务场景和判分数据由作业维护者提供。 [批测入口](../src/bench.ts)

```powershell
node src/bench.ts --questions "<题目目录>" --repeat 3 --model "fake/<本地脚本路径>" --content "<作业目录>" --platform-dir "<平台目录>" --max-cost 0
```

`--max-cost` 必填，真实模型要求正数。程序按已完成单次运行的用量估算费用，剩余额度不足已观察到的最高单次费用两倍时停止。首遍也可能超出预算。`--output` 可指定一个尚未创建的报告目录，省略时在系统临时目录生成。`report.json` 保留各题结果、工具或基础设施错误、用量和耗时。 [预算与判分测试](../test/bench.test.ts)


### 离线核验

平台仓库的 `examples/inbound-logistics-evaluation/run_baseline.py` 可以启动独立档案、签发临时消费令牌并运行参考查询。从已配置的测试档案直接运行时，提供消费 MCP 环境变量和只读判分用的 `ONTOLOGY_EVAL_WAREHOUSE`。

```text
node src/tamper.ts --questions "<题集目录>" --evaluation-dir "<平台评测目录>" --python "<平台 Python 解释器>" --output "<仓库外新目录>"
```

参考程序直接调用消费工具，使用网页相同的答卷核验和凭证渲染。报告列出原始答卷误拦数以及逐类篡改的可构造轮次和拦截数。`wrong-object` 用另一次查询真实返回的同类型对象替换所引行。真实模型用独立的 `bench.ts --live` 入口，只接收题目问句和查询时点。

## 离线题目核对

`src/tamper.ts` 的 `--questions` 接受平台入厂物流评测的开发集或保留集路径。对于 `v2/dev` 和 `v2/test`，参考程序根据数仓确定要查的对象，再通过消费 MCP 读取实际字段与函数结果。供应商准时票数由实际要货截止时间和到厂签到独立复算。用 `--verify-only` 可以核对题目和回执；完整启动命令见平台仓库的 `examples/inbound-logistics-evaluation/README.md`。

关联汇总的 CLI 凭证会列出聚合调用、组键、指标和成员样本。看到“样本，非全部”时，可用返回的原始记录号核对示例成员，组的总数以 `objectCount` 为准。
