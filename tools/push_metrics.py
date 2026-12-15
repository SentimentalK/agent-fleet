#!/usr/bin/env python3
"""Lightweight one-shot Prometheus exporter for agent-fleet fleet_* metrics.

Reads live quota/cooldown state, host capacity, Orca orchestration state, and
pushes Prometheus text line-protocol gauges to host-telemetry in one shot.
Stdlib + PyYAML only; no long-running daemon.

Usage:
  push_metrics.py [--dry-run] [--json] [--vm-url URL] [--host ID]
                  [--orca-cmd PATH] [--orca-db PATH]
                  [--models-policy PATH] [--compute-policy PATH]
                  [--timeout SEC] [--quiet-ok]
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cooldown as cooldown_mod  # noqa: E402
import probe as probe_mod  # noqa: E402

DEFAULT_MODELS_POLICY = REPO_ROOT / "policy" / "models.yaml"
DEFAULT_COMPUTE_POLICY = REPO_ROOT / "policy" / "compute.yaml"
DEFAULT_THRESHOLD = 95
DEFAULT_TIMEOUT = 10.0
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS

ACTIVE_WORKER_STATES = ("ready", "running", "working", "starting")
INACTIVE_STAGES = (
    "settled",
    "process_exited",
    "process_stopped",
    "terminal_missing",
    "agent_readiness",
)
CANONICAL_TASK_STATUSES = ("completed", "failed", "dispatched", "ready", "blocked")
CANONICAL_DISPATCH_STATES = ("succeeded", "failed", "stopped", "abandoned", "ready")

_HOST_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
GENERIC_PLACEHOLDER_HOSTS = {"local-workstation", "my-workstation", "localhost"}
MAX_VM_QUERY_TIMEOUT = 3.0


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# ---------------------------------------------------------------- formatting


def escape_label_value(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def format_labels(pairs: Sequence[Tuple[str, Any]]) -> str:
    return "{" + ",".join(f'{key}="{escape_label_value(value)}"' for key, value in pairs) + "}"


def format_number(value: Any) -> str:
    """Format a sample for Prometheus text line protocol.

    Non-finite floats use the protocol's canonical spellings (NaN, +Inf, -Inf)
    so lowercase Python nan/inf strings never leak into the wire format.
    """
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    num = float(value)
    if math.isnan(num):
        return "NaN"
    if math.isinf(num):
        return "+Inf" if num > 0 else "-Inf"
    return format(num, ".10g")


def format_metric_line(
    name: str,
    labels: Sequence[Tuple[str, Any]],
    value: Any,
    ts_ms: int,
) -> str:
    label_part = format_labels(labels) if labels else ""
    return f"{name}{label_part} {format_number(value)} {int(ts_ms)}"


# ---------------------------------------------------------------- config


def sanitize_host(value: Any) -> str:
    text = _HOST_SAFE_RE.sub("-", str(value or "").strip()).strip("-")
    if len(text) > 63:
        text = text[:63].strip("-")
    return text or "unknown"


def _config_host_candidate(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text.lower() in GENERIC_PLACEHOLDER_HOSTS:
        return ""
    return text


def resolve_host(
    args_host: Optional[str],
    env: Mapping[str, str],
    compute_cfg: Mapping[str, Any],
) -> str:
    raw = args_host or env.get("FLEET_HOST_ID")
    if not raw:
        board = compute_cfg.get("board") if isinstance(compute_cfg, Mapping) else None
        local_env = (compute_cfg.get("environments") or {}).get("local") if isinstance(compute_cfg, Mapping) else None
        raw = _config_host_candidate(board.get("host_id")) if isinstance(board, Mapping) else ""
        if not raw and isinstance(local_env, Mapping):
            raw = _config_host_candidate(local_env.get("host"))
    if not raw:
        raw = socket.gethostname().split(".")[0]
    return sanitize_host(raw)


def resolve_vm_url(
    args_vm_url: Optional[str],
    env: Mapping[str, str],
    compute_cfg: Mapping[str, Any],
) -> str:
    raw = args_vm_url or env.get("FLEET_VM_URL")
    if not raw and isinstance(compute_cfg, Mapping):
        telemetry = compute_cfg.get("telemetry")
        if isinstance(telemetry, Mapping):
            raw = telemetry.get("vm_url")
    return str(raw or "").strip().rstrip("/")


def resolve_orca_db(args_db: Optional[str], env: Mapping[str, str]) -> Path:
    raw = args_db or env.get("ORCA_ORCHESTRATION_DB") or str(Path.home() / ".config" / "orca" / "orchestration.db")
    return Path(raw).expanduser()


def _promql_string(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


# ---------------------------------------------------------------- host telemetry


def _extract_prom_value(payload: Any) -> Optional[float]:
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return None
    result = data.get("result")
    values: List[float] = []
    if isinstance(result, list):
        if result and isinstance(result[0], Mapping):
            for item in result:
                if not isinstance(item, Mapping):
                    continue
                pair = item.get("value")
                if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                    num = _parse_float(pair[1])
                    if num is not None:
                        values.append(num)
        elif len(result) >= 2 and not isinstance(result[0], Mapping):
            num = _parse_float(result[1])
            if num is not None:
                values.append(num)
    if not values:
        return None
    return max(values)


def _parse_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            num = float(value)
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def vm_query_value(
    vm_url: str,
    query: str,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    opener: Any = None,
) -> Optional[float]:
    if not vm_url:
        return None
    base = vm_url.rstrip("/")
    endpoint = base if base.endswith("/api/v1/query") else base + "/api/v1/query"
    url = endpoint + "?" + urllib.parse.urlencode({"query": query})
    call = opener or urllib.request.urlopen
    query_timeout = min(float(timeout), MAX_VM_QUERY_TIMEOUT)
    try:
        request = urllib.request.Request(url, method="GET")
        resp = call(request, timeout=query_timeout)
        try:
            raw = resp.read()
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        payload = json.loads(raw)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
        return None
    return _extract_prom_value(payload)


def fetch_host_telemetry(
    vm_url: str,
    host: str,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    opener: Any = None,
) -> Dict[str, Optional[float]]:
    if not vm_url:
        return {}
    host_lit = _promql_string(host)

    def query(expr: str) -> Optional[float]:
        return vm_query_value(vm_url, expr, timeout, opener=opener)

    cpu = query(f'system.cpu.logical.count{{host.name="{host_lit}"}}')
    mem = query(f'system.memory.usage{{host.name="{host_lit}",system.memory.state="available"}}')
    gpu_util = query(f'hw.gpu.utilization{{host.name="{host_lit}",hw.gpu.task="general"}}')
    if gpu_util is None:
        gpu_util = query(f'hw.gpu.utilization{{host.name="{host_lit}"}}')
    gpu_mem_used = query(f'hw.gpu.memory.usage{{host.name="{host_lit}"}}')
    gpu_mem_limit = query(f'hw.gpu.memory.limit{{host.name="{host_lit}"}}')
    return {
        "cpus": cpu,
        "mem_available": mem,
        "gpu_util": gpu_util,
        "gpu_mem_used": gpu_mem_used,
        "gpu_mem_limit": gpu_mem_limit,
    }


def _to_gb(value: Any) -> Optional[float]:
    if not _is_number(value):
        return None
    num = float(value)
    if num >= 1024 * 1024:
        return num / (1024.0 * 1024.0 * 1024.0)
    return num


def normalize_gpu_util(value: Any) -> Optional[float]:
    if not _is_number(value):
        return None
    num = float(value)
    if num > 1.0:
        num = num / 100.0
    return max(0.0, min(1.0, num))


def _ratio(used: Any, limit: Any) -> Optional[float]:
    if not _is_number(used) or not _is_number(limit) or float(limit) <= 0:
        return None
    return max(0.0, float(used) / float(limit))


def read_local_capacity() -> Tuple[int, float]:
    cpus = os.cpu_count() or 1
    mem_avail_gb = 0.0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    mem_avail_gb = float(parts[1]) / (1024.0 * 1024.0)
                break
    except (OSError, ValueError):
        mem_avail_gb = 0.0
    return int(cpus), mem_avail_gb


def compute_dynamic_capacity(
    cpus: Any,
    mem_avail_gb: Any,
    gpu_util: Optional[float] = None,
    gpu_mem_util: Optional[float] = None,
    *,
    max_gpu_util: float = 0.50,
    severe_gpu_util: float = 0.75,
    max_gpu_mem: float = 0.65,
    severe_gpu_mem: float = 0.85,
) -> Dict[str, Any]:
    cpus_num = float(cpus) if _is_number(cpus) else 1.0
    mem_num = float(mem_avail_gb) if _is_number(mem_avail_gb) else 0.0
    if cpus_num <= 4 or mem_num < 8.0:
        base_max = 1
    elif cpus_num <= 8 or mem_num < 16.0:
        base_max = 2
    else:
        base_max = 3

    gpu_throttled = False
    gpu_level = "idle"
    max_workers = base_max
    if _is_number(gpu_util) or _is_number(gpu_mem_util):
        severe = (_is_number(gpu_util) and float(gpu_util) >= severe_gpu_util) or (
            _is_number(gpu_mem_util) and float(gpu_mem_util) >= severe_gpu_mem
        )
        moderate = (_is_number(gpu_util) and float(gpu_util) >= max_gpu_util) or (
            _is_number(gpu_mem_util) and float(gpu_mem_util) >= max_gpu_mem
        )
        if severe:
            gpu_throttled = True
            gpu_level = "severe"
            max_workers = 0
        elif moderate:
            gpu_throttled = True
            gpu_level = "moderate"
            max_workers = min(1, base_max)

    return {
        "base_max_workers": base_max,
        "max_workers": max_workers,
        "gpu_throttled": gpu_throttled,
        "gpu_level": gpu_level,
    }


def collect_capacity(
    vm_url: str,
    host: str,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    dry_run: bool = False,
    opener: Any = None,
) -> Dict[str, Any]:
    tele: Dict[str, Optional[float]] = {}
    if vm_url and not dry_run:
        tele = fetch_host_telemetry(vm_url, host, timeout, opener=opener)

    cpus_raw = tele.get("cpus")
    if _is_number(cpus_raw) and float(cpus_raw) > 0:
        cpus = int(float(cpus_raw))
    else:
        cpus, _ = read_local_capacity()

    mem_gb = _to_gb(tele.get("mem_available"))
    if mem_gb is None:
        _, local_mem = read_local_capacity()
        mem_gb = local_mem

    gpu_util = normalize_gpu_util(tele.get("gpu_util"))
    gpu_mem_util = _ratio(tele.get("gpu_mem_used"), tele.get("gpu_mem_limit"))
    capacity = compute_dynamic_capacity(cpus, mem_gb, gpu_util, gpu_mem_util)
    return {
        "cpus": cpus,
        "mem_available_gb": round(float(mem_gb), 2),
        "gpu_util": gpu_util,
        "gpu_mem_util": gpu_mem_util,
        **capacity,
    }


# ---------------------------------------------------------------- quota / cooldowns


def collect_accounts_map(orca_cmd: Optional[str], timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    orca = orca_cmd or probe_mod.resolve_orca()
    if not orca:
        return {}
    try:
        data, _err = probe_mod.run_orca_json(orca, "account", "list", timeout=timeout)
    except (OSError, ValueError):
        return {}
    return probe_mod.extract_accounts_map(data)


def normalize_window(window_key: Any = None, window_minutes: Any = None) -> str:
    if _is_number(window_minutes):
        minutes = float(window_minutes)
        if minutes == 300:
            return "5h"
        if minutes == 10080:
            return "weekly"
        if minutes == 43200:
            return "monthly"
    key = str(window_key or "").strip().lower()
    if key in ("session", "weekly", "monthly"):
        return key
    if "weekly" in key:
        return "weekly"
    if "monthly" in key:
        return "monthly"
    if "session" in key:
        return "session"
    if _is_number(window_minutes):
        minutes = float(window_minutes)
        if minutes.is_integer():
            return f"{int(minutes)}m"
        return f"{format(minutes, '.10g')}m"
    return "unknown"


def _reset_seconds(resets_at: Any, now_ms: int) -> Optional[float]:
    if _is_number(resets_at) and float(resets_at) > 0:
        return max(0.0, (float(resets_at) - int(now_ms)) / 1000.0)
    return None


def collect_plan_metrics(
    models_cfg: Mapping[str, Any],
    accounts_map: Mapping[str, Any],
    now_ms: int,
    *,
    active_cooldowns: Optional[Mapping[str, Any]] = None,
    installed_agents: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    agents_set = set(installed_agents) if installed_agents is not None else set()
    states = probe_mod.evaluate_plans(
        dict(models_cfg),
        agents_set,
        dict(accounts_map),
        dict(active_cooldowns or {}),
        now_ms=now_ms,
    )
    threshold = int(models_cfg.get("quota_threshold_percent", DEFAULT_THRESHOLD))
    entries: List[Dict[str, Any]] = []

    for plan_name, pstate in states.items():
        if not isinstance(pstate, Mapping):
            continue
        tier = pstate.get("tier", "standard")
        buckets = pstate.get("buckets") if isinstance(pstate.get("buckets"), Mapping) else {}
        if buckets:
            for bid in sorted(buckets):
                binfo = buckets.get(bid)
                if not isinstance(binfo, Mapping):
                    continue
                pct = binfo.get("usedPercent")
                if not _is_number(pct):
                    continue
                window = normalize_window(binfo.get("windowName") or bid, binfo.get("windowMinutes"))
                reserve = probe_mod.evaluate_weekly_reserve(
                    dict(models_cfg),
                    tier,
                    bid,
                    dict(binfo),
                    threshold,
                    now_ms=now_ms,
                )
                entries.append(
                    {
                        "plan": plan_name,
                        "bucket": str(bid),
                        "window": window,
                        "usage_pct": float(pct),
                        "reset_seconds": _reset_seconds(binfo.get("resetsAt"), now_ms),
                        "reserve_active": bool(reserve.get("active")),
                    }
                )
        else:
            usage_windows = pstate.get("usage_windows") if isinstance(pstate.get("usage_windows"), Mapping) else {}
            usage = pstate.get("usage") if isinstance(pstate.get("usage"), Mapping) else {}
            keys = [w for w in ("session", "weekly", "monthly") if w in usage_windows or w in usage]
            keys += sorted(k for k in (set(usage_windows) | set(usage)) if k not in ("session", "weekly", "monthly"))
            for wkey in keys:
                winfo = usage_windows.get(wkey)
                if isinstance(winfo, Mapping):
                    pct = winfo.get("usedPercent")
                    minutes = winfo.get("windowMinutes")
                    resets_at = winfo.get("resetsAt")
                else:
                    pct = usage.get(wkey)
                    minutes = None
                    resets_at = None
                if not _is_number(pct):
                    continue
                window = normalize_window(wkey, minutes)
                bucket_info = {
                    "usedPercent": float(pct),
                    "windowMinutes": minutes,
                    "resetsAt": resets_at,
                }
                reserve = probe_mod.evaluate_weekly_reserve(
                    dict(models_cfg),
                    tier,
                    wkey,
                    bucket_info,
                    threshold,
                    now_ms=now_ms,
                )
                entries.append(
                    {
                        "plan": plan_name,
                        "bucket": "default",
                        "window": window,
                        "usage_pct": float(pct),
                        "reset_seconds": _reset_seconds(resets_at, now_ms),
                        "reserve_active": bool(reserve.get("active")),
                    }
                )

    entries.sort(key=lambda item: (item["plan"], item["bucket"], item["window"]))
    return entries


def cooldown_entries_from_active(
    active: Mapping[str, Any],
    now_s: float,
) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for key, item in active.items():
        if not isinstance(item, Mapping):
            continue
        target = str(item.get("target") or key)
        remaining = item.get("remaining_seconds")
        if not _is_number(remaining):
            expires_at = item.get("expires_at")
            remaining = max(0.0, float(expires_at) - float(now_s)) if _is_number(expires_at) else 0.0
        entries.append(
            {
                "model": target,
                "remaining_seconds": max(0, int(round(float(remaining)))),
            }
        )
    entries.sort(key=lambda item: item["model"])
    return entries


def collect_cooldowns(now_s: Optional[float] = None) -> List[Dict[str, Any]]:
    now_value = time.time() if now_s is None else float(now_s)
    try:
        active = cooldown_mod.load_cooldowns(now=now_value)
    except (OSError, ValueError):
        return []
    return cooldown_entries_from_active(active, now_value)


# ---------------------------------------------------------------- orca sqlite state


def parse_timestamp_ms(value: Any) -> Optional[int]:
    if _is_number(value):
        num = float(value)
        if num <= 0:
            return None
        return int(num * 1000.0) if num < 1e11 else int(num)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    dt: Optional[datetime] = None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _canonical_counts(observed: Mapping[str, int], canonical: Sequence[str]) -> Dict[str, int]:
    counts: Dict[str, int] = {name: int(observed.get(name, 0)) for name in canonical}
    for name in sorted(observed):
        if name not in counts:
            counts[str(name)] = int(observed[name])
    return counts


def collect_orca_metrics(db_path: Any, now_ms: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "active_workers": 0,
        "tasks_by_status": {name: 0 for name in CANONICAL_TASK_STATUSES},
        "dispatches_by_state": {name: 0 for name in CANONICAL_DISPATCH_STATES},
        "tasks_completed_24h": 0,
        "tasks_failed_24h": 0,
    }
    path = Path(db_path).expanduser()
    if not path.is_file():
        return out
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return out
    try:
        placeholders_states = ",".join("?" for _ in ACTIVE_WORKER_STATES)
        placeholders_stages = ",".join("?" for _ in INACTIVE_STAGES)
        try:
            row = conn.execute(
                f"SELECT COUNT(*) FROM worker_dispatches WHERE state IN ({placeholders_states}) "
                f"AND stage NOT IN ({placeholders_stages})",
                (*ACTIVE_WORKER_STATES, *INACTIVE_STAGES),
            ).fetchone()
            out["active_workers"] = int(row[0]) if row else 0
        except sqlite3.Error:
            pass

        observed_tasks: Dict[str, int] = {}
        try:
            for status, count in conn.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status"):
                observed_tasks[str(status)] = int(count)
        except sqlite3.Error:
            pass
        out["tasks_by_status"] = _canonical_counts(observed_tasks, CANONICAL_TASK_STATUSES)

        observed_dispatches: Dict[str, int] = {}
        try:
            for state, count in conn.execute("SELECT state, COUNT(*) FROM worker_dispatches GROUP BY state"):
                observed_dispatches[str(state)] = int(count)
        except sqlite3.Error:
            pass
        out["dispatches_by_state"] = _canonical_counts(observed_dispatches, CANONICAL_DISPATCH_STATES)

        cutoff = int(now_ms) - DAY_MS
        try:
            rows = conn.execute(
                "SELECT status, completed_at, created_at FROM tasks WHERE status IN ('completed', 'failed')"
            ).fetchall()
            for status, completed_at, created_at in rows:
                ts = parse_timestamp_ms(completed_at)
                if ts is None:
                    ts = parse_timestamp_ms(created_at)
                if ts is None or ts < cutoff or ts > int(now_ms):
                    continue
                if status == "completed":
                    out["tasks_completed_24h"] += 1
                elif status == "failed":
                    out["tasks_failed_24h"] += 1
        except sqlite3.Error:
            pass
    finally:
        conn.close()
    return out


# ---------------------------------------------------------------- snapshot + metrics


def make_snapshot(
    *,
    host: str,
    capacity: Mapping[str, Any],
    plan_metrics: Sequence[Mapping[str, Any]],
    cooldowns: Sequence[Mapping[str, Any]],
    orca_state: Mapping[str, Any],
    now_ms: int,
    duration_seconds: float,
) -> Dict[str, Any]:
    return {
        "host": host,
        "timestamp_ms": int(now_ms),
        "node_up": 1,
        "active_workers": int(orca_state.get("active_workers", 0)),
        "max_workers": int(capacity.get("max_workers", 1)),
        "gpu_throttled": bool(capacity.get("gpu_throttled", False)),
        "capacity": dict(capacity),
        "plans": [dict(item) for item in plan_metrics],
        "cooldowns": [dict(item) for item in cooldowns],
        "cooldown_active_total": len(cooldowns),
        "tasks_completed_24h": int(orca_state.get("tasks_completed_24h", 0)),
        "tasks_failed_24h": int(orca_state.get("tasks_failed_24h", 0)),
        "tasks_by_status": dict(orca_state.get("tasks_by_status") or {}),
        "dispatches_by_state": dict(orca_state.get("dispatches_by_state") or {}),
        "exporter_duration_seconds": float(duration_seconds),
    }


def prometheus_lines(snapshot: Mapping[str, Any]) -> str:
    host = str(snapshot.get("host") or "unknown")
    ts = int(snapshot.get("timestamp_ms") or int(time.time() * 1000))
    host_labels: List[Tuple[str, Any]] = [("host", host)]
    lines: List[str] = []

    def emit(name: str, labels: Sequence[Tuple[str, Any]], value: Any) -> None:
        lines.append(format_metric_line(name, labels, value, ts))

    emit("fleet_node_up", host_labels, int(snapshot.get("node_up", 1)))
    emit("fleet_active_workers", host_labels, int(snapshot.get("active_workers", 0)))
    emit("fleet_max_workers", host_labels, int(snapshot.get("max_workers", 0)))
    emit("fleet_gpu_throttled", host_labels, 1 if snapshot.get("gpu_throttled") else 0)

    for item in snapshot.get("plans") or []:
        if not isinstance(item, Mapping):
            continue
        labels = host_labels + [
            ("plan", item.get("plan", "")),
            ("bucket", item.get("bucket", "default")),
            ("window", item.get("window", "unknown")),
        ]
        emit("fleet_plan_usage_pct", labels, float(item.get("usage_pct", 0.0)))
        reset_seconds = item.get("reset_seconds")
        if _is_number(reset_seconds):
            emit("fleet_plan_reset_seconds", labels, float(reset_seconds))
        emit("fleet_plan_reserve_active", labels, 1 if item.get("reserve_active") else 0)

    cooldowns = [item for item in (snapshot.get("cooldowns") or []) if isinstance(item, Mapping)]
    for item in cooldowns:
        labels = host_labels + [("model", item.get("model", "unknown"))]
        emit("fleet_cooldown_active", labels, 1)
        emit("fleet_cooldown_remaining_seconds", labels, int(item.get("remaining_seconds", 0)))
    emit("fleet_cooldown_active_total", host_labels, int(snapshot.get("cooldown_active_total", len(cooldowns))))

    emit("fleet_tasks_completed_24h", host_labels, int(snapshot.get("tasks_completed_24h", 0)))
    emit("fleet_tasks_failed_24h", host_labels, int(snapshot.get("tasks_failed_24h", 0)))

    tasks_by_status = snapshot.get("tasks_by_status") or {}
    task_order = list(CANONICAL_TASK_STATUSES) + sorted(
        k for k in tasks_by_status if k not in CANONICAL_TASK_STATUSES
    )
    for status in task_order:
        emit(
            "fleet_tasks_state_count",
            host_labels + [("status", status)],
            int(tasks_by_status.get(status, 0)),
        )

    dispatches_by_state = snapshot.get("dispatches_by_state") or {}
    dispatch_order = list(CANONICAL_DISPATCH_STATES) + sorted(
        k for k in dispatches_by_state if k not in CANONICAL_DISPATCH_STATES
    )
    for state in dispatch_order:
        emit(
            "fleet_dispatches_state_count",
            host_labels + [("state", state)],
            int(dispatches_by_state.get(state, 0)),
        )

    emit("fleet_exporter_duration_seconds", host_labels, float(snapshot.get("exporter_duration_seconds", 0.0)))
    return "\n".join(lines) + "\n"


def push_prometheus(
    vm_url: str,
    body: str,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    opener: Any = None,
) -> int:
    base = str(vm_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("vm_url is required to push metrics")
    endpoint = base if base.endswith("/api/v1/import/prometheus") else base + "/api/v1/import/prometheus"
    request = urllib.request.Request(
        endpoint,
        data=body.encode("utf-8"),
        method="POST",
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )
    call = opener or urllib.request.urlopen
    resp = call(request, timeout=timeout)
    try:
        status = int(getattr(resp, "status", None) or getattr(resp, "code", 200))
        read = getattr(resp, "read", None)
        if callable(read):
            read()
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()
    if not 200 <= status < 300:
        raise RuntimeError(f"metrics push failed: HTTP {status}")
    return status


# ---------------------------------------------------------------- orchestration / CLI


def collect_snapshot(
    args: argparse.Namespace,
    models_cfg: Mapping[str, Any],
    compute_cfg: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    env_map = os.environ if env is None else env
    start = time.monotonic()
    now_ms = int(time.time() * 1000)
    host = resolve_host(getattr(args, "host", None), env_map, compute_cfg)
    vm_url = resolve_vm_url(getattr(args, "vm_url", None), env_map, compute_cfg)
    timeout = float(getattr(args, "timeout", DEFAULT_TIMEOUT))

    orca_timeout = min(timeout, 1.0) if getattr(args, "dry_run", False) else timeout
    accounts_map = collect_accounts_map(getattr(args, "orca_cmd", None), orca_timeout)

    now_s = now_ms / 1000.0
    try:
        active_cooldowns = cooldown_mod.load_cooldowns(now=now_s)
    except (OSError, ValueError):
        active_cooldowns = {}
    cooldowns = cooldown_entries_from_active(active_cooldowns, now_s)

    plan_metrics = collect_plan_metrics(
        models_cfg,
        accounts_map,
        now_ms,
        active_cooldowns=active_cooldowns,
    )
    capacity = collect_capacity(
        vm_url,
        host,
        timeout,
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    db_path = resolve_orca_db(getattr(args, "orca_db", None), env_map)
    orca_state = collect_orca_metrics(db_path, now_ms)
    duration = max(0.0, time.monotonic() - start)
    return make_snapshot(
        host=host,
        capacity=capacity,
        plan_metrics=plan_metrics,
        cooldowns=cooldowns,
        orca_state=orca_state,
        now_ms=now_ms,
        duration_seconds=duration,
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Push lightweight agent-fleet fleet_* Prometheus metrics.")
    ap.add_argument("--dry-run", action="store_true", help="Print Prometheus text metrics only; no network I/O")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON snapshot instead of Prometheus text")
    ap.add_argument("--vm-url", default=None, help="Telemetry base URL (default: FLEET_VM_URL or compute.yaml telemetry.vm_url)")
    ap.add_argument("--host", default=None, help="Host label (default: FLEET_HOST_ID, compute policy, hostname)")
    ap.add_argument("--orca-cmd", default=None, help="Path to the orca executable (default: ORCA_CLI_COMMAND or resolved orca)")
    ap.add_argument("--orca-db", default=None, help="Path to Orca orchestration.db (default: ORCA_ORCHESTRATION_DB or ~/.config/orca/orchestration.db)")
    ap.add_argument("--models-policy", type=Path, default=DEFAULT_MODELS_POLICY)
    ap.add_argument("--compute-policy", type=Path, default=DEFAULT_COMPUTE_POLICY)
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="HTTP and Orca CLI timeout in seconds")
    ap.add_argument("--quiet-ok", action="store_true", help="Print nothing on successful push")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        models_cfg = probe_mod.load_yaml(args.models_policy)
        compute_cfg = probe_mod.load_yaml(args.compute_policy)
    except (FileNotFoundError, OSError, yaml.YAMLError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    snapshot = collect_snapshot(args, models_cfg, compute_cfg)
    body = prometheus_lines(snapshot)

    if args.as_json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0
    if args.dry_run:
        sys.stdout.write(body)
        return 0

    vm_url = resolve_vm_url(args.vm_url, os.environ, compute_cfg)
    if not vm_url:
        print(
            "error: telemetry.vm_url not configured (set --vm-url, FLEET_VM_URL, or policy/compute.local.yaml)",
            file=sys.stderr,
        )
        return 2
    try:
        status = push_prometheus(vm_url, body, timeout=args.timeout)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not args.quiet_ok:
        line_count = len(body.splitlines())
        print(f"pushed {line_count} fleet_* metrics to {vm_url.rstrip('/')}/api/v1/import/prometheus (HTTP {status})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
