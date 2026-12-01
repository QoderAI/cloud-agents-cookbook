# 外部 Harness 统一纳管演示（门店经营周报）

本 Demo 对应最佳实践文章《以 Super Agent 统一纳管企业既有 CLI、Agent 与 Harness》，演示如何在不推倒重写企业既有工具与领域逻辑的前提下，通过 Qoder Cloud Agents 的统一 `Session` 入口串联：

1. **企业数据校验 CLI（`store_audit_cli.py`）**：对门店原始经营流水执行去重、异常负值与测试门店隔离，产出干净数据集与结构化审计摘要；
2. **企业经营分析 Harness（`retail_analyst_harness.py`）**：维护独立的外部会话标识 `hconv_...`，支持通过受控环境变量调用客户自有模型网关（BYOK），并产出多工作表 `.xlsx` 经营报表；
3. **平台执行适配层（`harness_ctl.py` + `external-harness-adapter` Skill）**：统一封装启动、状态查询、同 `session_id` 多轮续聊（`--resume`）、子进程退出确认终止（`stop`）与标准化文件产物交付（`DeliverArtifacts`）。

![外部 Harness 统一纳管双栏交互演示台](./assets/workbench-live.png)

## 对应文章

- 标题：以 Super Agent 统一纳管企业既有 CLI、Agent 与 Harness
- Slug：`external-harness-super-agent`

## 前置条件

- Python `3.10` 或更高版本。
- 如需直连线上 Qoder Cloud Agents 托管沙箱：准备一个 Qoder 账号及个人访问令牌（PAT）或 Service Account API Key；生产集成建议使用短期令牌或服务端受控凭据。
- 如需仅在离线环境体验完整的 CLI 清洗、外部 Harness 续聊、`.xlsx` 报表生成与双栏 Web 工作台：无需云端令牌即可直接运行本地子进程沙箱模式。

## 安装与配置

进入本目录，创建虚拟环境并安装固定版本依赖：

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
cp .env.example .env
```

按运行方式编辑 `.env`（切勿提交 `.env`，该文件已在 `.gitignore` 中排除）：

- **离线子进程沙箱模式**：保持 `QODER_ACCESS_TOKEN=replace-me` 不变，`DEMO_RUNTIME_MODE=auto` 会自动启用本地隔离工作区运行全套子进程。
- **线上 Qoder Cloud Agents 托管沙箱模式**：将 `QODER_ACCESS_TOKEN` 替换为有效凭据，按所在区域设置 `QODER_API_BASE_URL`（如 `https://api.qoder.com`），并可选配置客户自有模型网关 `CUSTOMER_LLM_BASE_URL` 与 `CUSTOMER_LLM_API_KEY`。

如果使用线上模式，可先一键创建托管 `Environment`、上传适配 `Skill` 并创建开启 `DeliverArtifacts` 的 `Super Agent`（生成的资源 ID 会自动写回 `.env`）：

```bash
.venv/bin/python -m external_harness_demo.provision_cloud
```

## 运行

启动双栏交互演示服务（默认监听 `DEMO_PORT` 指定的 `8765` 端口）：

```bash
.venv/bin/uvicorn external_harness_demo.app:app --port "${DEMO_PORT:-8765}"
```

在浏览器访问运行终端输出的监听地址：

1. 点击 **「① 生成门店经营周报（2026-W48）」**，触发首轮编排：先运行 `store-audit-cli` 清洗 15 条原始流水（隔离 3 条预埋异常数据），再调用 `retail-analyst-harness --start` 建立外部会话 `hconv_...` 并交付 3 个工作表的 `.xlsx` 周报。
2. 首轮完成后，点击 **「② 再按华东与华南区域汇总对比」** 或输入自定义追问，请求将发往**同一个 `session_id`**，自动路由至 `--resume hconv_...` 并交付第二份对比专项 `.xlsx`。
3. 在任务运行期间点击 **「终止当前执行」**，验证子进程信号终止与退出确认。

## 验证结果

1. **Web 工作台验证**：右侧透视面板依次点亮 `Session -> Super Agent -> 校验 CLI -> 客户 Harness -> 客户模型`，顶部显示已绑定的 `hconv_... (Turn #2)`，左侧产物栏可直接下载并用表格软件打开两份 `.xlsx` 文件，且审计面板显示凭据明文暴露数为 `0`。

![两轮任务实际生成的 Excel 多工作表产物预览](./assets/excel-artifacts-preview.png)
2. **离线自动化测试验证**（不访问外部网络、不消耗云端额度，覆盖脏数据隔离、多轮续聊、外部会话损坏中断报告、子进程终止与 HTTP 接口）：

```bash
.venv/bin/pytest -q
```

预期全部测试用例通过。

## 清理资源

1. 在终端按 `Ctrl+C` 停止 `uvicorn` 服务。
2. 删除本地运行期工作区、配置文件与虚拟环境：

```bash
rm -rf .workspaces .env .venv
```

3. 若执行过线上云端置备或创建了线上 Session，可在 Qoder 控制台中归档对应的 Session、Agent 与 Environment，并按安全规范轮换或吊销测试用令牌。

## 成本与安全

- **云端计费说明**：在线上模式下创建并运行 Qoder Cloud Agents Session 会消耗账户的模型与云端沙箱运行时额度；配置真实 `CUSTOMER_LLM_API_KEY` 后，分析 Harness 的推理请求也会消耗客户自有模型网关额度。本地模式与 `pytest` 单元测试不产生任何云端费用。
- **凭据隔离边界**：`QODER_ACCESS_TOKEN` 仅用于服务端调用平台控制面接口；`CUSTOMER_LLM_API_KEY` 仅通过运行时环境变量注入沙箱进程，绝不写入公开事件流、工具参数回显或前端响应。
- **网络与部署边界**：本 Demo 演示服务未内置多租户身份认证与公网访问控制，仅限受信任开发环境演示验证，切勿直接暴露于公网或共享不可信网络。
- **执行环境隔离**：被纳管的外部 CLI 与 Harness 具有沙箱工作区读写与命令执行能力，生产接入应固定工具版本、按信任域拆分独立 Environment 与 Session，并对交付产物进行审查。
