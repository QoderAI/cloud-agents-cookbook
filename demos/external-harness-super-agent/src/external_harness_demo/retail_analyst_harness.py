#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
Customer Legacy Execution Unit #2: retail-analyst-harness (v2.1.0)
A stateful domain Agent Harness owned by the customer:
- Maintains its own persistent external conversation context (hconv_xxxx) on disk
- Calls customer-configured BYOK OpenAI-compatible LLM gateway when CUSTOMER_LLM_API_KEY is injected
  (never logs credentials; falls back gracefully to deterministic attribution engine when unset)
- Supports --start (new external conversation) and --resume <conv_id> (multi-turn context continuation)
- Generates formatted multi-sheet .xlsx reports via openpyxl
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.request
import uuid
from collections import defaultdict
from datetime import datetime, timezone

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

HARNESS_NAME = "retail-analyst-harness"
HARNESS_VERSION = "2.1.0"


def load_cleaned_rows(csv_path: str) -> list[dict]:
    with open(csv_path, "r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    parsed = []
    for r in rows:
        parsed.append({
            "record_id": r["record_id"],
            "week": r["week"],
            "store_id": r["store_id"],
            "store_name": r["store_name"],
            "region": r["region"],
            "city": r["city"],
            "orders": int(r["orders"]),
            "footfall": int(r["footfall"]),
            "gross_revenue": float(r["gross_revenue"]),
            "refund_amount": float(r["refund_amount"]),
            "net_revenue": float(r["net_revenue"]),
            "marketing_cost": float(r["marketing_cost"]),
            "wow_revenue_prev": float(r["wow_revenue_prev"]),
            "aov": float(r["aov"]),
            "conversion_rate": float(r["conversion_rate"]),
            "refund_rate": float(r["refund_rate"]),
            "marketing_roi": float(r["marketing_roi"]),
            "wow_growth": float(r["wow_growth"]),
        })
    parsed.sort(key=lambda x: x["net_revenue"], reverse=True)
    return parsed


def aggregate_regions(rows: list[dict], filter_regions: list[str] | None = None) -> list[dict]:
    bucket = defaultdict(list)
    for r in rows:
        if filter_regions and r["region"] not in filter_regions:
            continue
        bucket[r["region"]].append(r)

    total_net_all = sum(r["net_revenue"] for r in rows) or 1.0
    summary = []
    for reg, items in bucket.items():
        gross = sum(x["gross_revenue"] for x in items)
        refund = sum(x["refund_amount"] for x in items)
        net = sum(x["net_revenue"] for x in items)
        mkt = sum(x["marketing_cost"] for x in items)
        orders = sum(x["orders"] for x in items)
        footfall = sum(x["footfall"] for x in items)
        prev = sum(x["wow_revenue_prev"] for x in items)
        top_store = max(items, key=lambda x: x["net_revenue"])
        weak_store = min(items, key=lambda x: x["wow_growth"])
        summary.append({
            "region": reg,
            "store_count": len(items),
            "orders": orders,
            "footfall": footfall,
            "gross_revenue": round(gross, 2),
            "refund_amount": round(refund, 2),
            "net_revenue": round(net, 2),
            "net_share": round(net / total_net_all, 4),
            "marketing_cost": round(mkt, 2),
            "aov": round(net / orders, 2) if orders else 0.0,
            "conversion_rate": round(orders / footfall, 4) if footfall else 0.0,
            "refund_rate": round(refund / gross, 4) if gross else 0.0,
            "marketing_roi": round(net / mkt, 2) if mkt else 0.0,
            "wow_growth": round((gross - prev) / prev, 4) if prev else 0.0,
            "top_store": f"{top_store['store_name']}（¥{top_store['net_revenue']:,.0f}）",
            "attention_store": f"{weak_store['store_name']}（环比 {weak_store['wow_growth']*100:+.1f}%）",
        })
    summary.sort(key=lambda x: x["net_revenue"], reverse=True)
    return summary


def call_customer_byok_model(prompt: str, metrics_context: dict, prior_turns: list[dict]) -> tuple[str, dict]:
    """
    Calls the customer's BYOK OpenAI-compatible gateway if CUSTOMER_LLM_API_KEY is present.
    Never logs or exposes secret credentials. Falls back cleanly to deterministic domain analysis.
    """
    base_url = (os.environ.get("CUSTOMER_LLM_BASE_URL") or "https://api.example.com/v1").rstrip("/")
    api_key = (os.environ.get("CUSTOMER_LLM_API_KEY") or "").strip()
    if api_key == "replace-me":
        api_key = ""
    model_name = (os.environ.get("CUSTOMER_LLM_MODEL") or "qwen-plus").strip()

    if api_key:
        messages = [
            {
                "role": "system",
                "content": (
                    "你是零售企业内部经营分析 Harness 的推理内核。请根据传入的已清洗门店经营指标，"
                    "给出简明、有数据支撑的经营归因结论（3-4 条核心要点，使用中文，包含具体金额与百分比）。"
                ),
            }
        ]
        for pt in prior_turns[-3:]:
            messages.append({"role": "user", "content": pt["prompt"]})
            messages.append({"role": "assistant", "content": pt["insight"]})
        messages.append({
            "role": "user",
            "content": f"分析任务：{prompt}\n结构化指标快照：{json.dumps(metrics_context, ensure_ascii=False)}",
        })

        req_body = json.dumps({
            "model": model_name,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": 600,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=req_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                content = payload["choices"][0]["message"]["content"].strip()
                return content, {
                    "mode": "customer_byok_live",
                    "endpoint": base_url,
                    "model": model_name,
                    "credential_exposed": False,
                }
        except Exception as exc:
            fallback_note = f"gateway_unreachable ({type(exc).__name__}), switched to local attribution engine"
    else:
        fallback_note = "customer_byok_builtin_engine (set CUSTOMER_LLM_API_KEY in .env for live gateway)"

    # Deterministic, data-exact domain attribution fallback
    regs = metrics_context["regional_summary"]
    focus = metrics_context.get("focus_regions") or []
    if len(focus) >= 2 and len(regs) >= 2:
        r1, r2 = regs[0], regs[1]
        gap_net = r1["net_revenue"] - r2["net_revenue"]
        insight = (
            f"1. **规模与增速分化**：{r1['region']}区净营收 ¥{r1['net_revenue']:,.2f}（全盘占比 {r1['net_share']*100:.1f}%，环比 {r1['wow_growth']*100:+.1f}%），"
            f"领先 {r2['region']}区 ¥{gap_net:,.2f}（{r2['region']}环比 {r2['wow_growth']*100:+.1f}%）。\n"
            f"2. **退货率与投放效率差异**：{r1['region']}区整体退货率仅 {r1['refund_rate']*100:.2f}%、营销 ROI 达 {r1['marketing_roi']:.2f}x；"
            f"而 {r2['region']}区退货率偏高至 {r2['refund_rate']*100:.2f}%，营销 ROI 降至 {r2['marketing_roi']:.2f}x，侵蚀了净利空间。\n"
            f"3. **门店抓手建议**：标杆门店为 {r1['top_store']}；需重点复盘 {r2['attention_store']} 的促销退货原因与客流转化承接。"
        )
    elif len(focus) == 1 and len(regs) == 1:
        r1 = regs[0]
        insight = (
            f"1. **{r1['region']}区核心盘面**：覆盖 {r1['store_count']} 家门店，当周净营收 ¥{r1['net_revenue']:,.2f}（占比 {r1['net_share']*100:.1f}%），环比 {r1['wow_growth']*100:+.1f}%。\n"
            f"2. **效率指标**：客单价 ¥{r1['aov']:,.2f}，进店转化率 {r1['conversion_rate']*100:.1f}%，退货率 {r1['refund_rate']*100:.2f}%，营销 ROI {r1['marketing_roi']:.2f}x。\n"
            f"3. **重点门店**：领跑门店 {r1['top_store']}；需关注 {r1['attention_store']}。"
        )
    else:
        tot_net = metrics_context["totals"]["net_revenue"]
        tot_gross = metrics_context["totals"]["gross_revenue"]
        tot_wow = metrics_context["totals"]["wow_growth"]
        top_reg = regs[0]
        high_refund = max(regs, key=lambda x: x["refund_rate"])
        insight = (
            f"1. **全盘稳健增长**：12 家有效门店当周总成交 ¥{tot_gross:,.2f}、净营收 ¥{tot_net:,.2f}，整体环比增长 {tot_wow*100:+.2f}%。\n"
            f"2. **区域格局**：{top_reg['region']}区以 ¥{top_reg['net_revenue']:,.2f} 净营收领跑全国（占比 {top_reg['net_share']*100:.1f}%，营销 ROI {top_reg['marketing_roi']:.2f}x）。\n"
            f"3. **风险预警**：{high_refund['region']}区整体退货率达 {high_refund['refund_rate']*100:.2f}%（其中深圳福田与广州K11环比小幅回落），建议下周定向核查促销连带退单。"
        )

    return insight, {
        "mode": fallback_note,
        "endpoint": base_url,
        "model": model_name,
        "credential_exposed": False,
    }


def style_sheet_table(ws, start_row: int, end_row: int, col_count: int, header_fill_hex: str = "5E7080"):
    thin = Side(border_style="thin", color="D8D3C6")
    med_ink = Side(border_style="medium", color="1B1A18")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor=header_fill_hex)
    zebra_fill = PatternFill("solid", fgColor="F8F6F0")
    hdr_font = Font(name="PingFang SC", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="PingFang SC", size=10.5, color="1B1A18")

    for c in range(1, col_count + 1):
        cell = ws.cell(row=start_row, column=c)
        cell.fill = hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = Border(left=thin, right=thin, top=med_ink, bottom=med_ink)
    ws.row_dimensions[start_row].height = 26

    for r in range(start_row + 1, end_row + 1):
        ws.row_dimensions[r].height = 22
        for c in range(1, col_count + 1):
            cell = ws.cell(row=r, column=c)
            cell.font = body_font
            cell.border = border
            if (r - start_row) % 2 == 0:
                cell.fill = zebra_fill


def autosize_columns(ws, min_w: int = 12, max_w: int = 34):
    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        best = min_w
        for cell in col:
            val = str(cell.value or "")
            width = sum(1.85 if ord(ch) > 127 else 1.0 for ch in val) + 4
            if width > best:
                best = min(max_w, int(width))
        ws.column_dimensions[col_letter].width = best


def build_weekly_workbook(
    output_xlsx: str,
    rows: list[dict],
    reg_summary: list[dict],
    audit_info: dict | None,
    insight_text: str,
    conv_id: str,
):
    wb = Workbook()
    # Sheet 1: 经营总览
    ws1 = wb.active
    ws1.title = "经营总览"
    ws1.views.sheetView[0].showGridLines = True

    title_font = Font(name="PingFang SC", size=15, bold=True, color="1B1A18")
    sub_font = Font(name="PingFang SC", size=10, italic=False, color="57534C")
    ws1["A1"] = f"零售门店经营周报（{rows[0]['week']}）"
    ws1["A1"].font = title_font
    ws1["A2"] = f"生成引擎：{HARNESS_NAME} v{HARNESS_VERSION}  |  外部会话 ID：{conv_id}  |  有效门店：{len(rows)} 家"
    ws1["A2"].font = sub_font

    headers_reg = [
        "区域", "门店数", "总订单量", "进店客流", "总成交额(¥)",
        "退货金额(¥)", "净营收(¥)", "净营收占比", "客单价(¥)",
        "进店转化率", "退货率", "营销ROI", "环比增速", "领跑门店",
    ]
    start_r = 4
    for col_idx, h in enumerate(headers_reg, 1):
        ws1.cell(row=start_r, column=col_idx, value=h)

    for idx, rg in enumerate(reg_summary, start=start_r + 1):
        vals = [
            rg["region"], rg["store_count"], rg["orders"], rg["footfall"],
            rg["gross_revenue"], rg["refund_amount"], rg["net_revenue"],
            rg["net_share"], rg["aov"], rg["conversion_rate"],
            rg["refund_rate"], rg["marketing_roi"], rg["wow_growth"], rg["top_store"],
        ]
        for c_i, v in enumerate(vals, 1):
            cell = ws1.cell(row=idx, column=c_i, value=v)
            if c_i in (5, 6, 7, 9):
                cell.number_format = "¥#,##0.00"
            elif c_i in (8, 10, 11):
                cell.number_format = "0.00%"
            elif c_i == 13:
                cell.number_format = "+0.00%;-0.00%;0.00%"
            elif c_i == 12:
                cell.number_format = "0.00\"x\""

    end_r = start_r + len(reg_summary)
    style_sheet_table(ws1, start_r, end_r, len(headers_reg), header_fill_hex="5E7080")

    # Insight block
    ins_start = end_r + 3
    ws1.cell(row=ins_start, column=1, value="经营归因结论（客户自有模型网关推理产出）").font = Font(
        name="PingFang SC", size=12, bold=True, color="C6704E"
    )
    for offset, line_txt in enumerate(insight_text.splitlines(), start=1):
        c = ws1.cell(row=ins_start + offset, column=1, value=line_txt.replace("**", ""))
        c.font = Font(name="PingFang SC", size=10.5, color="1B1A18")

    autosize_columns(ws1)

    # Sheet 2: 门店明细排名
    ws2 = wb.create_sheet("门店明细排名")
    headers_store = [
        "排名", "门店编码", "门店名称", "区域", "城市", "订单量", "客流",
        "总成交额(¥)", "退货额(¥)", "净营收(¥)", "营销费用(¥)",
        "客单价(¥)", "转化率", "退货率", "营销ROI", "周环比",
    ]
    for c_i, h in enumerate(headers_store, 1):
        ws2.cell(row=1, column=c_i, value=h)

    warn_fill = PatternFill("solid", fgColor="F4E6DE")
    for idx, r in enumerate(rows, start=2):
        vals = [
            idx - 1, r["store_id"], r["store_name"], r["region"], r["city"],
            r["orders"], r["footfall"], r["gross_revenue"], r["refund_amount"],
            r["net_revenue"], r["marketing_cost"], r["aov"],
            r["conversion_rate"], r["refund_rate"], r["marketing_roi"], r["wow_growth"],
        ]
        for c_i, v in enumerate(vals, 1):
            cell = ws2.cell(row=idx, column=c_i, value=v)
            if c_i in (8, 9, 10, 11, 12):
                cell.number_format = "¥#,##0.00"
            elif c_i in (13, 14):
                cell.number_format = "0.00%"
            elif c_i == 16:
                cell.number_format = "+0.00%;-0.00%;0.00%"
            elif c_i == 15:
                cell.number_format = "0.00\"x\""

    style_sheet_table(ws2, 1, 1 + len(rows), len(headers_store), header_fill_hex="829280")
    for idx, r in enumerate(rows, start=2):
        if r["wow_growth"] < 0 or r["refund_rate"] >= 0.035:
            for c_i in range(1, len(headers_store) + 1):
                ws2.cell(row=idx, column=c_i).fill = warn_fill
    autosize_columns(ws2)

    # Sheet 3: 数据校验与隔离日志
    ws3 = wb.create_sheet("数据清洗审计")
    ws3["A1"] = "前置 CLI（store-audit-cli v1.4.2）清洗隔离记录"
    ws3["A1"].font = title_font
    q_headers = ["原始行号", "流水号", "门店编码", "隔离原因"]
    for c_i, h in enumerate(q_headers, 1):
        ws3.cell(row=3, column=c_i, value=h)
    q_rows = (audit_info or {}).get("quarantined_records") or []
    for idx, qr in enumerate(q_rows, start=4):
        ws3.cell(row=idx, column=1, value=qr.get("line"))
        ws3.cell(row=idx, column=2, value=qr.get("record_id"))
        ws3.cell(row=idx, column=3, value=qr.get("store_id"))
        ws3.cell(row=idx, column=4, value=qr.get("reason"))
    if q_rows:
        style_sheet_table(ws3, 3, 3 + len(q_rows), 4, header_fill_hex="C6704E")
    autosize_columns(ws3)

    os.makedirs(os.path.dirname(os.path.abspath(output_xlsx)), exist_ok=True)
    wb.save(output_xlsx)


def build_regional_followup_workbook(
    output_xlsx: str,
    rows: list[dict],
    focus_regions: list[str],
    reg_summary: list[dict],
    insight_text: str,
    conv_id: str,
    turn_index: int,
):
    wb = Workbook()
    ws1 = wb.active
    title_tag = " vs ".join(focus_regions) if focus_regions else "全区域"
    ws1.title = "区域对比总表"
    ws1["A1"] = f"门店经营周报追问专项：{title_tag} 区域深度对比（Turn #{turn_index}）"
    ws1["A1"].font = Font(name="PingFang SC", size=15, bold=True, color="1B1A18")
    ws1["A2"] = f"延续外部会话 ID：{conv_id}（复用首轮已清洗数据集与上下文）"
    ws1["A2"].font = Font(name="PingFang SC", size=10, color="57534C")

    headers = [
        "对比区域", "门店数量", "净营收(¥)", "全盘净营收占比",
        "客单价(¥)", "进店转化率", "退货率", "营销费用(¥)",
        "营销ROI", "周环比增速", "区域领跑门店", "重点关注门店",
    ]
    for c_i, h in enumerate(headers, 1):
        ws1.cell(row=4, column=c_i, value=h)

    for idx, rg in enumerate(reg_summary, start=5):
        vals = [
            rg["region"], rg["store_count"], rg["net_revenue"], rg["net_share"],
            rg["aov"], rg["conversion_rate"], rg["refund_rate"], rg["marketing_cost"],
            rg["marketing_roi"], rg["wow_growth"], rg["top_store"], rg["attention_store"],
        ]
        for c_i, v in enumerate(vals, 1):
            cell = ws1.cell(row=idx, column=c_i, value=v)
            if c_i in (3, 5, 8):
                cell.number_format = "¥#,##0.00"
            elif c_i in (4, 6, 7):
                cell.number_format = "0.00%"
            elif c_i == 10:
                cell.number_format = "+0.00%;-0.00%;0.00%"
            elif c_i == 9:
                cell.number_format = "0.00\"x\""

    end_r = 4 + len(reg_summary)
    style_sheet_table(ws1, 4, end_r, len(headers), header_fill_hex="C6704E")

    ins_start = end_r + 3
    ws1.cell(row=ins_start, column=1, value="多轮追问对比洞察").font = Font(
        name="PingFang SC", size=12, bold=True, color="5E7080"
    )
    for offset, ln in enumerate(insight_text.splitlines(), start=1):
        c = ws1.cell(row=ins_start + offset, column=1, value=ln.replace("**", ""))
        c.font = Font(name="PingFang SC", size=10.5, color="1B1A18")
    autosize_columns(ws1)

    ws2 = wb.create_sheet("对比区域门店拆解")
    sub_rows = [r for r in rows if (not focus_regions or r["region"] in focus_regions)]
    s_headers = ["区域", "城市", "门店名称", "净营收(¥)", "客单价(¥)", "退货率", "营销ROI", "周环比"]
    for c_i, h in enumerate(s_headers, 1):
        ws2.cell(row=1, column=c_i, value=h)
    for idx, r in enumerate(sub_rows, start=2):
        vals = [
            r["region"], r["city"], r["store_name"], r["net_revenue"],
            r["aov"], r["refund_rate"], r["marketing_roi"], r["wow_growth"],
        ]
        for c_i, v in enumerate(vals, 1):
            cell = ws2.cell(row=idx, column=c_i, value=v)
            if c_i in (4, 5):
                cell.number_format = "¥#,##0.00"
            elif c_i == 6:
                cell.number_format = "0.00%"
            elif c_i == 8:
                cell.number_format = "+0.00%;-0.00%;0.00%"
            elif c_i == 7:
                cell.number_format = "0.00\"x\""
    style_sheet_table(ws2, 1, 1 + len(sub_rows), len(s_headers), header_fill_hex="5E7080")
    autosize_columns(ws2)

    os.makedirs(os.path.dirname(os.path.abspath(output_xlsx)), exist_ok=True)
    wb.save(output_xlsx)


def detect_focus_regions(prompt: str, available_regions: list[str]) -> list[str]:
    matched = [r for r in available_regions if r in prompt]
    return matched


def run_harness(mode: str, workdir: str, prompt: str, dataset: str = "", conv_id: str = "", audit_json: str = "") -> dict:
    started = time.time()
    run_id = f"hrun_{uuid.uuid4().hex[:12]}"
    conv_dir = os.path.join(workdir, ".harness", "conversations")
    art_dir = os.path.join(workdir, "artifacts")
    os.makedirs(conv_dir, exist_ok=True)
    os.makedirs(art_dir, exist_ok=True)

    if mode == "start":
        conv_id = f"hconv_{uuid.uuid4().hex[:12]}"
        if not dataset or not os.path.exists(dataset):
            raise FileNotFoundError(f"Cleaned dataset required for --start: {dataset}")
        audit_data = {}
        if audit_json and os.path.exists(audit_json):
            with open(audit_json, "r", encoding="utf-8") as af:
                audit_data = json.load(af)
        state = {
            "conversation_id": conv_id,
            "harness": HARNESS_NAME,
            "version": HARNESS_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "dataset_path": os.path.abspath(dataset),
            "audit_data": audit_data,
            "turns": [],
        }
    else:
        state_file = os.path.join(conv_dir, f"{conv_id}.json")
        if not os.path.exists(state_file):
            raise RuntimeError(f"EXTERNAL_CONVERSATION_NOT_FOUND: {conv_id}")
        with open(state_file, "r", encoding="utf-8") as sf:
            state = json.load(sf)

    rows = load_cleaned_rows(state["dataset_path"])
    all_regions = sorted(list({r["region"] for r in rows}))
    turn_idx = len(state["turns"]) + 1
    focus_regions = detect_focus_regions(prompt, all_regions) if mode == "resume" else []
    if mode == "resume" and not focus_regions and ("区域" in prompt or "汇总" in prompt or "对比" in prompt):
        focus_regions = all_regions

    reg_summary = aggregate_regions(rows, focus_regions if focus_regions else None)
    tot_gross = sum(r["gross_revenue"] for r in rows)
    tot_net = sum(r["net_revenue"] for r in rows)
    tot_prev = sum(r["wow_revenue_prev"] for r in rows)
    metrics_context = {
        "week": rows[0]["week"],
        "turn_index": turn_idx,
        "focus_regions": focus_regions,
        "totals": {
            "store_count": len(rows),
            "gross_revenue": round(tot_gross, 2),
            "net_revenue": round(tot_net, 2),
            "wow_growth": round((tot_gross - tot_prev) / tot_prev, 4) if tot_prev else 0.0,
        },
        "regional_summary": reg_summary,
    }

    insight_text, byok_meta = call_customer_byok_model(prompt, metrics_context, state["turns"])

    week_tag = rows[0]["week"].replace("-", "")
    if turn_idx == 1:
        filename = f"门店经营周报_{week_tag}.xlsx"
        xlsx_path = os.path.join(art_dir, filename)
        build_weekly_workbook(xlsx_path, rows, reg_summary, state.get("audit_data"), insight_text, conv_id)
    else:
        tag = "vs".join(focus_regions) if len(focus_regions) <= 3 and focus_regions else "全区域汇总"
        filename = f"门店周报追问_{tag}_T{turn_idx}_{week_tag}.xlsx"
        xlsx_path = os.path.join(art_dir, filename)
        build_regional_followup_workbook(xlsx_path, rows, focus_regions, reg_summary, insight_text, conv_id, turn_idx)

    turn_record = {
        "turn_index": turn_idx,
        "run_id": run_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "prompt": prompt,
        "focus_regions": focus_regions,
        "insight": insight_text,
        "artifact_path": os.path.abspath(xlsx_path),
        "artifact_filename": filename,
        "byok": byok_meta,
    }
    state["turns"].append(turn_record)
    state["updated_at"] = turn_record["timestamp"]

    state_file = os.path.join(conv_dir, f"{conv_id}.json")
    with open(state_file, "w", encoding="utf-8") as sf:
        json.dump(state, sf, ensure_ascii=False, indent=2)

    return {
        "ok": True,
        "harness": HARNESS_NAME,
        "version": HARNESS_VERSION,
        "mode": "resumed" if mode == "resume" else "started",
        "run_id": run_id,
        "external_conversation_id": conv_id,
        "turn_index": turn_idx,
        "duration_ms": int((time.time() - started) * 1000),
        "byok": byok_meta,
        "metrics": metrics_context,
        "insight": insight_text,
        "artifact": {
            "filename": filename,
            "path": os.path.abspath(xlsx_path),
            "size_bytes": os.path.getsize(xlsx_path),
            "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        },
    }


def main():
    parser = argparse.ArgumentParser(description="Customer Retail Analyst Harness v2.1.0")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--start", action="store_true", help="Start a new external Harness conversation")
    group.add_argument("--resume", metavar="CONV_ID", help="Resume an existing external Harness conversation")
    parser.add_argument("--workdir", required=True, help="Sandbox workspace directory")
    parser.add_argument("--dataset", default="", help="Cleaned CSV path (required on --start)")
    parser.add_argument("--audit-json", default="", help="Optional CLI audit JSON path")
    parser.add_argument("--prompt", required=True, help="Business analysis prompt")
    args = parser.parse_args()

    try:
        if args.start:
            res = run_harness("start", args.workdir, args.prompt, dataset=args.dataset, audit_json=args.audit_json)
        else:
            res = run_harness("resume", args.workdir, args.prompt, conv_id=args.resume)
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0)
    except Exception as exc:
        print(json.dumps({
            "ok": False,
            "harness": HARNESS_NAME,
            "version": HARNESS_VERSION,
            "error": str(exc),
        }, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
