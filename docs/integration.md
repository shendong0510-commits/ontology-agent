# Ontology Agent 接入与行动启用指南

## 从离线体验到接入平台

| 运行方式 | 入口与关键文件 | 数据、模型与写入边界 |
| --- | --- | --- |
| 离线静态前端 | `npm --prefix apps/web run dev -- --port 5175 --strictPort`，数据见 [`records.ts`](../apps/web/src/demo/records.ts) | 浏览器静态座椅回放，只读体验 |
| 本机车次演示 | [`workspace.py`](../examples/inbound-logistics/workspace.py)、[`local_catalog.py`](../examples/inbound-logistics/local_catalog.py)、[`trips.json`](../examples/inbound-logistics/trips.json) | 进程内模拟车次目录与本地规则解析，无需密钥，只读体验 |
| 接入兼容平台做只读问答 | [`connected_workspace.py`](../apps/server/src/ontology_agent/bootstrap/connected_workspace.py)、[`interactive_workspace.py`](../apps/server/src/ontology_agent/application/interactive_workspace.py)、[`transport.py`](../apps/server/src/ontology_agent/adapters/platform/transport.py) | 宿主应用提供用户身份、兼容平台 MCP 只读接口与外部模型，回答未预设业务问题 |
| 在受控演练入口启用行动 | [`actions.py`](../apps/server/src/ontology_agent/api/actions.py)、[`action_session.py`](../apps/server/src/ontology_agent/application/action_session.py)、[`action_preflight.py`](../apps/server/src/ontology_agent/application/action_preflight.py)、[`action_dispatch.py`](../apps/server/src/ontology_agent/application/action_dispatch.py)、[`action_reconcile.py`](../apps/server/src/ontology_agent/application/action_reconcile.py) | 配合 PostgreSQL 行动账本、双客户端委托与对应前端构建标记，支持预检、逐项确认、后台派发与原请求查证 |

**Python 模块搜索路径** [`apps/server/pyproject.toml`](../apps/server/pyproject.toml) 中配置了 `package = false`。本地示例入口 [`examples/inbound-logistics/workspace.py`](../examples/inbound-logistics/workspace.py) 启动时会把 `apps/server/src` 加入 `sys.path`。自己启动宿主进程前，请把 `apps/server/src` 加入 Python 模块搜索路径，例如设置 `PYTHONPATH=apps/server/src`。

## 业务问答怎样只读取证

普通问答按只读方式执行，模型提议与服务端取证核验分为两层。

1. **模型提议与出站审查** 通过 [`read_responses.py`](../apps/server/src/ontology_agent/adapters/models/read_responses.py) 的 `ResponsesReads` 和 [`read_tools.py`](../apps/server/src/ontology_agent/adapters/models/read_tools.py) 的 `ReadPacket` 调用外部模型时，发给模型的内容除业务问题与可见定义投影外，还可能带有服务端脱敏后的逐轮查证反馈 `ReadPacket.feedback`（匿名量值、时刻、计数或状态摘要）以及续问锚点 `ReadPacket.anchors`。每次出站字节都经过 `authorize(bytes)` 审查。模型可以组合查询、选择结果和跟进对象。记录原文、内部标识与平台令牌留在服务端。
2. **服务端按用户权限调 MCP** [`connected_workspace.py`](../apps/server/src/ontology_agent/bootstrap/connected_workspace.py) 的 `create_connected_workspace` 结合 [`transport.py`](../apps/server/src/ontology_agent/adapters/platform/transport.py) 的 `open_read_access`，由服务端持有当前用户短期令牌连接平台 `/mcp` 端点，非回环地址要求 HTTPS。连接前校验本体标识、应用名、发布号、协议标识与允许的只读工具契约，每次查询都在当前用户获准的本体范围内执行。
3. **程序校验结果并按需追查** [`interactive_workspace.py`](../apps/server/src/ontology_agent/application/interactive_workspace.py) 的 `investigate` 与 LangGraph 图 [`routing.py`](../apps/server/src/ontology_agent/agent/graph/routing.py) 里的 `ReadCycle`（`reason`、`execute`、`verify`）循环推进取证，服务端经 [`claim_verification.py`](../apps/server/src/ontology_agent/agent/delivery/claim_verification.py) 的 `present` 校验权限、口径与数值。当证据尚缺且额度有余时，服务端继续发起下一轮受控查询。模型草稿与核验数值不一致时以服务端核验结果为准，最终页面分开展示已完成查询的「核对过程」与可查看原始记录的「证据追溯」。

