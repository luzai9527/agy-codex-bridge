#!/usr/bin/env python3
"""Antigravity (AGY) local SQLite precheck, inbox transport, and optional Ego Lite Remote Control transport.

Zero-dependency default:
  - Uses local ~/.gemini/antigravity/conversation_summaries.db (read-only) to verify session health
    and detect corrupted/truncated media files.
  - Delivers Codex -> AGY replies/dispatches via local file inbox (~/.local/share/agy-codex-bridge/inbox/)
    and direct `codex_transport.read_codex_turn_reply()` readback without requiring Ego.

Optional Ego Lite enhancement (https://lite.ego.app/):
  - When `ego-browser` is installed and signed into https://antigravity.google.com, Codex can wake
    an idle AGY chat window directly via an isolated `agy-codex:<group>:<role>` TaskSpace.
  - User spaces (ownership === "user") and any non-`agy-codex:` spaces are strictly untouched.
"""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
from typing import Any
from urllib.parse import unquote, urlsplit
import urllib.request
import zlib

from registry import (
    MANAGED_SPACE_PREFIX,
    ROLES,
    bridge_home,
    file_lock,
    space_name_for,
    validate_group_id,
    validate_role,
)

AGY_APP_HOME = Path.home() / ".gemini" / "antigravity"
DSH_LOGIN_BRIDGE_PATH = Path(
    os.environ.get("DSH_LOGIN_BRIDGE_PATH") or (Path.home() / ".dsh" / ".private" / "web-login.json")
)
REMOTE_CONTROL_ORIGIN = "https://antigravity.google.com"
EGO_BIN = "ego-browser"
PRE_SEND_RETRYABLE_ERRORS = frozenset(
    {
        "INSTANCE_CONNECT_TIMEOUT",
        "COMPOSER_NOT_FOUND",
        "NEW_CONV_COMPOSER_NOT_FOUND",
        "TARGET_CONVERSATION_NOT_ACTIVE",
        "CREATE_PROJECT_BUTTON_NOT_FOUND",
    }
)
_UUID_RE = re.compile(
    r'installation_uuid:\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"'
)


def read_agy_instance_id(agy_app_home: Path = AGY_APP_HOME) -> str | None:
    """Read local AGY Remote Control instance ID (`<installation_uuid>-v2`) if present."""
    state_path = agy_app_home / "antigravity_state.pbtxt"
    try:
        text = state_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _UUID_RE.search(text)
    return f"{m.group(1)}-v2" if m else None


def find_agy_project_id_from_config(
    expected_cwd: str | Path,
    *,
    agy_app_home: Path = AGY_APP_HOME,
) -> str | None:
    """Look up an AGY project ID from ~/.gemini/config/projects/*.json matching expected_cwd."""
    projects_dir = agy_app_home.parent / "config" / "projects"
    if not projects_dir.is_dir():
        return None
    try:
        target = str(Path(expected_cwd).resolve())
    except OSError:
        return None
    for cfg_file in sorted(projects_dir.glob("*.json")):
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        pid = data.get("id")
        if not isinstance(pid, str) or not pid.strip():
            continue
        resources = (data.get("projectResources") or {}).get("resources") or []
        if not isinstance(resources, list):
            continue
        for res in resources:
            if not isinstance(res, dict):
                continue
            uri = res.get("folderUri")
            if not isinstance(uri, str) or not uri:
                continue
            parts = urlsplit(uri)
            if parts.scheme != "file":
                continue
            try:
                if str(Path(unquote(parts.path)).resolve()) == target:
                    return pid.strip()
            except OSError:
                continue
    return None


def is_agy_conversation_archived(db: sqlite3.Connection, conversation_id: str) -> bool:
    """Return True if conversations_fts marks the conversation as archived."""
    try:
        row = db.execute(
            "SELECT 1 FROM conversations_fts WHERE conversation_id=? AND archived=1 LIMIT 1",
            (conversation_id,),
        ).fetchone()
        return row is not None
    except sqlite3.OperationalError:
        return False


