#!/usr/bin/env python3
"""Registry, locking, dedupe, hop guard, inbox, and Ego space planning for Tri-Harness Bridge."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import tempfile
from typing import Any, Iterator

ROLES = ("dsh", "agy", "codex")
GROUP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MANAGED_SPACE_PREFIX = "agy-codex:"
DEFAULT_DSH_HOST_URL = "http://127.0.0.1:19387"
DEFAULT_AGY_HOSTNAME = socket.gethostname() or "local"
DEFAULT_MAX_AUTO_HOPS = 12
MAX_ALLOWED_AUTO_HOPS = 40
BRIDGE_HEADER_TAG = "[AGY-CODEX-BRIDGE]"
MAX_DEDUPE_ENTRIES = 500
MAX_INBOX_FILES = 200
DEFAULT_BRIDGE_SCRIPT = str((Path(__file__).resolve().parent / "bridge.py"))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def bridge_home(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser().resolve()
    env = os.environ.get("AGY_CODEX_BRIDGE_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".local" / "share" / "agy-codex-bridge").resolve()


def validate_group_id(group_id: str) -> str:
    if not isinstance(group_id, str) or not GROUP_ID_RE.fullmatch(group_id):
        raise ValueError(
            f"Invalid group_id {group_id!r}: expected lowercase [a-z0-9][a-z0-9._-]{{0,63}}"
        )
    return group_id


def validate_role(role: str) -> str:
    if role not in ROLES:
        raise ValueError(f"Invalid role {role!r}: expected one of {ROLES}")
    return role


def canonical_project_path(project_path: str | Path) -> str:
    p = Path(project_path).expanduser()
    if not p.is_absolute():
        raise ValueError(f"project_path must be absolute: {project_path!r}")
    return str(p.resolve())


def space_name_for(group_id: str, role: str) -> str:
    validate_group_id(group_id)
    validate_role(role)
    return f"{MANAGED_SPACE_PREFIX}{group_id}:{role}"


def default_ego_spaces(group_id: str) -> dict[str, dict[str, Any]]:
    validate_group_id(group_id)
    purposes = {
        "dsh": "Optional DSH -> AGY / browser coordination space",
        "agy": "Optional AGY browser automation space",
        "codex": "Optional Codex -> AGY remote-control wakeup space",
    }
    return {
        role: {
            "name": space_name_for(group_id, role),
            "space_id": None,
            "role": role,
            "purpose": purposes[role],
        }
        for role in ROLES
    }


def _ensure_home(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(home, 0o700)
    except OSError:
        pass


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def groups_file(home: Path) -> Path:
    return home / "groups.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _ensure_home(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _load_store_unlocked(home: Path) -> dict[str, Any]:
    path = groups_file(home)
    if not path.exists():
        return {"schema_version": 1, "groups": {}}
    with path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict) or not isinstance(raw.get("groups"), dict):
        raise RuntimeError(f"Corrupted registry store: {path}")
    return raw


def init_group(
    group_id: str,
    project_path: str | Path,
    *,
    project_name: str | None = None,
    dsh_host_url: str = DEFAULT_DSH_HOST_URL,
    agy_hostname: str = DEFAULT_AGY_HOSTNAME,
    max_auto_hops: int = DEFAULT_MAX_AUTO_HOPS,
    home: Path | None = None,
) -> dict[str, Any]:
    validate_group_id(group_id)
    if (
        not isinstance(max_auto_hops, int)
        or isinstance(max_auto_hops, bool)
        or max_auto_hops < 1
        or max_auto_hops > MAX_ALLOWED_AUTO_HOPS
    ):
        raise ValueError(f"max_auto_hops must be an integer between 1 and {MAX_ALLOWED_AUTO_HOPS}")
    canonical = canonical_project_path(project_path)
    root = bridge_home(home)
    _ensure_home(root)
    with file_lock(root / "groups.lock"):
        store = _load_store_unlocked(root)
        if group_id in store["groups"]:
            raise ValueError(f"Group {group_id!r} already exists")
        now = utc_now_iso()
        record = {
            "group_id": group_id,
            "project_name": (project_name or Path(canonical).name).strip(),
            "project_path": canonical,
            "status": "active",
            "synced_title": None,
            "created_at": now,
            "updated_at": now,
            "dsh": {
                "host_url": dsh_host_url.rstrip("/"),
                "workspace_id": None,
                "session_id": None,
            },
            "codex": {
                "project_id": None,
                "thread_id": None,
                "thread_title": None,
                "permission_verified": False,
            },
            "agy": {
                "project_id": None,
                "conversation_id": None,
                "conversation_title": None,
                "remote_hostname": agy_hostname,
            },
            "ego_spaces": default_ego_spaces(group_id),
            "policy": {
                "max_auto_hops": max_auto_hops,
                "header_tag": BRIDGE_HEADER_TAG,
            },
            "dedupe": [],
        }
        store["groups"][group_id] = record
        _atomic_write_json(groups_file(root), store)
        return record


def get_group(group_id: str, *, home: Path | None = None) -> dict[str, Any]:
    validate_group_id(group_id)
    root = bridge_home(home)
    with file_lock(root / "groups.lock"):
        store = _load_store_unlocked(root)
        if group_id not in store["groups"]:
            raise KeyError(f"Group {group_id!r} not found")
        return store["groups"][group_id]


def list_groups(*, include_archived: bool = False, home: Path | None = None) -> list[dict[str, Any]]:
    root = bridge_home(home)
    with file_lock(root / "groups.lock"):
        store = _load_store_unlocked(root)
        items = list(store["groups"].values())
    if not include_archived:
        items = [g for g in items if g.get("status") != "archived"]
    return sorted(items, key=lambda g: g.get("updated_at", ""), reverse=True)


def update_group(
    group_id: str,
    *,
    dsh_workspace_id: str | None = None,
    dsh_session_id: str | None = None,
    dsh_host_url: str | None = None,
    codex_project_id: str | None = None,
    codex_thread_id: str | None = None,
    codex_thread_title: str | None = None,
    codex_permission_verified: bool | None = None,
    agy_project_id: str | None = None,
    agy_conversation_id: str | None = None,
    agy_conversation_title: str | None = None,
    agy_remote_hostname: str | None = None,
    synced_title: str | None = None,
    ego_space_ids: dict[str, int | None] | None = None,
    max_auto_hops: int | None = None,
    status: str | None = None,
    last_takeover: dict[str, Any] | None = None,
    allow_rebind: bool = False,
    home: Path | None = None,
) -> dict[str, Any]:
    validate_group_id(group_id)
    if status is not None and status not in ("active", "paused", "archived"):
        raise ValueError(f"Invalid status: {status!r}")
    if max_auto_hops is not None and (
        not isinstance(max_auto_hops, int)
        or isinstance(max_auto_hops, bool)
        or max_auto_hops < 1
        or max_auto_hops > MAX_ALLOWED_AUTO_HOPS
    ):
        raise ValueError(f"max_auto_hops must be an integer between 1 and {MAX_ALLOWED_AUTO_HOPS}")
    root = bridge_home(home)
    with file_lock(root / "groups.lock"):
        store = _load_store_unlocked(root)
        if group_id not in store["groups"]:
            raise KeyError(f"Group {group_id!r} not found")
        rec = store["groups"][group_id]
        rec.setdefault("dsh", {"host_url": DEFAULT_DSH_HOST_URL, "workspace_id": None, "session_id": None})
        rec.setdefault("ego_spaces", default_ego_spaces(group_id))
        if "dsh" not in rec["ego_spaces"]:
            rec["ego_spaces"]["dsh"] = default_ego_spaces(group_id)["dsh"]

        next_status = status if status is not None else rec.get("status", "active")
        if next_status == "active" and not allow_rebind:
            new_dsh = dsh_session_id if dsh_session_id is not None else (rec.get("dsh") or {}).get("session_id")
            new_codex = codex_thread_id if codex_thread_id is not None else (rec.get("codex") or {}).get("thread_id")
            new_agy = agy_conversation_id if agy_conversation_id is not None else (rec.get("agy") or {}).get("conversation_id")
            for other_id, other in store["groups"].items():
                if other_id == group_id or other.get("status") != "active":
                    continue
                if dsh_session_id and new_dsh and (other.get("dsh") or {}).get("session_id") == new_dsh:
                    raise ValueError(
                        f"Binding collision: dsh.session_id {new_dsh!r} is already owned by active group {other_id!r} "
                        "(pass --allow-rebind only for intentional migration)"
                    )
                if codex_thread_id and new_codex and (other.get("codex") or {}).get("thread_id") == new_codex:
                    raise ValueError(
                        f"Binding collision: codex.thread_id {new_codex!r} is already owned by active group {other_id!r} "
                        "(pass --allow-rebind only for intentional migration)"
                    )
                if agy_conversation_id and new_agy and (other.get("agy") or {}).get("conversation_id") == new_agy:
                    raise ValueError(
                        f"Binding collision: agy.conversation_id {new_agy!r} is already owned by active group {other_id!r} "
                        "(pass --allow-rebind only for intentional migration)"
                    )
        if dsh_workspace_id is not None:
            rec["dsh"]["workspace_id"] = dsh_workspace_id or None
        if dsh_session_id is not None:
            rec["dsh"]["session_id"] = dsh_session_id or None
        if dsh_host_url is not None:
            rec["dsh"]["host_url"] = dsh_host_url.rstrip("/")
        if codex_project_id is not None:
            rec["codex"]["project_id"] = codex_project_id or None
        if codex_thread_id is not None:
            rec["codex"]["thread_id"] = codex_thread_id or None
        if codex_thread_title is not None:
            rec["codex"]["thread_title"] = codex_thread_title or None
        if codex_permission_verified is not None:
            rec["codex"]["permission_verified"] = bool(codex_permission_verified)
        if agy_project_id is not None:
            rec["agy"]["project_id"] = agy_project_id or None
        if agy_conversation_id is not None:
            rec["agy"]["conversation_id"] = agy_conversation_id or None
        if agy_conversation_title is not None:
            rec["agy"]["conversation_title"] = agy_conversation_title or None
        if agy_remote_hostname is not None:
            rec["agy"]["remote_hostname"] = agy_remote_hostname
        if synced_title is not None:
            rec["synced_title"] = synced_title or None
        if ego_space_ids:
            for role, sid in ego_space_ids.items():
                validate_role(role)
                if sid is not None and (not isinstance(sid, int) or isinstance(sid, bool) or sid < 0):
                    raise ValueError(f"Invalid space_id for {role}: {sid!r}")
                rec["ego_spaces"][role]["space_id"] = sid
        if max_auto_hops is not None:
            rec.setdefault("policy", {})["max_auto_hops"] = max_auto_hops
        if status is not None:
            rec["status"] = status
        if last_takeover is not None:
            rec["last_takeover"] = dict(last_takeover)
        rec["updated_at"] = utc_now_iso()
        _atomic_write_json(groups_file(root), store)
        return rec


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_pair_reply(
    *,
    from_peer: str,
    to_peer: str,
    hop: int,
    prior_dedupe: list[dict[str, Any]],
    max_age_seconds: int = 7200,
) -> bool:
    """Return True iff recent history shows `to_peer -> from_peer` dispatched at `hop - 1`."""
    if hop < 2 or not prior_dedupe:
        return False
    now = datetime.now(timezone.utc)
    expected_prev_hop = hop - 1
    checked = 0
    for entry in reversed(prior_dedupe):
        if checked >= 40:
            break
        checked += 1
        ts = _parse_iso_utc(entry.get("at"))
        if ts is not None and (now - ts).total_seconds() > max_age_seconds:
            break
        ef = entry.get("from")
        et = entry.get("to")
        eh = entry.get("hop")
        if not isinstance(eh, int) or isinstance(eh, bool):
            continue
        if ef == to_peer and et == from_peer:
            if eh != expected_prev_hop:
                return False
            prev_mode = entry.get("envelope_mode")
            if prev_mode in ("dispatch", "reply", "final_stop", "none"):
                return prev_mode == "dispatch"
            return (eh % 2) == 1
        if ef == from_peer and et == to_peer:
            if eh == hop:
                continue
            return False
    return False


def resolve_envelope_mode(
    *,
    from_peer: str,
    to_peer: str,
    hop: int,
    max_auto_hops: int = DEFAULT_MAX_AUTO_HOPS,
    expect_reply: bool = True,
    envelope_kind: str = "auto",
    prior_dedupe: list[dict[str, Any]] | None = None,
) -> str:
    """Classify a bridge handoff into 'dispatch', 'reply', 'final_stop', or 'none'."""
    if envelope_kind not in ("auto", "dispatch", "reply"):
        raise ValueError(f"Invalid envelope_kind {envelope_kind!r}: expected 'auto', 'dispatch', or 'reply'")
    if not expect_reply:
        return "none"
    if hop >= max_auto_hops:
        return "final_stop"
    if envelope_kind == "dispatch":
        return "dispatch"
    if envelope_kind == "reply":
        return "reply"
    if hop <= 1:
        return "dispatch"
    if prior_dedupe is not None:
        return "reply" if _is_pair_reply(
            from_peer=from_peer,
            to_peer=to_peer,
            hop=hop,
            prior_dedupe=prior_dedupe,
        ) else "dispatch"
    return "reply" if (hop % 2 == 0) else "dispatch"


def check_and_record_dispatch(
    group_id: str,
    *,
    message_id: str,
    from_peer: str,
    to_peer: str,
    hop: int,
    envelope_kind: str = "auto",
    expect_reply: bool = True,
    dry_run: bool = False,
    home: Path | None = None,
) -> dict[str, Any]:
    validate_group_id(group_id)
    validate_role(from_peer)
    validate_role(to_peer)
    if from_peer == to_peer:
        raise ValueError(f"Cannot dispatch to self ({from_peer} -> {to_peer})")
    if not isinstance(hop, int) or isinstance(hop, bool) or hop < 1:
        raise ValueError(f"hop must be an integer >= 1, got {hop!r}")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ValueError("message_id must be a non-empty string")

    root = bridge_home(home)
    with file_lock(root / "groups.lock"):
        store = _load_store_unlocked(root)
        if group_id not in store["groups"]:
            raise KeyError(f"Group {group_id!r} not found")
        rec = store["groups"][group_id]
        if rec.get("status") != "active":
            raise RuntimeError(f"Group {group_id!r} status is {rec.get('status')!r}, not active")
        policy = rec.get("policy", {})
        max_hops = int(policy.get("max_auto_hops", DEFAULT_MAX_AUTO_HOPS))
        if hop > max_hops:
            raise RuntimeError(
                f"Hop limit exceeded for group {group_id!r}: hop={hop} > max_auto_hops={max_hops}"
            )
        dedupe = rec.setdefault("dedupe", [])
        if any(entry.get("message_id") == message_id for entry in dedupe):
            raise RuntimeError(f"Duplicate message_id {message_id!r} already dispatched in {group_id!r}")
        envelope_mode = resolve_envelope_mode(
            from_peer=from_peer,
            to_peer=to_peer,
            hop=hop,
            max_auto_hops=max_hops,
            expect_reply=expect_reply,
            envelope_kind=envelope_kind,
            prior_dedupe=dedupe,
        )
        if not dry_run:
            dedupe.append(
                {
                    "message_id": message_id,
                    "from": from_peer,
                    "to": to_peer,
                    "hop": hop,
                    "envelope_mode": envelope_mode,
                    "at": utc_now_iso(),
                }
            )
            if len(dedupe) > MAX_DEDUPE_ENTRIES:
                del dedupe[: len(dedupe) - MAX_DEDUPE_ENTRIES]
            rec["updated_at"] = utc_now_iso()
            _atomic_write_json(groups_file(root), store)
        return rec


_LEADING_TAG_RE = re.compile(r"^\[AGY-CODEX-BRIDGE(?:｜[^\]]*)?\][^\n]*\n+")
_PLACEHOLDER_TITLE_EXACT = frozenset(
    {
        "新会话",
        "新建对话",
        "未命名会话",
        "new chat",
        "new session",
        "untitled",
        "untitled chat",
    }
)


def is_placeholder_title(title: str | None) -> bool:
    """Return True when title is empty or a static bridge/new-chat placeholder."""
    if not isinstance(title, str):
        return True
    cleaned = " ".join(title.strip().split())
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if lowered in _PLACEHOLDER_TITLE_EXACT:
        return True
    if cleaned.endswith("· 三端联调") or cleaned.endswith("· 双端联调") or cleaned.endswith("· AGY⇄Codex"):
        return True
    if lowered.startswith("agy-codex-bridge") or lowered.startswith("tri-bridge"):
        return True
    if "三端协作初始化" in cleaned or "双端协作初始化" in cleaned or "建组确认" in cleaned:
        return True
    return False


def format_handoff_envelope(
    *,
    from_peer: str,
    to_peer: str,
    group_id: str,
    body: str,
    message_id: str,
    hop: int,
    source_session_id: str | None = None,
    max_auto_hops: int = DEFAULT_MAX_AUTO_HOPS,
    expect_reply: bool = True,
    envelope_kind: str = "auto",
    envelope_mode: str | None = None,
    prior_dedupe: list[dict[str, Any]] | None = None,
    sync_title_hint: str | None = None,
    bridge_script: str = DEFAULT_BRIDGE_SCRIPT,
) -> str:
    validate_role(from_peer)
    validate_role(to_peer)
    validate_group_id(group_id)
    clean_body = _LEADING_TAG_RE.sub("", body.strip(), count=1).strip()
    if not clean_body:
        raise ValueError("Handoff body must not be empty")
    meta = f"from={from_peer} to={to_peer} group={group_id} hop={hop} msg={message_id}"
    if source_session_id:
        meta += f" source_session={source_session_id}"
    title_notice = ""
    if to_peer == "agy" and sync_title_hint and not is_placeholder_title(sync_title_hint):
        clean_hint = " ".join(sync_title_hint.strip().split())
        title_notice = (
            f"[BRIDGE 标题提示] 当前协作标题为「{clean_hint}」；如需同步标题可执行 "
            f"`/usr/bin/python3 -B {bridge_script} sync-title {group_id} --role agy`。\n\n"
        )
    envelope = f"{BRIDGE_HEADER_TAG} {meta}\n\n{title_notice}{clean_body}"
    mode = envelope_mode or resolve_envelope_mode(
        from_peer=from_peer,
        to_peer=to_peer,
        hop=hop,
        max_auto_hops=max_auto_hops,
        expect_reply=expect_reply,
        envelope_kind=envelope_kind,
        prior_dedupe=prior_dedupe,
    )
    if mode == "none":
        return envelope
    if mode == "final_stop":
        footer = (
            f"\n\n---\n[BRIDGE 终跳收口] 本消息已达单链跳数上限（hop={hop}/{max_auto_hops}），"
            "请仅在本窗口完成收口并向用户汇报，禁止再自动调用 bridge.py send 回传。"
            "（若用户在本窗口发出新一轮指令继续联调，新链请显式从 `--hop 1` 起跳。）"
        )
        return envelope + footer
    next_hop = hop + 1
    if mode == "reply":
        footer = (
            f"\n\n---\n[BRIDGE 来源回报] 以上为 `{from_peer}` 发回 `{to_peer}` 的第 {hop}/{max_auto_hops} 跳回报"
            f"（协作组 `{group_id}`）。若在同一条链上继续追问 `{from_peer}` 请调用 `bridge.py send`（下一跳 `--hop {next_hop}`）；"
            "若是用户新发指令请重置为 `--hop 1` 起新链；若已收口可直接向用户汇报，无需再自动回传。"
        )
        return envelope + footer
    reply_cmd = (
        f"/usr/bin/python3 -B {bridge_script} send {group_id} "
        f"--from {to_peer} --to {from_peer} --hop {next_hop} --message-file /tmp/bridge-reply-{group_id}-{to_peer}.md"
    )
    if from_peer == "dsh":
        frontend_hint = (
            "本任务由 DSH Desktop 主控会话发起；执行下方回传命令后，桥接器会优先通过 DSH 本机原生直投端点"
            "（`steer/followup`）毫秒级送达原会话（未装插件时自动安全写入本地收件箱）。\n"
        )
    elif from_peer == "agy":
        frontend_hint = (
            "本任务由 Antigravity (AGY) 发起；执行下方回传命令后，桥接器会自动把结论投递给 AGY"
            "（若本机已安装 Ego Lite 会直接弹窗唤醒 AGY 对话框；未装 Ego 时会写入本地收件箱并由 AGY `wait`/`inbox` 自动读取）。\n"
        )
    else:
        frontend_hint = (
            "本任务由 Codex Desktop 发起；执行下方回传命令后，消息会通过本机 Unix Socket 直投回原 Codex 对话框。\n"
        )
    footer = (
        f"\n\n---\n[BRIDGE 回传指令｜必做]\n"
        f"本消息来自协作组 `{group_id}` 的 `{from_peer}`（hop={hop}/{max_auto_hops}）。\n"
        f"{frontend_hint}"
        f"完成本轮分析/任务，或在执行中阻塞/失败停步后，**务必在本回合结束前**把精简结论或阻断原文写入临时文件并用下面命令回传给 `{from_peer}`"
        f"（即便上文要求“不要写代码/不要跑测试/停止勘察/失败停在该步”，此回传命令仍必须执行）：\n"
        f"`{reply_cmd}`\n"
        "（短回复也可直接用 `--message \"你的结论\"` 或 stdin `<<'EOF'`；回传成功一次即可在本窗口收口。）"
    )
    return envelope + footer


def derive_group_id(project_path: str | Path, session_hint: str | None = None) -> str:
    """Derive a deterministic, valid lowercase ASCII group_id from project_path + optional session_hint."""
    canonical = canonical_project_path(project_path)
    base_raw = Path(canonical).name.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", base_raw).strip("-")[:24]
    if not slug:
        slug = "proj-" + hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:6]
    suffix = ""
    if session_hint:
        cleaned = re.sub(r"^(?:session|conv)-", "", session_hint.strip().lower())
        cleaned = re.sub(r"[^a-z0-9]+", "", cleaned)
        if cleaned:
            suffix = "-" + cleaned[:8]
    candidate = f"{slug}{suffix}"[:64].strip("-._")
    if not candidate or not candidate[0].isalnum():
        candidate = "g-" + hashlib.sha1(f"{canonical}:{session_hint or ''}".encode("utf-8")).hexdigest()[:10]
    return validate_group_id(candidate)


def find_group_by_dsh_session(
    dsh_session_id: str,
    *,
    include_archived: bool = False,
    home: str | Path | None = None,
) -> dict[str, Any] | None:
    for rec in list_groups(include_archived=include_archived, home=home):
        if (rec.get("dsh") or {}).get("session_id") == dsh_session_id:
            return rec
    return None


def find_group_by_agy_conversation(
    agy_conversation_id: str,
    *,
    include_archived: bool = False,
    home: str | Path | None = None,
) -> dict[str, Any] | None:
    for rec in list_groups(include_archived=include_archived, home=home):
        if (rec.get("agy") or {}).get("conversation_id") == agy_conversation_id:
            return rec
    return None


def find_group_by_codex_thread(
    codex_thread_id: str,
    *,
    include_archived: bool = False,
    home: str | Path | None = None,
) -> dict[str, Any] | None:
    for rec in list_groups(include_archived=include_archived, home=home):
        if (rec.get("codex") or {}).get("thread_id") == codex_thread_id:
            return rec
    return None


# --- Local file inbox (zero-dependency fallback & wait channel) ---


def inbox_dir(group_id: str, *, home: Path | None = None) -> Path:
    validate_group_id(group_id)
    return bridge_home(home) / "inbox" / group_id


def append_inbox_message(
    group_id: str,
    *,
    to_peer: str,
    from_peer: str,
    message_id: str,
    hop: int,
    envelope_mode: str,
    body: str,
    envelope: str,
    transport_note: str = "local-inbox",
    home: Path | None = None,
) -> dict[str, Any]:
    validate_group_id(group_id)
    validate_role(to_peer)
    validate_role(from_peer)
    root = bridge_home(home)
    idir = inbox_dir(group_id, home=root)
    _ensure_home(idir)
    seq_name = f"{utc_now_iso().replace(':', '-')}-{message_id[:12]}.json"
    entry_path = idir / seq_name
    record = {
        "schema_version": 1,
        "group_id": group_id,
        "message_id": message_id,
        "from": from_peer,
        "to": to_peer,
        "hop": hop,
        "envelope_mode": envelope_mode,
        "body": body,
        "envelope": envelope,
        "transport_note": transport_note,
        "created_at": utc_now_iso(),
        "read_at": None,
        "file": str(entry_path),
    }
    with file_lock(idir / ".inbox.lock"):
        _atomic_write_json(entry_path, record)
        files = sorted(p for p in idir.glob("*.json") if not p.name.startswith("."))
        if len(files) > MAX_INBOX_FILES:
            for old in files[: len(files) - MAX_INBOX_FILES]:
                old.unlink(missing_ok=True)
    return record


def list_inbox_messages(
    group_id: str,
    *,
    for_role: str | None = None,
    unread_only: bool = False,
    mark_read: bool = False,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    validate_group_id(group_id)
    if for_role is not None:
        validate_role(for_role)
    root = bridge_home(home)
    idir = inbox_dir(group_id, home=root)
    if not idir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    with file_lock(idir / ".inbox.lock"):
        for path in sorted(p for p in idir.glob("*.json") if not p.name.startswith(".")):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if for_role is not None and rec.get("to") != for_role:
                continue
            if unread_only and rec.get("read_at"):
                continue
            if mark_read and not rec.get("read_at"):
                rec["read_at"] = utc_now_iso()
                _atomic_write_json(path, rec)
            out.append(rec)
    return out
