#!/usr/bin/env python3
"""Direct frontend delivery & turn readback for Codex Desktop via shared app-server Unix socket.

Primary transport:
  - ~/.codex/app-server-control/app-server-control.sock (private symlink -> daemon Unix socket)
  - WebSocket ws://localhost/rpc + JSON-RPC 2.0:
      initialize -> initialized -> thread/read -> thread/turns/list -> turn/steer / turn/start
  - Uses `websockets.sync.client.unix_connect` when installed, with a stdlib-only
    RFC 6455 Unix-socket WebSocket fallback so Python 3.9+ works with zero third-party deps.

Legacy fallback (only when app-server-control.sock is absent):
  - ~/.codex/ipc/ipc.sock (4-byte length-prefixed JSON frame IPC)
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import stat
import struct
import subprocess
import time
import uuid
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

CODEX_DIRECTORY = Path.home() / ".codex"
MAX_FRAME = 32 * 1024 * 1024
REQUEST_TIMEOUT = 12.0
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def resolve_codex_cli_bin() -> Path | None:
    """Locate an installed Codex CLI binary if present."""
    found = shutil.which("codex")
    if found:
        return Path(found)
    for candidate in (
        Path("/Applications/Codex.app/Contents/Resources/codex"),
        Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    ):
        if candidate.exists():
            return candidate
    return None


class ReceiptUnknown(RuntimeError):
    """Raised when a write request left the process and confirmation was lost; never retry blindly."""


class SharedAppServerRPCError(RuntimeError):
    """Raised when the shared app-server explicitly returns a JSON-RPC error response."""

    def __init__(self, method: str, message: str, *, code: Any = None):
        super().__init__(f"{method}: {message}")
        self.method = method
        self.rpc_message = message
        self.code = code


class _StdlibUnixWebSocket:
    """Minimal RFC 6455 client over AF_UNIX for loopback JSON-RPC text frames."""

    def __init__(self, endpoint_path: Path, uri_path: str = "/rpc", timeout: float = REQUEST_TIMEOUT):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(str(endpoint_path))
        self._buf = bytearray()
        self._handshake(uri_path, timeout)

    def _read_exact(self, size: int, deadline: float) -> bytes:
        while len(self._buf) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Shared app-server WebSocket timed out while reading")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(max(4096, size - len(self._buf)))
            if not chunk:
                raise ConnectionError("Shared app-server WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def _handshake(self, uri_path: str, timeout: float) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        req = (
            f"GET {uri_path} HTTP/1.1\r\n"
            f"Host: localhost\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self.sock.sendall(req)

        deadline = time.monotonic() + timeout
        while b"\r\n\r\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Shared app-server WebSocket handshake timed out")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("Shared app-server closed during WebSocket handshake")
            self._buf.extend(chunk)
            if len(self._buf) > 65536:
                raise ConnectionError("Oversized WebSocket handshake response")

        idx = self._buf.index(b"\r\n\r\n")
        header_raw = bytes(self._buf[:idx]).decode("iso-8859-1")
        del self._buf[: idx + 4]

        lines = header_raw.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise ConnectionError(f"Shared app-server rejected WebSocket upgrade: {lines[0] if lines else ''}")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            raise ConnectionError("Invalid Sec-WebSocket-Accept from shared app-server")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if len(payload) > MAX_FRAME:
            raise ValueError("WebSocket frame exceeds MAX_FRAME")
        mask = secrets.token_bytes(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv(self, timeout: float | None = None) -> str:
        deadline = time.monotonic() + (REQUEST_TIMEOUT if timeout is None else timeout)
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2, deadline)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._read_exact(2, deadline))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._read_exact(8, deadline))
            if length > MAX_FRAME:
                raise ConnectionError("Shared app-server WebSocket frame exceeds MAX_FRAME")
            mask_key = self._read_exact(4, deadline) if masked else b""
            payload = self._read_exact(length, deadline) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise ConnectionError("Shared app-server closed WebSocket")
            if opcode in (0x1, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8")
                continue
            raise ConnectionError(f"Unsupported WebSocket opcode: {opcode}")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


@contextmanager
def open_unix_websocket(
    endpoint_path: Path,
    *,
    force_stdlib: bool = False,
    timeout: float = REQUEST_TIMEOUT,
) -> Iterator[Any]:
    if not force_stdlib:
        try:
            from websockets.sync.client import unix_connect  # type: ignore[import-not-found]
        except ImportError:
            unix_connect = None
        if unix_connect is not None:
            with unix_connect(
                str(endpoint_path),
                uri="ws://localhost/rpc",
                max_size=MAX_FRAME,
                open_timeout=timeout,
                close_timeout=1,
            ) as conn:
                yield conn
            return

    ws = _StdlibUnixWebSocket(endpoint_path, uri_path="/rpc", timeout=timeout)
    try:
        yield ws
    finally:
        ws.close()


class SharedAppServerClient:
    """JSON-RPC 2.0 client over Codex's shared app-server Unix WebSocket."""

    def __init__(self, connection: Any, client_name: str = "agy-codex-bridge"):
        self.connection = connection
        self.request_id = 0
        self.request(
            "initialize",
            {
                "clientInfo": {"name": client_name, "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        self.connection.send(json.dumps({"jsonrpc": "2.0", "method": "initialized"}))

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.request_id += 1
        self.connection.send(
            json.dumps(
                {"jsonrpc": "2.0", "id": self.request_id, "method": method, "params": params},
                ensure_ascii=False,
            )
        )
        deadline = time.monotonic() + REQUEST_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Shared app-server did not acknowledge {method}")
            response = json.loads(self.connection.recv(timeout=remaining))
            if response.get("id") != self.request_id or "method" in response:
                continue
            if "error" in response:
                err = response["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                code = err.get("code") if isinstance(err, dict) else None
                raise SharedAppServerRPCError(method, str(msg), code=code)
            return response["result"]


class LegacyDesktopPeer:
    """Legacy ~/.codex/ipc/ipc.sock 4-byte length-prefixed JSON IPC client."""

    def __init__(self, connection: socket.socket, client_type: str = "agy-codex-bridge"):
        self.connection = connection
        self.client_id = "initializing-client"
        registered = self.request("initialize", {"clientType": client_type})
        self.client_id = registered["result"]["clientId"]

    def write(self, value: dict[str, Any]) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        if len(payload) > MAX_FRAME:
            raise ValueError("Codex Desktop IPC message exceeds frame limit")
        self.connection.sendall(struct.pack("<I", len(payload)) + payload)

    def read_bytes(self, size: int, deadline: float) -> bytearray:
        payload = bytearray()
        while len(payload) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex Desktop IPC did not acknowledge the request")
            self.connection.settimeout(remaining)
            chunk = self.connection.recv(size - len(payload))
            if not chunk:
                raise ConnectionError("Codex Desktop IPC closed before acknowledging the request")
            payload.extend(chunk)
        return payload

    def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        version: int = 0,
        target: str | None = None,
    ) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        message: dict[str, Any] = {
            "type": "request",
            "requestId": request_id,
            "sourceClientId": self.client_id,
            "method": method,
            "version": version,
            "params": params,
            "timeoutMs": 10000,
        }
        if target:
            message["targetClientId"] = target
        self.connection.settimeout(REQUEST_TIMEOUT)
        self.write(message)
        deadline = time.monotonic() + REQUEST_TIMEOUT
        while True:
            (size,) = struct.unpack("<I", self.read_bytes(4, deadline))
            if not 0 < size <= MAX_FRAME:
                raise ConnectionError("Invalid Codex Desktop IPC frame length")
            response = json.loads(self.read_bytes(size, deadline))
            if response.get("type") == "client-discovery-request":
                self.write(
                    {
                        "type": "client-discovery-response",
                        "requestId": response["requestId"],
                        "response": {"canHandle": False},
                    }
                )
                continue
            if response.get("type") == "response" and response.get("requestId") == request_id:
                if response.get("resultType") != "success":
                    raise RuntimeError(str(response.get("error", "Codex Desktop rejected the request")))
                return response


def validate_private_directory(path: Path) -> None:
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o077):
        raise RuntimeError(f"Expected a private owner-only directory (0700): {path}")


def resolve_shared_socket(path: Path) -> Path:
    validate_private_directory(path.parent)
    if path.lstat().st_uid != os.getuid():
        raise RuntimeError(f"Expected current user's shared app-server endpoint: {path}")
    endpoint = path.resolve(strict=True)
    validate_private_directory(endpoint.parent)
    st = endpoint.lstat()
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o077):
        raise RuntimeError(f"Expected current user's private shared app-server socket (0600): {endpoint}")
    return endpoint


@contextmanager
def open_codex_state_db(index: Path) -> Iterator[sqlite3.Connection]:
    """Open the Codex state DB read-only, tolerating a missing WAL sidecar set."""
    uri = index.as_uri() + "?mode=ro"

    def _open_ro() -> sqlite3.Connection:
        db = sqlite3.connect(uri, uri=True, timeout=2)
        db.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return db

    keeper: sqlite3.Connection | None = None
    try:
        db = _open_ro()
    except sqlite3.OperationalError:
        keeper = sqlite3.connect(str(index), timeout=2)
        keeper.execute("PRAGMA journal_mode").fetchone()
        db = _open_ro()
    try:
        yield db
    finally:
        db.close()
        if keeper is not None:
            keeper.close()


def read_codex_thread(
    thread_id: str,
    expected_cwd: str | Path,
    *,
    codex_home: Path = CODEX_DIRECTORY,
) -> dict[str, Any]:
    index = codex_home / "state_5.sqlite"
    if not index.exists():
        raise RuntimeError(f"Codex state database not found: {index}")
    with open_codex_state_db(index) as db:
        row = db.execute(
            "SELECT cwd, archived, sandbox_policy, approval_mode FROM threads WHERE id=?",
            (thread_id,),
        ).fetchone()
    if not row:
        raise RuntimeError(f"Codex thread not found: {thread_id}")
    cwd, archived, raw_policy, approval_mode = row
    if archived:
        raise RuntimeError(f"Codex thread is archived: {thread_id}")
    if Path(cwd).resolve() != Path(expected_cwd).resolve():
        raise RuntimeError(
            f"Codex thread cwd mismatch: thread={Path(cwd).resolve()} expected={Path(expected_cwd).resolve()}"
        )
    policy = json.loads(raw_policy) if isinstance(raw_policy, str) and raw_policy.strip() else {}
    sandbox_type = policy.get("type") if isinstance(policy, dict) else None
    full_access_never = approval_mode == "never" and sandbox_type in (
        "disabled",
        "dangerFullAccess",
        "danger-full-access",
    )
    return {
        "thread_id": thread_id,
        "cwd": str(Path(cwd).resolve()),
        "archived": bool(archived),
        "approval_mode": approval_mode,
        "sandbox_type": sandbox_type,
        "full_access_never": full_access_never,
    }


def _open_legacy_ipc_socket(path: Path) -> socket.socket:
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
        raise RuntimeError(f"Expected current user's private Codex Desktop socket (0600): {path}")
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(REQUEST_TIMEOUT)
    connection.connect(str(path))
    return connection


def _is_visible_chat(thread: dict[str, Any]) -> bool:
    source = thread.get("source")
    return not isinstance(source, dict) or "subAgent" not in source


def _describe_chat(thread: dict[str, Any]) -> dict[str, Any]:
    return {
        "thread_id": thread["id"],
        "title": thread.get("name"),
        "cwd": thread["cwd"],
        "status": thread["status"]["type"],
        "active": thread["status"]["type"] == "active",
        "link": f"codex://threads/{thread['id']}",
    }


def _iter_loaded_chats(server: SharedAppServerClient) -> Iterator[dict[str, Any]]:
    cursor = None
    while True:
        page = server.request("thread/loaded/list", {"limit": 100, "cursor": cursor})
        for thread_id in page.get("data", []):
            thread = server.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
            if _is_visible_chat(thread) and thread["status"]["type"] in ("active", "idle"):
                yield thread
        cursor = page.get("nextCursor")
        if not cursor:
            return


def list_codex_threads(
    *,
    codex_home: Path = CODEX_DIRECTORY,
    shared_sock_path: Path | None = None,
    force_stdlib_ws: bool = False,
) -> dict[str, Any]:
    shared = shared_sock_path or (codex_home / "app-server-control" / "app-server-control.sock")
    endpoint = resolve_shared_socket(shared)
    with open_unix_websocket(endpoint, force_stdlib=force_stdlib_ws) as conn:
        server = SharedAppServerClient(conn)
        chats = [_describe_chat(t) for t in _iter_loaded_chats(server)]
    return {"ok": True, "transport": "shared-app-server", "chats": chats}


def _extract_turn_reply_text(turn: dict[str, Any]) -> str | None:
    """Extract the final assistant agentMessage text from a Codex turn object."""
    items = turn.get("items") or []
    messages = [
        str(it.get("text") or "").strip()
        for it in items
        if isinstance(it, dict) and it.get("type") == "agentMessage" and str(it.get("text") or "").strip()
    ]
    if not messages:
        return None
    return "\n\n".join(messages) if len(messages) > 1 else messages[-1]


def read_codex_turn_reply(
    *,
    thread_id: str,
    turn_id: str | None = None,
    codex_home: Path = CODEX_DIRECTORY,
    shared_sock_path: Path | None = None,
    force_stdlib_ws: bool = False,
) -> dict[str, Any]:
    """Read a specific turn (or the latest turn) and its agentMessage text via thread/read."""
    shared = shared_sock_path or (codex_home / "app-server-control" / "app-server-control.sock")
    endpoint = resolve_shared_socket(shared)
    with open_unix_websocket(endpoint, force_stdlib=force_stdlib_ws) as conn:
        server = SharedAppServerClient(conn)
        thread = server.request("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]
    turns = thread.get("turns") or []
    target_turn: dict[str, Any] | None = None
    if turn_id:
        for t in reversed(turns):
            if isinstance(t, dict) and t.get("id") == turn_id:
                target_turn = t
                break
    elif turns:
        target_turn = turns[-1] if isinstance(turns[-1], dict) else None
    thread_status = (thread.get("status") or {}).get("type")
    if target_turn is None:
        return {
            "ok": True,
            "found": False,
            "thread_id": thread_id,
            "thread_status": thread_status,
            "turn_id": turn_id,
            "turn_status": None,
            "reply_text": None,
        }
    return {
        "ok": True,
        "found": True,
        "thread_id": thread_id,
        "thread_status": thread_status,
        "turn_id": target_turn.get("id"),
        "turn_status": target_turn.get("status"),
        "error": target_turn.get("error"),
        "duration_ms": target_turn.get("durationMs"),
        "reply_text": _extract_turn_reply_text(target_turn),
    }


def _shared_check_or_deliver(
    *,
    shared_sock_path: Path,
    thread_id: str,
    expected_cwd: str | Path | None,
    info: dict[str, Any] | None,
    text: str | None = None,
    message_id: str | None = None,
    allow_start_idle: bool = True,
    allow_resume_not_loaded: bool = True,
    force_stdlib_ws: bool = False,
) -> dict[str, Any]:
    endpoint = resolve_shared_socket(shared_sock_path)
    expected_resolved = Path(expected_cwd).resolve() if expected_cwd is not None else None
    with open_unix_websocket(endpoint, force_stdlib=force_stdlib_ws) as conn:
        server = SharedAppServerClient(conn)
        thread = server.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
        if not _is_visible_chat(thread):
            raise RuntimeError("Target must be a visible Codex Desktop chat")
        if expected_resolved is not None and Path(thread["cwd"]).resolve() != expected_resolved:
            raise RuntimeError("Shared app-server returned a thread in another project")
        status = thread["status"]["type"]
        resumed = False
        if status == "notLoaded" and text is not None and allow_resume_not_loaded:
            server.request("thread/resume", {"threadId": thread_id})
            thread = server.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
            status = thread["status"]["type"]
            resumed = True
        if status not in ("active", "idle"):
            if text is None and status == "notLoaded":
                return {
                    "ok": True,
                    "transport": "shared-app-server",
                    "desktop_owner": True,
                    "active": False,
                    "status": "notLoaded",
                    "resumable": True,
                    "target": _describe_chat(thread),
                    "thread": info,
                }
            raise RuntimeError(f"Codex thread is not loaded by shared app-server ({status})")
        if text is None:
            return {
                "ok": True,
                "transport": "shared-app-server",
                "desktop_owner": True,
                "active": status == "active",
                "status": status,
                "target": _describe_chat(thread),
                "thread": info,
            }

        msg_id = message_id or str(uuid.uuid4())
        input_blocks = [{"type": "text", "text": text, "text_elements": []}]
        transitioned_from_active = False
        steer_rejected_reason: str | None = None

        if status == "active":
            turns = server.request(
                "thread/turns/list",
                {"threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"},
            )["data"]
            if not turns or turns[0].get("status") != "inProgress":
                if allow_start_idle:
                    refreshed = server.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
                    if refreshed["status"]["type"] == "idle":
                        status = "idle"
                        transitioned_from_active = True
                if status != "idle":
                    raise RuntimeError("Codex thread has no current inProgress turn ID to steer")
            else:
                turn_id = turns[0]["id"]
                try:
                    receipt = server.request(
                        "turn/steer",
                        {
                            "threadId": thread_id,
                            "expectedTurnId": turn_id,
                            "clientUserMessageId": msg_id,
                            "input": input_blocks,
                        },
                    )
                except SharedAppServerRPCError as err:
                    if allow_start_idle:
                        refreshed = server.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
                        if refreshed["status"]["type"] == "idle":
                            status = "idle"
                            transitioned_from_active = True
                            steer_rejected_reason = str(err)
                    if status != "idle":
                        raise
                except Exception as err:
                    raise ReceiptUnknown(f"turn/steer receipt unknown for {thread_id}: {err}") from err
                else:
                    if receipt.get("turnId") != turn_id:
                        raise ReceiptUnknown(
                            f"Shared app-server turn/steer receipt mismatch: expected={turn_id} got={receipt.get('turnId')}"
                        )
                    return {
                        "ok": True,
                        "transport": "shared-app-server",
                        "mode": "steer",
                        "resumed": resumed,
                        "thread_id": thread_id,
                        "turn_id": turn_id,
                        "message_id": msg_id,
                        "full_access_never": bool(info["full_access_never"]) if info else None,
                    }

        if not allow_start_idle:
            raise RuntimeError("Codex thread is idle (no active inProgress turn to steer; allow_start_idle=False)")
        try:
            receipt = server.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "clientUserMessageId": msg_id,
                    "input": input_blocks,
                },
            )
        except Exception as err:
            raise ReceiptUnknown(f"turn/start receipt unknown for {thread_id}: {err}") from err
        turn_obj = receipt.get("turn") if isinstance(receipt, dict) else None
        started_turn_id = turn_obj.get("id") if isinstance(turn_obj, dict) else receipt.get("turnId")
        if not started_turn_id:
            raise ReceiptUnknown(f"Shared app-server turn/start did not return a turn ID for {thread_id}")
        result: dict[str, Any] = {
            "ok": True,
            "transport": "shared-app-server",
            "mode": "turn_start",
            "resumed": resumed,
            "thread_id": thread_id,
            "turn_id": started_turn_id,
            "message_id": msg_id,
            "full_access_never": bool(info["full_access_never"]) if info else None,
        }
        if transitioned_from_active:
            result["transitioned_from_active"] = True
            if steer_rejected_reason:
                result["steer_rejected_reason"] = steer_rejected_reason
        return result


