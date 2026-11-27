#!/usr/bin/env python3
"""Safely install, inspect, or uninstall the optional Codex AGY-Bridge hook in ~/.codex/hooks.json."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse")
DEFAULT_HOOK_SCRIPT = str((Path(__file__).resolve().parent / "codex_bridge_hook.py"))


def _is_bridge_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    for item in hooks:
        if isinstance(item, dict) and "codex_bridge_hook.py" in str(item.get("command") or ""):
            return True
    return False


def _make_hook_entry(hook_script: str) -> dict[str, Any]:
    return {
        "hooks": [
            {
                "type": "command",
                "command": f"/usr/bin/python3 -B {hook_script}",
            }
        ]
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def inspect_codex_hooks(*, codex_home: Path) -> dict[str, Any]:
    hooks_path = codex_home / "hooks.json"
    if not hooks_path.exists():
        return {"exists": False, "path": str(hooks_path), "installed_events": [], "all_installed": False}
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    hooks_obj = data.get("hooks") if isinstance(data, dict) else {}
    installed_events: list[str] = []
    if isinstance(hooks_obj, dict):
        for ev in HOOK_EVENTS:
            entries = hooks_obj.get(ev)
            if isinstance(entries, list) and any(_is_bridge_hook_entry(e) for e in entries):
                installed_events.append(ev)
    return {
        "exists": True,
        "path": str(hooks_path),
        "installed_events": installed_events,
        "all_installed": len(installed_events) == len(HOOK_EVENTS),
    }


def install_codex_hooks(
    *,
    codex_home: Path,
    hook_script: str = DEFAULT_HOOK_SCRIPT,
    dry_run: bool = False,
) -> dict[str, Any]:
    hooks_path = codex_home / "hooks.json"
    if hooks_path.exists():
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected JSON root in {hooks_path}")
    else:
        data = {"hooks": {}}

    hooks_obj = data.setdefault("hooks", {})
    if not isinstance(hooks_obj, dict):
        raise RuntimeError(f"Expected 'hooks' object in {hooks_path}")

    desired_entry = _make_hook_entry(hook_script)
    changed = False
    for ev in HOOK_EVENTS:
        raw_list = hooks_obj.get(ev)
        entries = list(raw_list) if isinstance(raw_list, list) else []
        cleaned = [e for e in entries if not _is_bridge_hook_entry(e)]
        cleaned.append(desired_entry)
        if cleaned != entries:
            hooks_obj[ev] = cleaned
            changed = True

    backup_path: str | None = None
    if changed and not dry_run:
        if hooks_path.exists():
            stamp = datetime.now().strftime("%Y%m%d%H%M%S")
            bkp = codex_home / f"hooks.json.bak-agy-codex-bridge-{stamp}"
            shutil.copy2(hooks_path, bkp)
            backup_path = str(bkp)
        _atomic_write_json(hooks_path, data)

    return {
        "ok": True,
        "action": "install",
        "dry_run": dry_run,
        "changed": changed,
        "path": str(hooks_path),
        "backup_path": backup_path,
        "hook_script": hook_script,
        "events": list(HOOK_EVENTS),
    }


def uninstall_codex_hooks(*, codex_home: Path, dry_run: bool = False) -> dict[str, Any]:
    hooks_path = codex_home / "hooks.json"
    if not hooks_path.exists():
        return {"ok": True, "action": "uninstall", "changed": False, "path": str(hooks_path)}
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    hooks_obj = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks_obj, dict):
        return {"ok": True, "action": "uninstall", "changed": False, "path": str(hooks_path)}

    changed = False
    for ev in HOOK_EVENTS:
        entries = hooks_obj.get(ev)
        if not isinstance(entries, list):
            continue
        cleaned = [e for e in entries if not _is_bridge_hook_entry(e)]
        if cleaned != entries:
            changed = True
            if cleaned:
                hooks_obj[ev] = cleaned
            else:
                hooks_obj.pop(ev, None)

    backup_path: str | None = None
    if changed and not dry_run:
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        bkp = codex_home / f"hooks.json.bak-agy-codex-bridge-{stamp}"
        shutil.copy2(hooks_path, bkp)
        backup_path = str(bkp)
        _atomic_write_json(hooks_path, data)

    return {
        "ok": True,
        "action": "uninstall",
        "dry_run": dry_run,
        "changed": changed,
        "path": str(hooks_path),
        "backup_path": backup_path,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", default=str(Path.home() / ".codex"), help="Override ~/.codex directory")
    parser.add_argument("--hook-script", default=DEFAULT_HOOK_SCRIPT, help="Path to codex_bridge_hook.py")
    parser.add_argument("--dry-run", action="store_true")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="store_true", help="Inspect current hooks.json status")
    mode.add_argument("--install", action="store_true", help="Install bridge hooks into hooks.json")
    mode.add_argument("--uninstall", action="store_true", help="Remove bridge hooks from hooks.json")
    args = parser.parse_args(argv)
    codex_home = Path(args.codex_home).expanduser().resolve()

    if args.status:
        res = {"ok": True, **inspect_codex_hooks(codex_home=codex_home)}
    elif args.install:
        res = install_codex_hooks(
            codex_home=codex_home,
            hook_script=str(Path(args.hook_script).expanduser().resolve()),
            dry_run=args.dry_run,
        )
    else:
        res = uninstall_codex_hooks(codex_home=codex_home, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