def _is_corrupted_media_file(path: Path) -> str | None:
    """Return corruption reason string if a media file is empty, truncated, or malformed, else None."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        return f"unreadable: {exc}"
    if not data:
        return "empty file (0 bytes)"
    ext = path.suffix.lower()
    head_l = data[:32].lstrip().lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf") and head_l.startswith(
        (b"<html", b"<!doctype", b"<xml", b"{", b"[")
    ):
        return f"text/HTML/JSON payload saved as {ext} ({len(data)} bytes)"
    if data.startswith(b"\x89PNG\r\n\x1a\n") or ext == ".png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return f"malformed PNG signature ({len(data)} bytes)"
        if len(data) < 33 or data[8:16] != b"\x00\x00\x00\rIHDR":
            return f"malformed PNG header ({len(data)} bytes)"
        pos = 8
        total = len(data)
        while pos + 12 <= total:
            length, ctype = struct.unpack(">I4s", data[pos : pos + 8])
            end = pos + 12 + length
            if end > total:
                return f"truncated PNG chunk {ctype.decode('ascii', 'replace')} at {len(data)} bytes (missing IEND)"
            crc_actual = struct.unpack(">I", data[pos + 8 + length : end])[0]
            if (zlib.crc32(data[pos + 4 : pos + 8 + length]) & 0xFFFFFFFF) != crc_actual:
                return f"corrupted PNG {ctype.decode('ascii', 'replace')} CRC ({len(data)} bytes)"
            if ctype == b"IEND":
                return None
            pos = end
        return f"truncated PNG missing IEND ({len(data)} bytes)"
    if data.startswith(b"\xff\xd8\xff") or ext in (".jpg", ".jpeg"):
        if not data.startswith(b"\xff\xd8\xff"):
            return f"malformed JPEG signature ({len(data)} bytes)"
        if not data.rstrip(b"\x00").endswith(b"\xff\xd9"):
            return f"truncated JPEG missing EOI ({len(data)} bytes)"
        return None
    if (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP") or ext == ".webp":
        if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
            return f"malformed WebP RIFF header ({len(data)} bytes)"
        declared = struct.unpack("<I", data[4:8])[0] + 8
        if len(data) < declared:
            return f"truncated WebP ({len(data)} < {declared} bytes)"
        return None
    if data.startswith((b"GIF87a", b"GIF89a")) or ext == ".gif":
        if not data.startswith((b"GIF87a", b"GIF89a")):
            return f"malformed GIF header ({len(data)} bytes)"
        if not data.rstrip(b"\x00").endswith(b";"):
            return f"truncated GIF missing trailer ({len(data)} bytes)"
        return None
    if data.startswith(b"%PDF-") or ext == ".pdf":
        if b"%PDF-" not in data[:1024]:
            return "missing %PDF- header"
        if b"%%EOF" not in data[-2048:]:
            return f"truncated PDF missing %%EOF ({len(data)} bytes)"
        return None
    return None


def inspect_agy_corrupted_media(
    conversation_id: str,
    *,
    agy_app_home: Path = AGY_APP_HOME,
) -> list[dict[str, Any]]:
    """Return list of corrupted/truncated cached media files in an AGY conversation."""
    media_dir = agy_app_home / "brain" / conversation_id / ".system_generated" / "logs" / "media"
    corrupted: list[dict[str, Any]] = []
    if not media_dir.is_dir():
        return corrupted
    for f in sorted(media_dir.iterdir()):
        if not f.is_file():
            continue
        reason = _is_corrupted_media_file(f)
        if reason:
            corrupted.append({"path": str(f), "bytes": f.stat().st_size, "reason": reason})
    return corrupted


def resolve_ego_bin(ego_bin: str = EGO_BIN) -> str | None:
    if ego_bin != EGO_BIN:
        return ego_bin if Path(ego_bin).exists() or shutil.which(ego_bin) else None
    found = shutil.which(ego_bin)
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "ego-browser",
        Path("/opt/homebrew/bin/ego-browser"),
        Path("/usr/local/bin/ego-browser"),
    ):
        if candidate.exists():
            return str(candidate)
    return None


def assert_managed_space_name(name: str, group_id: str | None = None) -> str:
    if not isinstance(name, str) or not name.startswith(MANAGED_SPACE_PREFIX):
        raise ValueError(
            f"Refusing to manage non-bridge Ego space {name!r} (must start with {MANAGED_SPACE_PREFIX!r})"
        )
    if group_id is not None:
        expected_prefix = f"{MANAGED_SPACE_PREFIX}{validate_group_id(group_id)}:"
        if not name.startswith(expected_prefix):
            raise ValueError(f"Space {name!r} does not belong to group {group_id!r}")
    return name


def space_lock_path(group_id: str, role: str, *, home: Path | None = None) -> Path:
    validate_group_id(group_id)
    validate_role(role)
    return bridge_home(home) / "locks" / f"ego-space-{group_id}-{role}.lock"


def check_agy_local_conversation(
    conversation_id: str,
    *,
    expected_cwd: str | Path | None = None,
    agy_app_home: Path = AGY_APP_HOME,
) -> dict[str, Any]:
    """Read-only check against Antigravity App's local summary DB (never mutates DB)."""
    db_path = agy_app_home / "conversation_summaries.db"
    if not db_path.exists():
        raise RuntimeError(f"Antigravity App summary database not found: {db_path}")
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=1.5)) as db:
        db.execute("PRAGMA query_only=ON")
        row = db.execute(
            "SELECT source, parent_conversation_id, nesting_depth, workspace_uris, killed, project_id, title "
            "FROM conversation_summaries WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        archived = is_agy_conversation_archived(db, conversation_id) if row is not None else False
    if row is None:
        raise RuntimeError(f"AGY desktop conversation not found: {conversation_id}")
    source, parent_id, depth, raw_uris, killed, project_id, title = row
    if killed:
        raise RuntimeError(f"AGY desktop conversation is killed: {conversation_id}")
    workspaces: list[str] = []
    if raw_uris:
        parsed = json.loads(raw_uris)
        for uri in parsed:
            parts = urlsplit(uri)
            if parts.scheme == "file":
                workspaces.append(str(Path(unquote(parts.path)).resolve()))
    cwd_matches = True
    if expected_cwd is not None:
        target = str(Path(expected_cwd).resolve())
        cwd_matches = target in workspaces
    corrupted_media = inspect_agy_corrupted_media(conversation_id, agy_app_home=agy_app_home)
    poisoned = bool(corrupted_media)
    return {
        "ok": bool(not killed and not archived and not poisoned and cwd_matches),
        "conversation_id": conversation_id,
        "project_id": project_id or None,
        "title": title or None,
        "is_root_session": bool(source == "" and not parent_id and depth == 0),
        "workspaces": workspaces,
        "cwd_matches": cwd_matches,
        "killed": bool(killed),
        "archived": bool(archived),
        "poisoned": poisoned,
        "corrupted_media_files": corrupted_media,
    }


def find_agy_project_for_cwd(
    expected_cwd: str | Path,
    *,
    exclude_ids: tuple[str, ...] = (),
    agy_app_home: Path = AGY_APP_HOME,
) -> dict[str, Any] | None:
    """Read-only lookup in AGY config + local summary DB for an existing project matching expected_cwd."""
    target = str(Path(expected_cwd).resolve())
    excluded = {str(x).strip() for x in exclude_ids if x}
    config_project_id = find_agy_project_id_from_config(target, agy_app_home=agy_app_home)
    db_path = agy_app_home / "conversation_summaries.db"
    found_project_id: str | None = config_project_id
    latest_root_conv_id: str | None = None
    latest_root_title: str | None = None
    if db_path.exists():
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=1.5)) as db:
            db.execute("PRAGMA query_only=ON")
            rows = db.execute(
                "SELECT conversation_id, title, project_id, workspace_uris, source, parent_conversation_id, nesting_depth "
                "FROM conversation_summaries WHERE killed=0 ORDER BY last_modified_time DESC"
            ).fetchall()
            for conv_id, title, project_id, raw_uris, source, parent_id, depth in rows:
                if not raw_uris:
                    continue
                try:
                    uris = json.loads(raw_uris)
                except json.JSONDecodeError:
                    continue
                matched = False
                for uri in uris:
                    parts = urlsplit(uri)
                    if parts.scheme == "file":
                        try:
                            if str(Path(unquote(parts.path)).resolve()) == target:
                                matched = True
                                break
                        except OSError:
                            pass
                if matched and project_id:
                    if found_project_id is None:
                        found_project_id = project_id
                    if project_id == found_project_id and latest_root_conv_id is None:
                        is_root = bool(source == "" and not parent_id and depth == 0)
                        if (
                            is_root
                            and conv_id
                            and conv_id not in excluded
                            and not is_agy_conversation_archived(db, conv_id)
                            and not inspect_agy_corrupted_media(conv_id, agy_app_home=agy_app_home)
                        ):
                            latest_root_conv_id = conv_id
                            latest_root_title = title or None
                            break
    if found_project_id is not None:
        return {
            "project_id": found_project_id,
            "latest_conversation_id": latest_root_conv_id,
            "latest_title": latest_root_title,
            "cwd": target,
        }
    return None


def find_latest_agy_conversation_for_cwd(
    expected_cwd: str | Path,
    *,
    exclude_ids: tuple[str, ...] = (),
    agy_app_home: Path = AGY_APP_HOME,
) -> dict[str, Any] | None:
    """Read-only lookup for the newest healthy, non-archived, non-killed root AGY conversation in expected_cwd."""
    db_path = agy_app_home / "conversation_summaries.db"
    if not db_path.exists():
        return None
    target = str(Path(expected_cwd).resolve())
    excluded = {str(x).strip() for x in exclude_ids if x}
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=1.5)) as db:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute(
            "SELECT conversation_id, title, project_id, workspace_uris, source, parent_conversation_id, nesting_depth "
            "FROM conversation_summaries WHERE killed=0 ORDER BY last_modified_time DESC"
        ).fetchall()
        for conv_id, title, project_id, raw_uris, source, parent_id, depth in rows:
            if not conv_id or conv_id in excluded or not raw_uris:
                continue
            is_root = bool(source == "" and not parent_id and depth == 0)
            if not is_root:
                continue
            try:
                uris = json.loads(raw_uris)
            except json.JSONDecodeError:
                continue
            matched = False
            for uri in uris:
                parts = urlsplit(uri)
                if parts.scheme == "file":
                    try:
                        if str(Path(unquote(parts.path)).resolve()) == target:
                            matched = True
                            break
                    except OSError:
                        pass
            if not matched:
                continue
            if is_agy_conversation_archived(db, conv_id):
                continue
            if inspect_agy_corrupted_media(conv_id, agy_app_home=agy_app_home):
                continue
            return {
                "conversation_id": conv_id,
                "project_id": project_id or None,
                "title": title or None,
                "cwd": target,
            }
    return None


