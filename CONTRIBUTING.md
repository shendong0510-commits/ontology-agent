# 参与贡献

欢迎通过问题反馈、文档改进或 Pull Request 参与 Ontology Agent。使用问题、缺陷报告与功能建议可直接提交至 [GitHub Issues](https://github.com/shendong0510-commits/ontology-agent/issues)。

## 提交流程

- 缺陷修复、文档完善或小范围改动可直接提交 Pull Request，在说明里写明改动影响与本地验证结果。
- 涉及服务端查证链路、受控行动账本、平台连接契约或宿主边界的改动，建议先开 Issue 对齐方案再动手。
- 提交代码前请检查工作区，将模型 API Key、用户令牌、本机配置与私有业务数据保留在仓库之外。

## 本地验证方法

提交代码前，按修改范围从仓库根目录运行以下验证命令。

### 前端类型检查与两种构建

准备 Node 24 并完成 `npm --prefix apps/web ci`。

```sh
npm --prefix apps/web run build
npm --prefix apps/web run build:workspace
```

### 后端语法检查

准备 uv 与 Python 3.15。

```sh
uv run --project apps/server --locked python -m compileall apps/server/src examples/inbound-logistics
```

### 本地演示核验

- 改动前端展示或离线样例时，按 [运行离线样例](README.md#运行离线样例) 启动服务并打开 [http://127.0.0.1:5175](http://127.0.0.1:5175)，验证三栏布局以及点击 120 套展开三条交接记录的交互。
- 改动工作台构建、宿主或本地演示时，按 [启动本地演示](README.md#启动本地演示) 启动服务并打开 [http://127.0.0.1:8765/#ask](http://127.0.0.1:8765/#ask)，验证输入“运输车次编号 TRIP-1220-A2 的车次状态是什么？”返回“在途”，以及 `TRIP-1220-A3` 返回“已签到排队”。

## 许可

向本仓库提交的贡献按现有 MIT 许可对外发布，详见 [LICENSE](LICENSE)。涉及安全问题时请先阅读 [SECURITY.md](SECURITY.md)。
