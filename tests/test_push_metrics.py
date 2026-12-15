"""Unit tests for tools/push_metrics.py."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import cooldown  # noqa: E402
import probe  # noqa: E402
import push_metrics  # noqa: E402

REQUIRED_METRICS = {
    "fleet_node_up",
    "fleet_active_workers",
    "fleet_max_workers",
    "fleet_gpu_throttled",
    "fleet_plan_usage_pct",
    "fleet_plan_reset_seconds",
    "fleet_plan_reserve_active",
    "fleet_cooldown_active",
    "fleet_cooldown_remaining_seconds",
    "fleet_cooldown_active_total",
    "fleet_tasks_completed_24h",
    "fleet_tasks_failed_24h",
    "fleet_tasks_state_count",
    "fleet_dispatches_state_count",
    "fleet_exporter_duration_seconds",
}
LINE_RE = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_]*)(\{[^}]*\})? (-?[0-9.eE+-]+|NaN|[+-]Inf) (\d+)$")


def _base_snapshot(**overrides):
    snapshot = push_metrics.make_snapshot(
        host="node-a",
        capacity={"max_workers": 3, "gpu_throttled": False},
        plan_metrics=[
            {
                "plan": "Antigravity",
                "bucket": "gemini-weekly",
                "window": "weekly",
                "usage_pct": 82.0,
                "reset_seconds": 345600.0,
                "reserve_active": True,
            },
            {
                "plan": "OpenCode Go",
                "bucket": "default",
                "window": "weekly",
                "usage_pct": 14.0,
                "reset_seconds": 345600.0,
                "reserve_active": False,
            },
        ],
        cooldowns=[{"model": "Antigravity / claude-opus-5-5", "remaining_seconds": 290}],
        orca_state={
            "active_workers": 2,
            "tasks_completed_24h": 4,
            "tasks_failed_24h": 1,
            "tasks_by_status": {
                "completed": 4,
                "failed": 1,
                "dispatched": 2,
                "ready": 3,
                "blocked": 1,
            },
            "dispatches_by_state": {
                "succeeded": 10,
                "failed": 2,
                "stopped": 1,
                "abandoned": 0,
                "ready": 1,
            },
        },
        now_ms=1_700_000_000_000,
        duration_seconds=0.012,
    )
    snapshot.update(overrides)
    return snapshot


class PrometheusFormatTests(unittest.TestCase):
    def test_label_escaping_and_line_format(self) -> None:
        line = push_metrics.format_metric_line(
            "fleet_test_metric",
            [("host", 'a"b\\c\nd')],
            1,
            1_700_000_000_000,
        )
        self.assertEqual(
            line,
            'fleet_test_metric{host="a\\"b\\\\c\\nd"} 1 1700000000000',
        )

    def test_format_number_non_finite_uses_prometheus_spellings(self) -> None:
        self.assertEqual(push_metrics.format_number(float("nan")), "NaN")
        self.assertEqual(push_metrics.format_number(float("inf")), "+Inf")
        self.assertEqual(push_metrics.format_number(float("-inf")), "-Inf")
        self.assertEqual(push_metrics.format_number(82.0), "82")
        self.assertEqual(
            push_metrics.format_metric_line("fleet_test", [("host", "h")], float("nan"), 123),
            'fleet_test{host="h"} NaN 123',
        )
        self.assertEqual(
            push_metrics.format_metric_line("fleet_test", [("host", "h")], float("inf"), 123),
            'fleet_test{host="h"} +Inf 123',
        )

    def test_lines_are_valid_and_include_all_required_metrics(self) -> None:
        snapshot = _base_snapshot()
        text = push_metrics.prometheus_lines(snapshot)
        lines = text.splitlines()
        self.assertTrue(lines)
        names = set()
        for line in lines:
            match = LINE_RE.match(line)
            self.assertIsNotNone(match, f"invalid Prometheus line: {line!r}")
            names.add(match.group(1))
            self.assertEqual(match.group(4), "1700000000000")
        self.assertTrue(REQUIRED_METRICS.issubset(names), REQUIRED_METRICS - names)
        self.assertIn(
            'fleet_plan_usage_pct{host="node-a",plan="Antigravity",bucket="gemini-weekly",window="weekly"} 82 1700000000000',
            lines,
        )
        self.assertIn(
            'fleet_plan_reset_seconds{host="node-a",plan="Antigravity",bucket="gemini-weekly",window="weekly"} 345600 1700000000000',
            lines,
        )
        self.assertIn(
            'fleet_plan_reserve_active{host="node-a",plan="Antigravity",bucket="gemini-weekly",window="weekly"} 1 1700000000000',
            lines,
        )
        self.assertIn('fleet_node_up{host="node-a"} 1 1700000000000', lines)
        self.assertIn('fleet_gpu_throttled{host="node-a"} 0 1700000000000', lines)
        self.assertIn('fleet_cooldown_active_total{host="node-a"} 1 1700000000000', lines)
        self.assertIn(
            'fleet_tasks_state_count{host="node-a",status="completed"} 4 1700000000000',
            lines,
        )
        self.assertIn(
            'fleet_dispatches_state_count{host="node-a",state="succeeded"} 10 1700000000000',
            lines,
        )
        self.assertIn('fleet_exporter_duration_seconds{host="node-a"} 0.012 1700000000000', lines)


class PlanMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.models_cfg = probe.load_yaml(REPO_ROOT / "policy" / "models.yaml")
        self.now_ms = 1_800_000_000_000

    def _accounts(self):
        hour = 3_600_000
        reset = self.now_ms + 96 * hour
        return {
            "antigravity": {
                "provider": "antigravity",
                "status": "ok",
                "session": {"usedPercent": 10, "windowMinutes": 300, "resetsAt": self.now_ms + hour},
                "weekly": {"usedPercent": 82, "windowMinutes": 10080, "resetsAt": reset},
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "windowName": "weekly",
                        "usedPercent": 82,
                        "windowMinutes": 10080,
                        "resetsAt": reset,
                    },
                    {
                        "id": "gemini-5h",
                        "windowName": "session",
                        "usedPercent": 10,
                        "windowMinutes": 300,
                        "resetsAt": self.now_ms + hour,
                    },
                    {
                        "id": "3p-weekly",
                        "windowName": "weekly",
                        "usedPercent": 20,
                        "windowMinutes": 10080,
                        "resetsAt": reset,
                    },
                    {
                        "id": "3p-5h",
                        "windowName": "session",
                        "usedPercent": 0,
                        "windowMinutes": 300,
                        "resetsAt": self.now_ms + hour,
                    },
                ],
            },
            "opencodeGo": {
                "provider": "opencode-go",
                "status": "ok",
                "session": {"usedPercent": 0, "windowMinutes": 300, "resetsAt": self.now_ms + hour},
                "weekly": {"usedPercent": 14, "windowMinutes": 10080, "resetsAt": reset},
                "monthly": {"usedPercent": 8, "windowMinutes": 43200, "resetsAt": self.now_ms + 720 * hour},
            },
        }

    def test_bucketed_and_windowed_plans_emit_metrics(self) -> None:
        entries = push_metrics.collect_plan_metrics(
            self.models_cfg,
            self._accounts(),
            self.now_ms,
        )
        by_key = {(e["plan"], e["bucket"], e["window"]): e for e in entries}
        ag = by_key[("Antigravity", "gemini-weekly", "weekly")]
        self.assertEqual(ag["usage_pct"], 82.0)
        self.assertAlmostEqual(ag["reset_seconds"], 96 * 3600.0, places=1)
        self.assertTrue(ag["reserve_active"])
        self.assertEqual(by_key[("Antigravity", "gemini-5h", "5h")]["reserve_active"], False)
        self.assertTrue(by_key[("Antigravity", "3p-weekly", "weekly")]["reserve_active"])

        self.assertIn(("OpenCode Go", "default", "5h"), by_key)
        self.assertIn(("OpenCode Go", "default", "weekly"), by_key)
        self.assertIn(("OpenCode Go", "default", "monthly"), by_key)
        self.assertFalse(by_key[("OpenCode Go", "default", "weekly")]["reserve_active"])
        self.assertAlmostEqual(by_key[("OpenCode Go", "default", "weekly")]["reset_seconds"], 96 * 3600.0, places=1)

        snapshot = _base_snapshot(plans=entries, timestamp_ms=self.now_ms)
        lines = push_metrics.prometheus_lines(snapshot).splitlines()
        self.assertIn(
            f'fleet_plan_usage_pct{{host="node-a",plan="Antigravity",bucket="gemini-weekly",window="weekly"}} 82 {self.now_ms}',
            lines,
        )
        self.assertIn(
            f'fleet_plan_usage_pct{{host="node-a",plan="OpenCode Go",bucket="default",window="weekly"}} 14 {self.now_ms}',
            lines,
        )
        self.assertIn(
            f'fleet_plan_reserve_active{{host="node-a",plan="OpenCode Go",bucket="default",window="weekly"}} 0 {self.now_ms}',
            lines,
        )

    def test_window_normalization_fallbacks(self) -> None:
        self.assertEqual(push_metrics.normalize_window("session", 300), "5h")
        self.assertEqual(push_metrics.normalize_window("session", 10080), "weekly")
        self.assertEqual(push_metrics.normalize_window("session", 43200), "monthly")
        self.assertEqual(push_metrics.normalize_window("session", None), "session")
        self.assertEqual(push_metrics.normalize_window(None, 60), "60m")
        self.assertEqual(push_metrics.normalize_window(None, None), "unknown")


class HostResolutionTests(unittest.TestCase):
    def _cfg(self, local_host: str, board_host: str = "") -> dict:
        return {
            "environments": {"local": {"host": local_host}},
            "board": {"host_id": board_host},
        }

    def test_placeholder_config_hosts_fall_back_to_real_hostname(self) -> None:
        for placeholder in ("local-workstation", "my-workstation", "localhost"):
            with mock.patch.object(
                push_metrics.socket, "gethostname", return_value="real-box.example.com"
            ):
                self.assertEqual(
                    push_metrics.resolve_host(None, {}, self._cfg(placeholder)),
                    "real-box",
                    placeholder,
                )

    def test_explicit_and_non_placeholder_host_precedence(self) -> None:
        self.assertEqual(
            push_metrics.resolve_host(
                "explicit-host",
                {"FLEET_HOST_ID": "env-host"},
                self._cfg("local-workstation", "board-host"),
            ),
            "explicit-host",
        )
        self.assertEqual(
            push_metrics.resolve_host(
                None,
                {"FLEET_HOST_ID": "env-host"},
                self._cfg("local-workstation", "board-host"),
            ),
            "env-host",
        )
        self.assertEqual(
            push_metrics.resolve_host(None, {}, self._cfg("local-workstation", "board-host")),
            "board-host",
        )
        self.assertEqual(
            push_metrics.resolve_host(None, {}, self._cfg("custom-box")),
            "custom-box",
        )
        self.assertEqual(
            push_metrics.resolve_host("local-workstation", {}, self._cfg("local-workstation")),
            "local-workstation",
        )

    def test_dry_run_resolves_placeholder_config_to_hostname(self) -> None:
        compute_cfg = {
            "environments": {"local": {"host": "local-workstation"}},
            "board": {"host_id": ""},
            "telemetry": {"vm_url": ""},
        }
        args = type(
            "Args",
            (),
            {
                "host": None,
                "vm_url": None,
                "timeout": 10.0,
                "dry_run": True,
                "orca_cmd": None,
                "orca_db": None,
            },
        )()
        with tempfile.TemporaryDirectory() as tmp, (
            mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}, clear=False)
        ), (
            mock.patch.object(push_metrics.socket, "gethostname", return_value="real-box.example.com")
        ), (
            mock.patch.object(push_metrics.cooldown_mod, "load_cooldowns", return_value={})
        ), (
            mock.patch.object(push_metrics.probe_mod, "resolve_orca", return_value="orca-fake")
        ), (
            mock.patch.object(
                push_metrics.probe_mod, "run_orca_json", return_value=(None, "offline fixture")
            )
        ):
            args.orca_db = str(Path(tmp) / "missing.db")
            snapshot = push_metrics.collect_snapshot(
                args,
                {"quota_threshold_percent": 95, "quota_reserve": {}, "plans": {}},
                compute_cfg,
                env={},
            )
        self.assertEqual(snapshot["host"], "real-box")


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body
        self.closed = False

    def read(self) -> bytes:
        return self._body.encode("utf-8")

    def close(self) -> None:
        self.closed = True


class HostTelemetryTests(unittest.TestCase):
    def test_vm_query_timeout_capped_at_three_seconds(self) -> None:
        calls = []

        def opener(_request, timeout=None):
            calls.append(timeout)
            return _FakeResponse(
                json.dumps({"status": "success", "data": {"result": [{"metric": {}, "value": [0, "1"]}]}})
            )

        value = push_metrics.vm_query_value(
            "http://192.0.2.10:8428", "up", timeout=10.0, opener=opener
        )
        self.assertEqual(value, 1.0)
        self.assertEqual(calls, [3.0])

        calls.clear()
        push_metrics.vm_query_value(
            "http://192.0.2.10:8428", "up", timeout=1.5, opener=opener
        )
        self.assertEqual(calls, [1.5])

    def test_all_host_telemetry_queries_capped(self) -> None:
        calls = []

        def opener(_request, timeout=None):
            calls.append(timeout)
            return _FakeResponse(
                json.dumps({"status": "success", "data": {"result": [{"metric": {}, "value": [0, "1"]}]}})
            )

        push_metrics.fetch_host_telemetry(
            "http://192.0.2.10:8428", "node-a", timeout=30.0, opener=opener
        )
        self.assertTrue(calls)
        self.assertTrue(all(timeout <= 3.0 for timeout in calls), calls)


class DynamicCapacityTests(unittest.TestCase):
    def test_idle_capacity_uses_full_base(self) -> None:
        res = push_metrics.compute_dynamic_capacity(16, 32.0, None, None)
        self.assertEqual(res["max_workers"], 3)
        self.assertFalse(res["gpu_throttled"])

    def test_no_gpu_is_unthrottled(self) -> None:
        res = push_metrics.compute_dynamic_capacity(16, 32.0, None, None)
        self.assertEqual(res["max_workers"], 3)
        self.assertEqual(res["gpu_throttled"], False)

    def test_moderate_gpu_throttles_to_one_worker(self) -> None:
        res = push_metrics.compute_dynamic_capacity(16, 32.0, 0.55, None)
        self.assertTrue(res["gpu_throttled"])
        self.assertEqual(res["max_workers"], 1)

    def test_severe_gaming_gpu_pauses_local_workers(self) -> None:
        res = push_metrics.compute_dynamic_capacity(16, 32.0, 0.82, None)
        self.assertTrue(res["gpu_throttled"])
        self.assertEqual(res["max_workers"], 0)

    def test_gpu_memory_thresholds_and_small_host_base(self) -> None:
        moderate = push_metrics.compute_dynamic_capacity(16, 32.0, None, 0.70)
        self.assertEqual((moderate["max_workers"], moderate["gpu_throttled"]), (1, True))
        severe = push_metrics.compute_dynamic_capacity(16, 32.0, None, 0.90)
        self.assertEqual((severe["max_workers"], severe["gpu_throttled"]), (0, True))
        small = push_metrics.compute_dynamic_capacity(4, 32.0, None, None)
        self.assertEqual(small["max_workers"], 1)
        mid = push_metrics.compute_dynamic_capacity(8, 12.0, None, None)
        self.assertEqual(mid["max_workers"], 2)

    def test_normalizes_percent_gpu_util(self) -> None:
        self.assertAlmostEqual(push_metrics.normalize_gpu_util(82), 0.82)
        self.assertAlmostEqual(push_metrics.normalize_gpu_util(0.82), 0.82)
        self.assertIsNone(push_metrics.normalize_gpu_util(None))


class CooldownMetricsTests(unittest.TestCase):
    def test_cooldowns_serialize_to_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            t0 = 1_700_000_000.0
            cooldown.set_cooldown("Antigravity / claude-opus-5-5", 300, "HTTP 429", now=t0, state_dir=state_dir)
            with mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}):
                entries = push_metrics.collect_cooldowns(now_s=t0 + 10)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["model"], "Antigravity / claude-opus-5-5")
            self.assertEqual(entries[0]["remaining_seconds"], 290)

            snapshot = _base_snapshot(cooldowns=entries, timestamp_ms=1_700_000_000_000)
            lines = push_metrics.prometheus_lines(snapshot).splitlines()
            self.assertIn(
                'fleet_cooldown_active{host="node-a",model="Antigravity / claude-opus-5-5"} 1 1700000000000',
                lines,
            )
            self.assertIn(
                'fleet_cooldown_remaining_seconds{host="node-a",model="Antigravity / claude-opus-5-5"} 290 1700000000000',
                lines,
            )
            self.assertIn('fleet_cooldown_active_total{host="node-a"} 1 1700000000000', lines)


def _iso_ms(ms: int) -> str:
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def _space_ms(ms: int) -> str:
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


class OrcaSqliteMetricsTests(unittest.TestCase):
    def test_read_only_sqlite_fixture_metrics(self) -> None:
        now_ms = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "orchestration.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT, completed_at TEXT)"
            )
            conn.execute(
                "CREATE TABLE worker_dispatches (dispatch_id TEXT PRIMARY KEY, state TEXT NOT NULL, "
                "stage TEXT NOT NULL, created_at TEXT, updated_at TEXT)"
            )
            tasks = [
                ("t1", "completed", _iso_ms(now_ms - 60 * 60 * 1000), _iso_ms(now_ms - 60 * 60 * 1000)),
                ("t2", "completed", _space_ms(now_ms - 2 * 3600 * 1000), _space_ms(now_ms - 2 * 3600 * 1000)),
                ("t3", "completed", _iso_ms(now_ms - 25 * 3600 * 1000), _iso_ms(now_ms - 25 * 3600 * 1000)),
                ("t4", "failed", _iso_ms(now_ms - 30 * 60 * 1000), _iso_ms(now_ms - 30 * 60 * 1000)),
                ("t5", "failed", _iso_ms(now_ms - 48 * 3600 * 1000), _iso_ms(now_ms - 48 * 3600 * 1000)),
                ("t6", "dispatched", _iso_ms(now_ms - 1000), None),
                ("t7", "ready", _iso_ms(now_ms - 1000), None),
                ("t8", "blocked", _iso_ms(now_ms - 1000), None),
            ]
            conn.executemany("INSERT INTO tasks VALUES (?, ?, ?, ?)", tasks)
            dispatches = [
                ("d1", "ready", "input_accepted", "2026-12-15 00:00:00", "2026-12-15 00:00:00"),
                ("d2", "starting", "accepted", "2026-12-15 00:00:00", "2026-12-15 00:00:00"),
                ("d3", "ready", "settled", "2026-12-15 00:00:00", "2026-12-15 00:00:00"),
                ("d4", "ready", "agent_readiness", "2026-12-15 00:00:00", "2026-12-15 00:00:00"),
                ("d5", "succeeded", "settled", "2026-12-15 00:00:00", "2026-12-15 00:00:00"),
                ("d6", "failed", "process_exited", "2026-12-15 00:00:00", "2026-12-15 00:00:00"),
                ("d7", "stopped", "process_stopped", "2026-12-15 00:00:00", "2026-12-15 00:00:00"),
                ("d8", "abandoned", "settled", "2026-12-15 00:00:00", "2026-12-15 00:00:00"),
            ]
            conn.executemany("INSERT INTO worker_dispatches VALUES (?, ?, ?, ?, ?)", dispatches)
            conn.commit()
            conn.close()
            before = hashlib.sha256(db_path.read_bytes()).hexdigest()

            state = push_metrics.collect_orca_metrics(db_path, now_ms)
            after = hashlib.sha256(db_path.read_bytes()).hexdigest()
            self.assertEqual(before, after)

            self.assertEqual(state["active_workers"], 2)
            self.assertEqual(state["tasks_completed_24h"], 2)
            self.assertEqual(state["tasks_failed_24h"], 1)
            for status in ("completed", "failed", "dispatched", "ready", "blocked"):
                self.assertIn(status, state["tasks_by_status"])
            self.assertEqual(state["tasks_by_status"]["completed"], 3)
            self.assertEqual(state["tasks_by_status"]["failed"], 2)
            self.assertEqual(state["tasks_by_status"]["dispatched"], 1)
            self.assertEqual(state["tasks_by_status"]["ready"], 1)
            self.assertEqual(state["tasks_by_status"]["blocked"], 1)
            for disp_state in ("succeeded", "failed", "stopped", "abandoned", "ready"):
                self.assertIn(disp_state, state["dispatches_by_state"])
            self.assertEqual(state["dispatches_by_state"]["ready"], 3)
            self.assertEqual(state["dispatches_by_state"]["succeeded"], 1)
            self.assertEqual(state["dispatches_by_state"]["failed"], 1)
            self.assertEqual(state["dispatches_by_state"]["stopped"], 1)
            self.assertEqual(state["dispatches_by_state"]["abandoned"], 1)

            snapshot = _base_snapshot(
                timestamp_ms=now_ms,
                active_workers=state["active_workers"],
                tasks_completed_24h=state["tasks_completed_24h"],
                tasks_failed_24h=state["tasks_failed_24h"],
                tasks_by_status=state["tasks_by_status"],
                dispatches_by_state=state["dispatches_by_state"],
            )
            lines = push_metrics.prometheus_lines(snapshot).splitlines()
            self.assertIn(f'fleet_active_workers{{host="node-a"}} 2 {now_ms}', lines)
            self.assertIn(f'fleet_tasks_completed_24h{{host="node-a"}} 2 {now_ms}', lines)
            self.assertIn(f'fleet_tasks_failed_24h{{host="node-a"}} 1 {now_ms}', lines)
            self.assertIn(f'fleet_tasks_state_count{{host="node-a",status="blocked"}} 1 {now_ms}', lines)
            self.assertIn(f'fleet_dispatches_state_count{{host="node-a",state="ready"}} 3 {now_ms}', lines)

    def test_missing_db_falls_back_to_zeros(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = push_metrics.collect_orca_metrics(Path(tmp) / "missing.db", 1_800_000_000_000)
        self.assertEqual(state["active_workers"], 0)
        self.assertEqual(state["tasks_completed_24h"], 0)
        self.assertEqual(state["tasks_failed_24h"], 0)
        self.assertEqual(state["tasks_by_status"]["completed"], 0)
        self.assertEqual(state["dispatches_by_state"]["succeeded"], 0)


class DryRunCliTests(unittest.TestCase):
    def test_dry_run_emits_clean_metrics_with_zero_network_io(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}, clear=False),
                mock.patch.object(push_metrics.probe_mod, "resolve_orca", return_value="orca-fake"),
                mock.patch.object(
                    push_metrics.probe_mod,
                    "run_orca_json",
                    return_value=(None, "offline fixture"),
                ),
                mock.patch.object(
                    push_metrics.urllib.request,
                    "urlopen",
                    side_effect=AssertionError("dry-run must not touch the network"),
                ) as mock_urlopen,
                redirect_stdout(buf),
            ):
                rc = push_metrics.main(
                    [
                        "--dry-run",
                        "--host",
                        "test-node",
                        "--orca-db",
                        str(Path(tmp) / "missing.db"),
                        "--models-policy",
                        str(REPO_ROOT / "policy" / "models.yaml"),
                        "--compute-policy",
                        str(REPO_ROOT / "policy" / "compute.yaml"),
                    ]
                )
        self.assertEqual(rc, 0)
        mock_urlopen.assert_not_called()
        lines = buf.getvalue().splitlines()
        self.assertTrue(lines)
        names = set()
        for line in lines:
            match = LINE_RE.match(line)
            self.assertIsNotNone(match, f"invalid Prometheus line: {line!r}")
            names.add(match.group(1))
            self.assertGreater(int(match.group(4)), 0)
        self.assertIn("fleet_node_up", names)
        self.assertIn("fleet_active_workers", names)
        self.assertIn("fleet_max_workers", names)
        self.assertIn("fleet_gpu_throttled", names)
        self.assertIn("fleet_tasks_completed_24h", names)
        self.assertIn("fleet_tasks_failed_24h", names)
        self.assertIn("fleet_tasks_state_count", names)
        self.assertIn("fleet_dispatches_state_count", names)
        self.assertIn("fleet_exporter_duration_seconds", names)
        self.assertIn('fleet_node_up{host="test-node"} 1 ', buf.getvalue())


if __name__ == "__main__":
    unittest.main()
