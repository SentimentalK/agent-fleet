#!/usr/bin/env python3
"""Deterministic health checker for agent-fleet.

Usage:
  doctor.py [--json] [--quiet-ok] [--orca-home PATH] [--warn-threshold 90]

Exit codes:
  0: healthy (no warnings or errors)
  1: warnings found
  2: errors found
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
BOTS_DIR = REPO_ROOT / "bots"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cooldown as cooldown_mod  # noqa: E402
import probe as probe_mod  # noqa: E402


def _issue(severity: str, category: str, message: str) -> Dict[str, str]:
    return {"severity": severity, "category": category, "message": message}


def check_bot_symlinks(
    orca_home: Path,
    bots_dir: Path = BOTS_DIR,
) -> List[Dict[str, str]]:
    issues: List[Dict[str, str]] = []
    if not bots_dir.is_dir():
        return issues

    for entry in sorted(bots_dir.iterdir()):
        if not entry.is_dir() or not (entry / "SOUL.md").is_file():
            continue
        bot_name = entry.name
        expected_soul = (entry / "SOUL.md").resolve()
        bot_dest = orca_home / "bots" / bot_name
        soul_dest = bot_dest / "SOUL.md"

        if not soul_dest.exists() and not soul_dest.is_symlink():
            issues.append(_issue("warn", "bots", f"{bot_name}: SOUL.md missing at {soul_dest} (run fleet bootstrap --bot {bot_name} --apply)"))
        elif soul_dest.is_symlink():
            raw_target = Path(os.readlink(soul_dest))
            if not soul_dest.exists():
                issues.append(_issue("error", "bots", f"{bot_name}: broken SOUL.md symlink -> {raw_target}"))
            else:
                resolved = soul_dest.resolve()
                if resolved != expected_soul:
                    issues.append(
                        _issue(
                            "warn",
                            "bots",
                            f"{bot_name}: SOUL.md points outside agent-fleet ({raw_target}); run fleet bootstrap --bot {bot_name} --apply",
                        )
                    )
        else:
            issues.append(
                _issue(
                    "warn",
                    "bots",
                    f"{bot_name}: SOUL.md at {soul_dest} is a regular file, not a symlink (run fleet bootstrap --bot {bot_name} --apply)",
                )
            )

        skill_link = bot_dest / "skills" / "ceo-orchestration"
        if skill_link.is_symlink() and not skill_link.exists():
            issues.append(_issue("error", "bots", f"{bot_name}: broken skill symlink {skill_link}"))
        elif not skill_link.exists() and not skill_link.is_symlink():
            issues.append(_issue("warn", "bots", f"{bot_name}: missing skills/ceo-orchestration symlink at {skill_link}"))

    return issues


def check_models_and_cooldowns(
    plan_states: Dict[str, Dict[str, Any]],
    active_cooldowns: Dict[str, Dict[str, Any]],
    warn_threshold: int = 90,
) -> List[Dict[str, str]]:
    issues: List[Dict[str, str]] = []
    pro_plans = [p for p in plan_states.values() if p.get("tier") == "pro"]
    available_pro = [p for p in pro_plans if p.get("available")]

    if pro_plans and not available_pro:
        issues.append(_issue("error", "models", "no pro model plan is currently available (private repo dispatch blocked)"))

    for p in plan_states.values():
        if p.get("tier") == "pro" and not p.get("available"):
            issues.append(_issue("warn", "models", f"pro plan '{p['name']}' unavailable: {'; '.join(p.get('reasons') or [])}"))

        if p.get("available"):
            if p.get("bucket_groups"):
                for gname, ginfo in p["bucket_groups"].items():
                    max_pct = ginfo.get("max_used_percent")
                    if max_pct is not None and max_pct >= warn_threshold:
                        issues.append(_issue("warn", "models", f"{p['name']} bucket '{gname}' quota high ({max_pct}% >= {warn_threshold}%)"))
            else:
                usage = p.get("usage") or {}
                max_pct = max(usage.values()) if usage else None
                if max_pct is not None and max_pct >= warn_threshold:
                    issues.append(_issue("warn", "models", f"{p['name']} quota high ({max_pct}% >= {warn_threshold}%)"))

    for cd in active_cooldowns.values():
        issues.append(
            _issue(
                "warn",
                "cooldown",
                f"active cooldown on '{cd['target']}' ({cd.get('remaining_seconds', 0)}s left: {cd.get('reason', '')})",
            )
        )

    return issues


def check_compute_and_auth(compute: Dict[str, Any]) -> List[Dict[str, str]]:
    issues: List[Dict[str, str]] = []

    instabox = compute.get("instabox") or {}
    if instabox.get("status") != "ok":
        issues.append(_issue("warn", "compute", f"instabox {instabox.get('status')}: {instabox.get('detail', '')}"))

    modal = compute.get("modal") or {}
    if modal.get("status") == "fallback_only":
        issues.append(_issue("warn", "compute", f"modal CLI not on PATH ({modal.get('detail', '')}); symlink to ~/.local/bin/modal"))
    elif modal.get("status") != "ok":
        issues.append(_issue("warn", "compute", f"modal {modal.get('status')}: {modal.get('detail', '')}"))

    tel = compute.get("host_telemetry") or {}
    if tel.get("status") not in ("ok", "not_configured"):
        issues.append(_issue("warn", "telemetry", f"host-telemetry unreachable ({tel.get('url', '')}): {tel.get('detail', '')}"))

    infisical = compute.get("infisical") or {}
    if infisical.get("status") != "ok":
        issues.append(_issue("warn", "auth", f"infisical {infisical.get('status')}: {infisical.get('detail', '')}"))

    gh = compute.get("gh") or {}
    if gh.get("status") != "ok":
        issues.append(_issue("warn", "auth", f"gh {gh.get('status')}: {gh.get('detail', '')}"))

    return issues


def evaluate_doctor(
    *,
    orca_home: Path,
    bots_dir: Path,
    plan_states: Dict[str, Dict[str, Any]],
    active_cooldowns: Dict[str, Dict[str, Any]],
    compute: Dict[str, Any],
    probe_warnings: Optional[List[str]] = None,
    warn_threshold: int = 90,
) -> Dict[str, Any]:
    issues: List[Dict[str, str]] = []
    for w in probe_warnings or []:
        issues.append(_issue("warn", "probe", w))
    issues.extend(check_bot_symlinks(orca_home, bots_dir=bots_dir))
    issues.extend(check_models_and_cooldowns(plan_states, active_cooldowns, warn_threshold=warn_threshold))
    issues.extend(check_compute_and_auth(compute))

    has_error = any(i["severity"] == "error" for i in issues)
    has_warn = any(i["severity"] == "warn" for i in issues)
    if has_error:
        status = "error"
        exit_code = 2
    elif has_warn:
        status = "warn"
        exit_code = 1
    else:
        status = "ok"
        exit_code = 0

    return {
        "status": status,
        "exit_code": exit_code,
        "issues": issues,
        "summary": {
            "errors": sum(1 for i in issues if i["severity"] == "error"),
            "warnings": sum(1 for i in issues if i["severity"] == "warn"),
        },
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Deterministic health check for agent-fleet.")
    ap.add_argument("--models-policy", type=Path, default=probe_mod.DEFAULT_MODELS_POLICY)
    ap.add_argument("--compute-policy", type=Path, default=probe_mod.DEFAULT_COMPUTE_POLICY)
    ap.add_argument("--orca-home", type=Path, default=Path.home() / ".orca")
    ap.add_argument("--warn-threshold", type=int, default=90)
    ap.add_argument("--quiet-ok", action="store_true", help="Print nothing and exit 0 when healthy")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    try:
        models_cfg = probe_mod.load_yaml(args.models_policy)
        compute_cfg = probe_mod.load_yaml(args.compute_policy)
    except (FileNotFoundError, OSError, yaml.YAMLError) as exc:
        print(f"error: failed to load policy: {exc}", file=sys.stderr)
        return 2

    orca = probe_mod.resolve_orca()
    inst_data, inst_err = probe_mod.run_orca_json(orca, "agent", "installed")
    acct_data, acct_err = probe_mod.run_orca_json(orca, "account", "list")
    installed = probe_mod.extract_installed_agents(inst_data)
    accounts_map = probe_mod.extract_accounts_map(acct_data)
    active_cooldowns = cooldown_mod.load_cooldowns()
    plan_states = probe_mod.evaluate_plans(models_cfg, installed, accounts_map, active_cooldowns)
    compute = probe_mod.probe_compute_and_auth(compute_cfg)
    probe_warnings = [e for e in (inst_err, acct_err) if e]

    report = evaluate_doctor(
        orca_home=args.orca_home.expanduser(),
        bots_dir=BOTS_DIR,
        plan_states=plan_states,
        active_cooldowns=active_cooldowns,
        compute=compute,
        probe_warnings=probe_warnings,
        warn_threshold=args.warn_threshold,
    )

    if args.quiet_ok and report["exit_code"] == 0:
        return 0

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if report["exit_code"] == 0:
            print("doctor: OK (no issues found)")
        else:
            print(
                f"doctor: {report['status'].upper()} "
                f"({report['summary']['errors']} errors, {report['summary']['warnings']} warnings)"
            )
            for item in report["issues"]:
                print(f"  [{item['severity'].upper()}] ({item['category']}) {item['message']}")
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
