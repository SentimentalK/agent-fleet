#!/usr/bin/env python3
"""On-the-fly live discovery and dispatch candidate selector for agent-fleet.

Usage:
  probe.py --all [--repo <public|private> | --repo-path <path>] [--json]
  probe.py [--profile <pro|lite|brain>] (--role <role> | --task-nature <nature>) [--cognitive-tier <brain|hands>] [--repo <public|private> | --repo-path <path>] [--json]
  probe.py --compute [--json]

Privacy routing (opt-out default-allow): --repo-path derives visibility from
the git origin via `gh` (unverifiable visibility defaults to private). Ordinary
private code repos default to allowing public_only plans (e.g. OpenCode Go /
DeepSeek) for hands tasks; repos marked confidential in policy/repos.local.yaml
(`confidential: true` or `allow_public_models: false`) or matching
`confidential_patterns` stay strictly blocked from public_only (fail-closed).
See policy/repos.example.yaml.

Reads minimal static policies from policy/models.yaml and policy/compute.yaml,
probes live host state (Orca installed agents, account quotas & Antigravity
buckets, active 429 cooldowns, Instabox/Modal/telemetry/Infisical/gh), and
returns deterministic ranked dispatch candidates.
"""

from __future__ import annotations

import argparse
import fnmatch
import http.client
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cooldown as cooldown_mod  # noqa: E402

DEFAULT_MODELS_POLICY = REPO_ROOT / "policy" / "models.yaml"
DEFAULT_COMPUTE_POLICY = REPO_ROOT / "policy" / "compute.yaml"
DEFAULT_REPOS_POLICY = REPO_ROOT / "policy" / "repos.local.yaml"
DEFAULT_CONFIDENTIAL_PATTERNS = ("*confidential*",)
DEFAULT_THRESHOLD = 95
DEFAULT_SUBPROCESS_TIMEOUT = 5
MODEL_CATALOG_TIMEOUT = 1.5
REPO_VISIBILITY_CACHE_TTL = 3600
GITHUB_HOSTS = {"github.com", "www.github.com"}

_MODEL_CATALOG_CACHE: Dict[str, Dict[str, str]] = {}

ACCOUNT_KEY_MAP = {
    "antigravity": "antigravity",
    "claude": "claude",
    "codex": "codex",
    "cursor": "cursor",
    "omp": "opencodeGo",
    "opencode-go": "opencodeGo",
    "opencodeGo": "opencodeGo",
    "kimi": "kimi",
    "minimax": "minimax",
    "grok": "grok",
    "zcode": "zcode",
    "muse": "muse",
}


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge override dict into a copy of base dict."""
    merged: Dict[str, Any] = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def local_overlay_path(path: Path) -> Path:
    """Return sibling *.local.yaml path for a YAML policy/layout file."""
    if path.name.endswith(".local.yaml") or path.name.endswith(".local.yml"):
        return path
    return path.with_name(f"{path.stem}.local{path.suffix}")


def load_yaml(path: Path, *, merge_local: bool = True) -> Dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Policy file not found: {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    base = data if isinstance(data, dict) else {}
    if merge_local:
        overlay_path = local_overlay_path(path)
        if overlay_path != path and overlay_path.is_file():
            overlay_data = yaml.safe_load(overlay_path.read_text(encoding="utf-8"))
            if isinstance(overlay_data, dict):
                base = deep_merge(base, overlay_data)
    return base


def resolve_orca() -> Optional[str]:
    env = os.environ.get("ORCA_CLI_COMMAND")
    if env:
        return env
    if os.environ.get("ORCA_DEV_REPO_ROOT") and shutil.which("orca-dev"):
        return "orca-dev"
    if shutil.which("orca-ide"):
        return "orca-ide"
    orca_bin = shutil.which("orca")
    if orca_bin and orca_bin != "/usr/bin/orca":
        return orca_bin
    return None


def run_orca_json(orca_cmd: Optional[str], *args: str, timeout: int = 10) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not orca_cmd:
        return None, "orca CLI not found"
    try:
        proc = subprocess.run(
            [orca_cmd, *args, "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as exc:
        return None, str(exc)
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, lines[-1] if lines else f"exit {proc.returncode}"
    try:
        return json.loads(proc.stdout), None
    except ValueError as exc:
        return None, f"invalid json: {exc}"


def extract_installed_agents(inst_data: Optional[Dict[str, Any]]) -> Optional[Set[str]]:
    if not isinstance(inst_data, dict):
        return None
    res = inst_data.get("result")
    if not isinstance(res, dict):
        return None
    agents = res.get("agents")
    if not isinstance(agents, list):
        return None
    return {a["id"] for a in agents if isinstance(a, dict) and isinstance(a.get("id"), str) and a.get("id")}


def extract_model_catalog(models_data: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Extract {model_id: display_label} from `orca agent models --json` output."""
    if not isinstance(models_data, dict):
        return {}
    res = models_data.get("result")
    if not isinstance(res, dict):
        return {}
    models = res.get("models")
    if not isinstance(models, list):
        return {}
    catalog: Dict[str, str] = {}
    for entry in models:
        if not isinstance(entry, dict):
            continue
        mid = entry.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        label = entry.get("label")
        catalog[mid] = label.strip() if isinstance(label, str) and label.strip() else ""
    return catalog


def clear_model_catalog_cache() -> None:
    _MODEL_CATALOG_CACHE.clear()


def model_catalog_for_agent(
    agent: str,
    *,
    orca_cmd: Optional[str] = None,
    timeout: float = MODEL_CATALOG_TIMEOUT,
) -> Dict[str, str]:
    """Return the live model catalog for one agent, cached once per invocation."""
    cached = _MODEL_CATALOG_CACHE.get(agent)
    if cached is not None:
        return cached
    cmd = orca_cmd if orca_cmd is not None else resolve_orca()
    catalog: Dict[str, str] = {}
    if cmd:
        try:
            data, err = run_orca_json(cmd, "agent", "models", "--agent", agent, timeout=timeout)
            if err is None:
                catalog = extract_model_catalog(data)
        except Exception:
            catalog = {}
    _MODEL_CATALOG_CACHE[agent] = catalog
    return catalog


_DISPLAY_REVISION_RE = re.compile(r"(?:^|[\s_/-])(\d{8}|\d{4})(?=$|[\s_/-])")


def _display_revision_token(label: Optional[str]) -> Optional[str]:
    if not label:
        return None
    matches = _DISPLAY_REVISION_RE.findall(label)
    return matches[-1] if matches else None


def _revision_sort_key(token: str) -> Tuple[int, int]:
    if len(token) > 4:
        return (int(token[-4:]), int(token))
    return (int(token), int(token))


def _revision_is_newer(candidate: str, base: Optional[str]) -> bool:
    if not candidate.isdigit():
        return False
    if base is None or not base.isdigit():
        return True
    if len(candidate) > 4 and len(base) > 4:
        return int(candidate) > int(base)
    cand_date = int(candidate[-4:])
    base_date = int(base[-4:])
    if cand_date != base_date:
        return cand_date > base_date
    return False


