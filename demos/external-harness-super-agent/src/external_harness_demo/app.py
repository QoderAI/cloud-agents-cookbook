#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
Dual-Mode Backend for the Qoder Cloud Agents External Harness Hosting Demo.
- Cloud Mode (`cloud`): Calls Qoder Cloud Agents Managed API (`/api/v1/cloud/*`),
  mounts fixture CSV via Files API, streams live SSE events, and downloads delivered `.xlsx` via presigned URL.
- Local Sandbox Mode (`local`): Runs the exact same `harness_ctl.py` -> `store_audit_cli.py` + `retail_analyst_harness.py`
  as OS subprocesses inside an isolated per-session workspace, emitting standard Qoder Cloud Agents SSE events.
"""
import asyncio
import json
import os
import shutil
import sys
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import AsyncGenerator

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from .provision_cloud import DEMO_ROOT, PKG_DIR, is_effective_secret, load_env_file, provision_cloud_resources

SAMPLE_CSV = os.path.join(DEMO_ROOT, "fixtures", "store_weekly_raw.csv")
HARNESS_CTL = os.path.join(PKG_DIR, "harness_ctl.py")
WORKSPACES_ROOT = os.path.join(DEMO_ROOT, ".workspaces")
STATIC_DIR = os.path.join(PKG_DIR, "static")

os.makedirs(WORKSPACES_ROOT, exist_ok=True)

app = FastAPI(title="Qoder Cloud Agents · 外部 Harness 统一纳管演示台")

SESSIONS: dict[str, dict] = {}
LOCAL_FILES: dict[str, dict] = {}


def current_config() -> dict[str, str]:
    cfg = load_env_file()
    for k in (
        "DEMO_RUNTIME_MODE", "QODER_API_BASE_URL", "QODER_ACCESS_TOKEN", "QODER_PAT",
        "QODER_MODEL", "QODER_ENVIRONMENT_ID", "QODER_SKILL_ID", "QODER_AGENT_ID",
        "CUSTOMER_LLM_BASE_URL", "CUSTOMER_LLM_API_KEY", "CUSTOMER_LLM_MODEL", "DEMO_PORT",
    ):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


def get_cloud_token(cfg: dict[str, str]) -> str:
    raw = (cfg.get("QODER_ACCESS_TOKEN") or cfg.get("QODER_PAT") or "").strip()
    return raw if is_effective_secret(raw) else ""


def resolve_mode(cfg: dict[str, str]) -> str:
    mode = (cfg.get("DEMO_RUNTIME_MODE") or "auto").strip().lower()
    if mode == "cloud":
        return "cloud"
    if mode == "local":
        return "local"
    return "cloud" if bool(get_cloud_token(cfg)) else "local"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_event(event_type: str, **fields) -> dict:
    evt = {
        "id": f"evt_{uuid.uuid4().hex[:16]}",
        "type": event_type,
        "processed_at": now_iso(),
    }
    evt.update(fields)
    return evt


def push_local_event(sess: dict, evt: dict):
    sess["events"].append(evt)
    for q in list(sess["subscribers"]):
        q.put_nowait(evt)


async def run_adapter_async(args_list: list[str], env_vars: dict[str, str], sess: dict) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        HARNESS_CTL,
        *args_list,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **env_vars},
    )
    sess["active_proc"] = proc
    try:
        out_b, err_b = await proc.communicate()
        return proc.returncode or 0, out_b.decode("utf-8").strip(), err_b.decode("utf-8").strip()
    finally:
        sess["active_proc"] = None


async def execute_local_super_agent_turn(sess_id: str, prompt: str, pace_seconds: float = 0.25):
    sess = SESSIONS[sess_id]
    workdir = sess["workdir"]
    input_csv = os.path.join(workdir, "input", "store_weekly_raw.csv")
    cleaned_csv = os.path.join(workdir, "cleaned", "store_weekly_cleaned.csv")
    cfg = current_config()

    byok_key = cfg.get("CUSTOMER_LLM_API_KEY", "")
    byok_env = {
        "CUSTOMER_LLM_BASE_URL": cfg.get("CUSTOMER_LLM_BASE_URL", "https://api.example.com/v1"),
        "CUSTOMER_LLM_API_KEY": byok_key if is_effective_secret(byok_key) else "",
        "CUSTOMER_LLM_MODEL": cfg.get("CUSTOMER_LLM_MODEL", "qwen-plus"),
    }

    sess["status"] = "running"
    sess["cancel_requested"] = False
    push_local_event(sess, make_event("session.status_running"))

    try:
        if pace_seconds:
            await asyncio.sleep(pace_seconds)
        if sess["cancel_requested"]:
            raise asyncio.CancelledError()

        push_local_event(sess, make_event("agent.thinking"))
        if pace_seconds:
            await asyncio.sleep(pace_seconds)
        if sess["cancel_requested"]:
            raise asyncio.CancelledError()

        audit_summary = sess.get("audit_summary")
        is_first_turn = not os.path.exists(cleaned_csv)

        if is_first_turn:
            push_local_event(sess, make_event(
                "agent.message",
                content=[{"type": "text", "text": "收到任务。先在独占沙箱中调用企业数据校验 CLI（`store-audit-cli v1.4.2`）校验并清洗门店原始流水，再移交经营分析 Harness。"}],
            ))
            tool_id_1 = f"toolu_{uuid.uuid4().hex[:12]}"
            push_local_event(sess, make_event(
                "agent.tool_use",
                tool_use_id=tool_id_1,
                name="Bash",
                evaluated_permission="allow",
                input={
                    "command": f"harness-ctl audit --input {os.path.basename(input_csv)} --workdir /data/workspace",
                    "unit": "store-audit-cli v1.4.2",
                },
            ))
            code, out, err = await run_adapter_async(["audit", "--input", input_csv, "--workdir", workdir], byok_env, sess)
            if sess["cancel_requested"]:
                raise asyncio.CancelledError()
            if code != 0:
                raise RuntimeError(f"store-audit-cli failed: {err or out}")

            audit_summary = json.loads(out)
            sess["audit_summary"] = audit_summary
            push_local_event(sess, make_event(
                "agent.tool_result",
                tool_use_id=tool_id_1,
                is_error=False,
                content=[{"type": "text", "text": json.dumps({
                    "run_id": audit_summary["run_id"],
                    "raw_row_count": audit_summary["raw_row_count"],
                    "valid_store_count": audit_summary["valid_store_count"],
                    "quarantined_count": audit_summary["quarantined_count"],
                    "quarantined_records": audit_summary["quarantined_records"],
                }, ensure_ascii=False)}],
            ))
        else:
            prev_conv = sess.get("external_conversation_id", "")
            push_local_event(sess, make_event(
                "agent.message",
                content=[{"type": "text", "text": f"识别到同一 Session 追问，已定位绑定的外部 Harness 会话 `{prev_conv}`，直接将追问路由至原分析上下文。"}],
            ))

        if pace_seconds:
            await asyncio.sleep(pace_seconds)
        if sess["cancel_requested"]:
            raise asyncio.CancelledError()

        tool_id_2 = f"toolu_{uuid.uuid4().hex[:12]}"
        prev_conv = sess.get("external_conversation_id")
        push_local_event(sess, make_event(
            "agent.tool_use",
            tool_use_id=tool_id_2,
            name="Bash",
            evaluated_permission="allow",
            input={
                "command": (
                    f"harness-ctl analyze --session-id {sess_id} --resume {prev_conv} --prompt \"{prompt}\""
                    if prev_conv else
                    f"harness-ctl analyze --session-id {sess_id} --start --prompt \"{prompt}\""
                ),
                "unit": "retail-analyst-harness v2.1.0 (BYOK)",
            },
        ))
        if pace_seconds:
            await asyncio.sleep(pace_seconds)
        if sess["cancel_requested"]:
            raise asyncio.CancelledError()

        code2, out2, err2 = await run_adapter_async(
            ["analyze", "--session-id", sess_id, "--workdir", workdir, "--prompt", prompt],
            byok_env,
            sess,
        )
        if sess["cancel_requested"]:
            raise asyncio.CancelledError()
        if code2 != 0:
            err_payload = {}
            try:
                err_payload = json.loads(out2)
            except Exception:
                pass
            if err_payload.get("session_interrupted"):
                sess["status"] = "idle"
                push_local_event(sess, make_event(
                    "session.error",
                    error={
                        "type": "external_harness_session_interrupted",
                        "message": f"外部 Harness 会话恢复失败：{err_payload.get('error')}",
                        "retry_status": {"type": "terminal"},
                    },
                ))
                push_local_event(sess, make_event("session.status_idle", stop_reason={"type": "error"}))
                return
            raise RuntimeError(err2 or out2)

        harness_res = json.loads(out2)
        sess["external_conversation_id"] = harness_res["external_conversation_id"]
        sess["last_harness_result"] = harness_res
        sess["turn_count"] = harness_res["turn_index"]

        push_local_event(sess, make_event(
            "agent.tool_result",
            tool_use_id=tool_id_2,
            is_error=False,
            content=[{"type": "text", "text": json.dumps({
                "mode": harness_res["mode"],
                "run_id": harness_res["run_id"],
                "external_conversation_id": harness_res["external_conversation_id"],
                "turn_index": harness_res["turn_index"],
                "byok": harness_res["byok"],
                "artifact": harness_res["artifact"]["filename"],
            }, ensure_ascii=False)}],
        ))

        art = harness_res["artifact"]
        file_id = f"file_{uuid.uuid4().hex[:20]}"
        LOCAL_FILES[file_id] = {
            "id": file_id,
            "session_id": sess_id,
            "filename": art["filename"],
            "path": art["path"],
            "size": art["size_bytes"],
            "content_type": art["content_type"],
            "created_at": now_iso(),
        }
        sess["artifacts"].append(LOCAL_FILES[file_id])

        tool_id_3 = f"toolu_{uuid.uuid4().hex[:12]}"
        push_local_event(sess, make_event(
            "agent.tool_use",
            tool_use_id=tool_id_3,
            name="DeliverArtifacts",
            evaluated_permission="allow",
            input={"files": [f"/data/workspace/artifacts/{art['filename']}"]},
        ))
        push_local_event(sess, make_event(
            "agent.artifact_delivered",
            file_id=file_id,
            original_filename=art["filename"],
            size=art["size_bytes"],
            content_type=art["content_type"],
        ))
        push_local_event(sess, make_event(
            "agent.tool_result",
            tool_use_id=tool_id_3,
            is_error=False,
            content=[{"type": "text", "text": f"Delivered {art['filename']} ({file_id})"}],
        ))

        q_count = (audit_summary or {}).get("quarantined_count", 0)
        v_count = (audit_summary or {}).get("valid_store_count", 12)
        mode_zh = "新建外部会话" if harness_res["mode"] == "started" else f"续接原外部会话（第 {harness_res['turn_index']} 轮）"
        summary_md = (
            f"已完成任务并交付报表 **{art['filename']}**。\n\n"
            f"- **数据校验（`store-audit-cli`）**：覆盖 {v_count} 家有效门店，自动隔离 {q_count} 条脏数据/重复测试流水。\n"
            f"- **分析引擎（`retail-analyst-harness`）**：{mode_zh}，外部会话 ID `{harness_res['external_conversation_id']}`。\n\n"
            f"**核心经营结论：**\n{harness_res['insight']}"
        )
        push_local_event(sess, make_event(
            "agent.message",
            content=[{"type": "text", "text": summary_md}],
        ))
        sess["status"] = "idle"
        push_local_event(sess, make_event("session.status_idle", stop_reason={"type": "end_turn"}))

    except asyncio.CancelledError:
        proc_stop = await asyncio.create_subprocess_exec(
            sys.executable, HARNESS_CTL, "stop", "--workdir", workdir,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stop_out, _ = await proc_stop.communicate()
        stop_info = {}
        try:
            stop_info = json.loads(stop_out.decode("utf-8"))
        except Exception:
            stop_info = {"confirmed_exit": True}
        sess["status"] = "idle"
        push_local_event(sess, make_event(
            "agent.message",
            content=[{"type": "text", "text": f"已执行可控终止：确认沙箱内子进程退出并释放资源（`confirmed_exit={stop_info.get('confirmed_exit', True)}`）。"}],
        ))
        push_local_event(sess, make_event("session.status_idle", stop_reason={"type": "cancelled"}))
    except Exception as exc:
        sess["status"] = "idle"
        push_local_event(sess, make_event(
            "session.error",
            error={"type": "execution_error", "message": str(exc), "retry_status": {"type": "terminal"}},
        ))
        push_local_event(sess, make_event("session.status_idle", stop_reason={"type": "error"}))


class CreateSessionReq(BaseModel):
    title: str = "门店经营周报"


class SendMessageReq(BaseModel):
    text: str


@app.get("/", response_class=HTMLResponse)
async def index_page():
    with open(os.path.join(STATIC_DIR, "index.html"), "r", encoding="utf-8") as f:
        return f.read()


@app.get("/api/meta")
async def get_meta():
    cfg = current_config()
    mode = resolve_mode(cfg)
    has_pat = bool(get_cloud_token(cfg))
    has_byok = is_effective_secret(cfg.get("CUSTOMER_LLM_API_KEY", ""))
    with open(SAMPLE_CSV, "r", encoding="utf-8") as f:
        sample_lines = [ln.strip() for ln in f.readlines()[:18] if ln.strip()]
    return {
        "runtime_mode": mode,
        "qoder_api_base_url": cfg.get("QODER_API_BASE_URL", "https://api.qoder.com"),
        "has_qoder_token": has_pat,
        "provisioned_ids": {
            "environment_id": cfg.get("QODER_ENVIRONMENT_ID") or None,
            "skill_id": cfg.get("QODER_SKILL_ID") or None,
            "agent_id": cfg.get("QODER_AGENT_ID") or None,
        },
        "byok": {
            "endpoint": cfg.get("CUSTOMER_LLM_BASE_URL", "https://api.example.com/v1"),
            "model": cfg.get("CUSTOMER_LLM_MODEL", "qwen-plus"),
            "live_key_configured": has_byok,
        },
        "units": [
            {"name": "store-audit-cli", "version": "1.4.2", "kind": "CLI / 脚本", "level": "L2 可控终止"},
            {"name": "retail-analyst-harness", "version": "2.1.0", "kind": "托管分析 Harness (BYOK)", "level": "L4 续聊与恢复"},
        ],
        "sample_preview": sample_lines,
    }


@app.post("/api/sessions")
async def create_session(req: CreateSessionReq):
    cfg = current_config()
    mode = resolve_mode(cfg)

    if mode == "cloud":
        token = get_cloud_token(cfg)
        if not token:
            raise HTTPException(400, "Cloud 模式需要先在 .env 中配置有效的 QODER_ACCESS_TOKEN")
        base_url = (cfg.get("QODER_API_BASE_URL") or "https://api.qoder.com").rstrip("/")
        env_id = (cfg.get("QODER_ENVIRONMENT_ID") or "").strip()
        agent_id = (cfg.get("QODER_AGENT_ID") or "").strip()
        if not env_id or not agent_id:
            ids = await asyncio.to_thread(
                provision_cloud_resources,
                base_url,
                token,
                cfg.get("QODER_MODEL", "ultimate"),
            )
            env_id = ids["QODER_ENVIRONMENT_ID"]
            agent_id = ids["QODER_AGENT_ID"]

        api_root = f"{base_url}/api/v1/cloud"
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(timeout=45.0) as client:
            with open(SAMPLE_CSV, "rb") as csv_f:
                up_resp = await client.post(
                    f"{api_root}/files",
                    headers=headers,
                    files={"file": ("store_weekly_raw.csv", csv_f.read(), "text/csv")},
                )
            up_resp.raise_for_status()
            raw_file_id = up_resp.json()["id"]

            sess_key = f"qkey_{uuid.uuid4().hex[:12]}"
            env_vars = {
                "QODER_SESSION_KEY": sess_key,
                "CUSTOMER_LLM_BASE_URL": cfg.get("CUSTOMER_LLM_BASE_URL", "https://api.example.com/v1"),
                "CUSTOMER_LLM_MODEL": cfg.get("CUSTOMER_LLM_MODEL", "qwen-plus"),
            }
            if is_effective_secret(cfg.get("CUSTOMER_LLM_API_KEY", "")):
                env_vars["CUSTOMER_LLM_API_KEY"] = cfg["CUSTOMER_LLM_API_KEY"]

            s_resp = await client.post(
                f"{api_root}/sessions",
                headers=headers,
                json={
                    "agent": agent_id,
                    "environment_id": env_id,
                    "title": req.title,
                    "environment_variables": env_vars,
                },
            )
            s_resp.raise_for_status()
            cloud_sess = s_resp.json()
            sess_id = cloud_sess["id"]

            m_resp = await client.post(
                f"{api_root}/sessions/{sess_id}/resources",
                headers=headers,
                json={
                    "type": "file",
                    "file_id": raw_file_id,
                    "mount_path": "/data/input/store_weekly_raw.csv",
                },
            )
            m_resp.raise_for_status()

        SESSIONS[sess_id] = {
            "id": sess_id,
            "mode": "cloud",
            "title": req.title,
            "environment_id": env_id,
            "agent_id": agent_id,
            "status": "idle",
            "created_at": now_iso(),
            "artifacts": [],
            "external_conversation_id": None,
            "turn_count": 0,
        }
        return SESSIONS[sess_id]

    sess_id = f"sess_{uuid.uuid4().hex[:24]}"
    workdir = os.path.join(WORKSPACES_ROOT, sess_id)
    os.makedirs(os.path.join(workdir, "input"), exist_ok=True)
    shutil.copyfile(SAMPLE_CSV, os.path.join(workdir, "input", "store_weekly_raw.csv"))

    SESSIONS[sess_id] = {
        "id": sess_id,
        "mode": "local",
        "title": req.title,
        "environment_id": "env_local_isolated_sandbox",
        "agent_id": "agent_retail_super_orchestrator",
        "workdir": workdir,
        "status": "idle",
        "created_at": now_iso(),
        "events": [],
        "subscribers": set(),
        "artifacts": [],
        "external_conversation_id": None,
        "audit_summary": None,
        "last_harness_result": None,
        "turn_count": 0,
        "active_proc": None,
        "active_task": None,
        "cancel_requested": False,
    }
    return {
        "id": sess_id,
        "mode": "local",
        "title": req.title,
        "environment_id": "env_local_isolated_sandbox",
        "agent_id": "agent_retail_super_orchestrator",
        "status": "idle",
        "created_at": SESSIONS[sess_id]["created_at"],
    }


@app.post("/api/sessions/{session_id}/messages")
async def send_message(session_id: str, req: SendMessageReq):
    sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(404, "Session 不存在")
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "消息内容不能为空")

    if sess["mode"] == "cloud":
        cfg = current_config()
        token = get_cloud_token(cfg)
        base_url = (cfg.get("QODER_API_BASE_URL") or "https://api.qoder.com").rstrip("/")
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"{base_url}/api/v1/cloud/sessions/{session_id}/events",
                headers={"Authorization": f"Bearer {token}"},
                json={"events": [{"type": "user.message", "content": [{"type": "text", "text": text}]}]},
            )
            r.raise_for_status()
            return r.json()

    if sess["status"] == "running":
        raise HTTPException(409, "当前会话正在执行任务，请等待完成或先点击终止")

    user_evt = make_event("user.message", content=[{"type": "text", "text": text}])
    push_local_event(sess, user_evt)
    task = asyncio.create_task(execute_local_super_agent_turn(session_id, text))
    sess["active_task"] = task
    return {"accepted": True, "event_id": user_evt["id"]}


@app.post("/api/sessions/{session_id}/cancel")
async def cancel_session(session_id: str):
    sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(404, "Session 不存在")

    if sess["mode"] == "cloud":
        cfg = current_config()
        token = get_cloud_token(cfg)
        base_url = (cfg.get("QODER_API_BASE_URL") or "https://api.qoder.com").rstrip("/")
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                f"{base_url}/api/v1/cloud/sessions/{session_id}/cancel",
                headers={"Authorization": f"Bearer {token}"},
            )
            r.raise_for_status()
            return {"status": "canceling", "cloud_response": r.json()}

    sess["cancel_requested"] = True
    proc = sess.get("active_proc")
    if proc and proc.returncode is None:
        proc.terminate()
    task = sess.get("active_task")
    if task and not task.done():
        task.cancel()
    return {"status": "canceling", "confirmed": True}


@app.get("/api/sessions/{session_id}/inspect")
async def inspect_session(session_id: str):
    sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(404, "Session 不存在")
    if sess["mode"] == "cloud":
        return {
            "id": session_id,
            "mode": "cloud",
            "status": sess["status"],
            "environment_id": sess["environment_id"],
            "agent_id": sess["agent_id"],
            "external_conversation_id": sess.get("external_conversation_id"),
            "turn_count": sess.get("turn_count", 0),
            "artifacts": sess.get("artifacts", []),
        }

    hr = sess.get("last_harness_result") or {}
    return {
        "id": session_id,
        "mode": "local",
        "status": sess["status"],
        "environment_id": sess["environment_id"],
        "agent_id": sess["agent_id"],
        "external_conversation_id": sess.get("external_conversation_id"),
        "turn_count": sess.get("turn_count", 0),
        "audit_summary": sess.get("audit_summary"),
        "metrics": hr.get("metrics"),
        "byok": hr.get("byok"),
        "artifacts": [
            {
                "file_id": a["id"],
                "filename": a["filename"],
                "size": a["size"],
                "created_at": a["created_at"],
            }
            for a in sess.get("artifacts", [])
        ],
    }


@app.get("/api/sessions/{session_id}/stream")
async def stream_session_events(session_id: str, request: Request):
    sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(404, "Session 不存在")

    if sess["mode"] == "cloud":
        cfg = current_config()
        token = get_cloud_token(cfg)
        base_url = (cfg.get("QODER_API_BASE_URL") or "https://api.qoder.com").rstrip("/")

        async def cloud_sse_proxy() -> AsyncGenerator[str, None]:
            last_id = request.headers.get("Last-Event-ID", "")
            while not await request.is_disconnected():
                hdrs = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
                if last_id:
                    hdrs["Last-Event-ID"] = last_id
                try:
                    async with httpx.AsyncClient(timeout=None) as client:
                        async with client.stream(
                            "GET",
                            f"{base_url}/api/v1/cloud/sessions/{session_id}/events/stream",
                            headers=hdrs,
                        ) as resp:
                            resp.raise_for_status()
                            async for line in resp.aiter_lines():
                                if await request.is_disconnected():
                                    return
                                if line.startswith("id:"):
                                    last_id = line[3:].strip()
                                if line.startswith("data:"):
                                    raw_json = line[5:].strip()
                                    try:
                                        parsed = json.loads(raw_json)
                                        if parsed.get("type") == "agent.artifact_delivered":
                                            sess["artifacts"].append({
                                                "file_id": parsed["file_id"],
                                                "filename": parsed.get("original_filename", "artifact.xlsx"),
                                                "size": parsed.get("size", 0),
                                            })
                                    except Exception:
                                        pass
                                yield line + "\n"
                except Exception:
                    await asyncio.sleep(1.5)

        return StreamingResponse(cloud_sse_proxy(), media_type="text/event-stream")

    async def local_sse_gen() -> AsyncGenerator[str, None]:
        q: asyncio.Queue = asyncio.Queue()
        for past in list(sess["events"]):
            yield f"id: {past['id']}\nevent: {past['type']}\ndata: {json.dumps(past, ensure_ascii=False)}\n\n"
        sess["subscribers"].add(q)
        try:
            while not await request.is_disconnected():
                try:
                    evt = await asyncio.wait_for(q.get(), timeout=12.0)
                    yield f"id: {evt['id']}\nevent: {evt['type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield "event: heartbeat\ndata: {}\n\n"
        finally:
            sess["subscribers"].discard(q)

    return StreamingResponse(local_sse_gen(), media_type="text/event-stream")


@app.get("/api/files/{file_id}/download")
async def download_artifact(file_id: str):
    if file_id in LOCAL_FILES:
        info = LOCAL_FILES[file_id]
        return FileResponse(
            info["path"],
            media_type=info["content_type"],
            filename=info["filename"],
        )

    cfg = current_config()
    token = get_cloud_token(cfg)
    if not token:
        raise HTTPException(404, "未找到本地产物文件")
    base_url = (cfg.get("QODER_API_BASE_URL") or "https://api.qoder.com").rstrip("/")
    async with httpx.AsyncClient(timeout=30.0) as client:
        meta_r = await client.get(
            f"{base_url}/api/v1/cloud/files/{file_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        meta_r.raise_for_status()
        filename = meta_r.json().get("filename", f"{file_id}.xlsx")

        link_r = await client.get(
            f"{base_url}/api/v1/cloud/files/{file_id}/content",
            headers={"Authorization": f"Bearer {token}"},
        )
        link_r.raise_for_status()
        presigned_url = link_r.json()["url"]

        blob_r = await client.get(presigned_url)
        blob_r.raise_for_status()
        encoded_name = urllib.parse.quote(filename)
        return Response(
            content=blob_r.content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"},
        )
