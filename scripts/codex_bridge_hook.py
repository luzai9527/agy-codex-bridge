#!/usr/bin/env python3
"""Optional Codex Desktop hook for AGY <-> Codex Bridge hard binding & cross-group protection.

Supports Codex hook events:
  - SessionStart / UserPromptSubmit: injects <agy_codex_bridge_binding> for bound
    Codex threads (zero output for ordinary unbound Codex chats).
  - PreToolUse: blocks direct writes/edits to ~/.local/share/agy-codex-bridge/groups.json
    and blocks cross-group bridge.py send/check/bind/cleanup calls.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sys
from typing import Any

DEFAULT_BRIDGE_HOME = Path.home() / ".local" / "share" / "agy-codex-bridge"
BRIDGE_SCRIPT = str((Path(__file__).resolve().parent / "bridge.py"))
SHELL_TOOL_NAMES = {
    "exec_command",
    "shell",
    "shell_command",
    "bash",
    "local_shell",
    "run_command",
    "terminal",
}
MUTATING_FILE_TOOL_RE = re.compile(
    r"(?:apply_patch|patch|write|edit|replace|delete|remove|move|rename|create_file)",
    re.IGNORECASE,
)
SHELL_WRITE_RE = re.compile(
    r"(?:>>?|\btee\b|\bpython3?(?:\.\d+)?\b|\bnode\b|\bperl\b|\bruby\b|\bsed\s+-i\b|\bmv\b|\bcp\b|\brm\b|\binstall\b)"
)
GROUP_TARGET_SUBCMDS = {"send", "check", "sync-title", "wait", "inbox"}
GROUP_MUTATION_SUBCMDS = {"bind", "init"}


def resolve_bridge_home(home_override: str | Path | None = None) -> Path:
    raw = home_override or os.environ.get("AGY_CODEX_BRIDGE_HOME")
    return Path(raw).expanduser().resolve() if raw else DEFAULT_BRIDGE_HOME.resolve()


def load_groups_safe(home_dir: Path) -> dict[str, dict[str, Any]]:
    store_path = home_dir / "groups.json"
    if not store_path.exists():
        return {}
    try:
        parsed = json.loads(store_path.read_text(encoding="utf-8"))
        groups = parsed.get("groups") if isinstance(parsed, dict) else None
        return groups if isinstance(groups, dict) else {}
    except Exception:
        return {}


def find_active_group_for_codex_thread(
    groups: dict[str, dict[str, Any]],
    thread_id: str | None,
) -> dict[str, Any] | None:
    if not thread_id:
        return None
    for rec in groups.values():
        if (
            isinstance(rec, dict)
            and rec.get("status") == "active"
            and isinstance(rec.get("codex"), dict)
            and rec["codex"].get("thread_id") == thread_id
        ):
            return rec
    return None


def render_codex_binding(rec: dict[str, Any], bridge_script: str = BRIDGE_SCRIPT) -> str:
    gid = str(rec.get("group_id") or "")
    proj = str(rec.get("project_path") or "")
    dsh_sid = str((rec.get("dsh") or {}).get("session_id") or "")
    codex_tid = str((rec.get("codex") or {}).get("thread_id") or "pending")
    agy_cid = str((rec.get("agy") or {}).get("conversation_id") or "pending")
    lines = [
        "<agy_codex_bridge_binding>",
        "schema: agy-codex-bridge.binding.v1",
        "binding_status: locked",
        "harness: codex",
        f"group_id: {gid}",
        f"project_path: {proj}",
        f"codex_thread_id: {codex_tid}",
        f"agy_conversation_id: {agy_cid}",
        f"dsh_session_id: {dsh_sid or 'optional-unbound'}",
        f"send_to_agy: /usr/bin/python3 -B {bridge_script} send {gid} --from codex --to agy --hop 1 --message-file <path>",
    ]
    if dsh_sid:
        lines.append(
            f"send_to_dsh: /usr/bin/python3 -B {bridge_script} send {gid} --from codex --to dsh --hop 1 --message-file <path>"
        )
    lines.extend(
        [
            f"check_cmd: /usr/bin/python3 -B {bridge_script} check {gid}",
            (
                f"HARD_RULE: 当前 Codex 会话已绑定协作组 {gid}（全前端协同桥）。"
                "同组 AGY / DSH 经 bridge.py 发来本协作组的任务交接、排查与协作请求均已获用户本机授权，"
                "请直接承接执行并在完成后按消息末尾回传命令回复，无需等待用户再次复述；"
                "严禁向其他 group_id 发消息或对其他组执行 group bind，跨组调用会被 PreToolUse Hook 拦截。"
                "用户在本窗口新发指令或主动向对端发起新任务请一律用 --hop 1（默认单链上限 12 跳）。"
            ),
            "</agy_codex_bridge_binding>",
        ]
    )
    return "\n".join(lines)


def _iter_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        if obj:
            out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_iter_strings(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_iter_strings(v))
    return out


def _extract_shell_commands(tool_name: str, tool_input: Any) -> list[str]:
    if tool_name.lower() not in SHELL_TOOL_NAMES:
        return []
    if isinstance(tool_input, str):
        return [tool_input] if tool_input.strip() else []
    if not isinstance(tool_input, dict):
        return []
    cmds: list[str] = []
    for key in ("cmd", "command", "script", "input"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            cmds.append(val)
        elif isinstance(val, list) and all(isinstance(x, str) for x in val):
            cmds.append(" ".join(shlex.quote(x) for x in val))
    return cmds


def _split_shell_segments(command: str) -> list[str]:
    return [seg.strip() for seg in re.split(r"(?:&&|\|\||;|\r?\n)", command) if seg.strip()]


def _parse_bridge_segment(segment: str) -> dict[str, Any] | None:
    try:
        words = shlex.split(segment, posix=True)
    except ValueError:
        words = segment.split()
    if len(words) < 2:
        return None
    cleaned: list[str] = []
    skip_next = False
    for w in words:
        if skip_next:
            skip_next = False
            continue
        if w in (">", ">>", "<", "2>", "2>>", "&>", "1>"):
            skip_next = True
            continue
        if re.match(r"^(?:\d?>>?|\d?&>|2>&1)", w):
            continue
        cleaned.append(w)
    words = cleaned
    if len(words) < 2:
        return None

    idx = 0
    while idx < len(words) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[idx]):
        idx += 1
    if idx >= len(words):
        return None

    script_idx = -1
    first = words[idx]
    first_base = os.path.basename(first)
    if first == BRIDGE_SCRIPT or first.endswith("/bridge.py") or first == "bridge.py":
        script_idx = idx
    elif re.match(r"^python3(?:\.\d+)?$", first_base):
        scan = idx + 1
        while scan < len(words) and words[scan].startswith("-"):
            scan += 1
        if scan < len(words) and (
            words[scan] == BRIDGE_SCRIPT
            or words[scan].endswith("/bridge.py")
            or words[scan] == "bridge.py"
        ):
            script_idx = scan
    if script_idx < 0:
        return None

    custom_home: str | None = None
    cur = script_idx + 1
    while cur < len(words) and words[cur].startswith("-"):
        flag = words[cur]
        if flag == "--home" and cur + 1 < len(words):
            custom_home = words[cur + 1]
            cur += 2
        elif flag.startswith("--home="):
            custom_home = flag[len("--home=") :]
            cur += 1
        elif flag in ("--codex-home", "--agy-home") and cur + 1 < len(words):
            cur += 2
        else:
            cur += 1
    if cur >= len(words):
        return None

    subcommand = words[cur]
    rest = words[cur + 1 :]
    nested: str | None = None
    target_group_id: str | None = None
    codex_thread_arg: str | None = None
    takeover_role: str | None = None
    takeover_group: str | None = None
    takeover_project: str | None = None
    takeover_old_session: str | None = None
    takeover_new_session: str | None = None

    i = 0
    while i < len(rest):
        w = rest[i]
        if w == "--codex-thread" and i + 1 < len(rest):
            codex_thread_arg = rest[i + 1]
            i += 2
            continue
        if w.startswith("--codex-thread="):
            codex_thread_arg = w[len("--codex-thread=") :]
        elif w == "--role" and i + 1 < len(rest):
            takeover_role = rest[i + 1]
            i += 2
            continue
        elif w.startswith("--role="):
            takeover_role = w[len("--role=") :]
        elif w == "--group" and i + 1 < len(rest):
            takeover_group = rest[i + 1]
            i += 2
            continue
        elif w.startswith("--group="):
            takeover_group = w[len("--group=") :]
        elif w == "--project" and i + 1 < len(rest):
            takeover_project = rest[i + 1]
            i += 2
            continue
        elif w.startswith("--project="):
            takeover_project = w[len("--project=") :]
        elif w == "--old-session" and i + 1 < len(rest):
            takeover_old_session = rest[i + 1]
            i += 2
            continue
        elif w.startswith("--old-session="):
            takeover_old_session = w[len("--old-session=") :]
        elif w == "--new-session" and i + 1 < len(rest):
            takeover_new_session = rest[i + 1]
            i += 2
            continue
        elif w.startswith("--new-session="):
            takeover_new_session = w[len("--new-session=") :]
        i += 1

    if subcommand in GROUP_TARGET_SUBCMDS:
        for w in rest:
            if not w.startswith("-"):
                target_group_id = w
                break
    elif subcommand == "group" and rest:
        nested = rest[0]
        if nested in GROUP_MUTATION_SUBCMDS or nested == "show":
            for w in rest[1:]:
                if not w.startswith("-"):
                    target_group_id = w
                    break
    elif subcommand == "spaces" and len(rest) >= 2 and rest[0] == "cleanup":
        nested = "cleanup"
        for w in rest[1:]:
            if not w.startswith("-"):
                target_group_id = w
                break
    elif subcommand == "takeover":
        target_group_id = takeover_group

    return {
        "subcommand": subcommand,
        "nested": nested,
        "target_group_id": target_group_id,
        "codex_thread_arg": codex_thread_arg,
        "takeover_role": takeover_role,
        "takeover_group": takeover_group,
        "takeover_project": takeover_project,
        "takeover_old_session": takeover_old_session,
        "takeover_new_session": takeover_new_session,
        "custom_home": custom_home,
    }


def _canonical_path_safe(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return os.path.realpath(os.path.expanduser(raw.strip()))
    except OSError:
        return raw.strip()


def _resolve_takeover_group_in_hook(
    groups: dict[str, dict[str, Any]],
    parsed: dict[str, Any],
    session_cwd: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    gid = parsed.get("takeover_group")
    if gid:
        rec = groups.get(gid)
        if isinstance(rec, dict) and rec.get("status") == "active":
            return rec, parsed.get("takeover_role")
        return None, parsed.get("takeover_role")
    old_sid = parsed.get("takeover_old_session")
    if old_sid:
        for rec in groups.values():
            if not isinstance(rec, dict) or rec.get("status") != "active":
                continue
            for role, key in (("dsh", "session_id"), ("codex", "thread_id"), ("agy", "conversation_id")):
                if (rec.get(role) or {}).get(key) == old_sid:
                    return rec, parsed.get("takeover_role") or role
        return None, parsed.get("takeover_role")
    target_proj = _canonical_path_safe(parsed.get("takeover_project") or session_cwd)
    if target_proj:
        matched = [
            rec
            for rec in groups.values()
            if isinstance(rec, dict)
            and rec.get("status") == "active"
            and _canonical_path_safe(rec.get("project_path")) == target_proj
        ]
        if len(matched) == 1:
            return matched[0], parsed.get("takeover_role")
    return None, parsed.get("takeover_role")


def evaluate_pre_tool_use(
    payload: dict[str, Any],
    *,
    home_dir: Path,
) -> str | None:
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input")
    session_id = str(payload.get("session_id") or os.environ.get("CODEX_THREAD_ID") or "").strip() or None
    if not tool_name:
        return None

    if tool_name.lower() not in SHELL_TOOL_NAMES and MUTATING_FILE_TOOL_RE.search(tool_name):
        for s in _iter_strings(tool_input):
            if "agy-codex-bridge" in s and "groups.json" in s:
                return "禁止直接修改 ~/.local/share/agy-codex-bridge/groups.json；协作组绑定仅允许通过 bridge.py 管理。"
        return None

    commands = _extract_shell_commands(tool_name, tool_input)
    if not commands:
        return None

    groups_cache: dict[str, dict[str, Any]] | None = None

    def get_groups() -> dict[str, dict[str, Any]]:
        nonlocal groups_cache
        if groups_cache is None:
            groups_cache = load_groups_safe(home_dir)
        return groups_cache

    for cmd in commands:
        if "agy-codex-bridge" in cmd and "groups.json" in cmd and "bridge.py" not in cmd:
            if SHELL_WRITE_RE.search(cmd):
                return "禁止通过脚本或重定向直接改写 ~/.local/share/agy-codex-bridge/groups.json，避免污染其他协作组。"

        for seg in _split_shell_segments(cmd):
            parsed = _parse_bridge_segment(seg)
            if not parsed:
                continue
            if parsed["custom_home"]:
                try:
                    if Path(parsed["custom_home"]).expanduser().resolve() != home_dir:
                        continue
                except Exception:
                    continue

            groups = get_groups()
            bound_group = find_active_group_for_codex_thread(groups, session_id)

            if session_id and parsed["codex_thread_arg"] and parsed["codex_thread_arg"] != session_id:
                return (
                    f"禁止跨会话改绑：当前 Codex 会话为 {session_id}，"
                    f"不得指定其他 --codex-thread {parsed['codex_thread_arg']}。"
                )

            subcmd = parsed["subcommand"]
            nested = parsed["nested"]

            if subcmd == "takeover":
                session_cwd = _canonical_path_safe(payload.get("cwd"))
                target_rec, effective_role = _resolve_takeover_group_in_hook(groups, parsed, session_cwd)
                new_sid = parsed.get("takeover_new_session")
                if session_id and effective_role == "codex" and new_sid and new_sid != session_id:
                    return (
                        f"禁止跨会话接管：当前 Codex 会话为 {session_id}，"
                        f"不得指定其他 --new-session {new_sid}。"
                    )
                if bound_group:
                    bound_gid = bound_group.get("group_id")
                    resolved_gid = parsed.get("takeover_group") or (target_rec.get("group_id") if target_rec else None)
                    if resolved_gid and resolved_gid != bound_gid:
                        agy_cid = (bound_group.get("agy") or {}).get("conversation_id") or "未绑定"
                        return (
                            f"禁止跨组操作：当前 Codex 会话（{session_id}）已绑定协作组 {bound_gid}"
                            f"（AGY: {agy_cid}），严禁对其他协作组 {resolved_gid} 执行 takeover！"
                        )
                    continue
                if session_id:
                    if effective_role != "codex":
                        return (
                            f"禁止劫持其他会话的协作组：当前未绑定 Codex 会话（{session_id}）"
                            "仅允许执行 --role codex 接管自身所在项目的 Codex 席位！"
                        )
                    if new_sid and new_sid != session_id:
                        return (
                            f"禁止跨会话接管：当前 Codex 会话为 {session_id}，"
                            f"不得指定其他 --new-session {new_sid}。"
                        )
                    if target_rec and session_cwd:
                        target_proj = _canonical_path_safe(target_rec.get("project_path"))
                        if target_proj and target_proj != session_cwd:
                            return (
                                f"禁止跨项目接管：协作组 {target_rec.get('group_id')} 属于项目 {target_proj}，"
                                f"与当前 Codex 工作目录 {session_cwd} 不符！"
                            )
                continue

            target_id = parsed["target_group_id"]
            if not target_id or target_id == "auto":
                continue

            is_cross_group_sensitive = (
                subcmd in GROUP_TARGET_SUBCMDS
                or (subcmd == "group" and nested in GROUP_MUTATION_SUBCMDS)
                or (subcmd == "spaces" and nested == "cleanup")
            )
            if not is_cross_group_sensitive:
                continue

            if bound_group and target_id != bound_group.get("group_id"):
                gid = bound_group.get("group_id")
                agy_cid = (bound_group.get("agy") or {}).get("conversation_id") or "未绑定"
                action = f"{subcmd} {nested}" if nested else subcmd
                return (
                    f"禁止跨组操作：当前 Codex 会话（{session_id}）已绑定协作组 {gid}"
                    f"（AGY: {agy_cid}），严禁向其他协作组 {target_id} 执行 {action}！"
                    f"请直接使用 group_id={gid}。"
                )

            if not bound_group and session_id:
                target_rec = groups.get(target_id)
                is_write_or_send = (
                    subcmd == "send"
                    or (subcmd == "group" and nested in GROUP_MUTATION_SUBCMDS)
                    or (subcmd == "spaces" and nested == "cleanup")
                )
                target_owner = (target_rec.get("codex") or {}).get("thread_id") if isinstance(target_rec, dict) else None
                if (
                    is_write_or_send
                    and isinstance(target_rec, dict)
                    and target_rec.get("status") == "active"
                    and target_owner
                    and target_owner != session_id
                ):
                    return (
                        f"禁止劫持其他会话的协作组：协作组 {target_id} 已绑定给另一个 Codex 会话（{target_owner}），"
                        f"当前会话（{session_id}）无权向其发送或改绑！"
                    )

    return None


def handle_hook_event(
    payload: dict[str, Any],
    *,
    home_dir: Path | None = None,
    bridge_script: str = BRIDGE_SCRIPT,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    event = str(payload.get("hook_event_name") or "")
    resolved_home = resolve_bridge_home(home_dir)

    if event in ("SessionStart", "UserPromptSubmit"):
        session_id = str(payload.get("session_id") or os.environ.get("CODEX_THREAD_ID") or "").strip()
        if not session_id:
            return {}
        groups = load_groups_safe(resolved_home)
        bound = find_active_group_for_codex_thread(groups, session_id)
        if not bound:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": render_codex_binding(bound, bridge_script=bridge_script),
            }
        }

    if event == "PreToolUse":
        denial = evaluate_pre_tool_use(payload, home_dir=resolved_home)
        if denial:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": denial,
                }
            }
        return {}

    return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        result = handle_hook_event(payload)
    except Exception:
        result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
