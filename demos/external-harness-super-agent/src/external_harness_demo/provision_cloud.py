#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
Provisions Qoder Cloud Agents resources for the External Harness Hosting Demo:
1. POST /api/v1/cloud/environments (cloud sandbox with openpyxl + customer CLI/Harness/adapter)
2. POST /api/v1/cloud/skills       (external-harness-adapter.zip)
3. POST /api/v1/cloud/agents       (Super Agent with Bash, Read, Write, DeliverArtifacts + custom skill)
"""
import base64
import io
import os
import re
import sys
import zipfile

import httpx

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
DEMO_ROOT = os.path.dirname(os.path.dirname(PKG_DIR))
ENV_FILE_PATH = os.path.join(DEMO_ROOT, ".env")
SKILL_DIR = os.path.join(DEMO_ROOT, "qoder_cloud_skill", "external-harness-adapter")


def is_effective_secret(val: str) -> bool:
    cleaned = (val or "").strip()
    return bool(cleaned) and cleaned != "replace-me"


def load_env_file(path: str = ENV_FILE_PATH) -> dict[str, str]:
    data: dict[str, str] = {}
    if not os.path.exists(path):
        return data
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip().strip("'").strip('"')
    return data


def update_env_file(updates: dict[str, str], path: str = ENV_FILE_PATH):
    content = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
    for k, v in updates.items():
        pattern = re.compile(rf"^{re.escape(k)}=.*$", re.MULTILINE)
        if pattern.search(content):
            content = pattern.sub(f"{k}={v}", content)
        else:
            content += f"\n{k}={v}\n"
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def build_setup_script() -> str:
    lines = [
        "set -euo pipefail",
        "mkdir -p /opt/customer-units /data/workspace /data/input",
    ]
    for fname in ("store_audit_cli.py", "retail_analyst_harness.py", "harness_ctl.py"):
        fpath = os.path.join(PKG_DIR, fname)
        with open(fpath, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        lines.append(f"echo '{b64}' | base64 -d > /opt/customer-units/{fname}")
        lines.append(f"chmod +x /opt/customer-units/{fname}")
    return "\n".join(lines)


def build_skill_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        skill_md = os.path.join(SKILL_DIR, "SKILL.md")
        zf.write(skill_md, arcname="external-harness-adapter/SKILL.md")
    return buf.getvalue()


def provision_cloud_resources(base_url: str, token: str, model: str = "ultimate") -> dict[str, str]:
    api_root = base_url.rstrip("/") + "/api/v1/cloud"
    headers = {"Authorization": f"Bearer {token}"}

    with httpx.Client(timeout=45.0) as client:
        env_resp = client.post(
            f"{api_root}/environments",
            headers=headers,
            json={
                "name": "retail-external-harness-env",
                "description": "预置门店数据校验 CLI (v1.4.2) 与经营分析 Harness (v2.1.0) 的独占托管环境",
                "config": {
                    "type": "cloud",
                    "packages": {"pip": ["openpyxl"]},
                    "setup_script": build_setup_script(),
                },
            },
        )
        env_resp.raise_for_status()
        env_id = env_resp.json()["id"]

        zip_bytes = build_skill_zip_bytes()
        skill_resp = client.post(
            f"{api_root}/skills",
            headers=headers,
            data={"display_title": "External Harness Adapter"},
            files={"files": ("external-harness-adapter.zip", zip_bytes, "application/zip")},
        )
        skill_resp.raise_for_status()
        skill_id = skill_resp.json()["id"]

        system_prompt = (
            "你是 Qoder Cloud Agents 上的零售经营 Super Agent，负责编排沙箱内已纳管的企业既有执行单元。\n"
            "请严格遵循 external-harness-adapter Skill 的规约：\n"
            "1. 首轮分析前先运行 `/opt/customer-units/harness_ctl.py audit` 校验并清洗 `/data/input/store_weekly_raw.csv`；\n"
            "2. 调用 `/opt/customer-units/harness_ctl.py analyze` 委派或续聊企业的 `retail-analyst-harness`；\n"
            "3. 使用 `DeliverArtifacts` 将生成的 `.xlsx` 报表交付给当前 Session，并用精炼中文汇报清洗情况、外部会话 ID 与核心经营结论。"
        )
        agent_resp = client.post(
            f"{api_root}/agents",
            headers=headers,
            json={
                "name": "retail-weekly-super-agent",
                "description": "串联企业校验 CLI 与经营分析 Harness 的 Super Agent",
                "model": model,
                "system": system_prompt,
                "tools": [
                    {
                        "type": "agent_toolset_20260401",
                        "enabled_tools": ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "DeliverArtifacts"],
                    }
                ],
                "skills": [{"type": "custom", "skill_id": skill_id}],
            },
        )
        agent_resp.raise_for_status()
        agent_id = agent_resp.json()["id"]

    ids = {
        "QODER_ENVIRONMENT_ID": env_id,
        "QODER_SKILL_ID": skill_id,
        "QODER_AGENT_ID": agent_id,
    }
    update_env_file(ids)
    return ids


def main():
    cfg = {**load_env_file(), **os.environ}
    token = (cfg.get("QODER_ACCESS_TOKEN") or cfg.get("QODER_PAT") or "").strip()
    base_url = (cfg.get("QODER_API_BASE_URL") or "https://api.qoder.com").strip()
    model = (cfg.get("QODER_MODEL") or "ultimate").strip()

    if not is_effective_secret(token):
        print("错误：未检测到有效的 QODER_ACCESS_TOKEN。请先在 .env 中填写 PAT 或 SA Key。", file=sys.stderr)
        sys.exit(1)

    print(f"正在向 {base_url} 置备外部 Harness 托管资源...")
    ids = provision_cloud_resources(base_url, token, model=model)
    print("置备完成并已写入 .env：")
    for k, v in ids.items():
        print(f"  {k}={v}")


if __name__ == "__main__":
    main()