### 对接交互式取证

当前交互工具协议为 `interactive-reads.v21`。如果接入方单独校验出站请求，请同时核对工具声明和每轮允许调用的工具。用户明确要求跟进整体结果时，模型可以与首次 `read_set` 在同一批请求中调用一次无参数的 `request_follow_up`。它只记录本轮意图，不发起业务操作。仅查看定义不会关闭这个选项。首次查数、提出交付或澄清后，后续轮次的可调用列表中不再包含它。

正常交付时，跟进范围以 `deliver` 的选择为准。`follow_ups` 中每项的 `ref` 指向已选择的结果，`items` 只能引用该结果向模型展示过的匿名成员。空成员数组表示该结果整组。选择只影响建议对象，计算和排序仍以已核范围为准。旧提议可省略该字段。

如果对反馈中的工具名称做白名单校验，请包含 `request_follow_up`。声明被采纳后，服务端会返回 `{"tool":"request_follow_up","status":"ok"}`。另外两项布尔反馈的含义如下。

- `truncated` 表示匿名摘要只展示了部分内容。比如 100 笔只展示前 64 笔，服务端仍按实际核实的范围计算。
- `needs_label` 提示部分记录缺少可读称呼。模型可以沿获准的关系补查，名称由服务端从本次查到的记录填入。

`create_connected_workspace` 接入 `InteractiveReads` 时默认领取时限为 480 秒。可用 `lease_seconds` 显式设置时限。若能保证从每次领取起有一段固定的只读有效期，可传 `read_window_seconds` 进一步收紧。剩余时间不足时，服务端可先交付已核实的部分。时限不会延长凭据有效期。

开启进度后，交互入口默认区分普通读取、核算、规则和比较。兼容旧页面时可设 `detailed_progress=False`。用户展开“核对过程”查看本轮做过的操作，再从结论打开当前有权查看的原件。

## 启用受控行动

启用受控行动需要数据库、服务端宿主与前端构建同步配合。

### 1. 执行行动账本迁移

行动记录、确认状态与恢复信息由 [`action_ledger.py`](../apps/server/src/ontology_agent/adapters/postgres/action_ledger.py) 写入 PostgreSQL，启动前按顺序执行 `apps/server/migrations/` 下全部 SQL 迁移。

- 基础任务与会话表 [`0001_create_runs.sql`](../apps/server/migrations/0001_create_runs.sql) 至 [`0005_answer_command.sql`](../apps/server/migrations/0005_answer_command.sql)
- 行动账本与行动意图专用表 [`0006_action_ledger.sql`](../apps/server/migrations/0006_action_ledger.sql) 与 [`0007_action_intents.sql`](../apps/server/migrations/0007_action_intents.sql)

### 2. 装配宿主实例与两类委托

