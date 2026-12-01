#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
Customer Legacy Execution Unit #1: store-audit-cli (Fixed Version v1.4.2)
Validates raw retail weekly CSV data, quarantines dirty/duplicate records,
and emits standardized cleaned CSV + structured JSON summary.
"""
import argparse
import csv
import json
import os
import sys
import time
import uuid

TOOL_NAME = "store-audit-cli"
TOOL_VERSION = "1.4.2"


def audit_and_clean(input_path: str, output_path: str, audit_log_path: str) -> dict:
    run_id = f"cli_{uuid.uuid4().hex[:12]}"
    started = time.time()

    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input file not found: {input_path}")

    seen_records = set()
    valid_rows = []
    rejected_rows = []

    with open(input_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        raw_rows = list(reader)

    for idx, row in enumerate(raw_rows, start=2):
        rec_id = (row.get("record_id") or "").strip()
        store_id = (row.get("store_id") or "").strip()
        store_name = (row.get("store_name") or "").strip()
        region = (row.get("region") or "").strip()
        city = (row.get("city") or "").strip()

        try:
            orders = int(float(row.get("orders") or 0))
            gross = float(row.get("gross_revenue") or 0.0)
            refund = float(row.get("refund_amount") or 0.0)
            mkt = float(row.get("marketing_cost") or 0.0)
            footfall = int(float(row.get("footfall") or 0))
            prev_gross = float(row.get("wow_revenue_prev") or 0.0)
        except ValueError as exc:
            rejected_rows.append({
                "line": idx,
                "record_id": rec_id,
                "store_id": store_id,
                "reason": f"字段数值解析失败: {exc}",
            })
            continue

        if rec_id in seen_records:
            rejected_rows.append({
                "line": idx,
                "record_id": rec_id,
                "store_id": store_id,
                "reason": "重复流水号（已自动去重）",
            })
            continue

        if not store_name:
            rejected_rows.append({
                "line": idx,
                "record_id": rec_id,
                "store_id": store_id,
                "reason": "门店名称缺失且营收为负异常值",
            })
            continue

        if gross <= 0 or orders <= 0:
            rejected_rows.append({
                "line": idx,
                "record_id": rec_id,
                "store_id": store_id,
                "reason": "零成交/联调虚拟门店测试流水，不计入经营周报",
            })
            continue

        seen_records.add(rec_id)
        net_rev = round(gross - refund, 2)
        aov = round(net_rev / orders, 2) if orders else 0.0
        conv = round(orders / footfall, 4) if footfall else 0.0
        refund_rate = round(refund / gross, 4) if gross else 0.0
        roi = round(net_rev / mkt, 2) if mkt > 0 else 0.0
        wow = round((gross - prev_gross) / prev_gross, 4) if prev_gross > 0 else 0.0

        valid_rows.append({
            "record_id": rec_id,
            "week": (row.get("week") or "").strip(),
            "store_id": store_id,
            "store_name": store_name,
            "region": region,
            "city": city,
            "orders": orders,
            "footfall": footfall,
            "gross_revenue": round(gross, 2),
            "refund_amount": round(refund, 2),
            "net_revenue": net_rev,
            "marketing_cost": round(mkt, 2),
            "wow_revenue_prev": round(prev_gross, 2),
            "aov": aov,
            "conversion_rate": conv,
            "refund_rate": refund_rate,
            "marketing_roi": roi,
            "wow_growth": wow,
        })

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    fieldnames = [
        "record_id", "week", "store_id", "store_name", "region", "city",
        "orders", "footfall", "gross_revenue", "refund_amount", "net_revenue",
        "marketing_cost", "wow_revenue_prev", "aov", "conversion_rate",
        "refund_rate", "marketing_roi", "wow_growth",
    ]
    with open(output_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(valid_rows)

    audit_payload = {
        "ok": True,
        "tool": TOOL_NAME,
        "version": TOOL_VERSION,
        "run_id": run_id,
        "duration_ms": int((time.time() - started) * 1000),
        "input_path": os.path.abspath(input_path),
        "cleaned_csv_path": os.path.abspath(output_path),
        "raw_row_count": len(raw_rows),
        "valid_store_count": len(valid_rows),
        "quarantined_count": len(rejected_rows),
        "quarantined_records": rejected_rows,
        "summary": {
            "week": valid_rows[0]["week"] if valid_rows else "N/A",
            "regions": sorted(list({r["region"] for r in valid_rows})),
            "total_gross_revenue": round(sum(r["gross_revenue"] for r in valid_rows), 2),
            "total_net_revenue": round(sum(r["net_revenue"] for r in valid_rows), 2),
            "total_orders": sum(r["orders"] for r in valid_rows),
        },
    }

    if audit_log_path:
        os.makedirs(os.path.dirname(os.path.abspath(audit_log_path)), exist_ok=True)
        with open(audit_log_path, "w", encoding="utf-8") as af:
            json.dump(audit_payload, af, ensure_ascii=False, indent=2)

    return audit_payload


def main():
    parser = argparse.ArgumentParser(description="Store Weekly Data Audit & Clean CLI v1.4.2")
    parser.add_argument("--input", required=True, help="Path to raw store weekly CSV")
    parser.add_argument("--output", required=True, help="Path to write cleaned CSV")
    parser.add_argument("--audit-log", default="", help="Optional path to save audit JSON")
    parser.add_argument("--version", action="version", version=f"{TOOL_NAME} {TOOL_VERSION}")
    args = parser.parse_args()

    try:
        res = audit_and_clean(args.input, args.output, args.audit_log)
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0)
    except Exception as exc:
        print(json.dumps({
            "ok": False,
            "tool": TOOL_NAME,
            "version": TOOL_VERSION,
            "error": str(exc),
        }, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