def inspect_agy_session_handoff(
    conversation_id: str,
    *,
    agy_app_home: Path = AGY_APP_HOME,
) -> dict[str, Any]:
    """Read-only context summary for safely taking over a previous AGY session."""
    logs_dir = agy_app_home / "brain" / conversation_id / ".system_generated" / "logs"
    transcript_path = logs_dir / "transcript.jsonl"
    transcript_full_path = logs_dir / "transcript_full.jsonl"

    corrupted_media = inspect_agy_corrupted_media(conversation_id, agy_app_home=agy_app_home)

    last_assistant_summary: str | None = None
    last_user_request: str | None = None
    if transcript_path.is_file():
        try:
            lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
            for raw in reversed(lines[-80:]):
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                tp = obj.get("type")
                content = str(obj.get("content") or "").strip()
                if not content:
                    continue
                if last_assistant_summary is None and tp == "PLANNER_RESPONSE":
                    last_assistant_summary = content[:600]
                elif last_user_request is None and tp == "USER_INPUT":
                    last_user_request = content[:400]
                if last_assistant_summary and last_user_request:
                    break
        except OSError:
            pass

    out: dict[str, Any] = {
        "old_conversation_id": conversation_id,
        "transcript_path": str(transcript_path) if transcript_path.is_file() else None,
        "transcript_full_path": str(transcript_full_path) if transcript_full_path.is_file() else None,
        "last_user_request": last_user_request,
        "last_assistant_summary": last_assistant_summary,
        "corrupted_media_files": corrupted_media,
    }
    if corrupted_media:
        out["corrupted_media_warning"] = (
            "旧会话存在截断/损坏图片，严禁使用 read_file 读取上述 media 文件或对应的原始损坏图片，"
            "否则新会话也会触发 HTTP 400 INVALID_MEDIA 死循环。请仅读取 transcript.jsonl 接续进度。"
        )
    return out


def build_list_managed_spaces_script(group_id: str | None = None) -> str:
    prefix = (
        f"{MANAGED_SPACE_PREFIX}{validate_group_id(group_id)}:"
        if group_id is not None
        else MANAGED_SPACE_PREFIX
    )
    return (
        f"const PREFIX = {json.dumps(prefix)};\n"
        "const spaces = await listTaskSpaces();\n"
        "const managed = spaces\n"
        "  .filter((s) => typeof s.name === 'string' && s.name.startsWith(PREFIX))\n"
        "  .map((s) => ({ id: s.id, name: s.name, ownership: s.ownership }));\n"
        "console.log(JSON.stringify({ ok: true, prefix: PREFIX, spaces: managed }));\n"
    )


def build_cleanup_group_spaces_script(group_id: str) -> str:
    prefix = f"{MANAGED_SPACE_PREFIX}{validate_group_id(group_id)}:"
    return (
        f"const PREFIX = {json.dumps(prefix)};\n"
        "const spaces = await listTaskSpaces();\n"
        "const closed = [];\n"
        "const skipped = [];\n"
        "for (const entry of spaces) {\n"
        "  if (typeof entry.name !== 'string' || !entry.name.startsWith(PREFIX)) continue;\n"
        "  if (entry.ownership === 'user') {\n"
        "    skipped.push({ id: entry.id, name: entry.name, reason: 'user-owned' });\n"
        "    continue;\n"
        "  }\n"
        "  const task = entry.ownership === 'agentDelegatedToUser'\n"
        "    ? await takeOverTaskSpace(entry.id)\n"
        "    : await taskSpace(entry.id);\n"
        "  await task.finish({ keep: [] });\n"
        "  closed.push({ id: entry.id, name: entry.name });\n"
        "}\n"
        "console.log(JSON.stringify({ ok: true, prefix: PREFIX, closed, skipped }));\n"
    )