1. **挂载条件** [`api/actions.py`](../apps/server/src/ontology_agent/api/actions.py) 的 `mount_actions` 要求主工作台已配置 `scope` 与 `historical`，即受信应用范围与原件复核能力，并向 `create_workspace_app` 显式传入 `actions` 参数才会挂载行动路由。
2. **宿主实例化** [`action_session.py`](../apps/server/src/ontology_agent/application/action_session.py) 定义了 `ControlledActions` 与 `ActionGrant` 等配置类。接入方在自己的宿主代码里创建 `ControlledActions` 实例，传入 `ActionLedger`、`ActionConnection` 以及按当前成员实时鉴权的 `authorize` 回调，再交给 `create_workspace_app(..., actions=...)`，无需改动库文件。`ActionGrant` 显式声明允许的 `actionType`、发布号、时区以及分开控制的 `can_write` 和 `can_check`。
3. **两类客户端与委托范围** [`adapters/platform/actions.py`](../apps/server/src/ontology_agent/adapters/platform/actions.py) 导出 `ActionConnection`，实际定义与用途校验位于 [`adapters/platform/_action_wire.py`](../apps/server/src/ontology_agent/adapters/platform/_action_wire.py)。`ActionConnection` 要求配置两个不同的客户端标识 `read_client` 与 `submit_client`，并按用途申请对应委托。
   - `agent_read` 委托使用 `read_client`，申请 `platform:read`，用于发现目录、`describe_action`、`list_action_candidates` 与只读前置核查。
   - 可提交预检 `validate_action`、提交 `submit_action` 与按原意图查证 `check_action` 均使用 `submit` 委托与 `submit_client`，同时携带 `platform:read` 和 `platform:submit`，需独立于普通只读凭据发放。停写后单独保留 `can_check` 时，按原意图查证依然受平台授权与 `submit` 委托约束。
4. **预检、后台派发与中断查证** 用户既可沿已有回答准备行动，也可在已授权入口手动选择行动起草。[`action_preflight.py`](../apps/server/src/ontology_agent/application/action_preflight.py) 在同一快照核对对象、归属、查重与数量边界并调用平台预检，展示预计变更与依据。人工逐项确认后，命令先写入行动账本，由 [`action_dispatch.py`](../apps/server/src/ontology_agent/application/action_dispatch.py) 在独立后台流程中二次鉴权、复检并领取一次性派发资格后调用 `submit_action`，请求期间不持数据库锁，资格消费后不再重发。提交中断或结果不明时，[`action_reconcile.py`](../apps/server/src/ontology_agent/application/action_reconcile.py) 按原请求通过 `check_action` 向平台查证处理结果。

### 3. 行动 API 端点

| 方法与路径 | 用途 |
| --- | --- |
| `POST /api/v1/action-runs` | 从已有回答或已授权手动入口准备行动草稿 |
| `POST /api/v1/runs/{runId}/drafts` | 修改草稿参数并重新预检 |
| `POST /api/v1/runs/{runId}/proposals/{proposalId}/decisions` | 逐项确认或拒绝待执行提议 |
| `POST /api/v1/runs/{runId}/cancellations` | 取消待消费的行动项 |
| `POST /api/v1/runs/{runId}/actions/{intentRef}/checks` | 显式触发对原请求的平台查证 |
| `GET /api/v1/action-runs/{runId}` | 读取行动任务当前快照与状态 |
| `GET /api/v1/action-runs/{runId}/evidence/{evidenceRef}` | 读取单项预检对应的依据明细 |

### 4. 构建受控演练前端

- [`vite.config.mjs`](../apps/web/vite.config.mjs) 中，`npm --prefix apps/web run build:workspace` 会把 `VITE_CONTROLLED_ACTIONS` 固定为 `0`，用于只读工作台构建。
- 构建带受控行动界面的演练前端时，设置 `VITE_ASK_RUN=1`、`VITE_ANSWER_RUN=1`、`VITE_REHEARSAL=1`、`VITE_CONTROLLED_ACTIONS=1`，然后运行 **`npm --prefix apps/web run build`**，不要使用 `build:workspace`。构建产物会写入 `oa-workspace` 与 `oa-actions` 标记。
- [`workspace_host.py`](../apps/server/src/ontology_agent/api/workspace_host.py) 的 `_build` 启动时会核对前端 `oa-actions` 标记与服务端 `actions` 装配一致后才允许启动。前端 [`main.tsx`](../apps/web/src/main.tsx) 经 [`features/decisions/session.ts`](../apps/web/src/features/decisions/session.ts) 的 `trustedDesktop` 校验顶层窗口与宿主标记后，再挂载 [`Preparation.tsx`](../apps/web/src/features/decisions/Preparation.tsx)、[`ActionCards.tsx`](../apps/web/src/features/decisions/ActionCards.tsx) 与 [`ActionEditor.tsx`](../apps/web/src/features/decisions/ActionEditor.tsx)。这套演练构建加回环宿主面向受控演练环境，多用户生产部署需由应用侧提供认证与受信宿主。

