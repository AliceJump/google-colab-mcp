#!/usr/bin/env python3
"""OAuth2 login, GCP quota project setup, and verification for google-colab-mcp."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from importlib import resources
from pathlib import Path
from typing import Any

import httpx
import requests as req_lib
from colab_cli.auth import PUBLIC_SCOPES, REMOTE_REDIRECT_URI
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

BASE_DIR = Path(__file__).resolve().parent
CRED_DIR = BASE_DIR / "credentials"
TOKEN_PATH = CRED_DIR / "token.json"
PKCE_PATH = CRED_DIR / "pkce_state.json"
CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_PROXY = ""
DEFAULT_ENDPOINT = "https://colaboratory.googleapis.com/mcp"


def _proxy_url() -> str:
    for k in ("COLAB_MCP_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = os.environ.get(k, "").strip()
        if v:
            return v
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if cfg.get("proxy_url"):
            return str(cfg["proxy_url"])
    return DEFAULT_PROXY


def _load_client_config() -> dict[str, Any]:
    return json.loads(resources.files("colab_cli").joinpath("oauth_config.json").read_text(encoding="utf-8"))


def _save_config(updates: dict[str, Any]) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cfg.setdefault("endpoint", DEFAULT_ENDPOINT)
    cfg.setdefault("proxy_url", _proxy_url())
    cfg.update(updates)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return cfg


def _get_token_str() -> tuple[Credentials, str]:
    proxy = _proxy_url()
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH))
    if not creds.valid or not creds.token:
        sess = req_lib.Session()
        if proxy:
            sess.proxies = {"http": proxy, "https": proxy}
        creds.refresh(GoogleAuthRequest(session=sess))
        TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
    return creds, creds.token


def cmd_url(_args: argparse.Namespace) -> None:
    CRED_DIR.mkdir(parents=True, exist_ok=True)
    client_config = _load_client_config()
    flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
    flow.redirect_uri = REMOTE_REDIRECT_URI
    auth_url, state = flow.authorization_url(prompt="consent", access_type="offline", token_usage="remote")
    PKCE_PATH.write_text(
        json.dumps({"state": state, "code_verifier": flow.code_verifier}, indent=2),
        encoding="utf-8",
    )
    print(auth_url)


def _list_projects(token: str, proxy: str) -> list[dict[str, Any]]:
    with httpx.Client(proxy=proxy or None, timeout=30.0) as client:
        r = client.get(
            "https://cloudresourcemanager.googleapis.com/v1/projects",
            params={"filter": "lifecycleState:ACTIVE"},
            headers={"Authorization": f"Bearer {token}"},
        )
        if r.status_code != 200:
            return [{"error": f"HTTP {r.status_code}: {r.text[:300]}"}]
        return r.json().get("projects", [])


def _enable_colab_api(project_id: str, token: str, proxy: str) -> dict[str, Any]:
    with httpx.Client(proxy=proxy or None, timeout=60.0) as client:
        r = client.post(
            f"https://serviceusage.googleapis.com/v1/projects/{project_id}/services/colaboratory.googleapis.com:enable",
            headers={"Authorization": f"Bearer {token}", "content-type": "application/json"},
            json={},
        )
        return {"status_code": r.status_code, "body": r.text[:500]}


def _verify_mcp(token: str, quota_project: str, proxy: str) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "x-goog-user-project": quota_project,
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }
    out: dict[str, Any] = {}
    with httpx.Client(proxy=proxy or None, timeout=60.0) as client:
        for idx, tool_name in enumerate(("get_subscription", "list_runtime_specs"), start=1):
            r = client.post(
                DEFAULT_ENDPOINT,
                headers=headers,
                json={"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": tool_name, "arguments": {}}},
            )
            out[tool_name] = {"status_code": r.status_code, "text": r.text[:1500]}
    return out


def cmd_exchange(args: argparse.Namespace) -> None:
    proxy = _proxy_url()
    if proxy:
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["HTTP_PROXY"] = proxy
    CRED_DIR.mkdir(parents=True, exist_ok=True)
    client_config = _load_client_config()
    flow = InstalledAppFlow.from_client_config(client_config, PUBLIC_SCOPES)
    flow.redirect_uri = REMOTE_REDIRECT_URI
    if PKCE_PATH.exists():
        pkce = json.loads(PKCE_PATH.read_text(encoding="utf-8"))
        if pkce.get("code_verifier"):
            flow.code_verifier = pkce["code_verifier"]

    flow.fetch_token(code=args.code.strip())
    creds = flow.credentials
    TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")
    if PKCE_PATH.exists():
        PKCE_PATH.unlink()

    with httpx.Client(proxy=proxy or None, timeout=30.0) as client:
        u = client.get("https://www.googleapis.com/oauth2/v2/userinfo", headers={"Authorization": f"Bearer {creds.token}"})
        userinfo = u.json() if u.status_code == 200 else {"error": u.text[:300]}

    email = userinfo.get("email", "")
    projects = _list_projects(creds.token, proxy)
    result: dict[str, Any] = {"email": email, "projects": projects}

    chosen_project = (args.project or "").strip()
    if not chosen_project and len(projects) == 1 and "projectId" in projects[0]:
        chosen_project = projects[0]["projectId"]

    _save_config({"account_email": email, "quota_project": chosen_project})
    if chosen_project:
        result["chosen_project"] = chosen_project
        result["enable_api"] = _enable_colab_api(chosen_project, creds.token, proxy)
        result["verify"] = _verify_mcp(creds.token, chosen_project, proxy)

    print(json.dumps(result, indent=2, ensure_ascii=False))


def cmd_set_project(args: argparse.Namespace) -> None:
    proxy = _proxy_url()
    _, token = _get_token_str()
    project_id = args.project_id.strip()
    _save_config({"quota_project": project_id})
    res = {
        "quota_project": project_id,
        "enable_api": _enable_colab_api(project_id, token, proxy),
        "verify": _verify_mcp(token, project_id, proxy),
    }
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_test(_args: argparse.Namespace) -> None:
    proc = subprocess.Popen(
        [sys.executable, str(BASE_DIR / "server.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1.0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    if TOKEN_PATH.exists() and CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if cfg.get("quota_project"):
            reqs.append({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_subscription", "arguments": {}}})

    assert proc.stdin and proc.stdout and proc.stderr
    for r in reqs:
        proc.stdin.write(json.dumps(r) + "\n")
    proc.stdin.close()
    out = proc.stdout.read()
    err = proc.stderr.read()
    proc.wait(timeout=30)
    for line in out.splitlines():
        obj = json.loads(line)
        if obj.get("id") == 2 and "result" in obj:
            names = [t["name"] for t in obj["result"].get("tools", [])]
            print(json.dumps({"id": 2, "tool_count": len(names), "tools": names}, ensure_ascii=False))
        else:
            print(line[:1200])
    if err.strip():
        print("STDERR:", err.strip(), file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("url")
    p_ex = sub.add_parser("exchange")
    p_ex.add_argument("code")
    p_ex.add_argument("--project", default="")
    p_sp = sub.add_parser("set-project")
    p_sp.add_argument("project_id")
    sub.add_parser("test")
    args = parser.parse_args()
    {"url": cmd_url, "exchange": cmd_exchange, "set-project": cmd_set_project, "test": cmd_test}[args.cmd](args)


if __name__ == "__main__":
    main()