def build_remote_control_send_script(
    *,
    group_id: str,
    sender_role: str,
    space_id: int | None,
    hostname: str,
    conversation_id: str,
    conversation_title: str | None,
    text: str,
    known_instance_id: str | None = None,
    remote_url: str = REMOTE_CONTROL_ORIGIN,
) -> str:
    """Generate an Ego ESM script to deliver a message to AGY Desktop via Remote Control."""
    name = assert_managed_space_name(space_name_for(group_id, sender_role), group_id)
    cfg = {
        "spaceName": name,
        "knownSpaceId": space_id,
        "hostname": hostname,
        "knownInstanceId": known_instance_id,
        "conversationId": conversation_id,
        "conversationTitle": conversation_title,
        "remoteUrl": remote_url.rstrip("/"),
        "text": text,
    }
    return (
        f"const CFG = {json.dumps(cfg, ensure_ascii=False)};\n"
        "function parseRef(line) {\n"
        "  const m = line && line.match(/\\[ref=(\\d+)/);\n"
        "  return m ? '@' + m[1] : null;\n"
        "}\n"
        "async function safeSnapshot(p) {\n"
        "  try {\n"
        "    return { text: String(await p.snapshot({ scope: 'full_page' })), err: null };\n"
        "  } catch (e) {\n"
        "    return { text: '', err: String((e && e.message) || e).slice(0, 200) };\n"
        "  }\n"
        "}\n"
        "function urlMatchesConv(rawUrl, convId) {\n"
        "  try {\n"
        "    const u = new URL(rawUrl);\n"
        "    const p = u.searchParams.get('p') || '';\n"
        "    return p === `c/${convId}` || p.startsWith(`c/${convId}?`) || rawUrl.includes(`/c/${convId}`);\n"
        "  } catch {\n"
        "    return false;\n"
        "  }\n"
        "}\n"
        "const spaces = await listTaskSpaces();\n"
        "let entry = CFG.knownSpaceId !== null\n"
        "  ? spaces.find((s) => s.id === CFG.knownSpaceId && s.name === CFG.spaceName)\n"
        "  : undefined;\n"
        "if (!entry) entry = spaces.find((s) => s.name === CFG.spaceName);\n"
        "if (entry && entry.ownership === 'user') {\n"
        "  throw new Error(`Refusing to touch user-owned space ${entry.id} (${entry.name})`);\n"
        "}\n"
        "const task = !entry\n"
        "  ? await taskSpace(CFG.spaceName)\n"
        "  : entry.ownership === 'agentDelegatedToUser'\n"
        "    ? await takeOverTaskSpace(entry.id)\n"
        "    : await taskSpace(entry.id);\n"
        "const pages = await task.pages();\n"
        "let page = null;\n"
        "for (const p of pages) {\n"
        "  if (String(await p.url()).startsWith(CFG.remoteUrl)) { page = p; break; }\n"
        "}\n"
        "if (!page) page = pages[0] ?? (await task.newPage());\n"
        "let pageUrl = String(await page.url());\n"
        "const directKnownUrl = CFG.knownInstanceId\n"
        "  ? `${CFG.remoteUrl}/r/${CFG.knownInstanceId}?p=${encodeURIComponent('c/' + CFG.conversationId)}`\n"
        "  : null;\n"
        "let targetConvUrl = directKnownUrl;\n"
        "if (!pageUrl.startsWith(CFG.remoteUrl)) {\n"
        "  await page.goto(directKnownUrl || CFG.remoteUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "} else if (!urlMatchesConv(pageUrl, CFG.conversationId)) {\n"
        "  if (/\\/r\\//.test(pageUrl)) {\n"
        "    const u = new URL(pageUrl);\n"
        "    targetConvUrl = `${u.origin}${u.pathname}?p=${encodeURIComponent('c/' + CFG.conversationId)}`;\n"
        "    await page.goto(targetConvUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "  } else if (directKnownUrl) {\n"
        "    await page.goto(directKnownUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "  }\n"
        "}\n"
        "let snap = '';\n"
        "let instanceReloaded = false;\n"
        "const instStart = Date.now();\n"
        "for (let i = 0; i < 25; i++) {\n"
        "  await page.waitForTimeout(1000);\n"
        "  pageUrl = String(await page.url());\n"
        "  const resSnap = await safeSnapshot(page);\n"
        "  snap = resSnap.text;\n"
        "  if (/accounts\\.google\\.com/.test(pageUrl) || /Sign in to continue/i.test(snap)) break;\n"
        "  if (/\\/r\\//.test(pageUrl) && (snap.includes('Message input') || snap.includes('/c/') || snap.includes('Create New Project'))) break;\n"
        "  if (!instanceReloaded && Date.now() - instStart >= 10000 && snap.includes('Connecting to instance')) {\n"
        "    instanceReloaded = true;\n"
        "    await page.goto(targetConvUrl || pageUrl || CFG.remoteUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "  }\n"
        "}\n"
        "pageUrl = String(await page.url());\n"
        "const signedOut = /accounts\\.google\\.com/.test(pageUrl) || /Sign in to continue/i.test(snap);\n"
        "if (signedOut) {\n"
        "  console.log(JSON.stringify({ ok: false, error: 'REMOTE_CONTROL_LOGIN_REQUIRED', spaceId: task.spaceId, pageUrl }));\n"
        "} else {\n"
        "  if (/\\/r\\//.test(pageUrl) && !urlMatchesConv(pageUrl, CFG.conversationId)) {\n"
        "    const u = new URL(pageUrl);\n"
        "    targetConvUrl = `${u.origin}${u.pathname}?p=${encodeURIComponent('c/' + CFG.conversationId)}`;\n"
        "    await page.goto(targetConvUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "    await page.waitForTimeout(1000);\n"
        "  }\n"
        "  const composerWaitCapMs = 24000;\n"
        "  const composerPollMs = 200;\n"
        "  const composerWaitStarted = Date.now();\n"
        "  let verifySnap = '';\n"
        "  let vLines = [];\n"
        "  let boxRef = null;\n"
        "  let composerAttempts = 0;\n"
        "  let snapshotErrors = 0;\n"
        "  let composerReloaded = false;\n"
        "  for (;;) {\n"
        "    composerAttempts += 1;\n"
        "    const sres = await safeSnapshot(page);\n"
        "    if (sres.err) {\n"
        "      snapshotErrors += 1;\n"
        "      verifySnap = `snapshot error: ${sres.err}`;\n"
        "    } else {\n"
        "      verifySnap = sres.text;\n"
        "    }\n"
        "    vLines = verifySnap.split('\\n');\n"
        "    boxRef = parseRef([...vLines].reverse().find((l) => /\"Message input\"\\s*\\[ref=\\d+/.test(l)));\n"
        "    if (boxRef || Date.now() - composerWaitStarted >= composerWaitCapMs) break;\n"
        "    if (!composerReloaded && Date.now() - composerWaitStarted >= 10000 && verifySnap.includes('Connecting to instance')) {\n"
        "      composerReloaded = true;\n"
        "      const curReloadUrl = String(await page.url());\n"
        "      await page.goto(targetConvUrl || curReloadUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "      await page.waitForTimeout(1000);\n"
        "      continue;\n"
        "    }\n"
        "    await page.waitForTimeout(composerPollMs);\n"
        "  }\n"
        "  const composerWaitedMs = Date.now() - composerWaitStarted;\n"
        "  pageUrl = String(await page.url());\n"
        "  const activeHeaderOk = Boolean(CFG.conversationTitle && verifySnap.includes(`button \"Conversation: ${CFG.conversationTitle}\"`));\n"
        "  const activeOk = urlMatchesConv(pageUrl, CFG.conversationId) || activeHeaderOk;\n"
        "  if (!/\\/r\\//.test(pageUrl) || (!boxRef && verifySnap.includes('Connecting to instance'))) {\n"
        "    console.log(JSON.stringify({ ok: false, error: 'INSTANCE_CONNECT_TIMEOUT', spaceId: task.spaceId, pageUrl, waitedMs: composerWaitedMs, attempts: composerAttempts, snapshotErrors, snapshotPreview: verifySnap.slice(-1200) }));\n"
        "  } else if (!activeOk) {\n"
        "    console.log(JSON.stringify({ ok: false, error: 'TARGET_CONVERSATION_NOT_ACTIVE', spaceId: task.spaceId, pageUrl, snapshotPreview: verifySnap.slice(0, 1200) }));\n"
        "  } else if (!boxRef) {\n"
        "    console.log(JSON.stringify({ ok: false, error: 'COMPOSER_NOT_FOUND', spaceId: task.spaceId, pageUrl, waitedMs: composerWaitedMs, attempts: composerAttempts, snapshotErrors, snapshotPreview: verifySnap.slice(-1400) }));\n"
        "  } else {\n"
        "    await page.click(boxRef);\n"
        "    await page.keyboard.insertText(CFG.text);\n"
        "    await page.waitForTimeout(400);\n"
        "    const afterTypeSnap = (await safeSnapshot(page)).text;\n"
        "    const sendLine = afterTypeSnap.split('\\n').find((l) => /button \"Send message\"/i.test(l) && /\\[ref=\\d+/.test(l) && !/disabled/i.test(l));\n"
        "    const sendRef = parseRef(sendLine);\n"
        "    if (sendRef) {\n"
        "      await page.click(sendRef);\n"
        "    } else {\n"
        "      await page.keyboard.press('Enter');\n"
        "    }\n"
        "    await page.waitForTimeout(1000);\n"
        "    console.log(JSON.stringify({ ok: true, transport: 'ego-remote-control-deeplink', spaceId: task.spaceId, spaceName: CFG.spaceName, conversationId: CFG.conversationId, pageUrl: String(await page.url()) }));\n"
        "  }\n"
        "}\n"
    )


