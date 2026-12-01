# SPDX-License-Identifier: Apache-2.0
import asyncio
import json
import os
import subprocess
import sys

import openpyxl

from external_harness_demo import app as demo_app
from external_harness_demo.provision_cloud import DEMO_ROOT, PKG_DIR, build_setup_script, build_skill_zip_bytes

HARNESS_CTL = os.path.join(PKG_DIR, "harness_ctl.py")
FIXTURE_CSV = os.path.join(DEMO_ROOT, "fixtures", "store_weekly_raw.csv")


def run_ctl(args: list[str]) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, HARNESS_CTL, *args],
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
    return proc.returncode, payload


def test_audit_cli_quarantines_dirty_rows(tmp_path):
    workdir = str(tmp_path / "ws")
    code, res = run_ctl(["audit", "--input", FIXTURE_CSV, "--workdir", workdir])
    assert code == 0
    assert res["ok"] is True
    assert res["raw_row_count"] == 15
    assert res["valid_store_count"] == 12
    assert res["quarantined_count"] == 3
    assert os.path.exists(res["cleaned_csv_path"])


def test_harness_start_resume_and_honest_interruption(tmp_path):
    workdir = str(tmp_path / "ws")
    run_ctl(["audit", "--input", FIXTURE_CSV, "--workdir", workdir])

    # Turn 1: Start external Harness conversation & emit 3-sheet Excel
    code1, res1 = run_ctl([
        "analyze",
        "--session-id", "sess_test_001",
        "--workdir", workdir,
        "--prompt", "生成门店经营周报",
    ])
    assert code1 == 0
    assert res1["mode"] == "started"
    assert res1["turn_index"] == 1
    conv_id = res1["external_conversation_id"]
    assert conv_id.startswith("hconv_")
    wb1 = openpyxl.load_workbook(res1["artifact"]["path"])
    assert wb1.sheetnames == ["经营总览", "门店明细排名", "数据清洗审计"]

    # Turn 2: Same session_id automatically resumes the exact external conversation_id
    code2, res2 = run_ctl([
        "analyze",
        "--session-id", "sess_test_001",
        "--workdir", workdir,
        "--prompt", "再按华东与华南区域汇总对比",
    ])
    assert code2 == 0
    assert res2["mode"] == "resumed"
    assert res2["external_conversation_id"] == conv_id
    assert res2["turn_index"] == 2
    wb2 = openpyxl.load_workbook(res2["artifact"]["path"])
    assert wb2.sheetnames == ["区域对比总表", "对比区域门店拆解"]

    # Simulate external state loss -> must report session_interrupted explicitly, never start a blank session silently
    state_file = os.path.join(workdir, ".harness", "conversations", f"{conv_id}.json")
    os.remove(state_file)
    code3, res3 = run_ctl([
        "analyze",
        "--session-id", "sess_test_001",
        "--workdir", workdir,
        "--prompt", "继续追问华北表现",
    ])
    assert code3 != 0
    assert res3["ok"] is False
    assert res3["session_interrupted"] is True


def test_cloud_provisioning_bundles_are_valid():
    script = build_setup_script()
    assert "/opt/customer-units/store_audit_cli.py" in script
    assert "/opt/customer-units/retail_analyst_harness.py" in script
    assert "/opt/customer-units/harness_ctl.py" in script
    skill_zip = build_skill_zip_bytes()
    assert len(skill_zip) > 100


def test_end_to_end_session_orchestration_and_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(demo_app, "WORKSPACES_ROOT", str(tmp_path / "sessions"))
    os.makedirs(demo_app.WORKSPACES_ROOT, exist_ok=True)
    monkeypatch.setenv("DEMO_RUNTIME_MODE", "local")

    async def scenario():
        created = await demo_app.create_session(demo_app.CreateSessionReq(title="单测周报会话"))
        sid = created["id"]
        await demo_app.execute_local_super_agent_turn(sid, "生成全国门店周报", pace_seconds=0.0)
        inspected = await demo_app.inspect_session(sid)
        assert inspected["turn_count"] == 1
        assert inspected["external_conversation_id"].startswith("hconv_")
        assert len(inspected["artifacts"]) == 1
        event_types = [e["type"] for e in demo_app.SESSIONS[sid]["events"]]
        assert "agent.artifact_delivered" in event_types
        assert event_types[-1] == "session.status_idle"

    asyncio.run(scenario())
