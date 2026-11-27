#!/usr/bin/env python3
"""Isolated unit tests for agy-codex-bridge (never touches real ~/.local/share or ~/.codex)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import agy_transport  # noqa: E402
import bridge  # noqa: E402
import codex_bridge_hook  # noqa: E402
import codex_transport  # noqa: E402
import dsh_transport  # noqa: E402
import install_codex_hook  # noqa: E402
import registry  # noqa: E402


def _make_fake_agy_db(agy_home: Path, conv_id: str, cwd: Path, *, archived: bool = False, killed: bool = False) -> None:
    agy_home.mkdir(parents=True, exist_ok=True)
    db_path = agy_home / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS conversation_summaries ("
        "conversation_id TEXT PRIMARY KEY, source TEXT, parent_conversation_id TEXT, "
        "nesting_depth INTEGER, workspace_uris TEXT, killed INTEGER, project_id TEXT, "
        "title TEXT, last_modified_time INTEGER)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS conversations_fts (conversation_id TEXT, archived INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO conversation_summaries VALUES (?, '', NULL, 0, ?, ?, 'proj-1', 'Test Chat', 1000)",
        (conv_id, json.dumps([cwd.resolve().as_uri()]), 1 if killed else 0),
    )
    conn.execute(
        "INSERT INTO conversations_fts VALUES (?, ?)",
        (conv_id, 1 if archived else 0),
    )
    conn.commit()
    conn.close()


def _make_fake_codex_db(codex_home: Path, thread_id: str, cwd: Path, *, approval_mode: str = "on-request") -> None:
    codex_home.mkdir(parents=True, exist_ok=True)
    db_path = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS threads ("
        "id TEXT PRIMARY KEY, cwd TEXT, archived INTEGER, sandbox_policy TEXT, approval_mode TEXT, updated_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO threads VALUES (?, ?, 0, ?, ?, 1000)",
        (thread_id, str(cwd.resolve()), json.dumps({"type": "workspaceWrite"}), approval_mode),
    )
    conn.commit()
    conn.close()


class _FakeSharedAppServer:
    """Minimal RFC 6455 Unix-socket server simulating Codex app-server-control.sock."""

    def __init__(self, sock_path: Path, thread_id: str, cwd: Path, *, initial_status: str = "idle"):
        self.sock_path = sock_path
        self.sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.thread_id = thread_id
        self.cwd = str(cwd.resolve())
        self.status = initial_status
        self.turns: list[dict] = [
            {
                "id": "turn-0",
                "status": "inProgress" if initial_status == "active" else "completed",
                "items": [{"type": "agentMessage", "text": "initial reply"}],
            }
        ]
        self.received_methods: list[tuple[str, dict]] = []
        self._stop = False
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._srv.bind(str(self.sock_path))
            self.sock_path.chmod(0o600)
            self._srv.listen(4)
            self._srv.settimeout(0.2)
        except Exception:
            self._srv.close()
            raise
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop = True
        self._thread.join(timeout=2.0)
        self._srv.close()

    def _recv_http(self, conn: socket.socket) -> bytes:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)

    def _read_ws_frame(self, conn: socket.socket) -> tuple[int, bytes] | None:
        hdr = conn.recv(2)
        if len(hdr) < 2:
            return None
        b1, b2 = hdr[0], hdr[1]
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", conn.recv(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", conn.recv(8))[0]
        mask = conn.recv(4) if masked else b""
        payload = bytearray()
        while len(payload) < length:
            chunk = conn.recv(length - len(payload))
            if not chunk:
                break
            payload.extend(chunk)
        if masked:
            payload = bytearray(b ^ mask[i & 3] for i, b in enumerate(payload))
        return opcode, bytes(payload)

    def _send_ws_text(self, conn: socket.socket, obj: dict) -> None:
        raw = json.dumps(obj).encode("utf-8")
        hdr = bytearray([0x81])
        if len(raw) < 126:
            hdr.append(len(raw))
        elif len(raw) < 65536:
            hdr.append(126)
            hdr.extend(struct.pack("!H", len(raw)))
        else:
            hdr.append(127)
            hdr.extend(struct.pack("!Q", len(raw)))
        conn.sendall(bytes(hdr) + raw)

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                req = self._recv_http(conn).decode("iso-8859-1")
                key = ""
                for line in req.split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((key + codex_transport.WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                while not self._stop:
                    frame = self._read_ws_frame(conn)
                    if frame is None:
                        break
                    opcode, payload = frame
                    if opcode == 0x8:
                        break
                    if opcode != 0x1:
                        continue
                    msg = json.loads(payload.decode("utf-8"))
                    method = msg.get("method")
                    params = msg.get("params") or {}
                    self.received_methods.append((method, params))
                    rid = msg.get("id")
                    if rid is None:
                        continue
                    if method == "initialize":
                        self._send_ws_text(conn, {"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": "fake"}}})
                    elif method == "thread/loaded/list":
                        self._send_ws_text(conn, {"jsonrpc": "2.0", "id": rid, "result": {"data": [self.thread_id], "nextCursor": None}})
                    elif method == "thread/read":
                        include_turns = bool(params.get("includeTurns"))
                        thread_obj = {
                            "id": self.thread_id,
                            "name": "Fake Thread",
                            "cwd": self.cwd,
                            "status": {"type": self.status},
                            "source": "app",
                        }
                        if include_turns:
                            thread_obj["turns"] = self.turns
                        self._send_ws_text(conn, {"jsonrpc": "2.0", "id": rid, "result": {"thread": thread_obj}})
                    elif method == "thread/resume":
                        self.status = "idle"
                        self._send_ws_text(conn, {"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
                    elif method == "thread/turns/list":
                        self._send_ws_text(conn, {"jsonrpc": "2.0", "id": rid, "result": {"data": [self.turns[-1]]}})
                    elif method == "turn/steer":
                        self._send_ws_text(conn, {"jsonrpc": "2.0", "id": rid, "result": {"turnId": params.get("expectedTurnId")}})
                    elif method == "turn/start":
                        new_turn_id = "turn-next"
                        self.turns.append(
                            {
                                "id": new_turn_id,
                                "status": "completed",
                                "durationMs": 42,
                                "items": [{"type": "agentMessage", "text": "Done from fake Codex!"}],
                            }
                        )
                        self._send_ws_text(conn, {"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": new_turn_id}}})
                    elif method == "thread/start":
                        self.turns.append({"id": "turn-boot", "status": "completed", "items": []})
                        self._send_ws_text(
                            conn,
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {"thread": {"id": self.thread_id, "name": None, "status": {"type": "idle"}}},
                            },
                        )
                    elif method == "thread/name/set":
                        self._send_ws_text(conn, {"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})


class BridgeTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="acb_")
        self.root = Path(self.tmp.name)
        self.home = self.root / "bridge_home"
        self.project = self.root / "demo-proj"
        self.project.mkdir()
        self.codex_home = self.root / "codex_home"
        self.agy_home = self.root / "agy_home"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_registry_and_envelope_mode(self) -> None:
        rec = registry.init_group("demo-g", self.project, home=self.home)
        self.assertEqual(rec["group_id"], "demo-g")
        self.assertEqual(rec["ego_spaces"]["codex"]["name"], "agy-codex:demo-g:codex")

        # Collision lock
        registry.update_group("demo-g", agy_conversation_id="conv-1", codex_thread_id="th-1", home=self.home)
        registry.init_group("other-g", self.project, home=self.home)
        with self.assertRaises(ValueError):
            registry.update_group("other-g", codex_thread_id="th-1", home=self.home)

        # Pair-aware envelope mode: hop 1 dispatch -> hop 2 reply -> hop 2 same-dir override as dispatch
        registry.check_and_record_dispatch("demo-g", message_id="m1", from_peer="agy", to_peer="codex", hop=1, home=self.home)
        r2 = registry.get_group("demo-g", home=self.home)
        self.assertEqual(
            registry.resolve_envelope_mode(from_peer="codex", to_peer="agy", hop=2, prior_dedupe=r2["dedupe"]),
            "reply",
        )
        self.assertEqual(
            registry.resolve_envelope_mode(from_peer="agy", to_peer="codex", hop=2, prior_dedupe=r2["dedupe"]),
            "dispatch",
        )
        self.assertEqual(
            registry.resolve_envelope_mode(from_peer="agy", to_peer="codex", hop=12, max_auto_hops=12),
            "final_stop",
        )

        env = registry.format_handoff_envelope(
            from_peer="agy",
            to_peer="codex",
            group_id="demo-g",
            body="check auth.py",
            message_id="m2",
            hop=1,
        )
        self.assertIn("[AGY-CODEX-BRIDGE]", env)
        self.assertIn("[BRIDGE 回传指令｜必做]", env)
        self.assertTrue(env.startswith("[AGY-CODEX-BRIDGE] "))

    def test_inbox_roundtrip(self) -> None:
        registry.init_group("demo-g", self.project, home=self.home)
        registry.append_inbox_message(
            "demo-g",
            to_peer="agy",
            from_peer="codex",
            message_id="m-1",
            hop=2,
            envelope_mode="reply",
            body="Tests passed 10/10",
            envelope="[AGY-CODEX-BRIDGE] ...",
            home=self.home,
        )
        unread = registry.list_inbox_messages("demo-g", for_role="agy", unread_only=True, home=self.home)
        self.assertEqual(len(unread), 1)
        self.assertEqual(unread[0]["body"], "Tests passed 10/10")
        consumed = registry.list_inbox_messages("demo-g", for_role="agy", unread_only=True, mark_read=True, home=self.home)
        self.assertEqual(len(consumed), 1)
        after = registry.list_inbox_messages("demo-g", for_role="agy", unread_only=True, home=self.home)
        self.assertEqual(len(after), 0)

    def test_agy_precheck_and_corrupted_media(self) -> None:
        conv_id = "11111111-1111-4111-8111-111111111111"
        _make_fake_agy_db(self.agy_home, conv_id, self.project)
        chk = agy_transport.check_agy_local_conversation(conv_id, expected_cwd=self.project, agy_app_home=self.agy_home)
        self.assertTrue(chk["ok"])

        # Poisoned PNG triggers precheck failure
        media_dir = self.agy_home / "brain" / conv_id / ".system_generated" / "logs" / "media"
        media_dir.mkdir(parents=True)
        (media_dir / "bad.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"truncated")
        chk_bad = agy_transport.check_agy_local_conversation(conv_id, expected_cwd=self.project, agy_app_home=self.agy_home)
        self.assertFalse(chk_bad["ok"])
        self.assertTrue(chk_bad["poisoned"])

        # Archived / wrong cwd checks
        conv_arch = "22222222-2222-4222-8222-222222222222"
        _make_fake_agy_db(self.agy_home, conv_arch, self.project, archived=True)
        self.assertFalse(
            agy_transport.check_agy_local_conversation(conv_arch, expected_cwd=self.project, agy_app_home=self.agy_home)["ok"]
        )

        # Ego space prefix enforcement
        with self.assertRaises(ValueError):
            agy_transport.assert_managed_space_name("tri:other:codex")
        self.assertEqual(agy_transport.assert_managed_space_name("agy-codex:demo:codex", "demo"), "agy-codex:demo:codex")

    def test_codex_stdlib_ws_steer_start_and_read_reply(self) -> None:
        tid = "33333333-3333-4333-8333-333333333333"
        _make_fake_codex_db(self.codex_home, tid, self.project)
        sock_dir = self.codex_home / "app-server-control"
        sock_path = sock_dir / "app-server-control.sock"
        srv = _FakeSharedAppServer(sock_path, tid, self.project, initial_status="idle")
        try:
            res = codex_transport.steer_codex_thread(
                thread_id=tid,
                expected_cwd=self.project,
                text="hello codex",
                message_id="msg-1",
                codex_home=self.codex_home,
                force_stdlib_ws=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["mode"], "turn_start")
            self.assertEqual(res["turn_id"], "turn-next")

            reply = codex_transport.read_codex_turn_reply(
                thread_id=tid,
                turn_id="turn-next",
                codex_home=self.codex_home,
                force_stdlib_ws=True,
            )
            self.assertTrue(reply["found"])
            self.assertEqual(reply["turn_status"], "completed")
            self.assertEqual(reply["reply_text"], "Done from fake Codex!")

            # Bootstrap defaults to NOT forcing danger-full-access
            codex_transport.bootstrap_codex_thread(
                project_path=self.project,
                bootstrap_prompt="hi",
                register_project=False,
                codex_home=self.codex_home,
                force_stdlib_ws=True,
            )
            start_calls = [p for m, p in srv.received_methods if m == "thread/start"]
            self.assertTrue(start_calls)
            self.assertNotIn("approvalPolicy", start_calls[-1])
            self.assertNotIn("sandbox", start_calls[-1])
        finally:
            srv.close()

    def test_hook_and_installer(self) -> None:
        registry.init_group("demo-g", self.project, home=self.home)
        registry.update_group("demo-g", agy_conversation_id="agy-1", codex_thread_id="cx-1", home=self.home)
        registry.init_group("other-g", self.project, home=self.home)

        ctx = codex_bridge_hook.handle_hook_event(
            {"hook_event_name": "SessionStart", "session_id": "cx-1"},
            home_dir=self.home,
        )
        self.assertIn("agy_codex_bridge_binding", ctx["hookSpecificOutput"]["additionalContext"])

        deny = codex_bridge_hook.handle_hook_event(
            {
                "hook_event_name": "PreToolUse",
                "session_id": "cx-1",
                "tool_name": "exec_command",
                "tool_input": {"cmd": "python3 bridge.py send other-g --from codex --to agy --message hi"},
            },
            home_dir=self.home,
        )
        self.assertEqual(deny["hookSpecificOutput"]["permissionDecision"], "deny")

        # Hook installer backup + idempotency
        self.codex_home.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "hooks.json").write_text(json.dumps({"hooks": {"Custom": []}}), encoding="utf-8")
        res1 = install_codex_hook.install_codex_hooks(codex_home=self.codex_home)
        self.assertTrue(res1["changed"])
        self.assertIsNotNone(res1["backup_path"])
        res2 = install_codex_hook.install_codex_hooks(codex_home=self.codex_home)
        self.assertFalse(res2["changed"])
        st = install_codex_hook.inspect_codex_hooks(codex_home=self.codex_home)
        self.assertTrue(st["all_installed"])
        res3 = install_codex_hook.uninstall_codex_hooks(codex_home=self.codex_home)
        self.assertTrue(res3["changed"])

    def test_cli_doctor_pair_send_inbox_without_ego(self) -> None:
        tid = "44444444-4444-4444-8444-444444444444"
        cid = "55555555-5555-4555-8555-555555555555"
        _make_fake_codex_db(self.codex_home, tid, self.project)
        _make_fake_agy_db(self.agy_home, cid, self.project)
        srv = _FakeSharedAppServer(
            self.codex_home / "app-server-control" / "app-server-control.sock",
            tid,
            self.project,
            initial_status="idle",
        )
        try:
            with mock.patch.object(agy_transport, "resolve_ego_bin", return_value=None), mock.patch.object(
                bridge, "resolve_ego_bin", return_value=None
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--codex-home",
                            str(self.codex_home),
                            "--agy-home",
                            str(self.agy_home),
                            "doctor",
                        ]
                    )
                self.assertEqual(rc, 0)
                doc = json.loads(buf.getvalue())
                self.assertTrue(doc["ready_without_ego"])
                self.assertFalse(doc["ready_with_ego_wakeup"])

                # Pair
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--codex-home",
                            str(self.codex_home),
                            "--agy-home",
                            str(self.agy_home),
                            "pair",
                            "--project",
                            str(self.project),
                            "--agy-conversation",
                            cid,
                            "--group-id",
                            "g1",
                            "--skip-codex-app-register",
                        ]
                    )
                self.assertEqual(rc, 0)
                paired = json.loads(buf.getvalue())
                self.assertEqual(paired["group_id"], "g1")

                # Send AGY -> Codex with --wait (zero Ego closed loop!)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--codex-home",
                            str(self.codex_home),
                            "--agy-home",
                            str(self.agy_home),
                            "send",
                            "g1",
                            "--from",
                            "agy",
                            "--to",
                            "codex",
                            "--message",
                            "ping",
                            "--wait",
                            "--timeout",
                            "5",
                            "--poll-interval",
                            "0.2",
                        ]
                    )
                self.assertEqual(rc, 0)
                sent = json.loads(buf.getvalue())
                self.assertEqual(sent["wait_result"]["reply_text"], "Done from fake Codex!")

                # Send Codex -> AGY without Ego falls back cleanly to local-inbox
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--codex-home",
                            str(self.codex_home),
                            "--agy-home",
                            str(self.agy_home),
                            "send",
                            "g1",
                            "--from",
                            "codex",
                            "--to",
                            "agy",
                            "--hop",
                            "2",
                            "--message",
                            "Codex reply via inbox",
                        ]
                    )
                self.assertEqual(rc, 0)
                to_agy = json.loads(buf.getvalue())
                self.assertEqual(to_agy["transport"], "local-inbox")

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(["--home", str(self.home), "inbox", "g1", "--for-role", "agy", "--unread", "--mark-read"])
                self.assertEqual(rc, 0)
                inb = json.loads(buf.getvalue())
                self.assertEqual(inb["count"], 1)
                self.assertEqual(inb["messages"][0]["body"], "Codex reply via inbox")
        finally:
            srv.close()

    def test_dsh_collision_and_lookup(self) -> None:
        registry.init_group("g-a", self.project, home=self.home)
        registry.update_group("g-a", dsh_session_id="dsh-sess-1", dsh_workspace_id="ws-1", home=self.home)
        found = registry.find_group_by_dsh_session("dsh-sess-1", home=self.home)
        self.assertIsNotNone(found)
        self.assertEqual(found["group_id"], "g-a")

        registry.init_group("g-b", self.project, home=self.home)
        with self.assertRaises(ValueError):
            registry.update_group("g-b", dsh_session_id="dsh-sess-1", home=self.home)

    def test_bootstrap_dsh_codex_without_ego_and_roundtrip(self) -> None:
        tid = "66666666-6666-4666-8666-666666666666"
        _make_fake_codex_db(self.codex_home, tid, self.project)
        dsh_home = self.root / "dsh_home"
        dsh_home.mkdir()
        srv = _FakeSharedAppServer(
            self.codex_home / "app-server-control" / "app-server-control.sock",
            tid,
            self.project,
            initial_status="idle",
        )
        try:
            with mock.patch.object(agy_transport, "resolve_ego_bin", return_value=None), mock.patch.object(
                bridge, "resolve_ego_bin", return_value=None
            ):
                # bootstrap --dry-run (without AGY DB or Ego)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--codex-home",
                            str(self.codex_home),
                            "--agy-home",
                            str(self.agy_home),
                            "--dsh-home",
                            str(dsh_home),
                            "bootstrap",
                            "--project",
                            str(self.project),
                            "--dsh-session",
                            "dsh-root-1",
                            "--group-id",
                            "dsh-demo",
                            "--dry-run",
                        ]
                    )
                self.assertEqual(rc, 0)
                dry = json.loads(buf.getvalue())
                self.assertTrue(dry["dry_run"])
                self.assertEqual(dry["agy_plan"]["action"], "skipped_no_ego")

                # Real bootstrap: binds DSH + Codex cleanly, gracefully skips AGY when absent
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--codex-home",
                            str(self.codex_home),
                            "--agy-home",
                            str(self.agy_home),
                            "--dsh-home",
                            str(dsh_home),
                            "bootstrap",
                            "--project",
                            str(self.project),
                            "--dsh-session",
                            "dsh-root-1",
                            "--dsh-workspace",
                            "ws-dsh",
                            "--group-id",
                            "dsh-demo",
                            "--skip-codex-app-register",
                        ]
                    )
                self.assertEqual(rc, 0)
                boot = json.loads(buf.getvalue())
                self.assertTrue(boot["ok"])
                self.assertEqual(boot["dsh"]["session_id"], "dsh-root-1")
                self.assertEqual(boot["codex"]["thread_id"], tid)
                self.assertTrue(boot["agy"]["skipped"])
                self.assertEqual(boot["agy"]["reason"], "skipped_no_ego")

                # send --from dsh --to codex --wait
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--codex-home",
                            str(self.codex_home),
                            "--agy-home",
                            str(self.agy_home),
                            "--dsh-home",
                            str(dsh_home),
                            "send",
                            "dsh-demo",
                            "--from",
                            "dsh",
                            "--to",
                            "codex",
                            "--hop",
                            "1",
                            "--message",
                            "Check build status",
                            "--wait",
                            "--timeout",
                            "5",
                            "--poll-interval",
                            "0.2",
                        ]
                    )
                self.assertEqual(rc, 0)
                sent = json.loads(buf.getvalue())
                self.assertEqual(sent["wait_result"]["source"], "codex-turn-read")
                self.assertEqual(sent["wait_result"]["reply_text"], "Done from fake Codex!")

                # send --from codex --to dsh falls back to local-inbox when relay unavailable
                with mock.patch.object(
                    bridge,
                    "deliver_to_dsh_native_host",
                    side_effect=dsh_transport.RelayNotAvailableError("plugin not running"),
                ):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = bridge.main(
                            [
                                "--home",
                                str(self.home),
                                "--codex-home",
                                str(self.codex_home),
                                "--agy-home",
                                str(self.agy_home),
                                "--dsh-home",
                                str(dsh_home),
                                "send",
                                "dsh-demo",
                                "--from",
                                "codex",
                                "--to",
                                "dsh",
                                "--hop",
                                "2",
                                "--message",
                                "Reply back to DSH",
                            ]
                        )
                    self.assertEqual(rc, 0)
                    to_dsh = json.loads(buf.getvalue())
                    self.assertEqual(to_dsh["transport"], "local-inbox")
                    self.assertEqual(to_dsh["fallback_from"], "dsh-native-host")

                # takeover --role dsh --dry-run and live rebind
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--dsh-home",
                            str(dsh_home),
                            "takeover",
                            "--role",
                            "dsh",
                            "--group",
                            "dsh-demo",
                            "--new-session",
                            "dsh-root-2",
                            "--dry-run",
                        ]
                    )
                self.assertEqual(rc, 0)
                dry_to = json.loads(buf.getvalue())
                self.assertTrue(dry_to["dry_run"])
                self.assertEqual(dry_to["to_session_id"], "dsh-root-2")

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = bridge.main(
                        [
                            "--home",
                            str(self.home),
                            "--dsh-home",
                            str(dsh_home),
                            "takeover",
                            "--role",
                            "dsh",
                            "--group",
                            "dsh-demo",
                            "--new-session",
                            "dsh-root-2",
                        ]
                    )
                self.assertEqual(rc, 0)
                live_to = json.loads(buf.getvalue())
                self.assertEqual(live_to["group"]["dsh"]["session_id"], "dsh-root-2")
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
