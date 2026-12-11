#!/usr/bin/env python3
"""Short-TTL 429 / transient error circuit-breaker state manager.

State file location: ${FLEET_STATE_DIR:-<main-repo-root>/.runtime}/cooldown.json

Usage:
  cooldown.py set <target> --seconds <N> [--reason '<msg>'] [--json]
  cooldown.py clear [<target> | --all] [--json]
  cooldown.py list [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


def _git_common_dir(repo_root: Path) -> Optional[Path]:
    """Return the git common dir for repo_root, resolving linked worktrees."""
    entry = repo_root / ".git"
    try:
        if entry.is_dir():
            return entry
        if not entry.is_file():
            return None
        for line in entry.read_text(encoding="utf-8").splitlines():
            if not line.startswith("gitdir:"):
                continue
            git_dir = Path(line[len("gitdir:"):].strip())
            if not git_dir.is_absolute():
                git_dir = (repo_root / git_dir).resolve()
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                common = commondir_file.read_text(encoding="utf-8").strip()
                if common:
                    return (git_dir / common).resolve()
            return git_dir
    except OSError:
        return None
    return None


def default_state_dir(repo_root: Optional[Path] = None) -> Path:
    """Return the default runtime state dir, rooted at the main repository checkout."""
    root = Path(__file__).resolve().parent.parent if repo_root is None else Path(repo_root)
    common = _git_common_dir(root)
    if common is not None:
        root = common.parent
    return root / ".runtime"


def state_path(state_dir: Optional[Path] = None) -> Path:
    if state_dir is not None:
        base = Path(state_dir)
    else:
        env_dir = os.environ.get("FLEET_STATE_DIR")
        base = Path(env_dir).expanduser() if env_dir else default_state_dir()
    return base / "cooldown.json"


def _write_entries(path: Path, entries: Dict[str, Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    payload = {"entries": entries}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_cooldowns(
    now: Optional[float] = None,
    state_dir: Optional[Path] = None,
    prune_disk: bool = True,
) -> Dict[str, Dict[str, Any]]:
    """Load active (non-expired) cooldown entries, auto-pruning expired ones."""
    ts = time.time() if now is None else float(now)
    path = state_path(state_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw_entries = raw.get("entries") if isinstance(raw, dict) else {}
    if not isinstance(raw_entries, dict):
        return {}

    active: Dict[str, Dict[str, Any]] = {}
    pruned = False
    for key, entry in raw_entries.items():
        if not isinstance(entry, dict):
            pruned = True
            continue
        expires_at = entry.get("expires_at")
        if not isinstance(expires_at, (int, float)) or expires_at <= ts:
            pruned = True
            continue
        item = dict(entry)
        item["target"] = item.get("target") or key
        item["remaining_seconds"] = max(0, int(round(expires_at - ts)))
        active[key] = item

    if pruned and prune_disk:
        clean = {
            k: {fk: fv for fk, fv in v.items() if fk != "remaining_seconds"}
            for k, v in active.items()
        }
        try:
            _write_entries(path, clean)
        except OSError:
            pass

    return active


def set_cooldown(
    target: str,
    seconds: int,
    reason: str = "",
    *,
    now: Optional[float] = None,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    if seconds <= 0:
        raise ValueError("seconds must be > 0")
    ts = time.time() if now is None else float(now)
    active = load_cooldowns(now=ts, state_dir=state_dir, prune_disk=False)
    clean = {
        k: {fk: fv for fk, fv in v.items() if fk != "remaining_seconds"}
        for k, v in active.items()
    }
    entry = {
        "target": target,
        "set_at": ts,
        "expires_at": ts + seconds,
        "reason": reason or "cooldown",
    }
    clean[target] = entry
    _write_entries(state_path(state_dir), clean)
    result = dict(entry)
    result["remaining_seconds"] = seconds
    return result


def clear_cooldown(
    target: Optional[str] = None,
    *,
    clear_all: bool = False,
    now: Optional[float] = None,
    state_dir: Optional[Path] = None,
) -> List[str]:
    ts = time.time() if now is None else float(now)
    path = state_path(state_dir)
    active = load_cooldowns(now=ts, state_dir=state_dir, prune_disk=False)
    if clear_all:
        removed = sorted(active.keys())
        if path.is_file():
            _write_entries(path, {})
        return removed

    if not target:
        return []

    removed = []
    remaining: Dict[str, Dict[str, Any]] = {}
    for k, v in active.items():
        if k == target or k.lower() == target.lower():
            removed.append(k)
        else:
            remaining[k] = {fk: fv for fk, fv in v.items() if fk != "remaining_seconds"}
    if removed or path.is_file():
        _write_entries(path, remaining)
    return removed


def matching_cooldown(
    plan_name: str,
    model_id: Optional[str] = None,
    bucket: Optional[str] = None,
    active_entries: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Return the first active cooldown matching plan, model, bucket, or 'Plan / model'."""
    entries = active_entries if active_entries is not None else load_cooldowns()
    if not entries:
        return None
    keys_to_check = {plan_name.lower()}
    if model_id:
        keys_to_check.add(model_id.lower())
        keys_to_check.add(f"{plan_name} / {model_id}".lower())
        keys_to_check.add(f"{plan_name}/{model_id}".lower())
    if bucket:
        keys_to_check.add(f"{plan_name}:{bucket}".lower())
        keys_to_check.add(f"{plan_name}/{bucket}".lower())

    for key, entry in entries.items():
        norm = key.strip().lower()
        if norm in keys_to_check:
            return entry
    return None


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Manage short-TTL 429 / error cooldowns.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_set = sub.add_parser("set", help="Set a cooldown for a plan, bucket, or 'Plan / model'")
    p_set.add_argument("target", help="Target key (e.g. 'Antigravity', 'Antigravity:gemini', 'Antigravity / gemini-4-neon')")
    p_set.add_argument("--seconds", type=int, required=True, help="Cooldown duration in seconds")
    p_set.add_argument("--reason", default="", help="Reason for cooldown (e.g. 'HTTP 429')")
    p_set.add_argument("--json", action="store_true", dest="as_json")

    p_clear = sub.add_parser("clear", help="Clear one target or --all cooldowns")
    p_clear.add_argument("target", nargs="?", help="Target key to clear")
    p_clear.add_argument("--all", action="store_true", dest="clear_all", help="Clear all cooldowns")
    p_clear.add_argument("--json", action="store_true", dest="as_json")

    p_list = sub.add_parser("list", help="List active cooldowns")
    p_list.add_argument("--json", action="store_true", dest="as_json")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.cmd == "set":
        try:
            entry = set_cooldown(args.target, args.seconds, args.reason)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(entry, ensure_ascii=False, indent=2))
        else:
            print(f"cooldown set: {entry['target']} ({entry['remaining_seconds']}s) reason={entry['reason']}")
        return 0

    if args.cmd == "clear":
        if not args.clear_all and not args.target:
            ap.error("clear requires <target> or --all")
        removed = clear_cooldown(args.target, clear_all=args.clear_all)
        if args.as_json:
            print(json.dumps({"cleared": removed}, ensure_ascii=False, indent=2))
        else:
            if removed:
                print(f"cleared: {', '.join(removed)}")
            else:
                print("no matching active cooldowns")
        return 0

    if args.cmd == "list":
        active = load_cooldowns()
        if args.as_json:
            print(json.dumps({"cooldowns": list(active.values())}, ensure_ascii=False, indent=2))
        else:
            if not active:
                print("no active cooldowns")
            else:
                for item in active.values():
                    print(f"  - {item['target']}: {item['remaining_seconds']}s left ({item.get('reason', '')})")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
