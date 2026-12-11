#!/usr/bin/env python3
"""Idempotent bot symlink and template installer for agent-fleet.

Usage:
  bootstrap.py --list
  bootstrap.py --bot chief-of-staff [--dry-run | --apply]
  bootstrap.py --bot chief-of-staff --apply --orca-home /tmp/orca --local-bin /tmp/bin
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
BOTS_DIR = REPO_ROOT / "bots"


def default_codes_dir() -> Path:
    env_dir = os.environ.get("FLEET_CODES_DIR")
    return Path(env_dir).expanduser() if env_dir else (Path.home() / "codes")


def default_orchestration_repo() -> Path:
    return default_codes_dir() / "ceo-orchestration"


@dataclass
class Action:
    kind: str  # symlink | backup_and_symlink | copy_template | mkdir | skip
    target: str
    source: Optional[str]
    status: str  # planned | applied | unchanged | skipped
    detail: str


def discover_bots(bots_dir: Path = BOTS_DIR) -> List[str]:
    if not bots_dir.is_dir():
        return []
    names = []
    for entry in sorted(bots_dir.iterdir()):
        if entry.is_dir() and (entry / "SOUL.md").is_file():
            names.append(entry.name)
    return names


def _same_symlink(target: Path, source: Path) -> bool:
    if not target.is_symlink():
        return False
    try:
        return Path(os.readlink(target)) == source or target.resolve() == source.resolve()
    except OSError:
        return False


def _unique_backup_path(target: Path) -> Path:
    base = target.with_name(target.name + ".bak")
    if not base.exists() and not base.is_symlink():
        return base
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = target.with_name(f"{target.name}.bak.{stamp}")
    if not candidate.exists() and not candidate.is_symlink():
        return candidate
    idx = 1
    while True:
        numbered = target.with_name(f"{target.name}.bak.{stamp}.{idx}")
        if not numbered.exists() and not numbered.is_symlink():
            return numbered
        idx += 1


def _plan_symlink(target: Path, source: Path, apply: bool, backup_regular: bool = False) -> Action:
    if _same_symlink(target, source):
        return Action(
            kind="symlink",
            target=str(target),
            source=str(source),
            status="unchanged",
            detail="already linked",
        )

    exists_or_link = target.exists() or target.is_symlink()
    if exists_or_link and not target.is_symlink():
        if backup_regular:
            backup_path = _unique_backup_path(target)
            if apply:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(target), str(backup_path))
                target.symlink_to(source)
                return Action(
                    kind="backup_and_symlink",
                    target=str(target),
                    source=str(source),
                    status="applied",
                    detail=f"backed up existing file to {backup_path} and created symlink",
                )
            return Action(
                kind="backup_and_symlink",
                target=str(target),
                source=str(source),
                status="planned",
                detail=f"would back up existing file to {backup_path} and symlink to {source}",
            )
        return Action(
            kind="skip",
            target=str(target),
            source=str(source),
            status="skipped",
            detail="target exists and is not a symlink",
        )

    if apply:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        target.symlink_to(source)
        return Action(
            kind="symlink",
            target=str(target),
            source=str(source),
            status="applied",
            detail=f"linked to {source}",
        )
    detail = f"would replace symlink with {source}" if target.is_symlink() else f"would symlink to {source}"
    return Action(
        kind="symlink",
        target=str(target),
        source=str(source),
        status="planned",
        detail=detail,
    )


def run_bootstrap(
    bot_name: str,
    *,
    apply: bool = False,
    orca_home: Optional[Path] = None,
    local_bin: Optional[Path] = None,
    modal_src: Optional[Path] = None,
    orchestration_repo: Optional[Path] = None,
    with_cli_links: bool = True,
    bots_dir: Path = BOTS_DIR,
) -> List[Action]:
    bot_src_dir = bots_dir / bot_name
    soul_src = bot_src_dir / "SOUL.md"
    if not soul_src.is_file():
        raise FileNotFoundError(f"Unknown bot '{bot_name}': missing {soul_src}")

    resolved_orca_home = (orca_home or (Path.home() / ".orca")).expanduser()
    resolved_local_bin = (local_bin or (Path.home() / ".local" / "bin")).expanduser()
    resolved_modal_src = (modal_src or (Path.home() / ".venvs" / "modal" / "bin" / "modal")).expanduser()
    resolved_orch_repo = (orchestration_repo or default_orchestration_repo()).expanduser()

    bot_dest_dir = resolved_orca_home / "bots" / bot_name
    actions: List[Action] = []

    # 1. SOUL.md symlink (back up non-symlink file to .bak)
    actions.append(_plan_symlink(bot_dest_dir / "SOUL.md", soul_src.resolve(), apply=apply, backup_regular=True))

    # 2. ceo-orchestration skill symlink
    skills_target = bot_dest_dir / "skills" / "ceo-orchestration"
    if resolved_orch_repo.exists():
        actions.append(_plan_symlink(skills_target, resolved_orch_repo.resolve(), apply=apply, backup_regular=False))
    else:
        actions.append(
            Action(
                kind="skip",
                target=str(skills_target),
                source=str(resolved_orch_repo),
                status="skipped",
                detail="orchestration repo path does not exist",
            )
        )

    # 3. MEMORY.md from MEMORY.template.md ONLY if missing
    memory_template = bot_src_dir / "MEMORY.template.md"
    memory_target = bot_dest_dir / "MEMORY.md"
    if memory_template.is_file():
        if memory_target.exists() or memory_target.is_symlink():
            actions.append(
                Action(
                    kind="copy_template",
                    target=str(memory_target),
                    source=str(memory_template),
                    status="unchanged",
                    detail="already exists (preserved)",
                )
            )
        elif apply:
            memory_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(memory_template, memory_target)
            actions.append(
                Action(
                    kind="copy_template",
                    target=str(memory_target),
                    source=str(memory_template),
                    status="applied",
                    detail="created from MEMORY.template.md",
                )
            )
        else:
            actions.append(
                Action(
                    kind="copy_template",
                    target=str(memory_target),
                    source=str(memory_template),
                    status="planned",
                    detail="would create from MEMORY.template.md",
                )
            )

    # 4. Optional CLI link: ~/.venvs/modal/bin/modal -> ~/.local/bin/modal
    if with_cli_links:
        modal_target = resolved_local_bin / "modal"
        if resolved_modal_src.is_file():
            if modal_target.exists() or modal_target.is_symlink():
                if _same_symlink(modal_target, resolved_modal_src):
                    actions.append(
                        Action(
                            kind="symlink",
                            target=str(modal_target),
                            source=str(resolved_modal_src),
                            status="unchanged",
                            detail="modal CLI already linked",
                        )
                    )
                else:
                    actions.append(
                        Action(
                            kind="skip",
                            target=str(modal_target),
                            source=str(resolved_modal_src),
                            status="skipped",
                            detail="target already exists (not overwriting)",
                        )
                    )
            else:
                actions.append(
                    _plan_symlink(modal_target, resolved_modal_src.resolve(), apply=apply, backup_regular=False)
                )
        else:
            actions.append(
                Action(
                    kind="skip",
                    target=str(modal_target),
                    source=str(resolved_modal_src),
                    status="skipped",
                    detail="modal venv binary not present",
                )
            )

    return actions


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Idempotently install agent-fleet bot symlinks and templates."
    )
    ap.add_argument("--list", action="store_true", help="List available bots in this repository")
    ap.add_argument("--bot", help="Bot name to bootstrap (e.g. chief-of-staff)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk (default)")
    mode.add_argument("--apply", action="store_true", help="Apply planned symlinks and templates")
    ap.add_argument("--orca-home", type=Path, help="Override ~/.orca directory (for testing)")
    ap.add_argument("--local-bin", type=Path, help="Override ~/.local/bin directory (for testing)")
    ap.add_argument("--modal-bin", type=Path, help="Override ~/.venvs/modal/bin/modal source path")
    ap.add_argument(
        "--orchestration-repo",
        type=Path,
        default=None,
        help="Override ceo-orchestration repo path (defaults to $FLEET_CODES_DIR/ceo-orchestration or ~/codes/ceo-orchestration)",
    )
    cli_group = ap.add_mutually_exclusive_group()
    cli_group.add_argument(
        "--with-cli-links",
        action="store_true",
        default=True,
        help="Include optional CLI links such as modal -> ~/.local/bin/modal (default)",
    )
    cli_group.add_argument(
        "--no-cli-links",
        action="store_false",
        dest="with_cli_links",
        help="Skip optional CLI links",
    )
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.list:
        bots = discover_bots()
        if args.as_json:
            print(json.dumps({"bots": bots}, indent=2))
        else:
            for b in bots:
                print(b)
        return 0

    if not args.bot:
        ap.error("Specify --bot <name> or --list")

    apply_changes = bool(args.apply)
    try:
        actions = run_bootstrap(
            args.bot,
            apply=apply_changes,
            orca_home=args.orca_home,
            local_bin=args.local_bin,
            modal_src=args.modal_bin,
            orchestration_repo=args.orchestration_repo,
            with_cli_links=args.with_cli_links,
        )
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    payload = {
        "bot": args.bot,
        "mode": "apply" if apply_changes else "dry-run",
        "actions": [asdict(a) for a in actions],
    }
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"bootstrap bot={args.bot} mode={payload['mode']}")
        for a in actions:
            print(f"  [{a.status}] {a.kind}: {a.target} ({a.detail})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