def run_ego_script(script: str, *, ego_bin: str = EGO_BIN, timeout: float = 65.0) -> dict[str, Any]:
    resolved_bin = resolve_ego_bin(ego_bin)
    if not resolved_bin:
        raise RuntimeError(
            "ego-browser not installed (optional: get Ego Lite at https://lite.ego.app/ for automatic AGY wakeup, "
            "or omit Ego and use local inbox / wait mode)"
        )
    proc = subprocess.run(
        [resolved_bin, "nodejs"],
        input=script,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    combined_lines = [
        line.strip()
        for stream in (proc.stdout, proc.stderr)
        for line in stream.splitlines()
        if line.strip()
    ]
    parsed = None
    for line in reversed(combined_lines):
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                break
            except json.JSONDecodeError:
                pass
    if proc.returncode != 0:
        raise RuntimeError(
            f"ego-browser exited with code {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    if parsed is None:
        sample = (proc.stdout.strip() or proc.stderr.strip())[:400]
        raise RuntimeError(f"ego-browser returned no JSON result: {sample}")
    return parsed


def send_via_ego_remote_control(
    *,
    group_id: str,
    sender_role: str,
    space_id: int | None,
    hostname: str,
    conversation_id: str,
    conversation_title: str | None,
    text: str,
    dry_run: bool = False,
    home: Path | None = None,
    agy_app_home: Path = AGY_APP_HOME,
    ego_bin: str = EGO_BIN,
) -> dict[str, Any]:
    known_instance_id = read_agy_instance_id(agy_app_home)
    script = build_remote_control_send_script(
        group_id=group_id,
        sender_role=sender_role,
        space_id=space_id,
        hostname=hostname,
        conversation_id=conversation_id,
        conversation_title=conversation_title,
        text=text,
        known_instance_id=known_instance_id,
    )
    space_name = space_name_for(group_id, sender_role)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "transport": "ego-remote-control",
            "space_name": space_name,
            "conversation_id": conversation_id,
            "known_instance_id": known_instance_id,
            "script_length": len(script),
        }
    with file_lock(space_lock_path(group_id, sender_role, home=home)):
        last_result: dict[str, Any] = {}
        for attempt in range(2):
            result = run_ego_script(script, ego_bin=ego_bin, timeout=75.0)
            if result.get("ok"):
                return result
            last_result = result
            if attempt == 0 and result.get("error") in PRE_SEND_RETRYABLE_ERRORS:
                continue
            break
        raise RuntimeError(
            f"Ego AGY send failed ({last_result.get('error')}): {json.dumps(last_result, ensure_ascii=False)}"
        )


def build_remote_control_bootstrap_script(
    *,
    group_id: str,
    sender_role: str,
    space_id: int | None,
    project_path: str,
    project_name: str,
    known_project_id: str | None,
    bootstrap_prompt: str,
    known_instance_id: str | None = None,
    remote_url: str = REMOTE_CONTROL_ORIGIN,
) -> str:
    """Generate an Ego ESM script to ensure an AGY Project exists and create a new AGY Conversation."""
    name = assert_managed_space_name(space_name_for(group_id, sender_role), group_id)
    cfg = {
        "spaceName": name,
        "knownSpaceId": space_id,
        "projectPath": str(Path(project_path).resolve()),
        "projectName": project_name,
        "knownProjectId": known_project_id,
        "knownInstanceId": known_instance_id,
        "remoteUrl": remote_url.rstrip("/"),
        "bootstrapPrompt": bootstrap_prompt,
    }
    return (
        f"const CFG = {json.dumps(cfg, ensure_ascii=False)};\n"
        "function parseRef(line) {\n"
        "  const m = line && line.match(/\\[ref=(\\d+)/);\n"
        "  return m ? '@' + m[1] : null;\n"
        "}\n"
        "async function safeSnapshot(p) {\n"
        "  try {\n"
        "    return { text: String(await p.snapshot({ scope: 'full_page' })), err: null };\n"
        "  } catch (e) {\n"
        "    return { text: '', err: String((e && e.message) || e).slice(0, 200) };\n"
        "  }\n"
        "}\n"
        "function findButtonRefByChildText(lines, textNeedle, startIdx = 0) {\n"
        "  for (let i = startIdx; i < lines.length; i++) {\n"
        "    if (lines[i].includes(`text \"${textNeedle}\"`)) {\n"
        "      for (let j = i; j >= Math.max(startIdx, i - 4); j--) {\n"
        "        const m = lines[j].match(/button\\b.*\\[ref=(\\d+)/);\n"
        "        if (m && !/disabled/i.test(lines[j])) return '@' + m[1];\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "  return null;\n"
        "}\n"
        "function extractProjectIds(snapText) {\n"
        "  const ids = [];\n"
        "  for (const m of snapText.matchAll(/\\?project=([0-9a-f-]{36})/gi)) {\n"
        "    if (!ids.includes(m[1])) ids.push(m[1]);\n"
        "  }\n"
        "  return ids;\n"
        "}\n"
        "function extractConvIdFromUrl(rawUrl) {\n"
        "  try {\n"
        "    const u = new URL(rawUrl);\n"
        "    const p = u.searchParams.get('p') || '';\n"
        "    const m = p.match(/^c\\/([0-9a-f-]{36})/i) || rawUrl.match(/\\/c\\/([0-9a-f-]{36})/i);\n"
        "    return m ? m[1] : null;\n"
        "  } catch {\n"
        "    return null;\n"
        "  }\n"
        "}\n"
        "function extractProjectIdFromUrl(rawUrl) {\n"
        "  try {\n"
        "    const u = new URL(rawUrl);\n"
        "    const p = u.searchParams.get('p') || '';\n"
        "    const m = p.match(/[?&]project=([0-9a-f-]{36})/i) || rawUrl.match(/[?&]project=([0-9a-f-]{36})/i);\n"
        "    return m ? m[1] : null;\n"
        "  } catch {\n"
        "    return null;\n"
        "  }\n"
        "}\n"
        "const spaces = await listTaskSpaces();\n"
        "let entry = CFG.knownSpaceId !== null\n"
        "  ? spaces.find((s) => s.id === CFG.knownSpaceId && s.name === CFG.spaceName)\n"
        "  : undefined;\n"
        "if (!entry) entry = spaces.find((s) => s.name === CFG.spaceName);\n"
        "if (entry && entry.ownership === 'user') {\n"
        "  throw new Error(`Refusing to touch user-owned space ${entry.id} (${entry.name})`);\n"
        "}\n"
        "const task = !entry\n"
        "  ? await taskSpace(CFG.spaceName)\n"
        "  : entry.ownership === 'agentDelegatedToUser'\n"
        "    ? await takeOverTaskSpace(entry.id)\n"
        "    : await taskSpace(entry.id);\n"
        "const pages = await task.pages();\n"
        "let page = null;\n"
        "for (const p of pages) {\n"
        "  if (String(await p.url()).startsWith(CFG.remoteUrl)) { page = p; break; }\n"
        "}\n"
        "if (!page) page = pages[0] ?? (await task.newPage());\n"
        "const targetRootUrl = (CFG.knownInstanceId && CFG.knownProjectId)\n"
        "  ? `${CFG.remoteUrl}/r/${CFG.knownInstanceId}?p=${encodeURIComponent('?project=' + CFG.knownProjectId)}`\n"
        "  : CFG.knownInstanceId\n"
        "    ? `${CFG.remoteUrl}/r/${CFG.knownInstanceId}`\n"
        "    : CFG.remoteUrl;\n"
        "const curStartUrl = String(await page.url());\n"
        "if (!curStartUrl.startsWith(CFG.remoteUrl) || (CFG.knownInstanceId && CFG.knownProjectId && extractProjectIdFromUrl(curStartUrl) !== CFG.knownProjectId) || extractConvIdFromUrl(curStartUrl)) {\n"
        "  await page.goto(targetRootUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "}\n"
        "let snap = '';\n"
        "let lastSnapErr = null;\n"
        "let instReloaded = false;\n"
        "const instStart = Date.now();\n"
        "for (let i = 0; i < 25; i++) {\n"
        "  await page.waitForTimeout(1000);\n"
        "  const cur = String(await page.url());\n"
        "  const sres = await safeSnapshot(page);\n"
        "  snap = sres.text;\n"
        "  lastSnapErr = sres.err;\n"
        "  if (/accounts\\.google\\.com/.test(cur) || /Sign in to continue/i.test(snap)) break;\n"
        "  if (/\\/r\\//.test(cur) && (snap.includes('Create New Project') || snap.includes('New Conversation') || snap.includes('\"Message input\"'))) break;\n"
        "  if (!instReloaded && Date.now() - instStart >= 10000 && (snap.includes('Connecting to instance') || !snap.includes('New Conversation'))) {\n"
        "    instReloaded = true;\n"
        "    await page.goto(targetRootUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "  }\n"
        "}\n"
        "let pageUrl = String(await page.url());\n"
        "if (/accounts\\.google\\.com/.test(pageUrl) || /Sign in to continue/i.test(snap)) {\n"
        "  console.log(JSON.stringify({ ok: false, error: 'REMOTE_CONTROL_LOGIN_REQUIRED', spaceId: task.spaceId, pageUrl }));\n"
        "} else if (!/\\/r\\//.test(pageUrl) || (!snap.includes('Create New Project') && !snap.includes('New Conversation') && !snap.includes('\"Message input\"'))) {\n"
        "  console.log(JSON.stringify({ ok: false, error: 'INSTANCE_CONNECT_TIMEOUT', spaceId: task.spaceId, pageUrl, lastSnapErr, snapshotPreview: snap.slice(-1200) }));\n"
        "} else {\n"
        "  const uBase = new URL(pageUrl);\n"
        "  const instanceRoot = `${uBase.origin}${uBase.pathname}`;\n"
        "  if (snap.includes('dialog \"Project already exists\"') || snap.includes('dialog \"Create Project\"')) {\n"
        "    const sLines0 = snap.split('\\n');\n"
        "    const dOpenIdx = sLines0.findIndex((l) => l.includes('dialog \"Project already exists\"') || l.includes('dialog \"Create Project\"'));\n"
        "    const closeLine = dOpenIdx >= 0 ? sLines0.slice(dOpenIdx, dOpenIdx + 12).find((l) => l.includes('button \"Close\"') && /\\[ref=\\d+/.test(l)) : null;\n"
        "    const closeRef = parseRef(closeLine);\n"
        "    if (closeRef) await page.click(closeRef);\n"
        "    else await page.keyboard.press('Escape');\n"
        "    await page.waitForTimeout(700);\n"
        "    snap = (await safeSnapshot(page)).text;\n"
        "  }\n"
        "  let projectId = null;\n"
        "  let createdProject = false;\n"
        "  const existingIds = extractProjectIds(snap);\n"
        "  if (CFG.knownProjectId) {\n"
        "    projectId = CFG.knownProjectId;\n"
        "  }\n"
        "  if (!projectId) {\n"
        "    const createBtnLine = snap.split('\\n').find((l) => l.includes('button \"Create New Project\"') && /\\[ref=\\d+/.test(l));\n"
        "    const createBtnRef = parseRef(createBtnLine);\n"
        "    if (!createBtnRef) {\n"
        "      console.log(JSON.stringify({ ok: false, error: 'CREATE_PROJECT_BUTTON_NOT_FOUND', spaceId: task.spaceId, pageUrl, snapshotPreview: snap.slice(0, 1200) }));\n"
        "    } else {\n"
        "      await page.click(createBtnRef);\n"
        "      await page.waitForTimeout(800);\n"
        "      const sModal = (await safeSnapshot(page)).text.split('\\n');\n"
        "      const dIdx = Math.max(0, sModal.findIndex((l) => l.includes('dialog \"Create Project\"')));\n"
        "      const afRef = findButtonRefByChildText(sModal, 'Add Folder', dIdx);\n"
        "      if (!afRef) {\n"
        "        await page.keyboard.press('Escape');\n"
        "        console.log(JSON.stringify({ ok: false, error: 'ADD_FOLDER_BUTTON_NOT_FOUND', spaceId: task.spaceId, dialogPreview: sModal.slice(dIdx).join('\\n').slice(0, 1200) }));\n"
        "      } else {\n"
        "        await page.click(afRef);\n"
        "        await page.waitForTimeout(900);\n"
        "        const sPicker = (await safeSnapshot(page)).text.split('\\n');\n"
        "        const pathInputLine = sPicker.find((l) => l.includes('Type absolute path or navigate folders') && /\\[ref=\\d+/.test(l));\n"
        "        const pathInputRef = parseRef(pathInputLine);\n"
        "        const okRef = findButtonRefByChildText(sPicker, 'OK', Math.max(0, sPicker.findIndex((l) => l.includes('Type absolute path'))));\n"
        "        if (!pathInputRef || !okRef) {\n"
        "          await page.keyboard.press('Escape');\n"
        "          console.log(JSON.stringify({ ok: false, error: 'PATH_PICKER_CONTROLS_NOT_FOUND', spaceId: task.spaceId, pathInputRef, okRef }));\n"
        "        } else {\n"
        "          await page.fill(pathInputRef, CFG.projectPath);\n"
        "          await page.waitForTimeout(500);\n"
        "          await page.click(okRef);\n"
        "          let usedExisting = false;\n"
        "          let clickedCreateConfirm = false;\n"
        "          for (let i = 0; i < 15; i++) {\n"
        "            await page.waitForTimeout(1000);\n"
        "            pageUrl = String(await page.url());\n"
        "            snap = (await safeSnapshot(page)).text;\n"
        "            const linesNow = snap.split('\\n');\n"
        "            const existIdx = linesNow.findIndex((l) => l.includes('dialog \"Project already exists\"'));\n"
        "            if (existIdx >= 0 && !usedExisting) {\n"
        "              const useExistingRef = findButtonRefByChildText(linesNow, 'Use Existing', existIdx);\n"
        "              if (useExistingRef) {\n"
        "                await page.click(useExistingRef);\n"
        "                usedExisting = true;\n"
        "                continue;\n"
        "              }\n"
        "            }\n"
        "            const d2Idx = linesNow.findIndex((l) => l.includes('dialog \"Create Project\"'));\n"
        "            if (d2Idx >= 0 && !clickedCreateConfirm) {\n"
        "              let confirmRef = null;\n"
        "              for (const label of ['Create Project', 'Create', 'Continue', 'Next', 'Done', 'Save']) {\n"
        "                confirmRef = findButtonRefByChildText(linesNow, label, d2Idx);\n"
        "                if (confirmRef) break;\n"
        "              }\n"
        "              if (confirmRef) {\n"
        "                await page.click(confirmRef);\n"
        "                clickedCreateConfirm = true;\n"
        "                continue;\n"
        "              }\n"
        "            }\n"
        "            const fromUrl = extractProjectIdFromUrl(pageUrl);\n"
        "            const nowIds = extractProjectIds(snap);\n"
        "            const added = nowIds.find((id) => !existingIds.includes(id));\n"
        "            const noModal = existIdx < 0 && d2Idx < 0;\n"
        "            if (usedExisting && fromUrl && noModal) { projectId = fromUrl; createdProject = false; break; }\n"
        "            if (added && !usedExisting && noModal) { projectId = added; createdProject = true; break; }\n"
        "            if (fromUrl && !existingIds.includes(fromUrl) && noModal) { projectId = fromUrl; createdProject = !usedExisting; break; }\n"
        "            if (fromUrl && noModal) { projectId = fromUrl; createdProject = false; break; }\n"
        "          }\n"
        "          if (!projectId) {\n"
        "            console.log(JSON.stringify({ ok: false, error: 'PROJECT_CREATE_NOT_CONFIRMED', spaceId: task.spaceId, pageUrl, snapshotPreview: snap.slice(-1400) }));\n"
        "          }\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "  if (projectId) {\n"
        "    const newConvUrl = `${instanceRoot}?p=${encodeURIComponent('?project=' + projectId)}`;\n"
        "    let readySnap = snap;\n"
        "    const alreadyAtProjectComposer = extractProjectIdFromUrl(pageUrl) === projectId && !extractConvIdFromUrl(pageUrl) && readySnap.includes('\"Message input\"');\n"
        "    if (!alreadyAtProjectComposer) {\n"
        "      await page.goto(newConvUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "      readySnap = '';\n"
        "      let convReloaded = false;\n"
        "      const convStart = Date.now();\n"
        "      for (let i = 0; i < 24; i++) {\n"
        "        await page.waitForTimeout(1000);\n"
        "        const sres = await safeSnapshot(page);\n"
        "        readySnap = sres.text;\n"
        "        if (readySnap.includes('\"Message input\"')) break;\n"
        "        if (!convReloaded && Date.now() - convStart >= 10000 && readySnap.includes('Connecting to instance')) {\n"
        "          convReloaded = true;\n"
        "          await page.goto(newConvUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "        }\n"
        "      }\n"
        "    }\n"
        "    const rLines = readySnap.split('\\n');\n"
        "    const boxLine = [...rLines].reverse().find((l) => /\"Message input\"\\s*\\[ref=\\d+/.test(l));\n"
        "    const boxRef = parseRef(boxLine);\n"
        "    if (!boxRef) {\n"
        "      console.log(JSON.stringify({ ok: false, error: 'NEW_CONV_COMPOSER_NOT_FOUND', spaceId: task.spaceId, projectId, pageUrl: await page.url(), snapshotPreview: readySnap.slice(-1200) }));\n"
        "    } else {\n"
        "      await page.click(boxRef);\n"
        "      await page.keyboard.insertText(CFG.bootstrapPrompt);\n"
        "      await page.waitForTimeout(400);\n"
        "      const afterType = (await safeSnapshot(page)).text;\n"
        "      const sendLine = afterType.split('\\n').find((l) => /button \"Send message\"/i.test(l) && /\\[ref=\\d+/.test(l) && !/disabled/i.test(l));\n"
        "      const sendRef = parseRef(sendLine);\n"
        "      if (sendRef) await page.click(sendRef);\n"
        "      else await page.keyboard.press('Enter');\n"
        "      let convId = null;\n"
        "      let finalUrl = String(await page.url());\n"
        "      let convTitle = null;\n"
        "      for (let i = 0; i < 20; i++) {\n"
        "        await page.waitForTimeout(1000);\n"
        "        finalUrl = String(await page.url());\n"
        "        convId = extractConvIdFromUrl(finalUrl);\n"
        "        if (convId) {\n"
        "          const doneSnap = (await safeSnapshot(page)).text;\n"
        "          const mTitle = doneSnap.match(/button \"Conversation: ([^\"]+)\"/);\n"
        "          if (mTitle) convTitle = mTitle[1];\n"
        "          break;\n"
        "        }\n"
        "      }\n"
        "      if (!convId) {\n"
        "        console.log(JSON.stringify({ ok: false, error: 'NEW_CONV_ID_NOT_OBSERVED', spaceId: task.spaceId, projectId, finalUrl }));\n"
        "      } else {\n"
        "        console.log(JSON.stringify({ ok: true, transport: 'ego-remote-control-bootstrap', spaceId: task.spaceId, spaceName: CFG.spaceName, projectId, conversationId: convId, conversationTitle: convTitle, createdProject, createdConversation: true, pageUrl: finalUrl }));\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "}\n"
    )


