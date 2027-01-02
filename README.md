# Ontology Agent

Ontology Agent 是一款基于业务本体的智能助手，支持自然语言问答与受控行动。Agent 按企业定义的业务规则查询数据、计算结果。回答中的数字可以追溯到原始记录。需要办理业务时，用户先查看预计改动，逐项确认后再执行。

Agent 通过 MCP 连接 [Ontology Platform](https://github.com/shendong0510-commits/ontology-platform) 等兼容平台，按当前用户的权限获取业务定义与操作接口。

[核心能力](#核心能力) · [系统架构](#系统架构) · [快速开始](#快速开始) · [入厂物流示例](#入厂物流示例) · [接入与代码](#接入与代码) · [社区与许可](#社区与许可)

![三栏工作台界面，左侧会话、中间问答、右侧证据追溯](assets/workbench.png)

这是本机可独立运行的离线只读界面，点击回答中带编号的数字，右侧会展开对应的原始记录与依据。

## 核心能力

- **用自然语言提问**　你可以直接提出临时的业务问题。Agent 根据你的权限查询数据，再根据查到的结果决定下一步查什么。
- **逐笔比较与跟进**　多笔记录按对象列出，方便对照差异。需要跟进时，Agent 可根据每笔记录的进度和时限提出建议，并注明所引用的业务说明。
- **核对答案的依据**　展开核对过程，查看已完成的查询、核算、规则核对和比较。点击结论旁的序号或明细表中的一行，在「证据追溯」里核对原始记录、对象关系和计算依据。缺少依据时，只影响单项的原因会显示在对应结论旁，影响整体判断的缺项会在汇总处说明。
- **确认后再执行**　用户可以从回答中发起操作，也可以直接选择已获授权的操作。平台完成预检后，Agent 展示预计变更，用户逐项确认后再提交。提交中途断线时，系统按原请求向平台查询结果。
- **接入其他业务**　当新本体的接口和计算规则保持兼容时，切换本体配置和授权数据后，可以沿用同一套 Agent。

## 系统架构

![业务问答与受控行动双路径架构图](assets/architecture.webp)

服务端基于 FastAPI 和 LangGraph。外部模型根据本体定义和脱敏后的查询结果，建议下一步查什么。服务端按当前用户的权限查询数据，再按业务规则计算结果。平台令牌与原始业务明细不会发送给外部模型。

需要执行业务操作时，用户逐项确认后的指令会先写入 PostgreSQL 行动账本，再由独立的后台流程向平台提交。架构与接入细节见 [接入指南](docs/integration.md)。

## 快速开始

| 使用方式 | 需要什么 | 能做什么 |
| --- | --- | --- |
| 离线前端 | Node 24 | 浏览静态工作台并查看依据，只读体验 |
| 本地演示服务 | Node 24、uv、Python 3.15 | 启动本地 Python 服务，按编号查询模拟数据，只读体验 |
| 接入平台与模型 | 兼容的本体平台、外部模型和用户登录 | 用自然语言查询真实业务数据，默认只读 |

启用受控行动还需要 PostgreSQL 行动账本、独立的平台提交权限，以及支持受控行动的前端。构建和配置步骤见 [接入指南](docs/integration.md)。

### 运行离线样例

安装 Node 24 后，在仓库根目录运行下面两条命令，即可打开离线工作台。

```sh
npm --prefix apps/web ci
npm --prefix apps/web run dev -- --port 5175 --strictPort
```

打开 [http://127.0.0.1:5175](http://127.0.0.1:5175)，示例操作见 [离线界面与本地演示](#离线界面与本地演示)。

### 启动本地演示

完成上面的 `npm --prefix apps/web ci` 后，准备 uv 和 Python 3.15，从仓库根目录执行以下命令构建工作台并启动本地演示服务，默认监听 8765 端口。

```sh
npm --prefix apps/web run build:workspace
cd apps/server
uv run --locked python ../../examples/inbound-logistics/workspace.py --dist ../web/dist
```

打开 [http://127.0.0.1:8765/#ask](http://127.0.0.1:8765/#ask) 可以按编号查询单个字段。示例问题和模拟数据见 [离线界面与本地演示](#离线界面与本地演示)。

## 入厂物流示例

以下示例均使用入厂物流模拟数据。

### 离线界面与本地演示

离线工作台展示了总装一线的座椅到料情况。产线在 2026 年 12 月 20 日 16 点需要 200 套主驾座椅。截至当天 15:40（北京时间），已确认可用 **120 套**，还差 **80 套**。

点击回答中的 **120 套**，右侧会列出 60、40、20 套三笔交接，其中 40 套和 20 套来自同一车次 P2 的两次交接。

剩余的 80 套分布在三辆车上。A1 车上的 20 套正在卸货，A3 载着 25 套排队等候，A2 车上的 35 套预计 16:40 才能到厂。

启动本地演示服务后，打开 [http://127.0.0.1:8765/#ask](http://127.0.0.1:8765/#ask) 可以按编号查询单个字段。输入“运输车次编号 TRIP-1220-A2 的车次状态是什么？”会返回“在途”，换成 `TRIP-1220-A3` 会返回“已签到排队”。模拟数据与脚本位于 `examples/inbound-logistics/` 下的 `trips.json`、`workspace.py` 和 `local_catalog.py`，修改模拟记录后重启服务即可生效。

### 接入平台后给 A2 建处置单

在接入本体平台与行动账本的隔离联调环境中，用户可以针对预计晚到的 A2 车次起草主驾座椅异常处置单。

A2 这趟车只分配了 **35 套**。填入 **36 套** 时会在数量核对环节被拦下，改为 **35 套** 才通过平台预检。

![A2 车次主驾座椅入厂物流异常处置单的待确认界面](assets/action.png)

进入待确认页面后，7 项预检条件已全部通过，右侧附带核查依据。此时可以修改参数重新预检、拒绝本项，或确认提交。确认后，平台会新建一张处置单，后续由业务人员跟进。

<details>
<summary>二线 16:40 要的仪表线束，现在用料点能用多少件？不够的话厂内主仓够补吗？</summary>

**用料点已确认可用 0 件。即使用上主仓的 20 件，仍缺 30 件。**

该示例接入了在线模型与本体平台，使用入厂物流模拟数据。截至北京时间 2026-12-20 15:40，50 件仪表线束虽然在 15:39 完成入账，但用料点可用时间未填，按规则不算已交接。厂内主仓在 15:30 的库存快照显示有 20 件可用，算上这 20 件仍缺 30 件。点击收货行可以查看 `GR-1220-122` 未计入的细节，图中展开的是主仓 20 件的库存记录。

![接入在线模型与平台核对仪表线束缺料并展开主仓 20 件记录](assets/shortage.png)

</details>

## 接入与代码

把 Agent 接入业务系统或启用受控行动的完整步骤见 [接入指南](docs/integration.md)。内置工作区服务仅监听本机 `127.0.0.1` 供单人使用，多人环境需要由业务应用提供登录认证。阅读源码可以从下面几个文件入手。

| 文件 | 主要职责 |
| --- | --- |
| [connected_workspace.py](apps/server/src/ontology_agent/bootstrap/connected_workspace.py) | 配置平台连接、用户鉴权与单次查询上限 |
| [interactive_workspace.py](apps/server/src/ontology_agent/application/interactive_workspace.py) | 用 LangGraph 推进多轮查证，分开整理核对过程与证据 |
| [read_responses.py](apps/server/src/ontology_agent/adapters/models/read_responses.py) | 对接外部模型接口，将模型输出转为结构化查询建议 |
| [actions.py](apps/server/src/ontology_agent/api/actions.py) · [action_session.py](apps/server/src/ontology_agent/application/action_session.py) | 挂载行动路由，定义行动授权配置与会话校验 |
| [action_dispatch.py](apps/server/src/ontology_agent/application/action_dispatch.py) · [action_reconcile.py](apps/server/src/ontology_agent/application/action_reconcile.py) | 在后台提交已确认的行动，中断后按原请求查询平台结果 |
| [workspace_host.py](apps/server/src/ontology_agent/api/workspace_host.py) | 本地 FastAPI 应用入口，托管前端页面与服务端路由 |

## 社区与许可

- 缺陷反馈与功能讨论请提交至 [GitHub Issues](https://github.com/shendong0510-commits/ontology-agent/issues)
- 参与协作前可先查阅 [贡献指南](CONTRIBUTING.md)、[行为准则](CODE_OF_CONDUCT.md) 与 [安全反馈说明](SECURITY.md)
- 本项目采用 MIT 许可，详见 [LICENSE](LICENSE)
