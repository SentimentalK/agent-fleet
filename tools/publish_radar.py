#!/usr/bin/env python3
"""Validate and publish a weekly model-market radar snapshot.

The radar JSON is validated fail-closed before any network I/O, then pushed to
the fleet board and (optionally) to VictoriaMetrics' Prometheus import endpoint.

Usage:
  publish_radar.py --file radar/YYYY-Www.json [--url URL] [--vm-url URL]
                   [--skip-board] [--skip-vm] [--dry-run] [--quiet-ok]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from sync_board import (  # noqa: E402
    ConfigError,
    load_board_policy,
    load_vm_url,
    post_json,
    post_text,
    resolve_url,
    sanitize_url,
    vm_import_endpoint,
)

WEEK_RE = re.compile(r"^\d{4}-W(?:0[1-9]|[1-4]\d|5[0-3])$")
TIERS = ("frontier_brain", "budget_hands", "local")
MODEL_STATUSES = ("active", "candidate", "watch", "avoid")
PRIVACY_SCOPES = ("all_repos", "public_only", "local_offline")
BILLING_TYPES = ("subscription", "api_payg", "local_hardware")
ACTIONS = ("keep", "ab_test", "switch")
CONFIDENCES = ("high", "medium", "low")


# ---------------------------------------------------------------- validation


def _fail(path: str, message: str) -> None:
    raise ConfigError(f"{path}: {message}" if path else message)


def _require_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        _fail(path, "must be an object")
    return value


def _require_list(value: Any, path: str) -> List[Any]:
    if not isinstance(value, list):
        _fail(path, "must be an array")
    return value


def _require_str(value: Any, path: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(path, "must be a string")
    if not allow_empty and not value.strip():
        _fail(path, "must not be empty")
    return value


def _opt_str(value: Any, path: str) -> Optional[str]:
    if value is None:
        return None
    return _require_str(value, path, allow_empty=True)


def _require_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        _fail(path, "must be a boolean")
    return value


def _require_number(value: Any, path: str, *, minimum: Optional[float] = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(path, "must be a number")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        _fail(path, "must be finite")
    if minimum is not None and number < minimum:
        _fail(path, f"must be >= {minimum:g}")
    return number


def _opt_number(value: Any, path: str, *, minimum: Optional[float] = None) -> Optional[float]:
    if value is None:
        return None
    return _require_number(value, path, minimum=minimum)


def _date(value: Any, path: str, *, required: bool = False) -> Optional[str]:
    if value is None or value == "":
        if required:
            _fail(path, "must be YYYY-MM-DD")
        return None
    text = _require_str(value, path)
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        _fail(path, "must be YYYY-MM-DD")
    return text


def _url(value: Any, path: str, *, required: bool = False) -> Optional[str]:
    if value is None or value == "":
        if required:
            _fail(path, "must be an absolute http(s) URL")
        return None
    if not isinstance(value, str) or sanitize_url(value) is None:
        _fail(path, "must be an absolute http(s) URL")
    return value.strip()


def _enum(value: Any, path: str, allowed: Sequence[str]) -> str:
    text = _require_str(value, path)
    if text not in allowed:
        _fail(path, f"must be one of {', '.join(allowed)}")
    return text


def _check_stack_role(value: Any, path: str) -> None:
    role = _require_mapping(value, path)
    if "plan" in role:
        _require_str(role["plan"], f"{path}.plan", allow_empty=True)
    models = role.get("models")
    if models is not None:
        for idx, model in enumerate(_require_list(models, f"{path}.models")):
            _require_str(model, f"{path}.models[{idx}]")
    if "monthly_usd" in role:
        _require_number(role["monthly_usd"], f"{path}.monthly_usd", minimum=0)
    if "monthly_cad" in role:
        _require_number(role["monthly_cad"], f"{path}.monthly_cad", minimum=0)
    if "billing_note" in role:
        _require_str(role["billing_note"], f"{path}.billing_note", allow_empty=True)


def _check_pricing(value: Any, path: str) -> None:
    pricing = _require_mapping(value, path)
    _enum(pricing.get("billing_type"), f"{path}.billing_type", BILLING_TYPES)
    for key in (
        "input_usd_per_1m",
        "output_usd_per_1m",
        "cached_input_usd_per_1m",
        "subscription_usd_monthly",
        "estimated_monthly_cad",
    ):
        _opt_number(pricing.get(key), f"{path}.{key}", minimum=0)
    if "pricing_verified_at" in pricing:
        _date(pricing["pricing_verified_at"], f"{path}.pricing_verified_at")
    _url(pricing.get("source_url"), f"{path}.source_url")


def _check_capabilities(value: Any, path: str) -> None:
    if value is None:
        return
    caps = _require_mapping(value, path)
    context = _opt_number(caps.get("context_k"), f"{path}.context_k", minimum=0)
    score = _opt_number(caps.get("coding_score"), f"{path}.coding_score", minimum=0)
    if score is not None and score > 100:
        _fail(f"{path}.coding_score", "must be <= 100")
    _opt_number(caps.get("speed_tok_per_s"), f"{path}.speed_tok_per_s", minimum=0)
    if context is not None and context > 100000:
        _fail(f"{path}.context_k", "is implausibly large")
    if "benchmark_name" in caps:
        _require_str(caps["benchmark_name"], f"{path}.benchmark_name", allow_empty=True)


def _check_local_fit(value: Any, path: str) -> None:
    if value is None:
        return
    fit = _require_mapping(value, path)
    _opt_number(fit.get("min_vram_gb"), f"{path}.min_vram_gb", minimum=0)
    for key in ("fits_current_6gb_vram", "fits_mac_mini_24gb", "fits_mac_mini_64gb"):
        if key in fit:
            _require_bool(fit[key], f"{path}.{key}")
    for key in ("quantization", "verdict"):
        if key in fit:
            _require_str(fit[key], f"{path}.{key}", allow_empty=True)


def validate_radar(data: Any) -> None:
    radar = _require_mapping(data, "$")
    if radar.get("schema_version") != 1:
        _fail("schema_version", "must be 1")
    week = _require_str(radar.get("week"), "week")
    if not WEEK_RE.match(week):
        _fail("week", "must match YYYY-Www")
    generated = _require_str(radar.get("generated_at"), "generated_at")
    try:
        datetime.fromisoformat(generated.replace("Z", "+00:00"))
    except ValueError:
        _fail("generated_at", "must be RFC3339")
    _require_number(radar.get("fx_rate_usd_to_cad"), "fx_rate_usd_to_cad", minimum=0.000001)
    if radar.get("fx_rate_usd_to_cad") == 0:
        _fail("fx_rate_usd_to_cad", "must be > 0")
    if "fx_source" in radar:
        _require_str(radar["fx_source"], "fx_source", allow_empty=True)
    _date(radar.get("fx_date"), "fx_date")

    stack = _require_mapping(radar.get("active_stack"), "active_stack")
    _check_stack_role(stack.get("brain"), "active_stack.brain")
    _check_stack_role(stack.get("hands"), "active_stack.hands")
    local = stack.get("local")
    if local is not None:
        local = _require_mapping(local, "active_stack.local")
        for key in ("hardware_profile", "upgrade_target"):
            if key in local:
                _require_str(local[key], f"active_stack.local.{key}", allow_empty=True)
        if local.get("active_model") is not None:
            _require_str(local["active_model"], "active_stack.local.active_model", allow_empty=True)
    _opt_number(stack.get("total_monthly_usd"), "active_stack.total_monthly_usd", minimum=0)
    _opt_number(stack.get("total_monthly_cad"), "active_stack.total_monthly_cad", minimum=0)

    decision = _require_mapping(radar.get("decision"), "decision")
    _enum(decision.get("action"), "decision.action", ACTIONS)
    _enum(decision.get("confidence"), "decision.confidence", CONFIDENCES)
    _require_str(decision.get("headline"), "decision.headline")
    _require_str(decision.get("badge_label"), "decision.badge_label")
    if "rationale" in decision:
        for idx, reason in enumerate(_require_list(decision["rationale"], "decision.rationale")):
            _require_str(reason, f"decision.rationale[{idx}]")
    _require_number(decision.get("monthly_delta_usd", 0), "decision.monthly_delta_usd")
    _require_number(decision.get("monthly_delta_cad", 0), "decision.monthly_delta_cad")
    _opt_str(decision.get("policy_diff_summary"), "decision.policy_diff_summary")
    _require_bool(decision.get("verified_by_brain"), "decision.verified_by_brain")

    models = _require_list(radar.get("models"), "models")
    if not models:
        _fail("models", "must contain at least one model")
    seen: set[str] = set()
    for idx, raw_model in enumerate(models):
        path = f"models[{idx}]"
        model = _require_mapping(raw_model, path)
        model_id = _require_str(model.get("id"), f"{path}.id")
        if model_id in seen:
            _fail(f"{path}.id", "is duplicated")
        seen.add(model_id)
        _require_str(model.get("name"), f"{path}.name")
        _require_str(model.get("provider"), f"{path}.provider")
        _enum(model.get("tier"), f"{path}.tier", TIERS)
        _enum(model.get("status"), f"{path}.status", MODEL_STATUSES)
        _enum(model.get("privacy_scope"), f"{path}.privacy_scope", PRIVACY_SCOPES)
        _check_pricing(model.get("pricing"), f"{path}.pricing")
        _check_capabilities(model.get("capabilities"), f"{path}.capabilities")
        _check_local_fit(model.get("local_fit"), f"{path}.local_fit")
        _date(model.get("release_date"), f"{path}.release_date")
        if "is_new_this_week" in model:
            _require_bool(model["is_new_this_week"], f"{path}.is_new_this_week")
        if "notes" in model:
            _require_str(model["notes"], f"{path}.notes", allow_empty=True)

    for idx, raw_change in enumerate(_require_list(radar.get("notable_changes", []), "notable_changes")):
        path = f"notable_changes[{idx}]"
        change = _require_mapping(raw_change, path)
        _date(change.get("date"), f"{path}.date")
        if change.get("tier") not in (None, ""):
            _enum(change["tier"], f"{path}.tier", TIERS)
        _require_str(change.get("summary"), f"{path}.summary")
        _url(change.get("source_url"), f"{path}.source_url")

    for idx, raw_source in enumerate(_require_list(radar.get("sources", []), "sources")):
        path = f"sources[{idx}]"
        source = _require_mapping(raw_source, path)
        _require_str(source.get("name"), f"{path}.name")
        _url(source.get("url"), f"{path}.url", required=True)
        _date(source.get("checked_at"), f"{path}.checked_at")


def load_radar_file(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from exc
    validate_radar(data)
    return dict(data)


# ---------------------------------------------------------------- prometheus


def _labels(pairs: Sequence[Tuple[str, str]]) -> str:
    def escape(value: str) -> str:
        return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    return "{" + ",".join(f'{key}="{escape(value)}"' for key, value in pairs) + "}"


def _num(value: float) -> str:
    return format(float(value), ".10g")


def generated_at_ms(radar: Mapping[str, Any]) -> int:
    raw = str(radar.get("generated_at") or "")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return int(datetime.now(tz=timezone.utc).timestamp() * 1000)


def prometheus_lines(radar: Mapping[str, Any]) -> str:
    ts = generated_at_ms(radar)
    lines: List[str] = []

    def emit(name: str, pairs: Sequence[Tuple[str, str]], value: float) -> None:
        lines.append(f"{name}{_labels(pairs)} {_num(value)} {ts}")

    for model in radar.get("models") or []:
        if not isinstance(model, Mapping):
            continue
        model_id = str(model.get("id") or "")
        provider = str(model.get("provider") or "")
        tier = str(model.get("tier") or "")
        pricing = model.get("pricing") or {}
        caps = model.get("capabilities") or {}
        base = [("provider", provider), ("model", model_id), ("tier", tier)]

        value = pricing.get("input_usd_per_1m")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            emit("fleet_radar_model_input_price_usd_per_1m", base, float(value))
        value = pricing.get("output_usd_per_1m")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            emit("fleet_radar_model_output_price_usd_per_1m", base, float(value))
        value = pricing.get("estimated_monthly_cad")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            emit(
                "fleet_radar_model_monthly_cost_cad",
                base + [("billing_type", str(pricing.get("billing_type") or ""))],
                float(value),
            )
        value = caps.get("coding_score")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            emit(
                "fleet_radar_model_coding_score",
                base + [("benchmark", str(caps.get("benchmark_name") or "unknown"))],
                float(value),
            )
        value = caps.get("speed_tok_per_s")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            emit("fleet_radar_model_speed_tokens_per_second", base, float(value))

    stack = radar.get("active_stack") or {}
    for role in ("brain", "hands"):
        value = (stack.get(role) or {}).get("monthly_cad")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            emit("fleet_radar_active_stack_monthly_cad", [("role", role)], float(value))
    total = stack.get("total_monthly_cad")
    if isinstance(total, (int, float)) and not isinstance(total, bool):
        emit("fleet_radar_active_stack_monthly_cad", [("role", "total")], float(total))
    decision = radar.get("decision") or {}
    delta = decision.get("monthly_delta_cad")
    if isinstance(delta, (int, float)) and not isinstance(delta, bool):
        emit(
            "fleet_radar_recommended_delta_cad",
            [("action", str(decision.get("action") or "keep"))],
            float(delta),
        )
    fx = radar.get("fx_rate_usd_to_cad")
    if isinstance(fx, (int, float)) and not isinstance(fx, bool):
        emit("fleet_radar_fx_usd_to_cad", [], float(fx))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- config / CLI


def board_endpoint(base_url: str, week: str) -> str:
    return base_url.rstrip("/") + f"/api/ingest/radar/{week}"


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate and publish a weekly model-market radar.")
    parser.add_argument("--file", required=True, help="Path to radar YYYY-Www.json")
    parser.add_argument("--url", help="Board base URL (default: FLEET_BOARD_URL or policy board.url)")
    parser.add_argument("--vm-url", help="VictoriaMetrics base URL (default: policy telemetry.vm_url)")
    parser.add_argument("--skip-board", action="store_true", help="Do not push to the fleet board")
    parser.add_argument("--skip-vm", action="store_true", help="Do not push metrics to VictoriaMetrics")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print targets + Prometheus lines")
    parser.add_argument("--quiet-ok", action="store_true", help="Print nothing on success")
    parser.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        radar = load_radar_file(Path(args.file))
        week = str(radar["week"])

        url = resolve_url(args.url, os.environ, load_board_policy())
        vm_url = (args.vm_url or load_vm_url()).strip()
        board_target = board_endpoint(url or "http://board.invalid", week)
        vm_target = vm_import_endpoint(vm_url) if vm_url else ""

        metrics = prometheus_lines(radar)
        if args.dry_run:
            print(f"week: {week}")
            print(f"board_target: {board_target if url and not args.skip_board else '(skipped)'}")
            print(f"vm_target: {vm_target if vm_target and not args.skip_vm else '(skipped)'}")
            print("prometheus:")
            sys.stdout.write(metrics)
            return 0

        if not args.skip_board:
            if not url:
                raise ConfigError("board URL is not configured (use --url, FLEET_BOARD_URL, or policy board.url)")
            token = os.environ.get("FLEET_INGEST_TOKEN", "")
            if not token:
                raise ConfigError("FLEET_INGEST_TOKEN is required for board ingest (env only, never argv)")
            status, body = post_json(board_target, radar, token, timeout=args.timeout)
            if status < 200 or status >= 300:
                raise ConfigError(f"board rejected radar: HTTP {status}: {body[:500]}")
            if not args.quiet_ok:
                print(f"published radar week={week} board_status={status}")

        if not args.skip_vm and vm_url:
            status, body = post_text(vm_target, metrics, timeout=args.timeout)
            if status < 200 or status >= 300:
                raise ConfigError(f"telemetry rejected metrics: HTTP {status}: {body[:500]}")
            if not args.quiet_ok:
                print(f"pushed metrics week={week} vm_status={status} lines={metrics.count(chr(10))}")
        elif not args.skip_vm and not args.quiet_ok:
            print("note: telemetry.vm_url is empty; skipped metrics push", file=sys.stderr)
        return 0
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (OSError, urllib.error.URLError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
