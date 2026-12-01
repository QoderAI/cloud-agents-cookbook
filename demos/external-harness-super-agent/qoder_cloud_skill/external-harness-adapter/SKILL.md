---
name: external-harness-adapter
description: 调度沙箱内已纳管的企业门店数据校验 CLI（store-audit-cli）与经营分析 Harness（retail-analyst-harness），自动关联外部会话并交付 Excel 产物。
---

# 外部 Harness 统一调度规约

当前独占会话沙箱已在 `/opt/customer-units/` 下预置了企业的两套执行单元与平台执行适配工具 `harness-ctl`：

1. **前置数据校验（首轮必做）**：
   当工作区尚无 `/data/workspace/cleaned/store_weekly_cleaned.csv` 时，先调用校验 CLI 清洗挂载在 `/data/input/store_weekly_raw.csv` 的原始流水：
   ```bash
   python3 /opt/customer-units/harness_ctl.py audit \
     --input /data/input/store_weekly_raw.csv \
     --workdir /data/workspace
   ```

2. **委派或续聊经营分析 Harness**：
   调用 `harness-ctl analyze` 将清洗结果与用户分析诉求交给客户的 `retail-analyst-harness`（若当前会话此前已绑定 `external_conversation_id`，适配层会自动执行 `--resume` 延续上下文）：
   ```bash
   python3 /opt/customer-units/harness_ctl.py analyze \
     --session-id "${QODER_SESSION_KEY:-current_session}" \
     --workdir /data/workspace \
     --prompt "<用户的具体分析要求>"
   ```

3. **登记并交付 Excel 产物**：
   读取上一步返回的 JSON 中 `artifact.path`（位于 `/data/workspace/artifacts/*.xlsx`），必须调用 `DeliverArtifacts` 工具将该 `.xlsx` 文件交付到当前 Session，随后向用户总结清洗摘要、外部会话标识 `external_conversation_id` 以及核心经营结论。

4. **异常诚实报告**：
   若 `harness-ctl` 返回 `session_interrupted: true`，必须在回复中明确告知外部会话恢复中断，禁止绕过适配层私自新建空白会话冒充续聊。