def _create_agy_conversation_via_ls_env(
    *,
    project_id: str,
    title: str | None = None,
    bootstrap_prompt: str,
) -> dict[str, Any] | None:
    """Create a conversation via documented ConversationService only when env vars are provided."""
    ls_addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not ls_addr or not csrf or not project_id:
        return None
    url = f"http://{ls_addr}/product.v1.ConversationService/CreateConversation"
    clean_title = " ".join(title.strip().split()) if isinstance(title, str) and title.strip() else None
    payload: dict[str, Any] = {
        "projectId": project_id,
        "prompt": [{"text": bootstrap_prompt}],
    }
    if clean_title:
        payload["title"] = clean_title
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        conv = data.get("conversation") or {}
        conv_id = conv.get("id")
        if isinstance(conv_id, str) and conv_id.strip():
            return {
                "ok": True,
                "transport": "agy-conversation-service",
                "projectId": project_id,
                "conversationId": conv_id.strip(),
                "conversationTitle": (conv.get("annotations") or {}).get("title") or clean_title,
                "createdProject": False,
                "createdConversation": True,
            }
    except Exception:
        return None
    return None


def update_agy_conversation_title_via_ls_env(
    *,
    conversation_id: str,
    title: str,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Update an AGY conversation's annotations.title via ConversationService/UpdateConversation."""
    cleaned_id = (conversation_id or "").strip()
    cleaned_title = " ".join((title or "").strip().split())
    if not cleaned_id:
        raise ValueError("conversation_id must not be empty")
    if not cleaned_title:
        raise ValueError("title must not be empty")
    ls_addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not ls_addr or not csrf:
        return {
            "ok": False,
            "skipped": True,
            "reason": "missing_ls_env",
            "conversationId": cleaned_id,
        }
    url = f"http://{ls_addr}/product.v1.ConversationService/UpdateConversation"
    payload = {
        "conversationId": cleaned_id,
        "annotations": {"title": cleaned_title},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    conv = data.get("conversation") if isinstance(data, dict) else None
    updated_title = (
        ((conv or {}).get("annotations") or {}).get("title")
        if isinstance(conv, dict)
        else None
    ) or cleaned_title
    return {
        "ok": True,
        "transport": "agy-conversation-service",
        "conversationId": cleaned_id,
        "title": updated_title,
    }


def bootstrap_agy_conversation(
    *,
    group_id: str,
    sender_role: str = "codex",
    space_id: int | None = None,
    project_path: str | Path,
    project_name: str,
    session_title: str | None = None,
    bootstrap_prompt: str,
    reuse_existing: bool = False,
    exclude_ids: tuple[str, ...] = (),
    dry_run: bool = False,
    home: Path | None = None,
    agy_app_home: Path = AGY_APP_HOME,
    ego_bin: str = EGO_BIN,
) -> dict[str, Any]:
    canonical = str(Path(project_path).resolve(strict=True))
    existing = find_agy_project_for_cwd(
        canonical,
        exclude_ids=exclude_ids,
        agy_app_home=agy_app_home,
    )
    if reuse_existing and existing and existing.get("latest_conversation_id"):
        return {
            "ok": True,
            "transport": "agy-local-db-reuse",
            "projectId": existing["project_id"],
            "conversationId": existing["latest_conversation_id"],
            "conversationTitle": existing.get("latest_title"),
            "createdProject": False,
            "createdConversation": False,
            "reused": True,
        }
    known_project_id = existing["project_id"] if existing else None
    known_instance_id = read_agy_instance_id(agy_app_home)
    if known_project_id and not dry_run:
        ls_created = _create_agy_conversation_via_ls_env(
            project_id=known_project_id,
            title=session_title,
            bootstrap_prompt=bootstrap_prompt,
        )
        if ls_created is not None:
            return ls_created
    script = build_remote_control_bootstrap_script(
        group_id=group_id,
        sender_role=sender_role,
        space_id=space_id,
        project_path=canonical,
        project_name=project_name,
        known_project_id=known_project_id,
        known_instance_id=known_instance_id,
        bootstrap_prompt=bootstrap_prompt,
    )
    space_name = space_name_for(group_id, sender_role)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "transport": "ego-remote-control-bootstrap",
            "space_name": space_name,
            "project_path": canonical,
            "known_project_id": known_project_id,
            "known_instance_id": known_instance_id,
            "script_length": len(script),
        }
    with file_lock(space_lock_path(group_id, sender_role, home=home)):
        last_result: dict[str, Any] = {}
        for attempt in range(2):
            result = run_ego_script(script, ego_bin=ego_bin, timeout=120.0)
            if result.get("ok"):
                return result
            last_result = result
            if attempt == 0 and result.get("error") in PRE_SEND_RETRYABLE_ERRORS:
                continue
            break
        raise RuntimeError(
            f"Ego AGY bootstrap failed ({last_result.get('error')}): {json.dumps(last_result, ensure_ascii=False)}"
        )


def list_managed_ego_spaces(
    group_id: str | None = None,
    *,
    ego_bin: str = EGO_BIN,
) -> dict[str, Any]:
    return run_ego_script(build_list_managed_spaces_script(group_id), ego_bin=ego_bin)


def cleanup_group_ego_spaces(
    group_id: str,
    *,
    dry_run: bool = False,
    ego_bin: str = EGO_BIN,
) -> dict[str, Any]:
    script = build_cleanup_group_spaces_script(group_id)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "group_id": group_id,
            "target_spaces": [space_name_for(group_id, r) for r in ROLES],
        }
    return run_ego_script(script, ego_bin=ego_bin)


