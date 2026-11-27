#!/usr/bin/env python3
"""Unified CLI for AGY <-> Codex <-> DSH Desktop Frontend Bridge."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
from typing import Any

from agy_transport import (
    AGY_APP_HOME,
    bootstrap_agy_conversation,
    check_agy_local_conversation,
    cleanup_group_ego_spaces,
    find_latest_agy_conversation_for_cwd,
    inspect_agy_session_handoff,
    list_managed_ego_spaces,
    read_agy_instance_id,
    resolve_ego_bin,
    send_via_ego_dsh_frontend,
    send_via_ego_remote_control,
    update_agy_conversation_title_via_ls_env,
)
from codex_bridge_hook import BRIDGE_SCRIPT
from codex_transport import (
    CODEX_DIRECTORY,
    bootstrap_codex_thread,
    check_codex_target,
    list_codex_threads,
    read_codex_turn_reply,
    set_codex_thread_title,
    steer_codex_thread,
)
from dsh_transport import (
    DEFAULT_DSH_LOGIN_BRIDGE_PATH,
    RelayNotAvailableError,
    check_dsh_native_host_health,
    deliver_to_dsh_native_host,
)
from install_codex_hook import inspect_codex_hooks
from registry import (
    DEFAULT_AGY_HOSTNAME,
    DEFAULT_DSH_HOST_URL,
    DEFAULT_MAX_AUTO_HOPS,
    ROLES,
    append_inbox_message,
    canonical_project_path,
    check_and_record_dispatch,
    derive_group_id,
    find_group_by_agy_conversation,
    find_group_by_codex_thread,
    find_group_by_dsh_session,
    format_handoff_envelope,
    get_group,
    init_group,
    is_placeholder_title,
    list_groups,
    list_inbox_messages,
    resolve_envelope_mode,
    update_group,
    utc_now_iso,
)

DEFAULT_DSH_HOME = Path.home() / ".dsh"


def _emit(payload: dict[str, Any], *, code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _compact_group_view(rec: dict[str, Any], *, dedupe_tail: int | None = 0) -> dict[str, Any]:
    out = dict(rec)
    dedupe = list(rec.get("dedupe") or [])
    out["dedupe_count"] = len(dedupe)
    if dedupe_tail is None:
        out["dedupe"] = dedupe
    elif dedupe_tail <= 0:
        out.pop("dedupe", None)
    else:
        out["dedupe"] = dedupe[-dedupe_tail:]
    return out


def _session_id_for_role(rec: dict[str, Any], role: str) -> str | None:
    if role == "dsh":
        return (rec.get("dsh") or {}).get("session_id")
    if role == "codex":
        return (rec.get("codex") or {}).get("thread_id")
    if role == "agy":
        return (rec.get("agy") or {}).get("conversation_id")
    raise ValueError(f"Unknown role: {role!r}")


def _active_bound_session_ids(
    role: str,
    *,
    exclude_group_id: str | None = None,
    home: str | None = None,
) -> tuple[str, ...]:
    ids: list[str] = []
    for g in list_groups(include_archived=False, home=home):
        if g.get("status") != "active":
            continue
        if exclude_group_id and g.get("group_id") == exclude_group_id:
            continue
        sid = _session_id_for_role(g, role)
        if isinstance(sid, str) and sid.strip() and sid.strip() not in ids:
            ids.append(sid.strip())
    return tuple(ids)


def _dsh_login_bridge_path(dsh_home: str | Path) -> Path:
    dsh_path = Path(dsh_home).expanduser()
    if dsh_path != DEFAULT_DSH_HOME:
        return dsh_path / ".private" / "web-login.json"
    env = os.environ.get("DSH_LOGIN_BRIDGE_PATH", "").strip()
    if env:
        return Path(env).expanduser()
    return DEFAULT_DSH_LOGIN_BRIDGE_PATH


def _resolve_dsh_session_lineage(session_id: str, dsh_home: str | Path | None = None) -> list[str]:
    """Return [session_id, parent_session_id, ...] by reading local DSH session headers when zstd exists."""
    sid = (session_id or "").strip()
    if not sid:
        return []
    lineage = [sid]
    sessions_root = Path(dsh_home or DEFAULT_DSH_HOME).expanduser() / "sessions"
    if not sessions_root.is_dir() or not shutil.which("zstd"):
        return lineage
    seen = {sid}
    current = sid
    for _ in range(8):
        matches = list(sessions_root.glob(f"*/{current}/session.v4.jsonl.zstd"))
        if not matches:
            break
        try:
            proc = subprocess.run(
                ["zstd", "-dc", str(matches[0])],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            first_line = (proc.stdout or "").splitlines()[0] if proc.stdout else ""
            header = json.loads(first_line) if first_line else {}
        except Exception:
            break
        parent = str(header.get("parentSession") or "").strip()
        if not parent or parent in seen:
            break
        seen.add(parent)
        lineage.append(parent)
        current = parent
    return lineage


def _resolve_cli_group_id(
    raw_group_id: str,
    *,
    for_dsh_session: str | None = None,
    dsh_home: str | Path | None = None,
    home: str | Path | None = None,
) -> str:
    if raw_group_id != "auto":
        return raw_group_id
    dsh_sid = (for_dsh_session or os.environ.get("DSH_SESSION_ID") or "").strip()
    if dsh_sid:
        for candidate_sid in _resolve_dsh_session_lineage(dsh_sid, dsh_home=dsh_home):
            found = find_group_by_dsh_session(candidate_sid, home=home)
            if found:
                return found["group_id"]
    codex_tid = (os.environ.get("CODEX_THREAD_ID") or "").strip()
    if codex_tid:
        found = find_group_by_codex_thread(codex_tid, home=home)
        if found:
            return found["group_id"]
    cwd = canonical_project_path(os.getcwd())
    matches = [
        g
        for g in list_groups(include_archived=False, home=home)
        if g.get("status") == "active" and canonical_project_path(g.get("project_path") or "") == cwd
    ]
    if len(matches) == 1:
        return matches[0]["group_id"]
    if not matches:
        raise KeyError(f"No active bridge group found for cwd {cwd!r}; run `bridge.py pair` or `bootstrap` first")
    raise ValueError(
        f"Multiple active bridge groups found for {cwd!r}: {[m['group_id'] for m in matches]}; pass group_id explicitly"
    )


def _next_commands(group_id: str, *, has_dsh: bool = False) -> dict[str, str]:
    script = BRIDGE_SCRIPT
    cmds = {
        "send_to_codex": f"/usr/bin/python3 -B {script} send {group_id} --from agy --to codex --hop 1 --message-file <path>",
        "send_to_codex_and_wait": f"/usr/bin/python3 -B {script} send {group_id} --from agy --to codex --hop 1 --wait --message-file <path>",
        "send_to_agy": f"/usr/bin/python3 -B {script} send {group_id} --from codex --to agy --hop 1 --message-file <path>",
        "read_agy_inbox": f"/usr/bin/python3 -B {script} inbox {group_id} --for-role agy --unread --mark-read",
        "check": f"/usr/bin/python3 -B {script} check {group_id}",
    }
    if has_dsh:
        cmds["dsh_to_codex_and_wait"] = (
            f"/usr/bin/python3 -B {script} send {group_id} --from dsh --to codex --hop 1 --wait --message-file <path>"
        )
        cmds["send_to_dsh"] = (
            f"/usr/bin/python3 -B {script} send {group_id} --from codex --to dsh --hop 1 --message-file <path>"
        )
    return cmds


def cmd_doctor(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home)
    agy_home = Path(args.agy_home)
    dsh_home = Path(args.dsh_home)

    py_ok = sys.version_info >= (3, 9)

    shared_sock = codex_home / "app-server-control" / "app-server-control.sock"
    legacy_sock = codex_home / "ipc" / "ipc.sock"
    codex_db = codex_home / "state_5.sqlite"
    codex_info: dict[str, Any] = {
        "codex_home": str(codex_home),
        "shared_socket_present": shared_sock.exists() or shared_sock.is_symlink(),
        "legacy_socket_present": legacy_sock.exists() or legacy_sock.is_symlink(),
        "state_db_present": codex_db.exists(),
        "ok": False,
    }
    if codex_info["shared_socket_present"]:
        try:
            listed = list_codex_threads(codex_home=codex_home)
            codex_info["ok"] = True
            codex_info["transport"] = listed.get("transport")
            codex_info["loaded_threads"] = len(listed.get("chats") or [])
        except Exception as exc:
            codex_info["error"] = str(exc)
    elif codex_info["legacy_socket_present"]:
        codex_info["ok"] = True
        codex_info["transport"] = "legacy-desktop-ipc"
    else:
        codex_info["error"] = "Codex Desktop app-server socket not found (open Codex Desktop App first)"

    agy_db = agy_home / "conversation_summaries.db"
    instance_id = read_agy_instance_id(agy_home)
    agy_info: dict[str, Any] = {
        "agy_home": str(agy_home),
        "summary_db_present": agy_db.exists(),
        "instance_id": instance_id,
        "ok": agy_db.exists(),
    }
    if not agy_db.exists():
        agy_info["error"] = "AGY conversation_summaries.db not found (open Antigravity Desktop App first)"

    ego_path = resolve_ego_bin()
    ego_info: dict[str, Any] = {
        "installed": bool(ego_path),
        "bin": ego_path,
        "optional": True,
        "download_url": "https://lite.ego.app/",
        "note": (
            "Ego Lite ready: automatic remote-control wakeup of idle AGY chats is available."
            if ego_path
            else "Ego Lite not installed (optional). Default zero-Ego mode (wait + local inbox) is ready! "
            "Install Ego Lite from https://lite.ego.app/ if you also want Codex/DSH to wake idle AGY windows automatically."
        ),
    }

    dsh_workspace_json = dsh_home / "storages" / "workspace.json"
    dsh_login_bridge = _dsh_login_bridge_path(dsh_home)
    dsh_info: dict[str, Any] = {
        "optional": True,
        "dsh_home": str(dsh_home),
        "host_url": args.dsh_host_url,
        "workspace_store_present": dsh_workspace_json.exists(),
        "login_bridge_present": dsh_login_bridge.exists(),
        "relay_ok": False,
    }
    if dsh_login_bridge.exists():
        try:
            relay_health = check_dsh_native_host_health(
                host_url=args.dsh_host_url,
                login_bridge_path=dsh_login_bridge,
                timeout=2.5,
            )
            dsh_info["relay_ok"] = bool(relay_health.get("ok", True))
            dsh_info["relay_health"] = relay_health
        except Exception as exc:
            dsh_info["relay_note"] = str(exc)
    else:
        dsh_info["relay_note"] = (
            "DSH Desktop not detected or plugin not installed (optional). "
            "Install dsh-plugin if you want DSH -> Codex/AGY native relay."
        )

    try:
        hook_info = inspect_codex_hooks(codex_home=codex_home)
    except Exception as exc:
        hook_info = {"exists": False, "all_installed": False, "error": str(exc)}

    active_groups = len(list_groups(include_archived=False, home=args.home))
    ready_without_ego = bool(py_ok and codex_info["ok"] and agy_info["ok"])
    ready_with_ego_wakeup = bool(ready_without_ego and ego_info["installed"] and instance_id)
    ready_with_dsh_relay = bool(py_ok and codex_info["ok"] and dsh_info["relay_ok"])

    return _emit(
        {
            "ok": ready_without_ego,
            "ready_without_ego": ready_without_ego,
            "ready_with_ego_wakeup": ready_with_ego_wakeup,
            "ready_with_dsh_relay": ready_with_dsh_relay,
            "python": {
                "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
                "ok": py_ok,
            },
            "codex": codex_info,
            "agy": agy_info,
            "ego_optional": ego_info,
            "dsh_optional": dsh_info,
            "codex_hook_optional": hook_info,
            "active_groups": active_groups,
        },
        code=0 if ready_without_ego else 1,
    )


def cmd_group_init(args: argparse.Namespace) -> int:
    rec = init_group(
        args.group_id,
        args.project,
        project_name=args.name,
        dsh_host_url=args.dsh_host_url,
        agy_hostname=args.agy_hostname,
        max_auto_hops=args.max_hops,
        home=args.home,
    )
    return _emit({"ok": True, "group": rec})


def cmd_group_bind(args: argparse.Namespace) -> int:
    ego_ids: dict[str, int | None] = {}
    if args.ego_space_dsh is not None:
        ego_ids["dsh"] = args.ego_space_dsh
    if args.ego_space_codex is not None:
        ego_ids["codex"] = args.ego_space_codex
    if args.ego_space_agy is not None:
        ego_ids["agy"] = args.ego_space_agy
    rec = update_group(
        args.group_id,
        dsh_workspace_id=args.dsh_workspace,
        dsh_session_id=args.dsh_session,
        dsh_host_url=args.dsh_host_url,
        codex_project_id=args.codex_project,
        codex_thread_id=args.codex_thread,
        codex_permission_verified=args.codex_perm_verified,
        agy_project_id=args.agy_project,
        agy_conversation_id=args.agy_conversation,
        agy_conversation_title=args.agy_title,
        agy_remote_hostname=args.agy_hostname,
        ego_space_ids=ego_ids or None,
        max_auto_hops=args.max_hops,
        status=args.status,
        allow_rebind=args.allow_rebind,
        home=args.home,
    )
    return _emit({"ok": True, "group": _compact_group_view(rec, dedupe_tail=5)})


def cmd_group_list(args: argparse.Namespace) -> int:
    items = list_groups(include_archived=args.all, home=args.home)
    if args.session:
        items = [
            g
            for g in items
            if args.session
            in (
                (g.get("dsh") or {}).get("session_id"),
                (g.get("codex") or {}).get("thread_id"),
                (g.get("agy") or {}).get("conversation_id"),
            )
        ]
    if not args.full:
        items = [_compact_group_view(g, dedupe_tail=0) for g in items]
    return _emit({"ok": True, "count": len(items), "groups": items})


def cmd_group_show(args: argparse.Namespace) -> int:
    rec = get_group(args.group_id, home=args.home)
    return _emit({"ok": True, "group": rec if args.full else _compact_group_view(rec, dedupe_tail=10)})


def cmd_check(args: argparse.Namespace) -> int:
    resolved_gid = _resolve_cli_group_id(args.group_id, dsh_home=args.dsh_home, home=args.home)
    rec = get_group(resolved_gid, home=args.home)
    unread_dsh = len(list_inbox_messages(resolved_gid, for_role="dsh", unread_only=True, home=args.home))
    unread_agy = len(list_inbox_messages(resolved_gid, for_role="agy", unread_only=True, home=args.home))
    unread_codex = len(list_inbox_messages(resolved_gid, for_role="codex", unread_only=True, home=args.home))
    ego_bin = resolve_ego_bin()
    dsh_bound = bool((rec.get("dsh") or {}).get("session_id"))
    report: dict[str, Any] = {
        "group_id": rec["group_id"],
        "project_path": rec["project_path"],
        "status": rec["status"],
        "ego_installed": bool(ego_bin),
        "inbox_unread": {"dsh": unread_dsh, "agy": unread_agy, "codex": unread_codex},
        "dsh": {
            "bound": dsh_bound,
            "session_id": (rec.get("dsh") or {}).get("session_id"),
            "host_url": (rec.get("dsh") or {}).get("host_url") or args.dsh_host_url,
            "checked": False,
        },
        "codex": {"bound": bool(rec["codex"].get("thread_id")), "checked": False},
        "agy": {"bound": bool(rec["agy"].get("conversation_id")), "checked": False},
    }

    if dsh_bound:
        dsh_login = _dsh_login_bridge_path(args.dsh_home)
        try:
            health = check_dsh_native_host_health(
                host_url=report["dsh"]["host_url"],
                login_bridge_path=dsh_login,
                timeout=2.5,
            )
            report["dsh"].update({"checked": True, "ok": bool(health.get("ok", True)), "relay": health})
        except Exception as exc:
            report["dsh"].update({"checked": True, "ok": False, "relay_note": str(exc)})

    if rec["codex"].get("thread_id"):
        try:
            res = check_codex_target(
                thread_id=rec["codex"]["thread_id"],
                expected_cwd=rec["project_path"],
                codex_home=Path(args.codex_home),
            )
            report["codex"].update({"checked": True, **res})
        except Exception as exc:
            report["codex"].update({"checked": True, "ok": False, "error": str(exc)})

    if rec["agy"].get("conversation_id"):
        try:
            res = check_agy_local_conversation(
                rec["agy"]["conversation_id"],
                expected_cwd=rec["project_path"],
                agy_app_home=Path(args.agy_home),
            )
            report["agy"].update({"checked": True, **res})
        except Exception as exc:
            report["agy"].update({"checked": True, "ok": False, "error": str(exc)})

    if args.check_ego:
        try:
            report["ego_live"] = list_managed_ego_spaces(rec["group_id"])
        except Exception as exc:
            report["ego_live"] = {"ok": False, "error": str(exc)}

    return _emit({"ok": True, "report": report})


def _maybe_auto_sync_agy_title(rec: dict[str, Any], *, home: str | Path | None = None) -> None:
    target = rec.get("synced_title")
    conv_id = (rec.get("agy") or {}).get("conversation_id")
    cur_title = (rec.get("agy") or {}).get("conversation_title")
    if not conv_id or not target or is_placeholder_title(target) or cur_title == target:
        return
    try:
        res = update_agy_conversation_title_via_ls_env(conversation_id=conv_id, title=target)
        if res.get("ok"):
            update_group(rec["group_id"], agy_conversation_title=res.get("title") or target, home=home)
    except Exception:
        pass


def _maybe_auto_sync_codex_title(
    rec: dict[str, Any],
    *,
    home: str | Path | None = None,
    codex_home: Path = CODEX_DIRECTORY,
) -> None:
    target = rec.get("synced_title")
    thread_id = (rec.get("codex") or {}).get("thread_id")
    cur_title = (rec.get("codex") or {}).get("thread_title")
    if not thread_id or not target or is_placeholder_title(target) or cur_title == target:
        return
    try:
        res = set_codex_thread_title(thread_id=thread_id, title=target, codex_home=codex_home)
        if res.get("ok"):
            update_group(rec["group_id"], codex_thread_title=res.get("title") or target, home=home)
    except Exception:
        pass


def _wait_for_reply(
    *,
    group_id: str,
    for_role: str,
    turn_id: str | None = None,
    since_message_ids: set[str] | None = None,
    timeout: float = 600.0,
    poll_interval: float = 1.5,
    home: str | Path | None = None,
    codex_home: Path = CODEX_DIRECTORY,
) -> dict[str, Any]:
    rec = get_group(group_id, home=home)
    codex_tid = (rec.get("codex") or {}).get("thread_id")
    known_ids = set(since_message_ids or ())
    deadline = time.monotonic() + max(1.0, timeout)

    while True:
        unread = list_inbox_messages(
            group_id,
            for_role=for_role,
            unread_only=True,
            mark_read=False,
            home=home,
        )
        fresh = [m for m in unread if m.get("message_id") not in known_ids]
        if fresh:
            list_inbox_messages(group_id, for_role=for_role, unread_only=True, mark_read=True, home=home)
            latest = fresh[-1]
            return {
                "ok": True,
                "source": "local-inbox",
                "group_id": group_id,
                "for_role": for_role,
                "messages": fresh,
                "reply_text": latest.get("body"),
                "from": latest.get("from"),
                "hop": latest.get("hop"),
            }

        if for_role in ("agy", "dsh") and codex_tid and turn_id:
            try:
                t_res = read_codex_turn_reply(
                    thread_id=codex_tid,
                    turn_id=turn_id,
                    codex_home=codex_home,
                )
                if t_res.get("found") and t_res.get("turn_status") in ("completed", "failed", "interrupted"):
                    return {
                        "ok": t_res.get("turn_status") == "completed",
                        "source": "codex-turn-read",
                        "group_id": group_id,
                        "for_role": for_role,
                        "thread_id": codex_tid,
                        "turn_id": t_res.get("turn_id"),
                        "turn_status": t_res.get("turn_status"),
                        "duration_ms": t_res.get("duration_ms"),
                        "error": t_res.get("error"),
                        "reply_text": t_res.get("reply_text"),
                    }
            except Exception:
                pass

        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "timed_out": True,
                "group_id": group_id,
                "for_role": for_role,
                "turn_id": turn_id,
                "error": f"Timed out after {timeout:.1f}s waiting for reply in group {group_id!r}",
            }
        time.sleep(max(0.2, poll_interval))


def cmd_pair(args: argparse.Namespace) -> int:
    """Pair an AGY conversation with a real Codex Desktop thread in the same project directory."""
    canonical = canonical_project_path(args.project or os.getcwd())
    if not Path(canonical).is_dir():
        raise ValueError(f"Project directory does not exist: {canonical}")
    proj_name = (args.name or Path(canonical).name).strip() or Path(canonical).name
    agy_home = Path(args.agy_home)
    codex_home = Path(args.codex_home)

    agy_conv_id = (args.agy_conversation or "").strip() or None
    if agy_conv_id is None:
        detected = find_latest_agy_conversation_for_cwd(canonical, agy_app_home=agy_home)
        if not detected or not detected.get("conversation_id"):
            raise RuntimeError(
                f"No healthy AGY conversation found in {canonical!r}; open a chat in AGY first or pass --agy-conversation <id>"
            )
        agy_conv_id = str(detected["conversation_id"])

    agy_chk = check_agy_local_conversation(
        agy_conv_id,
        expected_cwd=canonical,
        agy_app_home=agy_home,
    )
    if not agy_chk.get("ok"):
        raise RuntimeError(
            f"AGY conversation {agy_conv_id!r} failed local health precheck: "
            f"archived={agy_chk.get('archived')}, poisoned={agy_chk.get('poisoned')}, "
            f"cwd_matches={agy_chk.get('cwd_matches')}"
        )

    existing_group = None
    if args.group_id:
        try:
            existing_group = get_group(args.group_id, home=args.home)
        except KeyError:
            existing_group = None
    if existing_group is None:
        existing_group = find_group_by_agy_conversation(agy_conv_id, home=args.home)

    group_id = existing_group["group_id"] if existing_group else (
        args.group_id or derive_group_id(canonical, agy_conv_id)
    )

    if args.dry_run:
        return _emit(
            {
                "ok": True,
                "dry_run": True,
                "group_id": group_id,
                "project_path": canonical,
                "project_name": proj_name,
                "agy": agy_chk,
                "codex_plan": {
                    "action": "reuse_bound"
                    if (existing_group and (existing_group.get("codex") or {}).get("thread_id") and not args.force_new_codex)
                    else ("reuse_or_thread_start" if args.reuse_existing else "thread_start"),
                    "cwd": canonical,
                    "full_access": bool(args.codex_full_access),
                },
                "next_commands": _next_commands(group_id, has_dsh=bool((existing_group or {}).get("dsh", {}).get("session_id"))),
            }
        )

    if existing_group is None:
        rec = init_group(
            group_id,
            canonical,
            project_name=proj_name,
            dsh_host_url=args.dsh_host_url,
            home=args.home,
        )
    else:
        existing_path = canonical_project_path(existing_group["project_path"])
        if existing_path != canonical:
            raise ValueError(
                f"Existing group {group_id!r} belongs to project_path {existing_path!r}, refusing to rebind to {canonical!r}"
            )
        rec = existing_group

    rec = update_group(
        group_id,
        agy_project_id=agy_chk.get("project_id"),
        agy_conversation_id=agy_conv_id,
        agy_conversation_title=agy_chk.get("title"),
        home=args.home,
    )

    bound_codex = (rec.get("codex") or {}).get("thread_id")
    need_codex = True
    codex_result: dict[str, Any] = {}
    if bound_codex and not args.force_new_codex:
        try:
            chk = check_codex_target(
                thread_id=bound_codex,
                expected_cwd=canonical,
                codex_home=codex_home,
            )
            if chk.get("ok"):
                need_codex = False
                codex_result = {"ok": True, "already_bound": True, "thread_id": bound_codex, **chk}
        except Exception:
            need_codex = True

    title_hint = (
        " ".join(args.session_title.strip().split())
        if isinstance(args.session_title, str) and args.session_title.strip() and not is_placeholder_title(args.session_title)
        else (agy_chk.get("title") if agy_chk.get("title") and not is_placeholder_title(agy_chk.get("title")) else None)
    )

    if need_codex:
        ego_installed = bool(resolve_ego_bin())
        if args.one_way:
            reply_note = (
                "- 当前以**免回传单向模式**建组：后续收到任务直接在本窗口完成后汇报即可，无需回调 `bridge.py`。"
            )
        elif ego_installed:
            reply_note = (
                f"- 主动发给 AGY：`/usr/bin/python3 -B {BRIDGE_SCRIPT} send {group_id} --from codex --to agy --hop 1 --message-file <path>`\n"
                "- 后续凡收到带 `[AGY-CODEX-BRIDGE]` 的任务消息，完成后请务必按消息末尾的 `[BRIDGE 回传指令]` 执行 `bridge.py send` 将结论回传给 AGY。"
            )
        else:
            reply_note = (
                f"- 主动发给 AGY（写入本地收件箱）：`/usr/bin/python3 -B {BRIDGE_SCRIPT} send {group_id} --from codex --to agy --hop 1 --message-file <path>`\n"
                "- 后续凡收到带 `[AGY-CODEX-BRIDGE]` 的任务消息，完成后除在本窗口回复清晰结论外，请按末尾指令执行 `bridge.py send` 将结论写入收件箱。"
            )

        codex_msg_id = str(uuid.uuid4())
        codex_bootstrap_envelope = format_handoff_envelope(
            from_peer="agy",
            to_peer="codex",
            group_id=group_id,
            body=(
                f"AGY ⇄ Codex 协作组 `{group_id}`（项目：{proj_name}，目录：`{canonical}`）已完成配对绑定"
                f"（AGY 会话：`{agy_conv_id}`）。\n"
                f"{reply_note}\n"
                "- 本条建组握手无需修改任何文件，仅在本窗口回复「Codex 已就位」即可。"
            ),
            message_id=codex_msg_id,
            hop=1,
            source_session_id=agy_conv_id,
            expect_reply=False,
        )
        codex_result = bootstrap_codex_thread(
            project_path=canonical,
            title=title_hint,
            bootstrap_prompt=codex_bootstrap_envelope,
            reuse_existing=args.reuse_existing,
            register_project=not args.skip_codex_app_register,
            apply_full_permissions=bool(args.codex_full_access),
            codex_home=codex_home,
        )
        rec = update_group(
            group_id,
            codex_thread_id=codex_result["thread_id"],
            codex_thread_title=codex_result.get("title")
            if (codex_result.get("title") and not is_placeholder_title(codex_result.get("title")))
            else None,
            codex_permission_verified=bool(codex_result.get("full_access_never")),
            synced_title=title_hint,
            home=args.home,
        )

    return _emit(
        {
            "ok": True,
            "group_id": group_id,
            "project_path": canonical,
            "project_name": proj_name,
            "ego_installed": bool(resolve_ego_bin()),
            "agy": rec["agy"],
            "codex": codex_result,
            "next_commands": _next_commands(group_id, has_dsh=bool((rec.get("dsh") or {}).get("session_id"))),
        }
    )


def cmd_bootstrap(args: argparse.Namespace) -> int:
    """Bootstrap DSH + Codex (+ optional AGY) native collaboration group from DSH Desktop."""
    canonical = canonical_project_path(args.project or os.getcwd())
    if not Path(canonical).is_dir():
        raise ValueError(f"Project directory does not exist: {canonical}")
    proj_name = (args.name or Path(canonical).name).strip() or Path(canonical).name

    dsh_session = (args.dsh_session or os.environ.get("DSH_SESSION_ID") or "").strip()
    if not dsh_session:
        if args.dry_run:
            dsh_session = "<dry-run-dsh-session>"
        else:
            raise ValueError("bootstrap requires --dsh-session <session_id> (or DSH_SESSION_ID env var)")

    agy_home = Path(args.agy_home)
    codex_home = Path(args.codex_home)
    dsh_host_url = (args.dsh_host_url or DEFAULT_DSH_HOST_URL).rstrip("/")

    existing_group = None
    if args.group_id:
        try:
            existing_group = get_group(args.group_id, home=args.home)
        except KeyError:
            existing_group = None
    if existing_group is None and dsh_session != "<dry-run-dsh-session>":
        existing_group = find_group_by_dsh_session(dsh_session, home=args.home)

    group_id = (
        existing_group["group_id"]
        if existing_group
        else (args.group_id or derive_group_id(canonical, dsh_session))
    )

    ego_bin = resolve_ego_bin()
    detected_agy = (
        find_latest_agy_conversation_for_cwd(
            canonical,
            exclude_ids=_active_bound_session_ids("agy", exclude_group_id=group_id, home=args.home),
            agy_app_home=agy_home,
        )
        if not args.skip_agy and (agy_home / "conversation_summaries.db").exists()
        else None
    )

    if args.dry_run:
        if args.skip_agy:
            agy_plan: dict[str, Any] = {"action": "skipped", "reason": "skip_agy_flag"}
        elif existing_group and (existing_group.get("agy") or {}).get("conversation_id") and not args.force_new_peers:
            agy_plan = {
                "action": "reuse_bound",
                "conversation_id": existing_group["agy"]["conversation_id"],
            }
        elif detected_agy and (args.reuse_existing or not ego_bin):
            agy_plan = {
                "action": "reuse_local_db",
                "conversation_id": detected_agy.get("conversation_id"),
            }
        elif ego_bin:
            agy_plan = {"action": "bootstrap_via_ego", "cwd": canonical}
        else:
            agy_plan = {"action": "skipped_no_ego", "reason": "no_unbound_agy_and_no_ego"}

        return _emit(
            {
                "ok": True,
                "dry_run": True,
                "group_id": group_id,
                "project_path": canonical,
                "project_name": proj_name,
                "dsh": {
                    "session_id": dsh_session,
                    "workspace_id": args.dsh_workspace,
                    "host_url": dsh_host_url,
                },
                "codex_plan": {
                    "action": "reuse_bound"
                    if (existing_group and (existing_group.get("codex") or {}).get("thread_id") and not args.force_new_peers)
                    else ("reuse_or_thread_start" if args.reuse_existing else "thread_start"),
                    "cwd": canonical,
                    "full_access": bool(args.codex_full_access),
                },
                "agy_plan": agy_plan,
                "next_commands": _next_commands(group_id, has_dsh=True),
            }
        )

    if existing_group is None:
        rec = init_group(
            group_id,
            canonical,
            project_name=proj_name,
            dsh_host_url=dsh_host_url,
            home=args.home,
        )
    else:
        existing_path = canonical_project_path(existing_group["project_path"])
        if existing_path != canonical:
            raise ValueError(
                f"Existing group {group_id!r} belongs to project_path {existing_path!r}, refusing to rebind to {canonical!r}"
            )
        rec = existing_group

    rec = update_group(
        group_id,
        dsh_workspace_id=args.dsh_workspace,
        dsh_session_id=dsh_session,
        dsh_host_url=dsh_host_url,
        home=args.home,
    )

    title_hint = (
        " ".join(args.session_title.strip().split())
        if isinstance(args.session_title, str) and args.session_title.strip() and not is_placeholder_title(args.session_title)
        else None
    )

    bound_codex = (rec.get("codex") or {}).get("thread_id")
    need_codex = True
    codex_result: dict[str, Any] = {}
    if bound_codex and not args.force_new_peers:
        try:
            chk = check_codex_target(
                thread_id=bound_codex,
                expected_cwd=canonical,
                codex_home=codex_home,
            )
            if chk.get("ok"):
                need_codex = False
                codex_result = {"ok": True, "already_bound": True, "thread_id": bound_codex, **chk}
        except Exception:
            need_codex = True

    if need_codex:
        codex_msg_id = str(uuid.uuid4())
        codex_bootstrap_envelope = format_handoff_envelope(
            from_peer="dsh",
            to_peer="codex",
            group_id=group_id,
            body=(
                f"协作组 `{group_id}`（项目：{proj_name}，目录：`{canonical}`）已由 DSH 会话 `{dsh_session}` 完成建组绑定。\n"
                f"- 回传给 DSH：`/usr/bin/python3 -B {BRIDGE_SCRIPT} send {group_id} --from codex --to dsh --hop 2 --message-file <path>`\n"
                "- 收到带 `[AGY-CODEX-BRIDGE]` 的任务消息后，请在本窗口完成分析/修改/检查，并按末尾 `[BRIDGE 回传指令]` 回传精简结论。\n"
                "- 本条建组握手无需修改任何文件，仅在本窗口回复「Codex 已就位」即可。"
            ),
            message_id=codex_msg_id,
            hop=1,
            source_session_id=dsh_session,
            expect_reply=False,
        )
        codex_result = bootstrap_codex_thread(
            project_path=canonical,
            title=title_hint,
            bootstrap_prompt=codex_bootstrap_envelope,
            reuse_existing=args.reuse_existing,
            register_project=not args.skip_codex_app_register,
            apply_full_permissions=bool(args.codex_full_access),
            codex_home=codex_home,
        )
        rec = update_group(
            group_id,
            codex_thread_id=codex_result["thread_id"],
            codex_thread_title=codex_result.get("title")
            if (codex_result.get("title") and not is_placeholder_title(codex_result.get("title")))
            else None,
            codex_permission_verified=bool(codex_result.get("full_access_never")),
            synced_title=title_hint,
            home=args.home,
        )

    agy_result: dict[str, Any]
    if args.skip_agy:
        agy_result = {"ok": False, "skipped": True, "reason": "skip_agy_flag"}
    else:
        bound_agy = (rec.get("agy") or {}).get("conversation_id")
        need_agy = True
        agy_result = {}
        if bound_agy and not args.force_new_peers:
            try:
                agy_chk = check_agy_local_conversation(
                    bound_agy,
                    expected_cwd=canonical,
                    agy_app_home=agy_home,
                )
                if agy_chk.get("ok"):
                    need_agy = False
                    agy_result = {
                        "ok": True,
                        "already_bound": True,
                        "conversationId": bound_agy,
                        "projectId": agy_chk.get("project_id"),
                        "conversationTitle": agy_chk.get("title"),
                        **agy_chk,
                    }
            except Exception:
                need_agy = True

        if need_agy:
            if detected_agy and (args.reuse_existing or not ego_bin):
                agy_result = {
                    "ok": True,
                    "transport": "agy-local-db-reuse",
                    "projectId": detected_agy.get("project_id"),
                    "conversationId": detected_agy.get("conversation_id"),
                    "conversationTitle": detected_agy.get("title"),
                    "reused": True,
                }
            elif ego_bin:
                exclude_ids = _active_bound_session_ids("agy", exclude_group_id=group_id, home=args.home)
                agy_env = format_handoff_envelope(
                    from_peer="dsh",
                    to_peer="agy",
                    group_id=group_id,
                    body=(
                        f"协作组 `{group_id}`（项目：{proj_name}，目录：`{canonical}`）已完成 DSH + Codex + AGY 联调建组。\n"
                        f"- 派活给 Codex：`/usr/bin/python3 -B {BRIDGE_SCRIPT} send {group_id} --from agy --to codex --hop 1 --wait --message-file <path>`\n"
                        f"- 回传给 DSH：`/usr/bin/python3 -B {BRIDGE_SCRIPT} send {group_id} --from agy --to dsh --hop 2 --message-file <path>`\n"
                        "- 本条建组握手无需修改任何文件，仅在本窗口回复「AGY 已就位」即可。"
                    ),
                    message_id=str(uuid.uuid4()),
                    hop=1,
                    source_session_id=dsh_session,
                    expect_reply=False,
                )
                try:
                    agy_result = bootstrap_agy_conversation(
                        group_id=group_id,
                        sender_role="dsh",
                        space_id=((rec.get("ego_spaces") or {}).get("dsh") or {}).get("space_id"),
                        project_path=canonical,
                        project_name=proj_name,
                        session_title=title_hint,
                        bootstrap_prompt=agy_env,
                        reuse_existing=bool(args.reuse_existing),
                        exclude_ids=exclude_ids,
                        dry_run=False,
                        home=args.home,
                        agy_app_home=agy_home,
                    )
                except Exception as exc:
                    agy_result = {"ok": False, "skipped": True, "reason": "agy_bootstrap_error", "error": str(exc)}
            else:
                agy_result = {"ok": False, "skipped": True, "reason": "skipped_no_ego"}

        if agy_result.get("ok") and agy_result.get("conversationId"):
            space_upd = {"dsh": agy_result["spaceId"]} if isinstance(agy_result.get("spaceId"), int) else None
            rec = update_group(
                group_id,
                agy_project_id=agy_result.get("projectId"),
                agy_conversation_id=str(agy_result["conversationId"]),
                agy_conversation_title=agy_result.get("conversationTitle"),
                ego_space_ids=space_upd,
                home=args.home,
            )

    return _emit(
        {
            "ok": True,
            "group_id": group_id,
            "project_path": canonical,
            "project_name": proj_name,
            "ego_installed": bool(ego_bin),
            "dsh": rec["dsh"],
            "codex": codex_result,
            "agy": agy_result,
            "next_commands": _next_commands(group_id, has_dsh=True),
        }
    )


def cmd_send(args: argparse.Namespace) -> int:
    if args.message_file is not None:
        body = Path(args.message_file).read_text(encoding="utf-8")
    elif args.message is not None:
        body = args.message
    else:
        body = sys.stdin.read()
    body = body.strip()
    if not body:
        raise ValueError("Message body is empty (pass --message, --message-file, or pipe stdin)")

    resolved_gid = _resolve_cli_group_id(
        args.group_id,
        for_dsh_session=args.for_dsh_session,
        dsh_home=args.dsh_home,
        home=args.home,
    )
    args.group_id = resolved_gid
    message_id = args.message_id or str(uuid.uuid4())
    expect_reply = not (args.no_reply_footer or args.one_way)
    rec = check_and_record_dispatch(
        resolved_gid,
        message_id=message_id,
        from_peer=args.from_peer,
        to_peer=args.to_peer,
        hop=args.hop,
        envelope_kind=args.kind,
        expect_reply=expect_reply,
        dry_run=args.dry_run,
        home=args.home,
    )
    if not args.dry_run:
        _maybe_auto_sync_agy_title(rec, home=args.home)

    if args.from_peer == "codex":
        source_session = (rec.get("codex") or {}).get("thread_id")
    elif args.from_peer == "dsh":
        source_session = (rec.get("dsh") or {}).get("session_id")
    else:
        source_session = (rec.get("agy") or {}).get("conversation_id")

    max_auto_hops = int((rec.get("policy") or {}).get("max_auto_hops", DEFAULT_MAX_AUTO_HOPS))
    recorded_dedupe = rec.get("dedupe") or []
    if not args.dry_run and recorded_dedupe and recorded_dedupe[-1].get("message_id") == message_id:
        envelope_mode = str(recorded_dedupe[-1].get("envelope_mode") or "dispatch")
    else:
        prior_dedupe = [e for e in recorded_dedupe if e.get("message_id") != message_id]
        envelope_mode = resolve_envelope_mode(
            from_peer=args.from_peer,
            to_peer=args.to_peer,
            hop=args.hop,
            max_auto_hops=max_auto_hops,
            expect_reply=expect_reply,
            envelope_kind=args.kind,
            prior_dedupe=prior_dedupe,
        )
    synced_title = rec.get("synced_title")
    agy_title = (rec.get("agy") or {}).get("conversation_title")
    sync_title_hint = (
        synced_title
        if (
            args.from_peer in ("codex", "dsh")
            and args.to_peer == "agy"
            and synced_title
            and not is_placeholder_title(synced_title)
            and agy_title != synced_title
        )
        else None
    )
    envelope = format_handoff_envelope(
        from_peer=args.from_peer,
        to_peer=args.to_peer,
        group_id=args.group_id,
        body=body,
        message_id=message_id,
        hop=args.hop,
        source_session_id=source_session,
        max_auto_hops=max_auto_hops,
        expect_reply=expect_reply,
        envelope_kind=args.kind,
        envelope_mode=envelope_mode,
        sync_title_hint=sync_title_hint,
    )
    send_meta: dict[str, Any] = {
        "hop": args.hop,
        "max_auto_hops": max_auto_hops,
        "envelope_mode": envelope_mode,
        "expect_reply_from_peer": envelope_mode == "dispatch",
    }
    if envelope_mode == "final_stop":
        send_meta["warning"] = (
            f"已达单链终跳上限（hop={args.hop}/{max_auto_hops}），对方收到 [BRIDGE 终跳收口] 后不会自动回传；"
            "若要开始新一轮指令，请用 --hop 1 开启新链。"
        )

    if args.to_peer == "codex":
        thread_id = rec["codex"].get("thread_id")
        if not thread_id:
            raise RuntimeError(f"Group {args.group_id!r} has no bound codex.thread_id")
        if args.dry_run:
            return _emit(
                {
                    "ok": True,
                    "dry_run": True,
                    "transport": "codex-shared-app-server",
                    "thread_id": thread_id,
                    "message_id": message_id,
                    "will_wait": bool(args.wait),
                    **send_meta,
                    "envelope": envelope,
                }
            )
        prior_unread_ids = {
            str(m.get("message_id"))
            for m in list_inbox_messages(args.group_id, for_role=args.from_peer, unread_only=True, home=args.home)
            if m.get("message_id")
        }
        res = steer_codex_thread(
            thread_id=thread_id,
            expected_cwd=rec["project_path"],
            text=envelope,
            message_id=message_id,
            codex_home=Path(args.codex_home),
            require_full_access=args.require_full_access,
            allow_start_idle=(args.codex_idle_mode == "start"),
        )
        _maybe_auto_sync_codex_title(rec, home=args.home, codex_home=Path(args.codex_home))
        payload = {**res, **send_meta}
        if args.wait and res.get("turn_id"):
            waited = _wait_for_reply(
                group_id=args.group_id,
                for_role=args.from_peer,
                turn_id=str(res["turn_id"]),
                since_message_ids=prior_unread_ids,
                timeout=args.timeout,
                poll_interval=args.poll_interval,
                home=args.home,
                codex_home=Path(args.codex_home),
            )
            payload["wait_result"] = waited
        return _emit(payload)

    if args.to_peer == "agy":
        conv_id = rec["agy"].get("conversation_id")
        if not conv_id:
            raise RuntimeError(f"Group {args.group_id!r} has no bound agy.conversation_id")
        if not args.dry_run and not args.skip_agy_db_check:
            local_chk = check_agy_local_conversation(
                conv_id,
                expected_cwd=rec["project_path"],
                agy_app_home=Path(args.agy_home),
            )
            if not local_chk["ok"]:
                raise RuntimeError(
                    f"AGY conversation {conv_id!r} failed local project precheck "
                    f"(archived={local_chk.get('archived')}, poisoned={local_chk.get('poisoned')}, "
                    f"corrupted_media_count={len(local_chk.get('corrupted_media_files') or [])}, "
                    f"cwd_matches={local_chk['cwd_matches']}, expected={rec['project_path']}). "
                    f"Run `bridge.py takeover --role agy --group {args.group_id} --notify` to switch to a healthy replacement."
                )

        ego_bin = resolve_ego_bin()
        transport_choice = args.agy_transport
        if transport_choice == "auto":
            use_ego = bool(ego_bin)
        elif transport_choice == "ego":
            if not ego_bin:
                raise RuntimeError(
                    "Requested --agy-transport ego, but ego-browser is not installed "
                    "(download Ego Lite at https://lite.ego.app/ or use --agy-transport inbox / auto)"
                )
            use_ego = True
        else:
            use_ego = False

        if not use_ego:
            if args.dry_run:
                return _emit(
                    {
                        "ok": True,
                        "dry_run": True,
                        "transport": "local-inbox",
                        "ego_installed": bool(ego_bin),
                        "conversation_id": conv_id,
                        "message_id": message_id,
                        **send_meta,
                        "envelope": envelope,
                    }
                )
            inbox_entry = append_inbox_message(
                args.group_id,
                to_peer="agy",
                from_peer=args.from_peer,
                message_id=message_id,
                hop=args.hop,
                envelope_mode=envelope_mode,
                body=body,
                envelope=envelope,
                transport_note="local-inbox",
                home=args.home,
            )
            return _emit(
                {
                    "ok": True,
                    "transport": "local-inbox",
                    "ego_installed": bool(ego_bin),
                    "conversation_id": conv_id,
                    "message_id": message_id,
                    "inbox_file": inbox_entry["file"],
                    "note": (
                        "Saved to local AGY inbox (no Ego Lite required). "
                        "If AGY is running `bridge.py wait` it receives this automatically; "
                        f"otherwise run `bridge.py inbox {args.group_id} --for-role agy --unread --mark-read` in AGY. "
                        "Optional: install Ego Lite (https://lite.ego.app/) to wake idle AGY windows automatically."
                    ),
                    **send_meta,
                }
            )

        sender_space = rec["ego_spaces"][args.from_peer]
        res = send_via_ego_remote_control(
            group_id=args.group_id,
            sender_role=args.from_peer,
            space_id=sender_space.get("space_id"),
            hostname=rec["agy"].get("remote_hostname") or DEFAULT_AGY_HOSTNAME,
            conversation_id=conv_id,
            conversation_title=rec["agy"].get("conversation_title"),
            text=envelope,
            dry_run=args.dry_run,
            home=args.home,
            agy_app_home=Path(args.agy_home),
        )
        if not args.dry_run and isinstance(res.get("spaceId"), int):
            update_group(args.group_id, ego_space_ids={args.from_peer: res["spaceId"]}, home=args.home)
        return _emit({"message_id": message_id, **res, **send_meta})

    if args.to_peer == "dsh":
        dsh_sid = (rec.get("dsh") or {}).get("session_id")
        if not dsh_sid:
            raise RuntimeError(f"Group {args.group_id!r} has no bound dsh.session_id")
        host_url = (rec.get("dsh") or {}).get("host_url") or args.dsh_host_url or DEFAULT_DSH_HOST_URL
        login_bridge_path = _dsh_login_bridge_path(args.dsh_home)
        dsh_transport = args.dsh_transport

        if dsh_transport == "inbox":
            if args.dry_run:
                return _emit(
                    {
                        "ok": True,
                        "dry_run": True,
                        "transport": "local-inbox",
                        "session_id": dsh_sid,
                        "message_id": message_id,
                        **send_meta,
                        "envelope": envelope,
                    }
                )
            inbox_entry = append_inbox_message(
                args.group_id,
                to_peer="dsh",
                from_peer=args.from_peer,
                message_id=message_id,
                hop=args.hop,
                envelope_mode=envelope_mode,
                body=body,
                envelope=envelope,
                transport_note="local-inbox",
                home=args.home,
            )
            return _emit(
                {
                    "ok": True,
                    "transport": "local-inbox",
                    "session_id": dsh_sid,
                    "message_id": message_id,
                    "inbox_file": inbox_entry["file"],
                    "note": (
                        "Saved to local DSH inbox. "
                        f"Read with `bridge.py inbox {args.group_id} --for-role dsh --unread --mark-read`."
                    ),
                    **send_meta,
                }
            )

        if dsh_transport == "native-frontend":
            if not args.dry_run and not resolve_ego_bin():
                raise RuntimeError(
                    "Requested --dsh-transport native-frontend, but ego-browser is not installed "
                    "(install Ego Lite at https://lite.ego.app/ or use --dsh-transport auto)"
                )
            sender_space = rec["ego_spaces"][args.from_peer]
            res = send_via_ego_dsh_frontend(
                group_id=args.group_id,
                sender_role=args.from_peer,
                space_id=sender_space.get("space_id"),
                session_id=dsh_sid,
                text=envelope,
                host_url=host_url,
                dry_run=args.dry_run,
                home=args.home,
                login_bridge_path=login_bridge_path,
            )
            if not args.dry_run and isinstance(res.get("spaceId"), int):
                update_group(args.group_id, ego_space_ids={args.from_peer: res["spaceId"]}, home=args.home)
            return _emit({"message_id": message_id, **res, **send_meta})

        if args.dry_run:
            return _emit(
                {
                    "ok": True,
                    "dry_run": True,
                    "transport": "dsh-native-host",
                    "dsh_transport_policy": dsh_transport,
                    "session_id": dsh_sid,
                    "host_url": host_url,
                    "mode": args.dsh_mode,
                    "message_id": message_id,
                    **send_meta,
                    "envelope": envelope,
                }
            )

        try:
            res = deliver_to_dsh_native_host(
                host_url=host_url,
                group_id=args.group_id,
                session_id=dsh_sid,
                expected_cwd=rec["project_path"],
                from_peer=args.from_peer,
                message_id=message_id,
                hop=args.hop,
                text=envelope,
                mode=args.dsh_mode,
                login_bridge_path=login_bridge_path,
            )
            return _emit({"transport": "dsh-native-host", "message_id": message_id, **res, **send_meta})
        except RelayNotAvailableError as exc:
            if dsh_transport == "native-host":
                raise
            inbox_entry = append_inbox_message(
                args.group_id,
                to_peer="dsh",
                from_peer=args.from_peer,
                message_id=message_id,
                hop=args.hop,
                envelope_mode=envelope_mode,
                body=body,
                envelope=envelope,
                transport_note="local-inbox-fallback",
                home=args.home,
            )
            return _emit(
                {
                    "ok": True,
                    "transport": "local-inbox",
                    "fallback_from": "dsh-native-host",
                    "relay_note": str(exc),
                    "session_id": dsh_sid,
                    "message_id": message_id,
                    "inbox_file": inbox_entry["file"],
                    "note": (
                        "DSH Host relay is unavailable; saved to local DSH inbox cleanly. "
                        f"Read with `bridge.py inbox {args.group_id} --for-role dsh --unread --mark-read`, "
                        "or install dsh-plugin for automatic native DSH wakeups."
                    ),
                    **send_meta,
                }
            )

    raise ValueError(f"Unsupported target peer: {args.to_peer}")


def cmd_wait(args: argparse.Namespace) -> int:
    resolved_gid = _resolve_cli_group_id(args.group_id, dsh_home=args.dsh_home, home=args.home)
    res = _wait_for_reply(
        group_id=resolved_gid,
        for_role=args.for_role,
        turn_id=args.turn_id,
        timeout=args.timeout,
        poll_interval=args.poll_interval,
        home=args.home,
        codex_home=Path(args.codex_home),
    )
    return _emit(res, code=0 if res.get("ok") else 1)


def cmd_inbox(args: argparse.Namespace) -> int:
    resolved_gid = _resolve_cli_group_id(args.group_id, dsh_home=args.dsh_home, home=args.home)
    msgs = list_inbox_messages(
        resolved_gid,
        for_role=args.for_role,
        unread_only=args.unread,
        mark_read=args.mark_read,
        home=args.home,
    )
    return _emit(
        {
            "ok": True,
            "group_id": resolved_gid,
            "count": len(msgs),
            "messages": msgs,
        }
    )


def cmd_codex_list(args: argparse.Namespace) -> int:
    return _emit(list_codex_threads(codex_home=Path(args.codex_home)))


def cmd_codex_last(args: argparse.Namespace) -> int:
    resolved_gid = _resolve_cli_group_id(args.group_id, dsh_home=args.dsh_home, home=args.home)
    rec = get_group(resolved_gid, home=args.home)
    tid = (rec.get("codex") or {}).get("thread_id")
    if not tid:
        raise RuntimeError(f"Group {resolved_gid!r} has no bound codex.thread_id")
    res = read_codex_turn_reply(
        thread_id=tid,
        turn_id=args.turn_id,
        codex_home=Path(args.codex_home),
    )
    return _emit({"group_id": resolved_gid, **res})


def _resolve_takeover_target(
    *,
    role: str | None,
    group_id: str | None,
    old_session: str | None,
    project: str | None,
    home: str | None,
) -> tuple[dict[str, Any], str]:
    if group_id:
        rec = get_group(group_id, home=home)
        if rec.get("status") != "active":
            raise RuntimeError(f"Group {group_id!r} status is {rec.get('status')!r}, not active")
        inferred = role
        if old_session:
            matched_roles = [r for r in ROLES if _session_id_for_role(rec, r) == old_session]
            if not matched_roles:
                raise ValueError(f"Session {old_session!r} is not bound in active group {group_id!r}")
            if inferred is None:
                inferred = matched_roles[0]
            elif inferred not in matched_roles:
                raise ValueError(
                    f"Session {old_session!r} belongs to role {matched_roles[0]!r}, not --role {inferred!r}"
                )
        if not inferred:
            raise ValueError("takeover requires --role (or --old-session matching a bound peer)")
        return rec, inferred

    active_groups = [g for g in list_groups(include_archived=False, home=home) if g.get("status") == "active"]

    if old_session:
        matches: list[tuple[dict[str, Any], str]] = []
        for g in active_groups:
            for r in ROLES:
                if _session_id_for_role(g, r) == old_session:
                    matches.append((g, r))
        if not matches:
            raise KeyError(f"No active collaboration group owns session {old_session!r}")
        if len(matches) > 1:
            gids = [m[0]["group_id"] for m in matches]
            raise ValueError(f"Session {old_session!r} matched multiple groups {gids}; specify --group")
        rec, matched_role = matches[0]
        if role and role != matched_role:
            raise ValueError(f"Session {old_session!r} belongs to role {matched_role!r}, not --role {role!r}")
        return rec, matched_role

    if not role:
        raise ValueError("takeover requires --role (dsh|agy|codex) when --old-session is omitted")

    target_project = canonical_project_path(project or os.getcwd())
    by_proj = [
        g for g in active_groups if canonical_project_path(g.get("project_path") or "") == target_project
    ]
    if not by_proj:
        raise KeyError(
            f"No active collaboration group found for project {target_project!r} "
            "(pass --group or --old-session explicitly)"
        )
    if len(by_proj) > 1:
        candidates = [
            {
                "group_id": g["group_id"],
                "dsh": (g.get("dsh") or {}).get("session_id"),
                "codex": (g.get("codex") or {}).get("thread_id"),
                "agy": (g.get("agy") or {}).get("conversation_id"),
                "updated_at": g.get("updated_at"),
            }
            for g in by_proj
        ]
        raise ValueError(
            f"Multiple active collaboration groups found for {target_project!r}; "
            f"specify --group or --old-session explicitly: {json.dumps(candidates, ensure_ascii=False)}"
        )
    return by_proj[0], role


def cmd_takeover(args: argparse.Namespace) -> int:
    """Replace one peer session in an active collaboration group with a healthy replacement session."""
    rec, role = _resolve_takeover_target(
        role=args.role,
        group_id=args.group,
        old_session=args.old_session,
        project=args.project,
        home=args.home,
    )
    group_id = rec["group_id"]
    project_path = rec["project_path"]
    old_id = _session_id_for_role(rec, role)

    agy_project_id: str | None = None
    agy_title: str | None = args.new_title
    codex_perm_verified: bool | None = None
    ego_space_updates: dict[str, int] | None = None
    auto_created = False
    peer_check: dict[str, Any] = {"skipped": bool(args.skip_peer_check)}

    if role == "dsh":
        new_id = (args.new_session or os.environ.get("DSH_SESSION_ID") or "").strip()
        if not new_id:
            raise ValueError("DSH takeover requires --new-session <dsh_session_id> (or DSH_SESSION_ID)")
        peer_check = {
            "skipped": bool(args.skip_peer_check),
            "session_id": new_id,
            "workspace_id": args.dsh_workspace or (rec.get("dsh") or {}).get("workspace_id"),
        }
    elif role == "agy":
        new_id = (args.new_session or "").strip()
        if not new_id:
            exclude_ids = tuple(
                x
                for x in dict.fromkeys(
                    [old_id, *_active_bound_session_ids("agy", exclude_group_id=group_id, home=args.home)]
                )
                if x
            )
            detected = (
                None
                if getattr(args, "create", False)
                else find_latest_agy_conversation_for_cwd(
                    project_path,
                    exclude_ids=exclude_ids,
                    agy_app_home=Path(args.agy_home),
                )
            )
            if detected and detected.get("conversation_id"):
                new_id = str(detected["conversation_id"])
                agy_project_id = detected.get("project_id")
                if not agy_title:
                    agy_title = detected.get("title")
            else:
                if getattr(args, "no_auto_create", False) or not resolve_ego_bin():
                    raise RuntimeError(
                        f"Could not find an unbound healthy AGY conversation in {project_path!r}. "
                        "Open a new AGY chat in this project and pass `--new-session <conversation_id>` "
                        "(or install optional Ego Lite at https://lite.ego.app/ for automatic creation)."
                    )
                proj_name = rec.get("project_name") or Path(project_path).name
                old_handoff = (
                    inspect_agy_session_handoff(old_id, agy_app_home=Path(args.agy_home))
                    if old_id
                    else None
                )
                handoff_lines = [
                    f"AGY ⇄ Codex 协作组 `{group_id}`（项目：{proj_name}，目录：`{project_path}`）已完成 AGY 席位接管新建。",
                    f"- Codex：`{(rec.get('codex') or {}).get('thread_id') or '未绑定'}`",
                ]
                if (rec.get("dsh") or {}).get("session_id"):
                    handoff_lines.append(f"- DSH：`{rec['dsh']['session_id']}`")
                if old_id:
                    handoff_lines.append(f"- 已替换旧 AGY 会话：`{old_id}`")
                if old_handoff and old_handoff.get("transcript_path"):
                    handoff_lines.append(f"- 旧会话进度记录：`{old_handoff['transcript_path']}`")
                if old_handoff and old_handoff.get("corrupted_media_files"):
                    handoff_lines.append(
                        f"- 警告：{old_handoff.get('corrupted_media_warning')}（严禁 read_file 读取旧 media 图片）"
                    )
                handoff_lines.extend(
                    [
                        f"- 派活给 Codex：`/usr/bin/python3 -B {BRIDGE_SCRIPT} send {group_id} --from agy --to codex --hop 1 --message-file <path>`",
                        "- 本条接管建组确认无需回传，仅在本窗口回复「AGY 已就位」即可。",
                    ]
                )
                takeover_envelope = format_handoff_envelope(
                    from_peer="codex",
                    to_peer="agy",
                    group_id=group_id,
                    body="\n".join(handoff_lines),
                    message_id=str(uuid.uuid4()),
                    hop=1,
                    source_session_id=(rec.get("codex") or {}).get("thread_id"),
                    expect_reply=False,
                )
                takeover_title = (
                    rec.get("synced_title")
                    if rec.get("synced_title") and not is_placeholder_title(rec.get("synced_title"))
                    else None
                )
                if args.dry_run:
                    agy_plan = bootstrap_agy_conversation(
                        group_id=group_id,
                        sender_role="codex",
                        space_id=((rec.get("ego_spaces") or {}).get("codex") or {}).get("space_id"),
                        project_path=project_path,
                        project_name=proj_name,
                        session_title=takeover_title,
                        bootstrap_prompt=takeover_envelope,
                        reuse_existing=False,
                        exclude_ids=exclude_ids,
                        dry_run=True,
                        home=args.home,
                        agy_app_home=Path(args.agy_home),
                    )
                    new_id = "<auto-create-on-run>"
                    auto_created = True
                    peer_check = {"skipped": True, "auto_create_planned": True, "plan": agy_plan}
                else:
                    created = bootstrap_agy_conversation(
                        group_id=group_id,
                        sender_role="codex",
                        space_id=((rec.get("ego_spaces") or {}).get("codex") or {}).get("space_id"),
                        project_path=project_path,
                        project_name=proj_name,
                        session_title=takeover_title,
                        bootstrap_prompt=takeover_envelope,
                        reuse_existing=False,
                        exclude_ids=exclude_ids,
                        dry_run=False,
                        home=args.home,
                        agy_app_home=Path(args.agy_home),
                    )
                    new_id = str(created["conversationId"])
                    agy_project_id = created.get("projectId") or agy_project_id
                    if not agy_title:
                        agy_title = created.get("conversationTitle")
                    if isinstance(created.get("spaceId"), int):
                        ego_space_updates = {"codex": created["spaceId"]}
                    auto_created = True
                    peer_check = {"ok": True, "auto_created": True, "transport": created.get("transport")}
        if not args.skip_peer_check and not auto_created:
            chk = check_agy_local_conversation(
                new_id,
                expected_cwd=project_path,
                agy_app_home=Path(args.agy_home),
            )
            peer_check = chk
            if not chk.get("ok"):
                raise RuntimeError(
                    f"Replacement AGY conversation {new_id!r} failed local project precheck for {project_path!r}: {chk}"
                )
            agy_project_id = chk.get("project_id") or agy_project_id
            if not agy_title:
                agy_title = chk.get("title")
    else:  # codex
        new_id = (args.new_session or os.environ.get("CODEX_THREAD_ID") or "").strip()
        if not new_id or getattr(args, "create", False):
            if not args.new_session and not getattr(args, "no_auto_create", False) and (
                getattr(args, "create", False) or old_id is None
            ):
                proj_name = rec.get("project_name") or Path(project_path).name
                codex_env = format_handoff_envelope(
                    from_peer="agy",
                    to_peer="codex",
                    group_id=group_id,
                    body=(
                        f"AGY ⇄ Codex 协作组 `{group_id}`（项目：{proj_name}，目录：`{project_path}`）已完成 Codex 席位接管新建。\n"
                        "- 本条建组确认无需回传，仅在本窗口回复「Codex 已就位」即可，不要修改任何文件。"
                    ),
                    message_id=str(uuid.uuid4()),
                    hop=1,
                    source_session_id=(rec.get("agy") or {}).get("conversation_id"),
                    expect_reply=False,
                )
                if args.dry_run:
                    new_id = "<auto-create-on-run>"
                    auto_created = True
                    peer_check = {"skipped": True, "auto_create_planned": True}
                else:
                    codex_takeover_title = (
                        rec.get("synced_title")
                        if rec.get("synced_title") and not is_placeholder_title(rec.get("synced_title"))
                        else None
                    )
                    created_codex = bootstrap_codex_thread(
                        project_path=project_path,
                        title=codex_takeover_title,
                        bootstrap_prompt=codex_env,
                        reuse_existing=False,
                        apply_full_permissions=bool(args.codex_full_access),
                        codex_home=Path(args.codex_home),
                    )
                    new_id = str(created_codex["thread_id"])
                    codex_perm_verified = bool(created_codex.get("full_access_never"))
                    auto_created = True
                    peer_check = {"ok": True, "auto_created": True, **created_codex}
            elif not new_id:
                raise ValueError("Codex takeover requires --new-session or CODEX_THREAD_ID")
        if not args.skip_peer_check and not auto_created:
            chk = check_codex_target(
                thread_id=new_id,
                expected_cwd=project_path,
                codex_home=Path(args.codex_home),
            )
            peer_check = chk
            if not chk.get("ok"):
                raise RuntimeError(
                    f"Replacement Codex thread {new_id!r} failed precheck for {project_path!r}: {chk}"
                )
            thread_meta = chk.get("thread") if isinstance(chk.get("thread"), dict) else {}
            if "full_access_never" in thread_meta:
                codex_perm_verified = bool(thread_meta["full_access_never"])

    already_bound = bool(old_id and old_id == new_id)
    takeover_meta = {
        "role": role,
        "from_session_id": old_id,
        "to_session_id": new_id,
        "at": utc_now_iso(),
    }

    updated = rec
    if not args.dry_run and not already_bound:
        if role == "dsh":
            updated = update_group(
                group_id,
                dsh_session_id=new_id,
                dsh_workspace_id=args.dsh_workspace,
                last_takeover=takeover_meta,
                allow_rebind=args.allow_rebind,
                home=args.home,
            )
        elif role == "agy":
            updated = update_group(
                group_id,
                agy_project_id=agy_project_id,
                agy_conversation_id=new_id,
                agy_conversation_title=agy_title,
                ego_space_ids=ego_space_updates,
                last_takeover=takeover_meta,
                allow_rebind=args.allow_rebind,
                home=args.home,
            )
        else:
            updated = update_group(
                group_id,
                codex_thread_id=new_id,
                codex_permission_verified=codex_perm_verified,
                last_takeover=takeover_meta,
                allow_rebind=args.allow_rebind,
                home=args.home,
            )

    handoff: dict[str, Any] = {"role": role, "from_session_id": old_id, "to_session_id": new_id}
    if role == "agy" and old_id and old_id != new_id:
        handoff.update(inspect_agy_session_handoff(old_id, agy_app_home=Path(args.agy_home)))

    notify_result: dict[str, Any] = {"attempted": False}
    if args.notify and not args.dry_run and not already_bound:
        notice_body = (
            f"协作组 `{group_id}`（{updated.get('project_name') or project_path}）已完成 {role.upper()} 席位接管换绑：\n"
            f"- 旧会话：`{old_id or '无'}`\n"
            f"- 新会话：`{new_id}`\n"
            "- `groups.json` 已更新。本条为状态同步，无需回复。"
        )
        if role in ("agy", "dsh") and (updated.get("codex") or {}).get("thread_id"):
            msg_id = str(uuid.uuid4())
            envelope = format_handoff_envelope(
                from_peer=role,
                to_peer="codex",
                group_id=group_id,
                body=notice_body,
                message_id=msg_id,
                hop=2,
                source_session_id=new_id,
                expect_reply=False,
            )
            try:
                res = steer_codex_thread(
                    thread_id=updated["codex"]["thread_id"],
                    expected_cwd=project_path,
                    text=envelope,
                    message_id=msg_id,
                    codex_home=Path(args.codex_home),
                )
                notify_result = {"attempted": True, "target": "codex", "ok": True, "delivery": res}
            except Exception as exc:
                notify_result = {"attempted": True, "target": "codex", "ok": False, "error": str(exc)}
        else:
            notify_result = {
                "attempted": False,
                "reason": "other peer reads updated groups.json automatically",
            }

        if role in ("agy", "codex") and (updated.get("dsh") or {}).get("session_id"):
            dsh_sid = updated["dsh"]["session_id"]
            host_url = (updated.get("dsh") or {}).get("host_url") or args.dsh_host_url or DEFAULT_DSH_HOST_URL
            dsh_msg_id = str(uuid.uuid4())
            dsh_env = format_handoff_envelope(
                from_peer=role,
                to_peer="dsh",
                group_id=group_id,
                body=notice_body,
                message_id=dsh_msg_id,
                hop=2,
                source_session_id=new_id,
                expect_reply=False,
            )
            try:
                dsh_res = deliver_to_dsh_native_host(
                    host_url=host_url,
                    group_id=group_id,
                    session_id=dsh_sid,
                    expected_cwd=project_path,
                    from_peer=role,
                    message_id=dsh_msg_id,
                    hop=2,
                    text=dsh_env,
                    mode="auto",
                    login_bridge_path=_dsh_login_bridge_path(args.dsh_home),
                )
                notify_result["dsh"] = {"attempted": True, "ok": True, "delivery": dsh_res}
            except RelayNotAvailableError as exc:
                inbox_entry = append_inbox_message(
                    group_id,
                    to_peer="dsh",
                    from_peer=role,
                    message_id=dsh_msg_id,
                    hop=2,
                    envelope_mode="status_update",
                    body=notice_body,
                    envelope=dsh_env,
                    transport_note="local-inbox-fallback",
                    home=args.home,
                )
                notify_result["dsh"] = {
                    "attempted": True,
                    "ok": True,
                    "transport": "local-inbox",
                    "relay_note": str(exc),
                    "inbox_file": inbox_entry["file"],
                }
            except Exception as exc:
                notify_result["dsh"] = {"attempted": True, "ok": False, "error": str(exc)}

    return _emit(
        {
            "ok": True,
            "dry_run": bool(args.dry_run),
            "already_bound": already_bound,
            "auto_created": auto_created,
            "group_id": group_id,
            "project_path": project_path,
            "role": role,
            "from_session_id": old_id,
            "to_session_id": new_id,
            "peer_check": peer_check,
            "handoff": handoff,
            "notify": notify_result,
            "next_commands": _next_commands(group_id, has_dsh=bool((updated.get("dsh") or {}).get("session_id"))),
            "group": _compact_group_view(updated, dedupe_tail=5),
        }
    )


def cmd_spaces_status(args: argparse.Namespace) -> int:
    res = list_managed_ego_spaces(args.group_id)
    return _emit(res)


def cmd_spaces_cleanup(args: argparse.Namespace) -> int:
    res = cleanup_group_ego_spaces(args.group_id, dry_run=args.dry_run)
    if not args.dry_run:
        try:
            update_group(
                args.group_id,
                ego_space_ids={"dsh": None, "codex": None, "agy": None},
                home=args.home,
            )
        except KeyError:
            pass
    return _emit(res)


def _sync_title_for_group(
    rec: dict[str, Any],
    *,
    explicit_title: str | None,
    role: str,
    dry_run: bool,
    home: str | Path | None,
    codex_home: Path,
) -> dict[str, Any]:
    gid = rec["group_id"]
    raw_target = explicit_title if explicit_title is not None else rec.get("synced_title")
    if not isinstance(raw_target, str) or not raw_target.strip() or is_placeholder_title(raw_target):
        return {
            "group_id": gid,
            "ok": True,
            "skipped": True,
            "reason": "placeholder_or_missing_title",
        }
    target_title = " ".join(raw_target.strip().split())
    if explicit_title is not None and not dry_run and rec.get("synced_title") != target_title:
        rec = update_group(gid, synced_title=target_title, home=home)

    result: dict[str, Any] = {
        "group_id": gid,
        "ok": True,
        "title": target_title,
        "dry_run": dry_run,
    }
    if role in ("all", "codex"):
        tid = (rec.get("codex") or {}).get("thread_id")
        cur_codex = (rec.get("codex") or {}).get("thread_title")
        if not tid:
            result["codex"] = {"ok": False, "skipped": True, "reason": "unbound"}
        elif cur_codex == target_title:
            result["codex"] = {"ok": True, "already_synced": True, "thread_id": tid, "title": target_title}
        elif dry_run:
            result["codex"] = {"ok": True, "dry_run": True, "thread_id": tid, "target_title": target_title}
        else:
            try:
                cx_res = set_codex_thread_title(thread_id=tid, title=target_title, codex_home=codex_home)
                update_group(gid, codex_thread_title=cx_res.get("title") or target_title, home=home)
                result["codex"] = cx_res
            except Exception as exc:
                result["codex"] = {"ok": False, "thread_id": tid, "error": str(exc)}
                result["ok"] = False

    if role in ("all", "agy"):
        cid = (rec.get("agy") or {}).get("conversation_id")
        cur_agy = (rec.get("agy") or {}).get("conversation_title")
        if not cid:
            result["agy"] = {"ok": False, "skipped": True, "reason": "unbound"}
        elif cur_agy == target_title:
            result["agy"] = {"ok": True, "already_synced": True, "conversationId": cid, "title": target_title}
        elif dry_run:
            result["agy"] = {"ok": True, "dry_run": True, "conversationId": cid, "target_title": target_title}
        else:
            try:
                ag_res = update_agy_conversation_title_via_ls_env(conversation_id=cid, title=target_title)
                if ag_res.get("ok"):
                    update_group(gid, agy_conversation_title=ag_res.get("title") or target_title, home=home)
                    result["agy"] = ag_res
                elif ag_res.get("skipped"):
                    result["agy"] = {**ag_res, "pending_agy_sync": True}
                else:
                    result["agy"] = ag_res
                    result["ok"] = False
            except Exception as exc:
                result["agy"] = {"ok": False, "conversationId": cid, "error": str(exc)}
                result["ok"] = False

    return result


def cmd_sync_title(args: argparse.Namespace) -> int:
    if args.all:
        if args.title is not None:
            raise ValueError("--title cannot be combined with --all")
        items = [g for g in list_groups(include_archived=False, home=args.home) if g.get("status") == "active"]
        results = [
            _sync_title_for_group(
                rec,
                explicit_title=None,
                role=args.role,
                dry_run=args.dry_run,
                home=args.home,
                codex_home=Path(args.codex_home),
            )
            for rec in items
            if rec.get("synced_title") and not is_placeholder_title(rec.get("synced_title"))
        ]
        all_ok = all(item.get("ok") for item in results)
        return _emit({"ok": all_ok, "count": len(results), "results": results}, code=0 if all_ok else 1)

    if not args.group_id:
        raise ValueError("sync-title requires group_id (or pass --all)")
    resolved_gid = _resolve_cli_group_id(args.group_id, dsh_home=args.dsh_home, home=args.home)
    rec = get_group(resolved_gid, home=args.home)
    res = _sync_title_for_group(
        rec,
        explicit_title=args.title,
        role=args.role,
        dry_run=args.dry_run,
        home=args.home,
        codex_home=Path(args.codex_home),
    )
    return _emit(res, code=0 if res.get("ok") else 1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", default=None, help="Override bridge state dir (default: ~/.local/share/agy-codex-bridge)")
    parser.add_argument("--codex-home", default=str(CODEX_DIRECTORY), help="Override ~/.codex path")
    parser.add_argument("--agy-home", default=str(AGY_APP_HOME), help="Override ~/.gemini/antigravity path")
    parser.add_argument("--dsh-home", default=str(DEFAULT_DSH_HOME), help="Override ~/.dsh path")
    parser.add_argument("--dsh-host-url", default=DEFAULT_DSH_HOST_URL, help="DSH Host loopback URL (default: http://127.0.0.1:19387)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Read-only environment check for AGY, Codex Desktop, optional Ego Lite & DSH")
    p_doc.set_defaults(func=cmd_doctor)

    p_pair = sub.add_parser("pair", help="Pair an AGY conversation with a real Codex Desktop thread in one command")
    p_pair.add_argument("--project", default=None, help="Absolute project path (defaults to current working directory)")
    p_pair.add_argument("--agy-conversation", default=None, help="AGY conversation UUID (auto-detects latest healthy chat if omitted)")
    p_pair.add_argument("--group-id", default=None, help="Optional explicit group_id (auto-derived if omitted)")
    p_pair.add_argument("--name", default=None, help="Human-readable project name")
    p_pair.add_argument("--session-title", default=None, help="Optional title for newly created Codex thread")
    p_pair.add_argument("--reuse-existing", action="store_true", help="Reuse latest Codex thread in cwd if found")
    p_pair.add_argument("--force-new-codex", action="store_true", help="Always create a fresh Codex thread")
    p_pair.add_argument("--skip-codex-app-register", action="store_true", help="Skip calling codex app <path>")
    p_pair.add_argument("--codex-full-access", action="store_true", help="Request danger-full-access + never on new Codex thread")
    p_pair.add_argument("--one-way", action="store_true", help="Mention one-way mode in Codex handshake prompt")
    p_pair.add_argument("--dry-run", action="store_true")
    p_pair.set_defaults(func=cmd_pair)

    p_boot = sub.add_parser("bootstrap", help="Bootstrap DSH + Codex (+ optional AGY) collaboration group")
    p_boot.add_argument("--project", default=None, help="Absolute project path (defaults to current working directory)")
    p_boot.add_argument("--dsh-session", default=None, help="DSH session ID (defaults to DSH_SESSION_ID env)")
    p_boot.add_argument("--dsh-workspace", default=None, help="Optional DSH workspace ID")
    p_boot.add_argument("--dsh-host-url", default=DEFAULT_DSH_HOST_URL, help="DSH Host loopback URL")
    p_boot.add_argument("--group-id", default=None, help="Optional explicit group_id")
    p_boot.add_argument("--name", default=None, help="Human-readable project name")
    p_boot.add_argument("--session-title", default=None, help="Optional title for created threads/conversations")
    p_boot.add_argument("--reuse-existing", action="store_true", help="Reuse latest Codex/AGY sessions in cwd when available")
    p_boot.add_argument("--force-new-peers", action="store_true", help="Force creating fresh peer sessions")
    p_boot.add_argument("--skip-codex-app-register", action="store_true", help="Skip calling codex app <path>")
    p_boot.add_argument("--codex-full-access", action="store_true", help="Request danger-full-access + never on new Codex thread")
    p_boot.add_argument("--skip-agy", action="store_true", help="Only bind DSH + Codex without pairing AGY")
    p_boot.add_argument("--dry-run", action="store_true")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_grp = sub.add_parser("group", help="Manage AGY <-> Codex <-> DSH collaboration groups")
    grp_sub = p_grp.add_subparsers(dest="group_cmd", required=True)

    p_gi = grp_sub.add_parser("init", help="Create a new collaboration group")
    p_gi.add_argument("group_id")
    p_gi.add_argument("--project", required=True, help="Absolute project root path")
    p_gi.add_argument("--name", default=None)
    p_gi.add_argument("--dsh-host-url", default=DEFAULT_DSH_HOST_URL)
    p_gi.add_argument("--agy-hostname", default=DEFAULT_AGY_HOSTNAME)
    p_gi.add_argument("--max-hops", type=int, default=DEFAULT_MAX_AUTO_HOPS)
    p_gi.set_defaults(func=cmd_group_init)

    p_gb = grp_sub.add_parser("bind", help="Bind native frontend session/project IDs to a group")
    p_gb.add_argument("group_id")
    p_gb.add_argument("--dsh-workspace", default=None)
    p_gb.add_argument("--dsh-session", default=None)
    p_gb.add_argument("--dsh-host-url", default=None)
    p_gb.add_argument("--codex-project", default=None)
    p_gb.add_argument("--codex-thread", default=None)
    p_gb.add_argument("--codex-perm-verified", type=lambda v: v.lower() == "true", default=None)
    p_gb.add_argument("--agy-project", default=None)
    p_gb.add_argument("--agy-conversation", default=None)
    p_gb.add_argument("--agy-title", default=None)
    p_gb.add_argument("--agy-hostname", default=None)
    p_gb.add_argument("--ego-space-dsh", type=int, default=None)
    p_gb.add_argument("--ego-space-codex", type=int, default=None)
    p_gb.add_argument("--ego-space-agy", type=int, default=None)
    p_gb.add_argument("--max-hops", type=int, default=None, help="Update group policy.max_auto_hops (1..40)")
    p_gb.add_argument("--status", choices=("active", "paused", "archived"), default=None)
    p_gb.add_argument("--allow-rebind", action="store_true", help="Allow moving an ID already owned by another active group")
    p_gb.set_defaults(func=cmd_group_bind)

    p_gl = grp_sub.add_parser("list", help="List collaboration groups (compact newest-first by default)")
    p_gl.add_argument("--all", action="store_true", help="Include archived groups")
    p_gl.add_argument("--session", default=None, help="Filter to the group owning this DSH/Codex/AGY session ID")
    p_gl.add_argument("--full", action="store_true", help="Include full dedupe history arrays")
    p_gl.set_defaults(func=cmd_group_list)

    p_gs = grp_sub.add_parser("show", help="Show one collaboration group")
    p_gs.add_argument("group_id")
    p_gs.add_argument("--full", action="store_true", help="Include full dedupe history array")
    p_gs.set_defaults(func=cmd_group_show)

    p_chk = sub.add_parser("check", help="Read-only health check for bound DSH, Codex & AGY sessions")
    p_chk.add_argument("group_id", help="Group ID, or 'auto'")
    p_chk.add_argument("--check-ego", action="store_true", help="Also query optional Ego managed spaces")
    p_chk.set_defaults(func=cmd_check)

    p_send = sub.add_parser("send", help="Send a direct frontend handoff between bound AGY, Codex & DSH sessions")
    p_send.add_argument("group_id", help="Group ID, or 'auto'")
    p_send.add_argument("--from", dest="from_peer", required=True, choices=ROLES)
    p_send.add_argument("--to", dest="to_peer", required=True, choices=ROLES)
    p_send.add_argument("--for-dsh-session", default=None, help="Explicit DSH session ID for group auto resolution")
    p_send.add_argument("--message", default=None, help="Inline text (otherwise read from --message-file or stdin)")
    p_send.add_argument("--message-file", default=None, help="Read UTF-8 message body from a local file")
    p_send.add_argument("--message-id", default=None)
    p_send.add_argument("--hop", type=int, default=1)
    p_send.add_argument(
        "--kind",
        choices=("auto", "dispatch", "reply"),
        default="auto",
        help="Semantic intent: auto (pair-history aware), dispatch (require reply), or reply (report without bounce)",
    )
    p_send.add_argument("--one-way", action="store_true", help="Do not require reply from target peer")
    p_send.add_argument("--no-reply-footer", action="store_true", help="Alias for --one-way")
    p_send.add_argument(
        "--agy-transport",
        choices=("auto", "inbox", "ego"),
        default="auto",
        help="Delivery channel when --to agy: auto (Ego if installed, else local-inbox), inbox, or ego",
    )
    p_send.add_argument(
        "--dsh-mode",
        choices=("auto", "followup", "steer"),
        default="auto",
        help="Delivery mode when --to dsh host relay",
    )
    p_send.add_argument(
        "--dsh-transport",
        choices=("auto", "native-host", "inbox", "native-frontend"),
        default="auto",
        help="Delivery channel when --to dsh: auto (native-host then inbox fallback), native-host, inbox, or native-frontend",
    )
    p_send.add_argument(
        "--codex-idle-mode",
        choices=("start", "refuse"),
        default="start",
        help="When target Codex thread is idle: start next turn on same thread (default) or refuse",
    )
    p_send.add_argument("--require-full-access", action="store_true")
    p_send.add_argument("--skip-agy-db-check", action="store_true", help="Bypass local AGY summary DB precheck")
    p_send.add_argument("--wait", action="store_true", help="Wait for Codex reply (zero-Ego closed loop via thread/read + inbox)")
    p_send.add_argument("--timeout", type=float, default=600.0, help="Wait timeout in seconds when --wait is set")
    p_send.add_argument("--poll-interval", type=float, default=1.5, help="Poll interval seconds when --wait is set")
    p_send.add_argument("--dry-run", action="store_true")
    p_send.set_defaults(func=cmd_send)

    p_wait = sub.add_parser("wait", help="Wait for peer reply via local inbox and/or Codex turn completion")
    p_wait.add_argument("group_id", help="Group ID, or 'auto'")
    p_wait.add_argument("--for-role", choices=ROLES, default="agy")
    p_wait.add_argument("--turn-id", default=None, help="Codex turn ID to monitor when --for-role agy|dsh")
    p_wait.add_argument("--timeout", type=float, default=600.0)
    p_wait.add_argument("--poll-interval", type=float, default=1.5)
    p_wait.set_defaults(func=cmd_wait)

    p_inb = sub.add_parser("inbox", help="Read local inbox messages for a group")
    p_inb.add_argument("group_id", help="Group ID, or 'auto'")
    p_inb.add_argument("--for-role", choices=ROLES, default=None)
    p_inb.add_argument("--unread", action="store_true")
    p_inb.add_argument("--mark-read", action="store_true")
    p_inb.set_defaults(func=cmd_inbox)

    p_to = sub.add_parser(
        "takeover",
        help="Replace one bound peer session (dsh|agy|codex) in an active group with a healthy replacement",
    )
    p_to.add_argument("--role", choices=ROLES, default=None, help="Peer role to replace (dsh|agy|codex)")
    p_to.add_argument("--group", default=None, help="Explicit group_id (otherwise resolved by --old-session or cwd)")
    p_to.add_argument("--project", default=None, help="Project directory path (defaults to cwd)")
    p_to.add_argument("--old-session", default=None, help="Previous bound session ID being replaced")
    p_to.add_argument("--new-session", default=None, help="New replacement session ID")
    p_to.add_argument("--new-title", default=None, help="Optional replacement title for AGY")
    p_to.add_argument("--dsh-workspace", default=None, help="Optional replacement DSH workspace ID when --role dsh")
    p_to.add_argument("--skip-peer-check", action="store_true", help="Skip local peer existence/cwd verification")
    p_to.add_argument("--allow-rebind", action="store_true", help="Allow moving an ID already owned by another active group")
    p_to.add_argument("--create", action="store_true", help="Create a fresh peer session instead of reusing existing")
    p_to.add_argument("--no-auto-create", action="store_true", help="Fail instead of auto-creating")
    p_to.add_argument("--codex-full-access", action="store_true", help="Pass danger-full-access + never if creating Codex thread")
    p_to.add_argument("--notify", action="store_true", help="Notify peer sessions after takeover")
    p_to.add_argument("--dry-run", action="store_true")
    p_to.set_defaults(func=cmd_takeover)

    p_cx = sub.add_parser("codex", help="Inspect loaded Codex Desktop threads & replies")
    cx_sub = p_cx.add_subparsers(dest="codex_cmd", required=True)
    p_cx_list = cx_sub.add_parser("list", help="List loaded visible Codex Desktop threads")
    p_cx_list.set_defaults(func=cmd_codex_list)
    p_cx_last = cx_sub.add_parser("last", help="Read latest turn status and reply text from bound Codex thread")
    p_cx_last.add_argument("group_id", help="Group ID, or 'auto'")
    p_cx_last.add_argument("--turn-id", default=None, help="Optional specific turn ID")
    p_cx_last.set_defaults(func=cmd_codex_last)

    p_sp = sub.add_parser("spaces", help="Inspect or clean up optional Ego spaces managed by this bridge")
    sp_sub = p_sp.add_subparsers(dest="spaces_cmd", required=True)
    p_sp_st = sp_sub.add_parser("status", help="List managed agy-codex:* spaces (read-only)")
    p_sp_st.add_argument("--group-id", default=None)
    p_sp_st.set_defaults(func=cmd_spaces_status)

    p_sp_cl = sp_sub.add_parser("cleanup", help="Close only agy-codex:<group>:* non-user Ego spaces")
    p_sp_cl.add_argument("group_id")
    p_sp_cl.add_argument("--dry-run", action="store_true")
    p_sp_cl.set_defaults(func=cmd_spaces_cleanup)

    p_st = sub.add_parser("sync-title", help="Sync collaboration title to Codex and/or AGY")
    p_st.add_argument("group_id", nargs="?", default=None, help="Group ID, or 'auto'")
    p_st.add_argument("--title", default=None, help="Latest title to persist and sync")
    p_st.add_argument("--role", choices=("all", "codex", "agy"), default="all")
    p_st.add_argument("--all", action="store_true", help="Sync all active groups that have synced_title")
    p_st.add_argument("--dry-run", action="store_true")
    p_st.set_defaults(func=cmd_sync_title)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