## 接入方需要装配什么

| 装配项 | 源码入口与参数 | 接入方职责与参数来源 |
| --- | --- | --- |
| 用户身份与可见性 | `create_connected_workspace` 的 `authenticate`、`authorize`、`visible`、`scope`、`historical` | 接入应用自有登录鉴权系统，按当前用户绑定 `RunPrincipal` 与 `DeliveryAccess` |
| 平台 MCP 只读连接 | `open_read` 调用 `open_read_access`（`url`、`token`、`protocol`、`ontology`、`application`、`version`、`artifacts`、`max_requests`、`timeout`） | 从兼容平台（如 [ontology-platform](https://github.com/shendong0510-commits/ontology-platform) 消费应用接入信息与 `contracts/mcp/dist/`）获取 `/mcp` 地址、本体与发布标识及只读契约，传入当前用户短期令牌 |
| 任务策略与额度 | `WorkspacePolicy`（`release`、`zone`、`kinds`、`max_requests`、`reads_left`、`model_calls`、`max_pages`、`max_bytes`、`directory_bytes`） | 由应用按当前发布、业务时区与单次查证预算上限显式设定 |
| 外部模型与外发审查 | `ResponsesReads`（`api_key`、`input_budget`、`output_budget`、`max_output_tokens`、`timeout`、`authorize`、`audit`）与 `InteractiveReads` / `ModelDispatch` | 接入方保管模型 API Key、预算，并通过 `authorize(bytes)` 逐次审查包含问题、定义、脱敏反馈与锚点的出站载荷 |
| 受控行动（按需启用） | 宿主实例化 `ControlledActions`、`ActionGrant` 与 `ActionConnection`（`read_client`、`submit_client`、`delegate`） | 执行 PostgreSQL 迁移、分离只读与提交客户端委托、在平台侧分别配置权限，并与演练前端构建标记对齐 |
| 宿主与模块路径 | `create_workspace_app` 与 `PYTHONPATH` | 启动自建宿主前把 `apps/server/src` 加入模块搜索路径，内置宿主运行于 `127.0.0.1` 单人回环，生产环境由业务应用托管认证与同源宿主 |

## 联调核对与切换业务

装配完成后可对照 [`examples/inbound-logistics/workspace.py`](../examples/inbound-logistics/workspace.py) 的结构，重点验证五项场景。

1. **权限与出站隔离** 使用不同数据范围的用户令牌提问，确认未授权对象与敏感列不在回答中出现，且模型出站载荷不含用户令牌。
2. **过程与来源一致性** 展开「核对过程」确认列出的均为已完成查询，点击关键数字确认「证据追溯」显示的记录编号、数量、单位与数据时点与平台一致。
3. **数量拦截与修改重检** 针对已授权行动输入超限数量，例如 A2 车次分配 35 套时填入 36 套，确认在核对数量时被拦下，改为 35 套后通过平台预检并显示预计变更与右侧依据。
4. **单次提交与中断查证** 逐项确认提交后确认平台新建一张操作记录。模拟提交超时或网络中断，确认系统按原请求调用 `check_action` 查证结果，不会重复写入。
5. **停写退化** 撤销 `can_write` 或暂停新写入后，确认无法准备或提交新行动，持有 `can_check` 且具备平台 `submit` 查证授权的原主体仍可查看并查证已有行动。

更换另一套遵循兼容 MCP 契约的业务本体定义时，问答与行动的核心代码、确认界面和账本均可复用。上游平台需先为新业务建好对象、关系、口径、行动预检规则与权限并审批发布，接入方再同步更新 `WorkspacePolicy`、连接参数与工具契约。
