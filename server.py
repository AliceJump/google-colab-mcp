#!/usr/bin/env python3
"""Stdio MCP bridge for Google Colab remote MCP endpoint (https://colaboratory.googleapis.com/mcp)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import requests as req_lib
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("COLAB_MCP_CONFIG", str(BASE_DIR / "config.json")))
TOKEN_PATH = Path(os.environ.get("COLAB_MCP_TOKEN", str(BASE_DIR / "credentials" / "token.json")))
DEFAULT_ENDPOINT = "https://colaboratory.googleapis.com/mcp"
COLAB_SCOPE = "https://www.googleapis.com/auth/colaboratory"
HTTP_TIMEOUT_SEC = float(os.environ.get("COLAB_MCP_TIMEOUT_SEC", "660"))

_token_lock = threading.Lock()
_cached_creds: Credentials | None = None
_cached_token_mtime: float = 0.0


def _load_config() -> dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            sys.stderr.write(f"[google-colab-mcp] Warning: failed to read {CONFIG_PATH}: {exc}\n")
    return {}


def _get_proxy_url(cfg: dict[str, Any]) -> str | None:
    for key in ("COLAB_MCP_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    val = str(cfg.get("proxy_url") or "").strip()
    return val or None


def _get_quota_project(cfg: dict[str, Any]) -> str:
    env_proj = os.environ.get("COLAB_QUOTA_PROJECT", "").strip()
    if env_proj:
        return env_proj
    return str(cfg.get("quota_project") or "").strip()


def _get_endpoint(cfg: dict[str, Any]) -> str:
    return (os.environ.get("COLAB_MCP_ENDPOINT") or cfg.get("endpoint") or DEFAULT_ENDPOINT).strip()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _get_access_token(proxy_url: str | None) -> str:
    global _cached_creds, _cached_token_mtime

    if not TOKEN_PATH.exists():
        raise RuntimeError(
            f"OAuth token not found at {TOKEN_PATH}. Run auth_setup.py to sign in with your Google account."
        )

    with _token_lock:
        mtime = TOKEN_PATH.stat().st_mtime
        if _cached_creds is None or mtime != _cached_token_mtime:
            token_data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
            _cached_creds = Credentials.from_authorized_user_info(token_data)
            _cached_token_mtime = mtime

        creds = _cached_creds
        scopes = set(creds.scopes or [])
        if scopes and COLAB_SCOPE not in scopes:
            raise RuntimeError(f"Token at {TOKEN_PATH} lacks required scope {COLAB_SCOPE}.")

        needs_refresh = not creds.token or not creds.valid
        if not needs_refresh and creds.expiry:
            exp = creds.expiry
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= datetime.now(timezone.utc) + timedelta(seconds=120):
                needs_refresh = True

        if needs_refresh:
            if not creds.refresh_token:
                raise RuntimeError("OAuth token expired and has no refresh_token; re-run auth_setup.py.")
            session = req_lib.Session()
            if proxy_url:
                session.proxies = {"http": proxy_url, "https": proxy_url}
            creds.refresh(GoogleAuthRequest(session=session))
            try:
                _atomic_write_text(TOKEN_PATH, creds.to_json())
                _cached_token_mtime = TOKEN_PATH.stat().st_mtime
            except Exception as exc:
                sys.stderr.write(f"[google-colab-mcp] Warning: could not persist refreshed token: {exc}\n")

        if not creds.token:
            raise RuntimeError("Failed to obtain a valid access token.")
        return creds.token


def _parse_mcp_response(resp: httpx.Response, req_id: Any) -> dict[str, Any]:
    ctype = (resp.headers.get("content-type") or "").lower()
    if ctype.startswith("text/event-stream"):
        last_msg: dict[str, Any] | None = None
        for raw_line in resp.text.splitlines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                evt = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(evt, dict) and ("result" in evt or "error" in evt):
                last_msg = evt
        if last_msg is not None:
            last_msg["id"] = req_id
            return last_msg
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": f"Empty SSE response (HTTP {resp.status_code})"},
        }

    try:
        data = resp.json()
    except Exception:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32000,
                "message": f"Non-JSON response from Colab MCP (HTTP {resp.status_code}): {resp.text[:500]}",
            },
        }

    if isinstance(data, dict):
        if "jsonrpc" in data:
            data["id"] = req_id
            return data
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32000,
                "message": f"HTTP {resp.status_code}: {json.dumps(data, ensure_ascii=False)[:1000]}",
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32000, "message": f"Unexpected response type (HTTP {resp.status_code})"},
    }


def _forward_request(msg: dict[str, Any]) -> dict[str, Any]:
    req_id = msg.get("id")
    method = msg.get("method", "")
    cfg = _load_config()
    endpoint = _get_endpoint(cfg)
    proxy_url = _get_proxy_url(cfg)

    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }

    # tools/list works unauthenticated; all other calls (especially tools/call) require auth + quota project.
    needs_auth = method != "tools/list"
    if needs_auth or TOKEN_PATH.exists():
        try:
            token = _get_access_token(proxy_url)
            headers["Authorization"] = f"Bearer {token}"
            quota_project = _get_quota_project(cfg)
            if quota_project:
                headers["x-goog-user-project"] = quota_project
            elif needs_auth:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32001,
                        "message": "Missing quota_project in config.json (or COLAB_QUOTA_PROJECT env). Run auth_setup.py set-project <PROJECT_ID>.",
                    },
                }
        except Exception as exc:
            if needs_auth:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32001, "message": str(exc)},
                }

    client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(HTTP_TIMEOUT_SEC, connect=30.0)}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    with httpx.Client(**client_kwargs) as client:
        resp = client.post(endpoint, headers=headers, json=msg)

    if resp.status_code >= 400:
        parsed = _parse_mcp_response(resp, req_id)
        if "error" in parsed or (isinstance(parsed.get("result"), dict) and parsed["result"].get("isError")):
            return parsed
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32000,
                "message": f"Colab MCP HTTP {resp.status_code}: {resp.text[:1000]}",
            },
        }

    return _parse_mcp_response(resp, req_id)


def _handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method", "")

    # Notifications have no id -> no JSON-RPC response expected.
    if req_id is None:
        return None

    if method == "initialize":
        params = msg.get("params") or {}
        proto = params.get("protocolVersion") or "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "google-colab-mcp-bridge", "version": "1.0.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

    if method in ("tools/list", "tools/call"):
        try:
            return _forward_request(msg)
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": f"Bridge error: {exc}"},
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        if not isinstance(msg, dict):
            continue

        response = _handle_message(msg)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()