def check_codex_target(
    *,
    thread_id: str,
    expected_cwd: str | Path,
    codex_home: Path = CODEX_DIRECTORY,
    shared_sock_path: Path | None = None,
    sock_path: Path | None = None,
    force_stdlib_ws: bool = False,
) -> dict[str, Any]:
    info = read_codex_thread(thread_id, expected_cwd, codex_home=codex_home)
    shared = shared_sock_path or (codex_home / "app-server-control" / "app-server-control.sock")
    if shared.exists() or shared.is_symlink():
        return _shared_check_or_deliver(
            shared_sock_path=shared,
            thread_id=thread_id,
            expected_cwd=expected_cwd,
            info=info,
            text=None,
            force_stdlib_ws=force_stdlib_ws,
        )

    legacy = sock_path or (codex_home / "ipc" / "ipc.sock")
    try:
        with _open_legacy_ipc_socket(legacy) as connection:
            desktop = LegacyDesktopPeer(connection)
            found = desktop.request(
                "thread-owner-discovery",
                {"hostId": "local", "conversationId": thread_id},
                version=1,
            )
            owner = found.get("handledByClientId")
    except OSError as err:
        raise ConnectionError(f"{err}; shared app-server socket is absent ({shared})") from err

    return {
        "ok": bool(owner),
        "transport": "legacy-desktop-ipc",
        "desktop_owner": bool(owner),
        "owner_client_id": owner,
        "thread": info,
    }


