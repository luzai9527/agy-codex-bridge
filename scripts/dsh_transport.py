#!/usr/bin/env python3
"""Optional 3rd-peer loopback HTTP transport for DSH Desktop (DeepSeek Harness)."""

from __future__ import annotations

import http.cookiejar
import json
import os
from pathlib import Path
from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

NATIVE_HOST_ROUTE_BASE = os.environ.get("DSH_BRIDGE_HOST_ROUTE", "/api/tri-bridge-bootstrap")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_DSH_LOGIN_BRIDGE_PATH = Path(
    os.environ.get("DSH_LOGIN_BRIDGE_PATH") or (Path.home() / ".dsh" / ".private" / "web-login.json")
)


class RelayNotAvailableError(RuntimeError):
    """Raised ONLY before delivery could have occurred (e.g. 404 route missing or host unreachable)."""


def _assert_loopback_url(host_url: str) -> str:
    parsed = urllib_parse.urlsplit(host_url.rstrip("/"))
    if parsed.scheme != "http" or parsed.hostname not in LOOPBACK_HOSTS:
        raise ValueError(f"DSH bridge host_url must be loopback http://127.0.0.1:<port>, got {host_url!r}")
    return f"{parsed.scheme}://{parsed.netloc}"


def _native_host_opener(
    host_url: str,
    *,
    login_bridge_path: Path = DEFAULT_DSH_LOGIN_BRIDGE_PATH,
    timeout: float = 5.0,
) -> tuple[str, urllib_request.OpenerDirector]:
    """Authenticate strictly in-memory via DSH's local loopback login bridge (never logs URL or cookie)."""
    base = _assert_loopback_url(host_url)
    if not login_bridge_path.exists():
        raise RelayNotAvailableError(f"DSH login bridge file not found: {login_bridge_path}")
    try:
        bridge = json.loads(login_bridge_path.read_text(encoding="utf-8"))
        auth_url = str(bridge.get("authenticatedUrl") or "").strip()
    except Exception as exc:
        raise RelayNotAvailableError(f"Failed to read DSH login bridge metadata: {exc}") from None
    if not auth_url:
        raise RelayNotAvailableError("DSH login bridge metadata missing authenticatedUrl")
    parsed_auth = urllib_parse.urlsplit(auth_url)
    if parsed_auth.scheme != "http" or parsed_auth.hostname not in LOOPBACK_HOSTS:
        raise ValueError("DSH login bridge authenticatedUrl must be loopback HTTP")

    jar = http.cookiejar.CookieJar()
    opener = urllib_request.build_opener(
        urllib_request.ProxyHandler({}),
        urllib_request.HTTPCookieProcessor(jar),
    )
    try:
        with opener.open(urllib_request.Request(auth_url, method="GET"), timeout=timeout) as resp:
            resp.read(256)
    except urllib_error.URLError as err:
        raise RelayNotAvailableError(f"DSH Host unreachable at {base}: {err.reason}") from None
    return base, opener


def check_dsh_native_host_health(
    *,
    host_url: str,
    login_bridge_path: Path = DEFAULT_DSH_LOGIN_BRIDGE_PATH,
    timeout: float = 5.0,
) -> dict[str, Any]:
    base, opener = _native_host_opener(host_url, login_bridge_path=login_bridge_path, timeout=timeout)
    url = f"{base}{NATIVE_HOST_ROUTE_BASE}/health"
    req = urllib_request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {"ok": True}
    except urllib_error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        if err.code == 404:
            raise RelayNotAvailableError(f"DSH native host route missing (404) at {url}") from None
        raise RuntimeError(f"DSH native host health HTTP {err.code}: {raw[:300]}") from None
    except urllib_error.URLError as err:
        raise RelayNotAvailableError(f"DSH native host unreachable at {url}: {err.reason}") from None


def deliver_to_dsh_native_host(
    *,
    host_url: str,
    group_id: str,
    session_id: str,
    expected_cwd: str,
    from_peer: str,
    message_id: str,
    hop: int,
    text: str,
    mode: str = "auto",
    login_bridge_path: Path = DEFAULT_DSH_LOGIN_BRIDGE_PATH,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Deliver directly into DSH Host's native agent.steer / agent.followup via loopback HTTP."""
    if mode not in ("auto", "followup", "steer"):
        raise ValueError(f"Invalid DSH delivery mode: {mode!r}")
    base, opener = _native_host_opener(host_url, login_bridge_path=login_bridge_path, timeout=min(timeout, 5.0))
    url = f"{base}{NATIVE_HOST_ROUTE_BASE}/relay"
    payload = {
        "groupId": group_id,
        "sessionId": session_id,
        "expectedCwd": expected_cwd,
        "fromPeer": from_peer,
        "messageId": message_id,
        "hop": hop,
        "mode": mode,
        "text": text,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib_request.Request(
        url,
        data=data,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {"ok": True}
    except urllib_error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
            detail = parsed.get("error") or raw
        except json.JSONDecodeError:
            detail = raw
        if err.code == 404 and "未找到协作组" not in detail and "无法解析会话" not in detail:
            raise RelayNotAvailableError(f"DSH native host relay route unavailable (404): {detail[:200]}") from None
        raise RuntimeError(f"DSH native host relay HTTP {err.code}: {detail}") from None
    except urllib_error.URLError as err:
        raise RelayNotAvailableError(f"DSH native host relay unreachable at {url}: {err.reason}") from None
