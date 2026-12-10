#!/usr/bin/env python3
"""Localhost OAuth2 login for google-colab-mcp (auto-opens browser, zero copy-paste)."""

from __future__ import annotations

import json
import os
from importlib import resources
from pathlib import Path

import httpx
from colab_cli.auth import PUBLIC_SCOPES
from google_auth_oauthlib.flow import InstalledAppFlow

BASE_DIR = Path(__file__).resolve().parent
CRED_DIR = BASE_DIR / "credentials"
TOKEN_PATH = CRED_DIR / "token.json"
CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_PROXY = ""
DEFAULT_ENDPOINT = "https://colaboratory.googleapis.com/mcp"


def main() -> None:
    existing_cfg = {}
    if CONFIG_PATH.exists():
        try:
            existing_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing_cfg = {}

    proxy = (
        os.environ.get("COLAB_MCP_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("HTTP_PROXY")
        or str(existing_cfg.get("proxy_url") or DEFAULT_PROXY)
    ).strip()
    if proxy:
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["HTTP_PROXY"] = proxy
        os.environ["NO_PROXY"] = "localhost,127.0.0.1"

    CRED_DIR.mkdir(parents=True, exist_ok=True)
    client_config = json.loads(
        resources.files("colab_cli").joinpath("oauth_config.json").read_text(encoding="utf-8")
    )
    flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
    print("OPENING_BROWSER_FOR_OAUTH", flush=True)
    creds = flow.run_local_server(
        host="localhost",
        port=0,
        prompt="consent",
        access_type="offline",
        open_browser=True,
        success_message="Google Colab MCP 授权成功！你可以关闭此标签页并返回对话。",
    )
    TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")

    with httpx.Client(proxy=proxy or None, timeout=30.0) as client:
        u = client.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {creds.token}"},
        )
        userinfo = u.json() if u.status_code == 200 else {"error": u.text[:300]}
        p = client.get(
            "https://cloudresourcemanager.googleapis.com/v1/projects",
            params={"filter": "lifecycleState:ACTIVE"},
            headers={"Authorization": f"Bearer {creds.token}"},
        )
        projects = p.json().get("projects", []) if p.status_code == 200 else [{"error": f"HTTP {p.status_code}: {p.text[:300]}"}]

    email = userinfo.get("email", "")
    chosen_project = str(existing_cfg.get("quota_project") or "").strip()
    if not chosen_project and len(projects) == 1 and isinstance(projects[0], dict) and projects[0].get("projectId"):
        chosen_project = projects[0]["projectId"]

    endpoint = str(existing_cfg.get("endpoint") or DEFAULT_ENDPOINT).strip()
    cfg = {
        "endpoint": endpoint,
        "proxy_url": proxy,
        "account_email": email,
        "quota_project": chosen_project,
    }
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    result = {"status": "ok", "email": email, "projects": projects, "chosen_project": chosen_project}
    if chosen_project:
        with httpx.Client(proxy=proxy or None, timeout=60.0) as client:
            en = client.post(
                f"https://serviceusage.googleapis.com/v1/projects/{chosen_project}/services/colaboratory.googleapis.com:enable",
                headers={"Authorization": f"Bearer {creds.token}", "content-type": "application/json"},
                json={},
            )
            result["enable_api"] = {"status_code": en.status_code, "body": en.text[:500]}
            headers = {
                "Authorization": f"Bearer {creds.token}",
                "x-goog-user-project": chosen_project,
                "content-type": "application/json",
                "accept": "application/json, text/event-stream",
            }
            verify = {}
            for idx, tool_name in enumerate(("get_subscription", "list_runtime_specs"), start=1):
                r = client.post(
                    endpoint,
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": tool_name, "arguments": {}}},
                )
                verify[tool_name] = {"status_code": r.status_code, "body": r.text[:1000]}
            result["verify"] = verify

    print("LOGIN_RESULT_JSON:" + json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