def steer_codex_thread(
    *,
    thread_id: str,
    expected_cwd: str | Path,
    text: str,
    message_id: str,
    codex_home: Path = CODEX_DIRECTORY,
    shared_sock_path: Path | None = None,
    sock_path: Path | None = None,
    require_full_access: bool = False,
    allow_start_idle: bool = True,
    force_stdlib_ws: bool = False,
) -> dict[str, Any]:
    info = read_codex_thread(thread_id, expected_cwd, codex_home=codex_home)
    if require_full_access and not info["full_access_never"]:
        raise RuntimeError(
            f"Codex thread {thread_id} does not have danger-full-access + never enabled "
            "(adjust thread settings in Codex Desktop or recreate with --codex-full-access)"
        )

    shared = shared_sock_path or (codex_home / "app-server-control" / "app-server-control.sock")
    if shared.exists() or shared.is_symlink():
        return _shared_check_or_deliver(
            shared_sock_path=shared,
            thread_id=thread_id,
            expected_cwd=expected_cwd,
            info=info,
            text=text,
            message_id=message_id,
            allow_start_idle=allow_start_idle,
            force_stdlib_ws=force_stdlib_ws,
        )

    project_str = str(Path(expected_cwd).resolve())
    legacy = sock_path or (codex_home / "ipc" / "ipc.sock")
    try:
        with _open_legacy_ipc_socket(legacy) as connection:
            desktop = LegacyDesktopPeer(connection)
            found = desktop.request(
                "thread-owner-discovery",
                {"hostId": "local", "conversationId": thread_id},
                version=1,
            )
            owner = found.get("handledByClientId")
            if not owner:
                raise RuntimeError(f"Codex thread {thread_id} has no active Desktop owner")
            result = desktop.request(
                "thread-follower-steer-turn",
                {
                    "conversationId": thread_id,
                    "clientUserMessageId": message_id,
                    "input": [{"type": "text", "text": text, "text_elements": []}],
                    "serviceTier": None,
                    "attachments": [],
                    "restoreMessage": {
                        "cwd": project_str,
                        "context": {"workspaceRoots": [project_str], "commentAttachments": []},
                    },
                },
                version=1,
                target=owner,
            )
            turn_id = result.get("result", {}).get("result", {}).get("turnId")
    except OSError as err:
        raise ConnectionError(f"{err}; shared app-server socket is absent ({shared})") from err

    return {
        "ok": True,
        "transport": "legacy-desktop-ipc",
        "mode": "steer",
        "thread_id": thread_id,
        "turn_id": turn_id,
        "message_id": message_id,
        "full_access_never": info["full_access_never"],
    }


