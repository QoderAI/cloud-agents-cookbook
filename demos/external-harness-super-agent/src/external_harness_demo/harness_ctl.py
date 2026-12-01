#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
Platform Execution Adapter CLI: harness-ctl
Encapsulates customer CLI & Harness invocation inside the dedicated session sandbox:
- Unified dispatch (`audit` for store-audit-cli, `analyze` for retail-analyst-harness)
- Automatic session_id <-> external_conversation_id binding & reload (.adapter/session_map.json)
- Process PID tracking & confirmed termination (`stop`)
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AUDIT_CLI = os.path.join(SCRIPT_DIR, "store_audit_cli.py")
ANALYST_HARNESS = os.path.join(SCRIPT_DIR, "retail_analyst_harness.py")


def adapter_dir(workdir: str) -> str:
    d = os.path.join(workdir, ".adapter")
    os.makedirs(d, exist_ok=True)
    return d


def load_session_map(workdir: str) -> dict:
    p = os.path.join(adapter_dir(workdir), "session_map.json")
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_session_map(workdir: str, data: dict):
    p = os.path.join(adapter_dir(workdir), "session_map.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def record_pid(workdir: str, pid: int, unit_name: str):
    p = os.path.join(adapter_dir(workdir), "active_pid.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"pid": pid, "unit": unit_name, "started_at": time.time()}, f)


def clear_pid(workdir: str):
    p = os.path.join(adapter_dir(workdir), "active_pid.json")
    if os.path.exists(p):
        try:
            os.remove(p)
        except OSError:
            pass


def run_child(cmd: list[str], workdir: str, unit_name: str) -> tuple[int, str, str]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    record_pid(workdir, proc.pid, unit_name)
    try:
        out, err = proc.communicate()
        return proc.returncode, out.strip(), err.strip()
    finally:
        clear_pid(workdir)


def cmd_audit(args):
    cleaned = os.path.join(args.workdir, "cleaned", "store_weekly_cleaned.csv")
    audit_json = os.path.join(args.workdir, "cleaned", "audit_summary.json")
    code, out, err = run_child(
        [sys.executable, AUDIT_CLI, "--input", args.input, "--output", cleaned, "--audit-log", audit_json],
        args.workdir,
        "store-audit-cli",
    )
    if code != 0:
        print(json.dumps({"ok": False, "stage": "audit", "exit_code": code, "stderr": err or out}, ensure_ascii=False))
        sys.exit(code)
    print(out)


def cmd_analyze(args):
    smap = load_session_map(args.workdir)
    bound = smap.get(args.session_id)

    if bound and bound.get("external_conversation_id"):
        conv_id = bound["external_conversation_id"]
        cmd = [
            sys.executable, ANALYST_HARNESS,
            "--resume", conv_id,
            "--workdir", args.workdir,
            "--prompt", args.prompt,
        ]
    else:
        cleaned = args.dataset or os.path.join(args.workdir, "cleaned", "store_weekly_cleaned.csv")
        audit_json = os.path.join(args.workdir, "cleaned", "audit_summary.json")
        cmd = [
            sys.executable, ANALYST_HARNESS,
            "--start",
            "--workdir", args.workdir,
            "--dataset", cleaned,
            "--audit-json", audit_json,
            "--prompt", args.prompt,
        ]

    code, out, err = run_child(cmd, args.workdir, "retail-analyst-harness")
    if code != 0:
        # Explicit failure state if external session resume fails — never silently start a fresh blank session!
        print(json.dumps({
            "ok": False,
            "stage": "analyze",
            "exit_code": code,
            "session_interrupted": True,
            "error": err or out,
        }, ensure_ascii=False))
        sys.exit(code)

    payload = json.loads(out)
    smap[args.session_id] = {
        "external_conversation_id": payload["external_conversation_id"],
        "harness": payload["harness"],
        "last_turn_index": payload["turn_index"],
        "updated_at": time.time(),
    }
    save_session_map(args.workdir, smap)
    payload["session_id"] = args.session_id
    print(json.dumps(payload, ensure_ascii=False))


def cmd_stop(args):
    p = os.path.join(adapter_dir(args.workdir), "active_pid.json")
    if not os.path.exists(p):
        print(json.dumps({"ok": True, "stopped": True, "confirmed_exit": True, "detail": "no_active_process"}, ensure_ascii=False))
        return
    with open(p, "r", encoding="utf-8") as f:
        info = json.load(f)
    pid = int(info["pid"])
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            try:
                os.kill(pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                break
        else:
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    clear_pid(args.workdir)
    print(json.dumps({
        "ok": True,
        "stopped": True,
        "confirmed_exit": True,
        "terminated_pid": pid,
        "unit": info.get("unit"),
    }, ensure_ascii=False))


def cmd_status(args):
    smap = load_session_map(args.workdir)
    p = os.path.join(adapter_dir(args.workdir), "active_pid.json")
    active = None
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            active = json.load(f)
    print(json.dumps({
        "ok": True,
        "bindings": smap,
        "active_process": active,
    }, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description="Execution Adapter CLI (harness-ctl)")
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_audit = sub.add_parser("audit")
    p_audit.add_argument("--input", required=True)
    p_audit.add_argument("--workdir", required=True)
    p_audit.set_defaults(func=cmd_audit)

    p_an = sub.add_parser("analyze")
    p_an.add_argument("--session-id", required=True)
    p_an.add_argument("--workdir", required=True)
    p_an.add_argument("--prompt", required=True)
    p_an.add_argument("--dataset", default="")
    p_an.set_defaults(func=cmd_analyze)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--workdir", required=True)
    p_stop.set_defaults(func=cmd_stop)

    p_st = sub.add_parser("status")
    p_st.add_argument("--workdir", required=True)
    p_st.set_defaults(func=cmd_status)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