def build_dsh_native_frontend_send_script(
    *,
    group_id: str,
    sender_role: str,
    space_id: int | None,
    session_id: str,
    text: str,
    host_url: str = "http://127.0.0.1:19387",
    login_bridge_path: Path = DSH_LOGIN_BRIDGE_PATH,
) -> str:
    """Optional Ego ESM script to deliver directly via DSH Desktop's native Web frontend."""
    parsed = urlsplit(host_url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError(f"DSH native frontend must be local loopback HTTP, got {host_url!r}")
    name = assert_managed_space_name(space_name_for(group_id, sender_role), group_id)
    cfg = {
        "spaceName": name,
        "knownSpaceId": space_id,
        "hostOrigin": host_url.rstrip("/"),
        "sessionId": session_id,
        "loginBridgePath": str(login_bridge_path),
        "text": text,
    }
    return (
        "const { readFileSync } = await import('node:fs');\n"
        f"const CFG = {json.dumps(cfg, ensure_ascii=False)};\n"
        "const spaces = await listTaskSpaces();\n"
        "let entry = CFG.knownSpaceId !== null\n"
        "  ? spaces.find((s) => s.id === CFG.knownSpaceId && s.name === CFG.spaceName)\n"
        "  : undefined;\n"
        "if (!entry) entry = spaces.find((s) => s.name === CFG.spaceName);\n"
        "if (entry && entry.ownership === 'user') {\n"
        "  throw new Error(`Refusing to touch user-owned space ${entry.id} (${entry.name})`);\n"
        "}\n"
        "const task = !entry\n"
        "  ? await taskSpace(CFG.spaceName)\n"
        "  : entry.ownership === 'agentDelegatedToUser'\n"
        "    ? await takeOverTaskSpace(entry.id)\n"
        "    : await taskSpace(entry.id);\n"
        "const pages = await task.pages();\n"
        "let page = null;\n"
        "for (const p of pages) {\n"
        "  if (String(await p.url()).startsWith(CFG.hostOrigin)) { page = p; break; }\n"
        "}\n"
        "if (!page) page = pages[0] ?? (await task.newPage());\n"
        "const targetUrl = `${CFG.hostOrigin}/?session=${encodeURIComponent(CFG.sessionId)}`;\n"
        "const currentUrl = String(await page.url());\n"
        "const authenticate = async () => {\n"
        "  const bridge = JSON.parse(readFileSync(CFG.loginBridgePath, 'utf8'));\n"
        "  await page.goto(bridge.authenticatedUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "  await page.waitForTimeout(1500);\n"
        "};\n"
        "if (!currentUrl.startsWith(CFG.hostOrigin)) {\n"
        "  await authenticate();\n"
        "}\n"
        "await page.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "await page.waitForTimeout(2000);\n"
        "const needsReauth = await page.evaluate(() => /dsh web authentication required/i.test(document.body?.innerText || ''));\n"
        "if (needsReauth) {\n"
        "  await authenticate();\n"
        "  await page.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });\n"
        "  await page.waitForTimeout(2500);\n"
        "}\n"
        "const check = await page.evaluate((sid) => {\n"
        "  const u = new URL(window.location.href);\n"
        "  const okSession = u.searchParams.get('session') === sid;\n"
        "  const box = document.querySelector('div[role=\"textbox\"][contenteditable=\"true\"], div[role=\"textbox\"]');\n"
        "  if (okSession && box) box.focus();\n"
        "  return { okSession, hasBox: Boolean(box), title: document.title, cleanUrl: `${u.origin}${u.pathname}?session=${encodeURIComponent(u.searchParams.get('session') || '')}` };\n"
        "}, CFG.sessionId);\n"
        "if (!check.okSession || !check.hasBox) {\n"
        "  console.log(JSON.stringify({ ok: false, error: 'DSH_TARGET_SESSION_NOT_READY', spaceId: task.spaceId, check }));\n"
        "} else {\n"
        "  await page.keyboard.insertText(CFG.text);\n"
        "  await page.waitForTimeout(300);\n"
        "  const clicked = await page.evaluate(() => {\n"
        "    const btn = document.querySelector('button[aria-label=\"发送消息\"]');\n"
        "    if (!btn || btn.disabled) return false;\n"
        "    btn.click();\n"
        "    return true;\n"
        "  });\n"
        "  if (!clicked) await page.keyboard.press('Enter');\n"
        "  await page.waitForTimeout(800);\n"
        "  console.log(JSON.stringify({ ok: true, transport: 'ego-dsh-native-frontend', spaceId: task.spaceId, spaceName: CFG.spaceName, sessionId: CFG.sessionId, title: check.title, cleanUrl: check.cleanUrl }));\n"
        "}\n"
    )


def send_via_ego_dsh_frontend(
    *,
    group_id: str,
    sender_role: str,
    space_id: int | None,
    session_id: str,
    text: str,
    host_url: str = "http://127.0.0.1:19387",
    dry_run: bool = False,
    home: Path | None = None,
    ego_bin: str = EGO_BIN,
    login_bridge_path: Path = DSH_LOGIN_BRIDGE_PATH,
) -> dict[str, Any]:
    script = build_dsh_native_frontend_send_script(
        group_id=group_id,
        sender_role=sender_role,
        space_id=space_id,
        session_id=session_id,
        text=text,
        host_url=host_url,
        login_bridge_path=login_bridge_path,
    )
    space_name = space_name_for(group_id, sender_role)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "transport": "ego-dsh-native-frontend",
            "space_name": space_name,
            "session_id": session_id,
            "host_url": host_url.rstrip("/"),
            "script_length": len(script),
        }
    with file_lock(space_lock_path(group_id, sender_role, home=home)):
        result = run_ego_script(script, ego_bin=ego_bin)
        if not result.get("ok"):
            raise RuntimeError(f"Ego DSH send failed ({result.get('error')}): {json.dumps(result, ensure_ascii=False)}")
        return result