def codex_project_is_registered(project_path: str | Path, *, codex_home: Path = CODEX_DIRECTORY) -> bool:
    """Read-only check whether project_path appears in Codex Desktop's local-projects state."""
    canonical = str(Path(project_path).resolve())
    gs_path = codex_home / ".codex-global-state.json"
    if not gs_path.exists():
        return False
    try:
        data = json.loads(gs_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    local_projects = data.get("local-projects")
    if isinstance(local_projects, dict):
        for entry in local_projects.values():
            if not isinstance(entry, dict):
                continue
            roots = entry.get("rootPaths") or []
            for root in roots:
                try:
                    if str(Path(root).resolve()) == canonical:
                        return True
                except OSError:
                    if root == canonical:
                        return True
    return False


def ensure_codex_project_registered(
    project_path: str | Path,
    *,
    codex_home: Path = CODEX_DIRECTORY,
    codex_cli_bin: Path | None = None,
) -> dict[str, Any]:
    canonical = str(Path(project_path).resolve(strict=True))
    if codex_project_is_registered(canonical, codex_home=codex_home):
        return {"registered": True, "already_registered": True, "path": canonical}
    resolved_bin = codex_cli_bin if codex_cli_bin is not None else resolve_codex_cli_bin()
    if resolved_bin is None or not resolved_bin.exists():
        return {"registered": False, "already_registered": False, "path": canonical, "reason": "codex_cli_missing"}
    proc = subprocess.run(
        [str(resolved_bin), "app", canonical],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return {
        "registered": proc.returncode == 0,
        "already_registered": False,
        "path": canonical,
        "returncode": proc.returncode,
        "stderr": proc.stderr.strip()[:300] if proc.stderr else "",
    }


def bootstrap_codex_thread(
    *,
    project_path: str | Path,
    title: str | None = None,
    bootstrap_prompt: str | None = None,
    reuse_existing: bool = False,
    register_project: bool = True,
    apply_full_permissions: bool = False,
    codex_home: Path = CODEX_DIRECTORY,
    shared_sock_path: Path | None = None,
    force_stdlib_ws: bool = False,
) -> dict[str, Any]:
    """Create (or optionally reuse) a real Codex Desktop thread in project_path via shared app-server."""
    canonical = str(Path(project_path).resolve(strict=True))
    if not Path(canonical).is_dir():
        raise ValueError(f"Project path is not an existing directory: {canonical}")

    project_reg = (
        ensure_codex_project_registered(canonical, codex_home=codex_home)
        if register_project
        else {"registered": None, "skipped": True, "path": canonical}
    )

    shared = shared_sock_path or (codex_home / "app-server-control" / "app-server-control.sock")
    endpoint = resolve_shared_socket(shared)

    created = False
    resumed = False
    bootstrap_turn_id: str | None = None
    with open_unix_websocket(endpoint, force_stdlib=force_stdlib_ws) as conn:
        server = SharedAppServerClient(conn)
        chosen: dict[str, Any] | None = None
        if reuse_existing:
            for t in _iter_loaded_chats(server):
                if Path(t["cwd"]).resolve() == Path(canonical):
                    chosen = t
                    break
            if chosen is None:
                index = codex_home / "state_5.sqlite"
                if index.exists():
                    with open_codex_state_db(index) as db:
                        row = db.execute(
                            "SELECT id FROM threads WHERE cwd=? AND archived=0 ORDER BY updated_at DESC LIMIT 1",
                            (canonical,),
                        ).fetchone()
                    if row:
                        tid = row[0]
                        server.request("thread/resume", {"threadId": tid})
                        chosen = server.request("thread/read", {"threadId": tid, "includeTurns": False})["thread"]
                        resumed = True

        if chosen is not None:
            thread_id = chosen["id"]
            thread_title = chosen.get("name")
            status = chosen["status"]["type"]
            if apply_full_permissions:
                try:
                    existing_perm = read_codex_thread(thread_id, canonical, codex_home=codex_home)
                except RuntimeError:
                    existing_perm = None
                if existing_perm is None or not existing_perm["full_access_never"]:
                    server.request(
                        "thread/resume",
                        {
                            "threadId": thread_id,
                            "approvalPolicy": "never",
                            "sandbox": "danger-full-access",
                        },
                    )
                    resumed = True
        else:
            start_params: dict[str, Any] = {"cwd": canonical}
            if apply_full_permissions:
                start_params["approvalPolicy"] = "never"
                start_params["sandbox"] = "danger-full-access"
            started = server.request("thread/start", start_params)
            thread_obj = started.get("thread") if isinstance(started, dict) else None
            if not isinstance(thread_obj, dict) or not thread_obj.get("id"):
                raise RuntimeError(f"Codex shared app-server thread/start returned unexpected payload: {started}")
            thread_id = thread_obj["id"]
            created = True
            status = (thread_obj.get("status") or {}).get("type", "idle")
            thread_title = thread_obj.get("name")
            if title:
                try:
                    server.request("thread/name/set", {"threadId": thread_id, "name": title})
                    thread_title = title
                except Exception:
                    pass
            if bootstrap_prompt:
                turn_params: dict[str, Any] = {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": bootstrap_prompt}],
                }
                if apply_full_permissions:
                    turn_params["approvalPolicy"] = "never"
                    turn_params["sandboxPolicy"] = {"type": "dangerFullAccess"}
                t_res = server.request("turn/start", turn_params)
                turn_obj = t_res.get("turn") if isinstance(t_res, dict) else None
                if isinstance(turn_obj, dict) and isinstance(turn_obj.get("id"), str):
                    bootstrap_turn_id = turn_obj["id"]
                status = "active"

    perm_info: dict[str, Any] | None = None
    for _ in range(10):
        try:
            perm_info = read_codex_thread(thread_id, canonical, codex_home=codex_home)
            if perm_info["full_access_never"] or not apply_full_permissions:
                break
        except RuntimeError:
            pass
        time.sleep(0.25)

    permission_applied = bool(perm_info and perm_info["full_access_never"])

    return {
        "ok": True,
        "transport": "shared-app-server",
        "thread_id": thread_id,
        "link": f"codex://threads/{thread_id}",
        "cwd": canonical,
        "title": thread_title,
        "status": status,
        "created": created,
        "resumed": resumed,
        "bootstrap_turn_id": bootstrap_turn_id,
        "project_registration": project_reg,
        "permission_applied": permission_applied,
        "full_access_never": bool(perm_info["full_access_never"]) if perm_info else False,
        "approval_mode": perm_info.get("approval_mode") if perm_info else None,
        "sandbox_type": perm_info.get("sandbox_type") if perm_info else None,
    }


def set_codex_thread_title(
    *,
    thread_id: str,
    title: str,
    codex_home: Path = CODEX_DIRECTORY,
    shared_sock_path: Path | None = None,
    force_stdlib_ws: bool = False,
) -> dict[str, Any]:
    """Update a Codex Desktop thread title via shared app-server thread/name/set."""
    cleaned_id = (thread_id or "").strip()
    cleaned_title = " ".join((title or "").strip().split())
    if not cleaned_id:
        raise ValueError("thread_id must not be empty")
    if not cleaned_title:
        raise ValueError("title must not be empty")
    shared = shared_sock_path or (codex_home / "app-server-control" / "app-server-control.sock")
    endpoint = resolve_shared_socket(shared)
    with open_unix_websocket(endpoint, force_stdlib=force_stdlib_ws) as conn:
        server = SharedAppServerClient(conn)
        server.request("thread/name/set", {"threadId": cleaned_id, "name": cleaned_title})
    return {
        "ok": True,
        "transport": "shared-app-server",
        "thread_id": cleaned_id,
        "title": cleaned_title,
    }