def resolve_latest_model(
    model_id: str,
    catalog: Optional[Dict[str, str]],
) -> Tuple[str, Optional[str], Optional[str]]:
    """Resolve a configured model ID against its live catalog.

    Returns (effective_model_id, live_display_name, resolved_from). A dated
    revision sibling (`<id>-<digits>` or `<id>:<digits>`) is selected only when
    it is strictly newer than any date in the base alias's display name.
    """
    if not catalog:
        return model_id, None, None
    base_display = catalog.get(model_id) or None
    sibling_re = re.compile(rf"^{re.escape(model_id)}[-:](\d+)$")
    dated: List[Tuple[str, str]] = []
    for cid in catalog:
        if not isinstance(cid, str):
            continue
        match = sibling_re.match(cid)
        if match:
            dated.append((match.group(1), cid))
    if not dated:
        return model_id, base_display, None
    newest_token, newest_id = max(dated, key=lambda item: _revision_sort_key(item[0]))
    base_token = _display_revision_token(base_display)
    if _revision_is_newer(newest_token, base_token):
        return newest_id, catalog.get(newest_id) or None, model_id
    return model_id, base_display, None


def extract_accounts_map(acct_data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(acct_data, dict):
        return {}
    res = acct_data.get("result")
    if not isinstance(res, dict):
        return {}
    rl = res.get("rateLimits")
    return rl if isinstance(rl, dict) else {}


def _parse_percent(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return float(value)


def _quota_reserve_config(models_cfg: Any) -> Dict[str, Any]:
    if not isinstance(models_cfg, dict):
        return {}
    cfg = models_cfg.get("quota_reserve")
    return cfg if isinstance(cfg, dict) else {}


def evaluate_weekly_reserve(
    models_cfg: Any,
    plan_tier: Any,
    bucket_id: Any,
    bucket_info: Any,
    base_threshold: Any,
    *,
    now_ms: Optional[int] = None,
    ignore_reserve: bool = False,
) -> Dict[str, Any]:
    """Return the weekly reserve buffer decision for one quota window/bucket."""
    info = bucket_info if isinstance(bucket_info, dict) else {}
    minutes = info.get("windowMinutes")
    is_weekly = (
        "weekly" in str(bucket_id or "").lower()
        or "weekly" in str(info.get("windowName") or "").lower()
        or (
            isinstance(minutes, (int, float))
            and not isinstance(minutes, bool)
            and int(minutes) == 10080
        )
    )
    cfg = _quota_reserve_config(models_cfg)
    raw_buffer = cfg.get("brain_weekly_buffer_percent", 20)
    if isinstance(raw_buffer, bool) or not isinstance(raw_buffer, (int, float)) or not math.isfinite(raw_buffer):
        raw_buffer = 20
    buffer_pct = float(raw_buffer)
    raw_release = cfg.get("release_within_hours", 24)
    if isinstance(raw_release, bool) or not isinstance(raw_release, (int, float)) or not math.isfinite(raw_release):
        raw_release = 24
    release_within_hours = float(raw_release)
    tiers = cfg.get("apply_to_tiers")
    if not isinstance(tiers, (list, tuple)):
        tiers = ["pro"]

    if ignore_reserve or buffer_pct <= 0 or plan_tier not in tiers or not is_weekly:
        return {
            "active": False,
            "effective_threshold": base_threshold,
            "buffer_percent": 0,
            "hours_to_reset": None,
        }

    resets_at = info.get("resetsAt")
    if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool) and resets_at > 0:
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        hours_to_reset = max(0.0, (resets_at - now) / 3_600_000.0)
        if hours_to_reset > release_within_hours:
            eff = min(base_threshold, max(0, 100 - int(buffer_pct)))
            return {
                "active": True,
                "effective_threshold": eff,
                "buffer_percent": int(buffer_pct),
                "hours_to_reset": round(hours_to_reset, 2),
            }
        return {
            "active": False,
            "effective_threshold": base_threshold,
            "buffer_percent": int(buffer_pct),
            "hours_to_reset": round(hours_to_reset, 2),
        }

    return {
        "active": False,
        "effective_threshold": base_threshold,
        "buffer_percent": int(buffer_pct),
        "hours_to_reset": None,
    }


def parse_account_entry(
    plan: Dict[str, Any],
    accounts_map: Dict[str, Any],
    threshold: int,
    *,
    models_cfg: Optional[Dict[str, Any]] = None,
    reserve_cfg: Optional[Dict[str, Any]] = None,
    now_ms: Optional[int] = None,
    ignore_reserve: bool = False,
) -> Dict[str, Any]:
    """Parse an Orca rateLimits entry including top-level windows and multi-bucket quotas."""
    acct_key = plan.get("account_key") or ACCOUNT_KEY_MAP.get(plan.get("agent", ""))
    if reserve_cfg is not None:
        reserve_models_cfg: Dict[str, Any] = {"quota_reserve": reserve_cfg}
    elif isinstance(models_cfg, dict):
        reserve_models_cfg = models_cfg
    else:
        reserve_models_cfg = {}
    plan_tier = plan.get("tier", "standard")
    raw_release = _quota_reserve_config(reserve_models_cfg).get("release_within_hours", 24)
    if isinstance(raw_release, (int, float)) and not isinstance(raw_release, bool) and math.isfinite(raw_release):
        release_within_hours = raw_release
    else:
        release_within_hours = 24

    if not acct_key or not accounts_map:
        return {
            "account_key": acct_key,
            "status": "unknown",
            "reason": None,
            "usage": {},
            "usage_windows": {},
            "buckets": {},
            "bucket_groups": {},
        }

    entry = accounts_map.get(acct_key)
    if not isinstance(entry, dict):
        return {
            "account_key": acct_key,
            "status": "unknown",
            "reason": None,
            "usage": {},
            "usage_windows": {},
            "buckets": {},
            "bucket_groups": {},
        }

    raw_status = entry.get("status")
    usage: Dict[str, float] = {}
    usage_windows: Dict[str, Dict[str, Any]] = {}
    for window in ("session", "weekly", "monthly"):
        val = entry.get(window)
        if isinstance(val, dict):
            pct = _parse_percent(val.get("usedPercent"))
            if pct is not None:
                usage[window] = pct
                usage_windows[window] = {
                    "usedPercent": pct,
                    "windowMinutes": val.get("windowMinutes"),
                    "resetsAt": val.get("resetsAt"),
                }

    buckets: Dict[str, Dict[str, Any]] = {}
    raw_buckets = entry.get("buckets")
    if isinstance(raw_buckets, list):
        for b in raw_buckets:
            if not isinstance(b, dict):
                continue
            bid = b.get("id") or b.get("name")
            if not bid:
                continue
            buckets[str(bid)] = {
                "id": str(bid),
                "name": b.get("name"),
                "group": b.get("group"),
                "windowName": b.get("windowName"),
                "usedPercent": _parse_percent(b.get("usedPercent")),
                "windowMinutes": b.get("windowMinutes"),
                "resetsAt": b.get("resetsAt"),
            }

    top_max = max(usage.values()) if usage else None

    def _reserve_block(
        bucket_id: str,
        binfo: Dict[str, Any],
        pct: float,
    ) -> Tuple[bool, bool, Optional[Dict[str, Any]]]:
        res = evaluate_weekly_reserve(
            reserve_models_cfg,
            plan_tier,
            bucket_id,
            binfo,
            threshold,
            now_ms=now_ms,
            ignore_reserve=ignore_reserve,
        )
        eff = res["effective_threshold"]
        if pct >= eff:
            if res["active"] and pct < threshold:
                detail = dict(res)
                detail["bucket_id"] = bucket_id
                detail["used_percent"] = pct
                detail["release_within_hours"] = release_within_hours
                return False, True, detail
            return True, False, None
        return False, False, None

    top_normal_blocked = False
    top_reserve_held = False
    top_reserve_detail: Optional[Dict[str, Any]] = None
    for window in ("session", "weekly", "monthly"):
        pct = usage.get(window)
        winfo = usage_windows.get(window)
        if pct is None or not winfo:
            continue
        blocked_normal, held, detail = _reserve_block(window, winfo, pct)
        if blocked_normal:
            top_normal_blocked = True
        if held and detail is not None:
            if not top_reserve_held or pct > (top_reserve_detail or {}).get("used_percent", -1):
                top_reserve_held = True
                top_reserve_detail = detail

    # Evaluate configured bucket groups (e.g. Antigravity gemini vs 3p)
    bucket_groups: Dict[str, Dict[str, Any]] = {}
    plan_buckets_cfg = plan.get("buckets")
    any_bucket_data = False
    if isinstance(plan_buckets_cfg, dict) and plan_buckets_cfg:
        for group_name, bucket_ids in plan_buckets_cfg.items():
            group_usage: Dict[str, float] = {}
            group_normal_blocked = False
            group_reserve_held = False
            group_held_detail: Optional[Dict[str, Any]] = None
            for bid in bucket_ids or []:
                binfo = buckets.get(bid)
                if binfo and binfo.get("usedPercent") is not None:
                    pct = binfo["usedPercent"]
                    group_usage[bid] = pct
                    blocked_normal, held, detail = _reserve_block(str(bid), binfo, pct)
                    if blocked_normal:
                        group_normal_blocked = True
                    if held and detail is not None:
                        group_reserve_held = True
                        if group_held_detail is None or pct > group_held_detail.get("used_percent", -1):
                            group_held_detail = detail
            if group_normal_blocked:
                # Normal threshold exhaustion dominates; do not report this group as reserve-held.
                group_reserve_held = False
                group_held_detail = None
            if group_usage:
                any_bucket_data = True
                max_pct: Optional[float] = max(group_usage.values())
                exhausted = bool(group_normal_blocked or group_reserve_held or max_pct >= threshold)
            elif top_max is not None:
                # Fall back to top-level session/weekly/monthly usage when buckets are omitted/malformed
                group_usage = dict(usage)
                max_pct = top_max
                if top_max >= threshold or top_normal_blocked:
                    exhausted = True
                elif top_reserve_held:
                    exhausted = True
                    group_reserve_held = True
                    group_held_detail = dict(top_reserve_detail) if top_reserve_detail else None
                else:
                    exhausted = False
            else:
                max_pct = None
                exhausted = True
            group_state: Dict[str, Any] = {
                "usage": group_usage,
                "max_used_percent": max_pct,
                "exhausted": exhausted,
                "reserve_held": group_reserve_held,
            }
            if group_reserve_held and group_held_detail is not None:
                group_state["reserve_buffer"] = group_held_detail
            bucket_groups[group_name] = group_state

    if raw_status != "ok":
        return {
            "account_key": acct_key,
            "status": "unavailable",
            "reason": entry.get("error") or str(raw_status),
            "usage": usage,
            "usage_windows": usage_windows,
            "buckets": buckets,
            "bucket_groups": bucket_groups,
        }

    if bucket_groups:
        if not any_bucket_data and top_max is None:
            return {
                "account_key": acct_key,
                "status": "unavailable",
                "reason": "missing or malformed quota bucket and top-level usage data",
                "usage": usage,
                "usage_windows": usage_windows,
                "buckets": buckets,
                "bucket_groups": bucket_groups,
            }
        # Plan is exhausted if ALL configured bucket groups are exhausted
        all_exhausted = all(g["exhausted"] for g in bucket_groups.values())
        if all_exhausted:
            max_any = max(
                (g["max_used_percent"] for g in bucket_groups.values() if g["max_used_percent"] is not None),
                default=threshold,
            )
            all_reserve_held = all(g.get("reserve_held") for g in bucket_groups.values())
            held_detail = next(
                (g.get("reserve_buffer") for g in bucket_groups.values() if g.get("reserve_buffer")),
                None,
            )
            if all_reserve_held:
                reason = "all buckets held by weekly reserve buffer"
                if held_detail:
                    reason += (
                        f" ({held_detail.get('used_percent', max_any):.1f}% >= "
                        f"{held_detail.get('effective_threshold')}% with "
                        f"{held_detail.get('hours_to_reset', 0.0):.1f}h > "
                        f"{release_within_hours}h until reset)"
                    )
            else:
                reason = f"all buckets exhausted (max {max_any}% >= {threshold}%)"
            return {
                "account_key": acct_key,
                "status": "exhausted",
                "reason": reason,
                "usage": usage,
                "usage_windows": usage_windows,
                "buckets": buckets,
                "bucket_groups": bucket_groups,
                "reserve_held": all_reserve_held,
                "reserve_buffer": held_detail if all_reserve_held else None,
            }
    else:
        if top_max is not None and top_max >= threshold:
            return {
                "account_key": acct_key,
                "status": "exhausted",
                "reason": f"usage {top_max}% >= {threshold}%",
                "usage": usage,
                "usage_windows": usage_windows,
                "buckets": buckets,
                "bucket_groups": bucket_groups,
            }
        if top_reserve_held and top_reserve_detail is not None:
            detail = top_reserve_detail
            window = detail.get("bucket_id", "weekly")
            return {
                "account_key": acct_key,
                "status": "exhausted",
                "reason": (
                    f"weekly reserve buffer: window '{window}' held "
                    f"({detail.get('used_percent', top_max):.1f}% >= "
                    f"{detail.get('effective_threshold')}% with "
                    f"{detail.get('hours_to_reset', 0.0):.1f}h > "
                    f"{release_within_hours}h until reset)"
                ),
                "usage": usage,
                "usage_windows": usage_windows,
                "buckets": buckets,
                "bucket_groups": bucket_groups,
                "reserve_held": True,
                "reserve_buffer": detail,
            }

    return {
        "account_key": acct_key,
        "status": "ok",
        "reason": None,
        "usage": usage,
        "usage_windows": usage_windows,
        "buckets": buckets,
        "bucket_groups": bucket_groups,
        "reserve_held": False,
        "reserve_buffer": None,
    }


def evaluate_plans(
    models_cfg: Dict[str, Any],
    installed_agents: Optional[Set[str]],
    accounts_map: Dict[str, Any],
    active_cooldowns: Dict[str, Dict[str, Any]],
    threshold: Optional[int] = None,
    *,
    now_ms: Optional[int] = None,
    ignore_reserve: bool = False,
    reserve_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    eff_threshold = threshold if threshold is not None else int(models_cfg.get("quota_threshold_percent", DEFAULT_THRESHOLD))
    out: Dict[str, Dict[str, Any]] = {}
    for name, plan in (models_cfg.get("plans") or {}).items():
        agent = plan.get("agent")
        acct = parse_account_entry(
            plan,
            accounts_map,
            eff_threshold,
            models_cfg=models_cfg,
            reserve_cfg=reserve_cfg,
            now_ms=now_ms,
            ignore_reserve=ignore_reserve,
        )
        plan_cd = cooldown_mod.matching_cooldown(name, active_entries=active_cooldowns)

        reasons: List[str] = []
        if installed_agents is None:
            reasons.append("installed agents unknown (Orca agent probe unavailable)")
        elif agent not in installed_agents:
            reasons.append(f"agent '{agent}' not installed")
        if not accounts_map:
            reasons.append("account quotas unknown (Orca account probe unavailable)")
        elif acct["status"] == "unavailable":
            reasons.append(f"account unavailable: {acct['reason']}")
        elif acct["status"] == "exhausted":
            reasons.append(f"quota exhausted: {acct['reason']}")
        if plan.get("enabled") is False:
            reasons.append("disabled in policy/models.yaml")
        if plan_cd:
            reasons.append(f"in cooldown ({plan_cd['remaining_seconds']}s left: {plan_cd.get('reason', '')})")

        out[name] = {
            "name": name,
            "agent": agent,
            "account_key": acct["account_key"],
            "tier": plan.get("tier", "standard"),
            "allowed_repos": plan.get("allowed_repos", "all"),
            "purpose": plan.get("purpose", ""),
            "available": not reasons,
            "account_status": acct["status"],
            "reasons": reasons,
            "usage": acct["usage"],
            "usage_windows": acct.get("usage_windows") or {},
            "buckets": acct["buckets"],
            "bucket_groups": acct["bucket_groups"],
            "reserve_held": acct.get("reserve_held", False),
            "reserve_buffer": acct.get("reserve_buffer"),
            "models": plan.get("models") or [],
            "cooldown": plan_cd,
        }
    return out


def format_dispatch_args(agent: str, model_id: str, effort: Optional[str], agents_cfg: Dict[str, Any]) -> str:
    if not effort:
        return f"--agent {agent} --model {model_id}"
    mode = (agents_cfg.get(agent) or {}).get("effort_mode", "flag")
    if mode == "model_suffix":
        return f"--agent {agent} --model {model_id}-{effort}"
    if mode == "none":
        return f"--agent {agent} --model {model_id}"
    return f"--agent {agent} --model {model_id} --effort {effort}"


def resolve_role_name(models_cfg: Dict[str, Any], routing: Dict[str, Any], requested_role: str) -> str:
    if requested_role in routing:
        return requested_role
    aliases = models_cfg.get("role_aliases") or {}
    mapped = aliases.get(requested_role.lower())
    if mapped and mapped in routing:
        return mapped
    for key in routing:
        if key.lower() == requested_role.lower():
            return key
    raise ValueError(f"unknown role: {requested_role} (available: {', '.join(routing)})")


def resolve_profile_name(
    models_cfg: Dict[str, Any],
    profile_name: Optional[str],
    repo_vis: str,
) -> str:
    if profile_name:
        return profile_name
    defaults = models_cfg.get("default_profile_by_repo") or {}
    if repo_vis in defaults and defaults[repo_vis]:
        return str(defaults[repo_vis])
    return "pro" if repo_vis == "private" else "lite"


def resolve_routing_context(
    models_cfg: Dict[str, Any],
    *,
    profile_name: Optional[str],
    role_name: Optional[str],
    task_nature: Optional[str],
    cognitive_tier: Optional[str],
    repo_vis: str,
) -> Dict[str, Any]:
    tiers = models_cfg.get("cognitive_tiers") or {}
    if cognitive_tier is not None and cognitive_tier not in tiers:
        raise ValueError(
            f"unknown cognitive tier: {cognitive_tier} (available: {', '.join(tiers) or 'none'})"
        )

    nature_tier: Optional[str] = None
    nature_role: Optional[str] = None
    if task_nature is not None:
        natures = models_cfg.get("task_natures") or {}
        if task_nature not in natures:
            raise ValueError(
                f"unknown task nature: {task_nature} (available: {', '.join(natures) or 'none'})"
            )
        nature_cfg = natures[task_nature] or {}
        nature_tier = nature_cfg.get("cognitive_tier")
        nature_role = nature_cfg.get("role")

    role = role_name or nature_role
    if not role:
        raise ValueError("--role or --task-nature is required")

    warnings: List[str] = []
    tier: Optional[str] = None
    tier_source: Optional[str] = None
    if cognitive_tier:
        tier = cognitive_tier
        tier_source = "explicit"
        if nature_tier and nature_tier != cognitive_tier:
            warnings.append(
                f"explicit --cognitive-tier {cognitive_tier} overrides task nature '{task_nature}' ({nature_tier})"
            )
    elif nature_tier:
        tier = nature_tier
        tier_source = "task_nature"
    else:
        aliases = models_cfg.get("role_aliases") or {}
        canonical = aliases.get(role.lower(), role)
        inferred = (models_cfg.get("role_cognitive_tier") or {}).get(canonical)
        if inferred:
            tier = inferred
            tier_source = "role"

    matrix = models_cfg.get("profile_matrix") or {}
    if profile_name:
        profile = profile_name
        profile_source = "explicit"
        if tier is not None:
            matrix_profile = (matrix.get(repo_vis) or {}).get(tier)
            if matrix_profile and matrix_profile != profile_name:
                warnings.append(
                    f"explicit --profile {profile_name} overrides cognitive tier {tier} (matrix -> {matrix_profile})"
                )
    elif tier is not None:
        matrix_profile = (matrix.get(repo_vis) or {}).get(tier)
        if not matrix_profile:
            raise ValueError(f"profile_matrix has no entry for repo={repo_vis} tier={tier}")
        profile = matrix_profile
        profile_source = "matrix"
    else:
        profile = resolve_profile_name(models_cfg, None, repo_vis)
        profile_source = "repo_default"

    return {
        "profile": profile,
        "profile_source": profile_source,
        "role": role,
        "cognitive_tier": tier,
        "cognitive_tier_source": tier_source,
        "task_nature": task_nature,
        "warnings": warnings,
    }


def resolve_candidates(
    models_cfg: Dict[str, Any],
    plan_states: Dict[str, Dict[str, Any]],
    profile_name: Optional[str],
    role_name: str,
    repo_vis: str,
    active_cooldowns: Optional[Dict[str, Dict[str, Any]]] = None,
    threshold: Optional[int] = None,
    *,
    ignore_reserve: bool = False,
    now_ms: Optional[int] = None,
    model_catalog_lookup: Optional[Callable[[str], Dict[str, str]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    profiles = models_cfg.get("profiles") or {}
    effective_profile = resolve_profile_name(models_cfg, profile_name, repo_vis)
    if effective_profile not in profiles:
        raise ValueError(f"unknown profile: {effective_profile} (available: {', '.join(profiles) or 'none'})")
    prof = profiles[effective_profile]
    allowed_tiers = set(prof.get("allowed_tiers") or [])
    routing = prof.get("routing") or {}

    canonical_role = resolve_role_name(models_cfg, routing, role_name)
    default_effort = models_cfg.get("default_effort", "high")
    eff_threshold = threshold if threshold is not None else int(models_cfg.get("quota_threshold_percent", DEFAULT_THRESHOLD))
    agents_cfg = models_cfg.get("agents") or {}
    cd_map = active_cooldowns if active_cooldowns is not None else {}

    candidates: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for entry in routing[canonical_role]:
        parts = [p.strip() for p in entry.split("/", 1)]
        if len(parts) != 2:
            skipped.append({"entry": entry, "reason": "invalid format (expected 'Plan / model_id')"})
            continue
        pname, model_id = parts
        pstate = plan_states.get(pname)
        if not pstate:
            skipped.append({"entry": entry, "reason": f"plan '{pname}' not defined"})
            continue
        if allowed_tiers and pstate["tier"] not in allowed_tiers:
            skipped.append({"entry": entry, "reason": f"tier '{pstate['tier']}' excluded by profile '{effective_profile}'"})
            continue
        if repo_vis != "public" and pstate["allowed_repos"] != "all":
            skipped.append({"entry": entry, "reason": f"{pstate['allowed_repos']} plan disallowed for private repo"})
            continue
        if not pstate["available"]:
            skipped.append({"entry": entry, "reason": "; ".join(pstate["reasons"])})
            continue

        m_cfg = next((m for m in pstate["models"] if isinstance(m, dict) and m.get("id") == model_id), {})
        bucket_name = m_cfg.get("bucket")

        # Bucket-level quota check (e.g. Antigravity gemini vs 3p)
        model_usage = dict(pstate["usage"])
        if bucket_name and bucket_name in (pstate.get("bucket_groups") or {}):
            bgroup = pstate["bucket_groups"][bucket_name]
            model_usage = dict(bgroup.get("usage") or {})
            if bgroup.get("exhausted"):
                if bgroup.get("reserve_held") and not ignore_reserve:
                    rb = bgroup.get("reserve_buffer") or {}
                    used = rb.get("used_percent", bgroup.get("max_used_percent"))
                    eff = rb.get("effective_threshold")
                    hrs = rb.get("hours_to_reset")
                    rel = rb.get("release_within_hours", 24)
                    try:
                        detail = f"{float(used):.1f}% >= {eff}% with {float(hrs):.1f}h > {rel}h until reset"
                    except (TypeError, ValueError):
                        detail = f"{used}% >= {eff}% until reset"
                    skipped.append({
                        "entry": entry,
                        "reason": f"bucket '{bucket_name}' held by weekly reserve buffer ({detail})",
                    })
                    continue
                if not (bgroup.get("reserve_held") and ignore_reserve):
                    skipped.append({
                        "entry": entry,
                        "reason": f"bucket '{bucket_name}' exhausted ({bgroup.get('max_used_percent')}% >= {eff_threshold}%)",
                    })
                    continue

        # Model- or bucket-level 429 cooldown check
        cd = cooldown_mod.matching_cooldown(pname, model_id=model_id, bucket=bucket_name, active_entries=cd_map)
        if cd:
            skipped.append({
                "entry": entry,
                "reason": f"in cooldown ({cd['remaining_seconds']}s left: {cd.get('reason', '')})",
            })
            continue

        effort = m_cfg.get("effort", default_effort)
        effective_model = model_id
        display_name: Optional[str] = None
        resolved_from: Optional[str] = None
        if model_catalog_lookup is not None:
            try:
                catalog = model_catalog_lookup(pstate["agent"]) or {}
            except Exception:
                catalog = {}
            effective_model, display_name, resolved_from = resolve_latest_model(model_id, catalog)
        candidate = {
            "plan": pname,
            "tier": pstate["tier"],
            "agent": pstate["agent"],
            "model": effective_model,
            "model_display_name": display_name,
            "bucket": bucket_name,
            "effort": effort,
            "usage": model_usage,
            "args": format_dispatch_args(pstate["agent"], effective_model, effort, agents_cfg),
        }
        if resolved_from:
            candidate["resolved_from"] = resolved_from
        candidates.append(candidate)

    return candidates, skipped


_TRANSIENT_UPSTREAM_SIGNALS = (
    "503",
    "502",
    "504",
    "500",
    "timeout",
    "timed out",
    "temporarily unavailable",
    "cooldown",
    "429",
)

TRANSIENT_UPSTREAM_WARNING = (
    "upstream transient outage detected (503/timeout/cooldown): default to wait-and-retry; "
    "do NOT silently escalate to higher-tier/expensive pro/brain models. If genuinely urgent, "
    "ask the owner first; for Antigravity hands workers use gemini-4-hydrogen, never gemini-4-neon."
)


def has_transient_upstream_skip(skipped: List[Dict[str, Any]]) -> bool:
    for item in skipped:
        text = f"{item.get('reason', '')} {item.get('entry', '')}".lower()
        if any(signal in text for signal in _TRANSIENT_UPSTREAM_SIGNALS):
            return True
    return False


def _run_quick(cmd: List[str], timeout: int = DEFAULT_SUBPROCESS_TIMEOUT, discard_stdout: bool = False) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if discard_stdout else subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, "" if discard_stdout else (proc.stdout or ""), proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


class RepoVisibilityConflict(ValueError):
    """Raised when --repo and --repo-path disagree on a confidential repo."""


def repo_slug_from_remote(remote_url: str) -> Optional[str]:
    """Extract 'owner/repo' from a GitHub origin URL; None for anything else."""
    raw = (remote_url or "").strip()
    if not raw:
        return None
    host = ""
    path = ""
    scp = re.match(r"^(?:[\w.-]+@)?([\w.-]+):(?!//)(.+)$", raw)
    if scp:
        host, path = scp.group(1), scp.group(2)
    else:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme not in ("ssh", "git", "http", "https"):
            return None
        host = parsed.hostname or ""
        path = parsed.path.lstrip("/")
    if host.lower() not in GITHUB_HOSTS:
        return None
    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [p for p in path.split("/") if p]
    if len(parts) != 2:
        return None
    return f"{parts[0]}/{parts[1]}"


def git_origin_slug(repo_path: Path, timeout: int = DEFAULT_SUBPROCESS_TIMEOUT) -> Tuple[Optional[str], str]:
    rc, out, err = _run_quick(["git", "-C", str(repo_path), "remote", "get-url", "origin"], timeout=timeout)
    if rc != 0:
        return None, (err.strip() or out.strip() or f"git exit {rc}")
    slug = repo_slug_from_remote(out.strip())
    if slug is None:
        return None, f"unsupported origin remote: {out.strip()}"
    return slug, ""


def load_repo_policy(path: Optional[Path]) -> Dict[str, Any]:
    """Load local repo registry + confidential patterns; missing/invalid -> empty."""
    empty: Dict[str, Any] = {"repos": {}, "confidential_patterns": []}
    if path is None:
        return empty
    policy_path = Path(path)
    if not policy_path.is_file():
        return empty
    try:
        data = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return empty
    if not isinstance(data, dict):
        return empty
    repos = data.get("repos")
    raw_patterns = data.get("confidential_patterns")
    patterns = (
        [str(p).strip().lower() for p in raw_patterns if isinstance(p, str) and p.strip()]
        if isinstance(raw_patterns, list)
        else []
    )
    return {
        "repos": repos if isinstance(repos, dict) else {},
        "confidential_patterns": patterns,
    }


def load_repo_registry(path: Optional[Path]) -> Dict[str, Any]:
    """Load the local (gitignored) repo registry; missing/invalid -> no entries."""
    return load_repo_policy(path)["repos"]


def repo_matches_confidential_patterns(
    patterns: List[str], repo_path: Path, slug: Optional[str]
) -> Optional[str]:
    """Return the first matching confidential glob, or None."""
    targets = [repo_path.name]
    if slug:
        targets.extend([slug, slug.rsplit("/", 1)[-1]])
    lowered = [t.strip().lower() for t in targets if t and t.strip()]
    for pattern in patterns:
        pat = pattern.strip().lower()
        if not pat:
            continue
        for target in lowered:
            if fnmatch.fnmatchcase(target, pat):
                return pattern
    return None


def _entry_blocks_public_models(entry: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(entry, dict):
        return False
    return entry.get("confidential") is True or entry.get("allow_public_models") is False


def _normalize_repo_slug(value: str) -> str:
    slug = value.strip().rstrip("/")
    if slug.endswith(".git"):
        slug = slug[:-4]
    return slug.lower()


def _registry_key_matches(key: str, repo_path: Path, slug: Optional[str]) -> bool:
    text = key.strip()
    if not text:
        return False
    if text.startswith(("/", "~", ".")):
        try:
            return Path(text).expanduser().resolve() == repo_path.expanduser().resolve()
        except OSError:
            return False
    return slug is not None and _normalize_repo_slug(text) == _normalize_repo_slug(slug)


def find_repo_entry(registry: Dict[str, Any], repo_path: Path, slug: Optional[str]) -> Optional[Dict[str, Any]]:
    for key, entry in registry.items():
        if isinstance(entry, dict) and _registry_key_matches(str(key), repo_path, slug):
            return entry
    return None


def visibility_cache_path() -> Path:
    env_dir = (os.environ.get("FLEET_STATE_DIR") or "").strip()
    base = Path(env_dir).expanduser() if env_dir else cooldown_mod.default_state_dir(REPO_ROOT)
    return base / "repo-visibility-cache.json"


def _read_visibility_cache(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_visibility_cache(path: Path, cache: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def lookup_gh_visibility(slug: str, timeout: int = DEFAULT_SUBPROCESS_TIMEOUT, now: Optional[float] = None) -> Tuple[Optional[bool], str]:
    """Return (is_private, detail) via `gh repo view` with a 1h local cache.

    None means unverified; callers must fail closed to private.
    """
    now = time.time() if now is None else now
    cache_file = visibility_cache_path()
    cache = _read_visibility_cache(cache_file)
    cached = cache.get(_normalize_repo_slug(slug))
    if isinstance(cached, dict):
        checked_at = cached.get("checked_at")
        is_private = cached.get("is_private")
        if (
            isinstance(checked_at, (int, float))
            and not isinstance(checked_at, bool)
            and isinstance(is_private, bool)
            and now - checked_at < REPO_VISIBILITY_CACHE_TTL
        ):
            return is_private, "cached gh repo view"

    cli = shutil.which("gh")
    if not cli:
        return None, "gh CLI not found"
    rc, out, err = _run_quick([cli, "repo", "view", slug, "--json", "isPrivate,visibility"], timeout=timeout)
    if rc != 0:
        lines = (err or out or f"exit {rc}").strip().splitlines()
        return None, f"gh repo view failed: {lines[0] if lines else rc}"
    try:
        data = json.loads(out)
    except ValueError:
        return None, "gh repo view returned invalid JSON"
    if not isinstance(data, dict):
        return None, "gh repo view returned an unexpected payload"
    is_private = data.get("isPrivate")
    visibility = str(data.get("visibility") or "").strip().lower()
    if isinstance(is_private, bool):
        resolved = is_private or visibility in ("private", "internal")
    elif visibility in ("public", "private", "internal"):
        resolved = visibility != "public"
    else:
        return None, "gh repo view omitted visibility"
    cache[_normalize_repo_slug(slug)] = {"is_private": resolved, "checked_at": now}
    _write_visibility_cache(cache_file, cache)
    return resolved, f"gh visibility={visibility or ('private' if resolved else 'public')}"


def resolve_repo_context(
    explicit_repo: Optional[str] = None,
    repo_path: Optional[Path] = None,
    repos_policy: Optional[Path] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Resolve routing tier, actual visibility, and audit provenance.

    Opt-out policy: ordinary private code repos default-allow public_only plans.
    Repos marked confidential (registry flag or pattern match) stay blocked from
    public_only (fail-closed). Unverifiable visibility is still reported private.
    """
    if repo_path is None:
        if explicit_repo:
            return {
                "repo": explicit_repo,
                "repo_visibility": explicit_repo,
                "visibility_source": "explicit_flag",
                "repo_path": None,
                "visibility_detail": "--repo flag",
            }
        return {
            "repo": "public",
            "repo_visibility": "public",
            "visibility_source": "default_public_legacy",
            "repo_path": None,
            "visibility_detail": "no --repo/--repo-path; legacy public default",
        }

    path = Path(repo_path).expanduser()
    if not path.is_dir():
        raise ValueError(f"--repo-path is not a directory: {path}")
    path = path.resolve()
    slug, remote_detail = git_origin_slug(path)
    policy = load_repo_policy(repos_policy or DEFAULT_REPOS_POLICY)
    entry = find_repo_entry(policy["repos"], path, slug)
    patterns = list(DEFAULT_CONFIDENTIAL_PATTERNS) + list(policy["confidential_patterns"])
    pattern_hit = repo_matches_confidential_patterns(patterns, path, slug)

    entry_visibility = str(entry.get("visibility") or "").strip().lower() if isinstance(entry, dict) else ""
    entry_reason = str(entry.get("reason") or "") if isinstance(entry, dict) else ""
    if entry_visibility in ("public", "private"):
        visibility = entry_visibility
        source = "local_registry"
        detail = entry_reason or "local registry entry"
    elif slug is None:
        visibility = "private"
        source = "unverified"
        detail = remote_detail or "no GitHub origin remote"
    else:
        gh_private, gh_detail = lookup_gh_visibility(slug, now=now)
        if gh_private is None:
            visibility = "private"
            source = "unverified"
            detail = gh_detail
        else:
            visibility = "private" if gh_private else "public"
            source = "gh_verified"
            detail = gh_detail

    if explicit_repo == "public" and visibility != "public":
        raise RepoVisibilityConflict(
            f"conflicting repo visibility: --repo public but --repo-path {path} resolves to "
            f"{visibility} ({source}: {detail})"
        )

    if _entry_blocks_public_models(entry) or pattern_hit is not None:
        reasons: List[str] = []
        if _entry_blocks_public_models(entry):
            reasons.append(entry_reason or "confidential registry entry")
        if pattern_hit is not None:
            reasons.append(f"matched confidential pattern '{pattern_hit}'")
        if entry_reason and entry_reason not in reasons:
            reasons.append(entry_reason)
        if detail and detail not in reasons:
            reasons.append(detail)
        return {
            "repo": "private",
            "repo_visibility": visibility,
            "visibility_source": "confidential_blocked",
            "repo_path": str(path),
            "visibility_detail": "; ".join(reasons) or "confidential repo blocked",
        }

    if entry is not None and entry.get("allow_public_models") is True:
        return {
            "repo": "private" if explicit_repo == "private" else "public",
            "repo_visibility": visibility,
            "visibility_source": "local_exemption",
            "repo_path": str(path),
            "visibility_detail": entry_reason or "local exemption",
        }

    if visibility == "public":
        return {
            "repo": explicit_repo or "public",
            "repo_visibility": "public",
            "visibility_source": source,
            "repo_path": str(path),
            "visibility_detail": detail,
        }

    if explicit_repo == "private":
        return {
            "repo": "private",
            "repo_visibility": "private",
            "visibility_source": "explicit_flag",
            "repo_path": str(path),
            "visibility_detail": detail,
        }

    return {
        "repo": "public",
        "repo_visibility": "private",
        "visibility_source": "default_allow",
        "repo_path": str(path),
        "visibility_detail": detail,
    }


def probe_instabox(timeout: int = DEFAULT_SUBPROCESS_TIMEOUT) -> Dict[str, Any]:
    cli = shutil.which("instabox")
    if not cli:
        return {"installed": False, "status": "missing", "detail": "instabox CLI not found", "running_sandboxes": 0}
    rc, out, err = _run_quick([cli, "ls", "--json"], timeout=timeout)
    if rc == 124:
        return {"installed": True, "cli": cli, "status": "timeout", "detail": err, "running_sandboxes": 0}
    try:
        data = json.loads(out) if out.strip() else {}
    except ValueError:
        data = None

    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        msg = data["error"].get("message") or "instabox error"
        status = "auth_required" if "login" in msg.lower() or "expired" in msg.lower() else "error"
        return {"installed": True, "cli": cli, "status": status, "detail": msg, "running_sandboxes": 0}

    if rc != 0:
        msg = (err or out or f"exit {rc}").strip().splitlines()[0]
        status = "auth_required" if "login" in msg.lower() or "expired" in msg.lower() else "error"
        return {"installed": True, "cli": cli, "status": status, "detail": msg, "running_sandboxes": 0}

    boxes = data if isinstance(data, list) else (data.get("sandboxes") or data.get("boxes") or [] if isinstance(data, dict) else [])
    running = sum(1 for b in boxes if isinstance(b, dict) and str(b.get("status", "")).lower() == "running")
    return {
        "installed": True,
        "cli": cli,
        "status": "ok",
        "detail": f"{running} running / {len(boxes)} total",
        "running_sandboxes": running,
        "total_sandboxes": len(boxes),
    }


def probe_modal(compute_cfg: Dict[str, Any], timeout: int = DEFAULT_SUBPROCESS_TIMEOUT) -> Dict[str, Any]:
    modal_cfg = (compute_cfg.get("environments") or {}).get("modal") or {}
    fallback = Path(modal_cfg.get("cli_fallback") or "~/.venvs/modal/bin/modal").expanduser()
    on_path = shutil.which("modal")
    cli = on_path or (str(fallback) if fallback.is_file() else None)
    config_present = (Path.home() / ".modal.toml").is_file()

    if not cli:
        return {
            "installed": False,
            "on_path": False,
            "config_present": config_present,
            "status": "missing",
            "detail": "modal CLI not found on PATH or fallback venv",
        }

    rc, out, err = _run_quick([cli, "--version"], timeout=timeout)
    version = (out or err).strip().splitlines()[0] if (out or err).strip() else None
    if rc != 0:
        return {
            "installed": True,
            "cli": cli,
            "on_path": bool(on_path),
            "config_present": config_present,
            "status": "error",
            "detail": version or f"exit {rc}",
        }
    status = "ok" if on_path else "fallback_only"
    detail = f"{version}" + ("" if on_path else f" (not on PATH; using {cli})")
    return {
        "installed": True,
        "cli": cli,
        "on_path": bool(on_path),
        "config_present": config_present,
        "status": status,
        "detail": detail,
    }


def probe_telemetry(compute_cfg: Dict[str, Any], timeout: int = 3) -> Dict[str, Any]:
    tel = compute_cfg.get("telemetry") or {}
    raw_url = tel.get("vm_url")
    vm_url = str(raw_url).strip().rstrip("/") if raw_url is not None else ""
    if not vm_url:
        return {
            "url": None,
            "status": "not_configured",
            "detail": "telemetry.vm_url not set (override in policy/compute.local.yaml)",
        }
    parsed = urllib.parse.urlparse(vm_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {
            "url": vm_url,
            "status": "error",
            "detail": "invalid telemetry.vm_url (expected http:// or https:// URL)",
        }
    health_path = str(tel.get("health_path") or "/health")
    url = f"{vm_url}{health_path}"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            if 200 <= code < 300:
                return {"url": url, "status": "ok", "detail": f"HTTP {code}"}
            return {"url": url, "status": "error", "detail": f"HTTP {code}"}
    except (urllib.error.URLError, http.client.HTTPException, ValueError, TimeoutError, OSError) as exc:
        return {"url": url, "status": "unreachable", "detail": str(exc)}


def probe_infisical(timeout: int = DEFAULT_SUBPROCESS_TIMEOUT) -> Dict[str, Any]:
    cli = shutil.which("infisical")
    if not cli:
        return {"installed": False, "authenticated": False, "status": "missing", "detail": "infisical CLI not found"}
    # Discard stdout so no access token is ever read into memory or printed.
    rc, _, err = _run_quick([cli, "user", "get", "token", "--silent"], timeout=timeout, discard_stdout=True)
    if rc == 0:
        return {"installed": True, "cli": cli, "authenticated": True, "status": "ok", "detail": "authenticated"}
    if rc == 124:
        return {"installed": True, "cli": cli, "authenticated": False, "status": "timeout", "detail": err}
    hint = "not authenticated (run `infisical login`)"
    if "no valid login session" in err.lower() or "infisical login" in err.lower():
        hint = "no valid login session (run `infisical login`)"
    return {"installed": True, "cli": cli, "authenticated": False, "status": "auth_required", "detail": hint}


def probe_gh(timeout: int = DEFAULT_SUBPROCESS_TIMEOUT) -> Dict[str, Any]:
    cli = shutil.which("gh")
    if not cli:
        return {"installed": False, "authenticated": False, "status": "missing", "detail": "gh CLI not found"}
    rc, out, err = _run_quick([cli, "auth", "status"], timeout=timeout)
    combined = (out + "\n" + err).strip()
    if rc == 0:
        # Extract account line safely without any token line
        account_line = next((l.strip() for l in combined.splitlines() if "Logged in to" in l), "authenticated")
        return {"installed": True, "cli": cli, "authenticated": True, "status": "ok", "detail": account_line}
    if rc == 124:
        return {"installed": True, "cli": cli, "authenticated": False, "status": "timeout", "detail": err}
    return {"installed": True, "cli": cli, "authenticated": False, "status": "auth_required", "detail": "not logged in (run `gh auth login`)"}


def probe_compute_and_auth(compute_cfg: Dict[str, Any], timeout: int = DEFAULT_SUBPROCESS_TIMEOUT) -> Dict[str, Any]:
    return {
        "local": {
            "host": socket.gethostname(),
            "status": "ok",
        },
        "instabox": probe_instabox(timeout=timeout),
        "modal": probe_modal(compute_cfg, timeout=timeout),
        "host_telemetry": probe_telemetry(compute_cfg, timeout=min(timeout, 3)),
        "infisical": probe_infisical(timeout=timeout),
        "gh": probe_gh(timeout=timeout),
    }


def _print_compute(compute: Dict[str, Any]) -> None:
    print("compute & auth:")
    print(f"  - local: {compute['local']['host']} [{compute['local']['status']}]")
    for key in ("instabox", "modal", "host_telemetry", "infisical", "gh"):
        item = compute[key]
        print(f"  - {key}: {item['status']} ({item.get('detail', '')})")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="On-the-fly live discovery and dispatch selector.")
    ap.add_argument("--models-policy", type=Path, default=DEFAULT_MODELS_POLICY)
    ap.add_argument("--compute-policy", type=Path, default=DEFAULT_COMPUTE_POLICY)
    ap.add_argument("--all", action="store_true", help="Full live snapshot (models, quotas, cooldowns, compute, auth)")
    ap.add_argument("--compute", action="store_true", help="Probe compute & auth readiness only")
    ap.add_argument("--profile", help="Profile from policy/models.yaml (e.g. pro, lite)")
    ap.add_argument("--role", help="Routing role (e.g. Master, Conductor, 编码、测试、脚本)")
    ap.add_argument("--cognitive-tier", choices=("brain", "hands"), default=None, help="Cognitive tier axis: brain (frontier 0->1 thinking) or hands (spec-driven execution)")
    ap.add_argument("--task-nature", default=None, help="Task nature from policy task_natures (e.g. research, design, implement, gathering); implies cognitive tier and default role")
    ap.add_argument("--repo", choices=("public", "private"), default=None, help="Repo visibility flag (legacy; prefer --repo-path)")
    ap.add_argument("--repo-path", type=Path, default=None, help="Local repo path; derives visibility via git origin + gh, fail-closed to private")
    ap.add_argument("--repos-policy", type=Path, default=None, help="Local repo confidentiality registry (default policy/repos.local.yaml)")
    ap.add_argument("--threshold", type=int, default=None, help="Quota exhaustion threshold percent (default from policy)")
    ap.add_argument("--ignore-reserve", action="store_true", help="Bypass the weekly reserve buffer (full quota up to threshold)")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    try:
        compute_cfg = load_yaml(args.compute_policy)
    except (FileNotFoundError, OSError, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.compute and not args.all and not args.role and not args.task_nature:
        compute = probe_compute_and_auth(compute_cfg)
        if args.as_json:
            print(json.dumps({"compute": compute}, ensure_ascii=False, indent=2))
        else:
            _print_compute(compute)
        return 0

    try:
        models_cfg = load_yaml(args.models_policy)
    except (FileNotFoundError, OSError, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.cognitive_tier and not (args.role or args.task_nature):
        print("error: --cognitive-tier requires --role or --task-nature", file=sys.stderr)
        return 2

    repo_ctx: Dict[str, Any] = {
        "repo": "public",
        "repo_visibility": "public",
        "visibility_source": "default_public_legacy",
        "repo_path": None,
        "visibility_detail": "",
    }
    # Resolve repo provenance whenever the caller supplied repo intent, in
    # routing and --all modes alike; otherwise --repo-path was silently dropped.
    if args.repo or args.repo_path or args.role or args.task_nature:
        try:
            repo_ctx = resolve_repo_context(args.repo, args.repo_path, args.repos_policy)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    repo_vis = repo_ctx["repo"]

    orca = resolve_orca()
    inst_data, inst_err = run_orca_json(orca, "agent", "installed")
    acct_data, acct_err = run_orca_json(orca, "account", "list")
    installed = extract_installed_agents(inst_data)
    accounts_map = extract_accounts_map(acct_data)
    active_cooldowns = cooldown_mod.load_cooldowns()
    ignore_reserve = bool(args.ignore_reserve or args.threshold is not None)
    plan_states = evaluate_plans(
        models_cfg,
        installed,
        accounts_map,
        active_cooldowns,
        threshold=args.threshold,
        ignore_reserve=ignore_reserve,
    )
    probe_warnings = [e for e in (inst_err, acct_err) if e]

    if args.role or args.task_nature:
        try:
            ctx = resolve_routing_context(
                models_cfg,
                profile_name=args.profile,
                role_name=args.role,
                task_nature=args.task_nature,
                cognitive_tier=args.cognitive_tier,
                repo_vis=repo_vis,
            )
            candidates, skipped = resolve_candidates(
                models_cfg,
                plan_states,
                ctx["profile"],
                ctx["role"],
                repo_vis,
                active_cooldowns=active_cooldowns,
                threshold=args.threshold,
                ignore_reserve=ignore_reserve,
                model_catalog_lookup=lambda agent: model_catalog_for_agent(agent, orca_cmd=orca),
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not candidates and has_transient_upstream_skip(skipped):
            ctx["warnings"].append(TRANSIENT_UPSTREAM_WARNING)

        payload = {
            "profile": ctx["profile"],
            "role": ctx["role"],
            "repo": repo_vis,
            "repo_visibility": repo_ctx["repo_visibility"],
            "visibility_source": repo_ctx["visibility_source"],
            "repo_path": repo_ctx["repo_path"],
            "visibility_detail": repo_ctx["visibility_detail"],
            "candidates": candidates,
            "skipped": skipped,
            "active_cooldowns": list(active_cooldowns.values()),
            "probe_warnings": probe_warnings,
            "cognitive_tier": ctx["cognitive_tier"],
            "cognitive_tier_source": ctx["cognitive_tier_source"],
            "task_nature": ctx["task_nature"],
            "profile_source": ctx["profile_source"],
            "routing_warnings": ctx["warnings"],
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            header = f"profile={payload['profile']} role={payload['role']} repo={repo_vis}"
            if repo_ctx["repo_path"]:
                header += f" visibility={repo_ctx['repo_visibility']}({repo_ctx['visibility_source']})"
            if ctx["cognitive_tier"] is not None:
                header += f" cognitive_tier={ctx['cognitive_tier']}({ctx['cognitive_tier_source']})"
                if ctx["task_nature"]:
                    header += f" task_nature={ctx['task_nature']}"
            print(header)
            if candidates:
                for i, c in enumerate(candidates, 1):
                    b = f" bucket={c['bucket']}" if c.get("bucket") else ""
                    u = f" usage={c['usage']}" if c.get("usage") else ""
                    label = f' label="{c["model_display_name"]}"' if c.get("model_display_name") else ""
                    print(f"  {i}. [{c['plan']} ({c['tier']}){b}] {c['args']}{u}{label}")
            else:
                print("  NO AVAILABLE CANDIDATES")
            for s in skipped:
                print(f"  skip: {s['entry']} ({s['reason']})")
            for w in ctx["warnings"]:
                print(f"  note: {w}")
            for w in probe_warnings:
                print(f"  warn: {w}")
        return 0 if candidates else 1

    # Default / --all mode
    compute = probe_compute_and_auth(compute_cfg)
    payload = {
        "installed_agents": sorted(installed) if installed is not None else None,
        "repo": repo_vis,
        "repo_visibility": repo_ctx["repo_visibility"],
        "visibility_source": repo_ctx["visibility_source"],
        "repo_path": repo_ctx["repo_path"],
        "visibility_detail": repo_ctx["visibility_detail"],
        "plans": plan_states,
        "profiles": list((models_cfg.get("profiles") or {}).keys()),
        "profile_matrix": models_cfg.get("profile_matrix") or {},
        "active_cooldowns": list(active_cooldowns.values()),
        "compute": compute,
        "probe_warnings": probe_warnings,
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"installed agents: {', '.join(payload['installed_agents']) if payload['installed_agents'] is not None else 'unknown'}")
        repo_line = f"repo: {repo_vis} visibility={repo_ctx['repo_visibility']} source={repo_ctx['visibility_source']}"
        if repo_ctx["repo_path"]:
            repo_line += f" path={repo_ctx['repo_path']}"
        if repo_ctx["visibility_detail"]:
            repo_line += f" ({repo_ctx['visibility_detail']})"
        print(repo_line)
        print(f"profiles: {', '.join(payload['profiles']) or 'none'}")
        print("plans:")
        for p in plan_states.values():
            state = "OK" if p["available"] else "SKIP (" + "; ".join(p["reasons"]) + ")"
            u = f" usage={p['usage']}" if p["usage"] else ""
            print(f"  - {p['name']} [{p['tier']}, {p['agent']}, {p['allowed_repos']}]: {state}{u}")
            if p.get("bucket_groups"):
                for gname, ginfo in p["bucket_groups"].items():
                    gstate = "EXHAUSTED" if ginfo["exhausted"] else "ok"
                    if ginfo.get("reserve_held"):
                        gstate = "RESERVE HELD"
                    print(f"      bucket[{gname}]: {gstate} {ginfo['usage']}")
        if active_cooldowns:
            print("active cooldowns:")
            for cd in active_cooldowns.values():
                print(f"  - {cd['target']}: {cd['remaining_seconds']}s left ({cd.get('reason', '')})")
        else:
            print("active cooldowns: none")
        _print_compute(compute)
        for w in probe_warnings:
            print(f"  warn: {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
