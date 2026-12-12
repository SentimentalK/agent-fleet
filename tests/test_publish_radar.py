"""Unit tests for tools/publish_radar.py."""

from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import publish_radar  # noqa: E402


def radar() -> dict:
    return {
        "schema_version": 1,
        "week": "2026-W50",
        "generated_at": "2026-12-13T15:05:00Z",
        "fx_rate_usd_to_cad": 1.42,
        "fx_source": "reference",
        "fx_date": "2026-12-12",
        "active_stack": {
            "brain": {
                "plan": "Brain Plan",
                "models": ["provider/model-a"],
                "monthly_usd": 20.0,
                "monthly_cad": 28.4,
                "billing_note": "subscription pool",
            },
            "hands": {
                "plan": "Hands Plan",
                "models": ["provider/model-b"],
                "monthly_usd": 10.0,
                "monthly_cad": 14.2,
                "billing_note": "budget pool",
            },
            "local": {
                "hardware_profile": "test hardware",
                "upgrade_target": "test upgrade",
                "active_model": None,
            },
            "total_monthly_usd": 30.0,
            "total_monthly_cad": 42.6,
        },
        "decision": {
            "action": "keep",
            "badge_label": "Keep Current Stack",
            "headline": "Current stack remains best.",
            "rationale": ["No cheaper option matched quality."],
            "monthly_delta_usd": 0.0,
            "monthly_delta_cad": 0.0,
            "policy_diff_summary": None,
            "confidence": "high",
            "verified_by_brain": True,
        },
        "models": [
            {
                "id": "provider/model-a",
                "name": "Model A",
                "provider": "Provider",
                "tier": "frontier_brain",
                "status": "active",
                "privacy_scope": "all_repos",
                "pricing": {
                    "billing_type": "subscription",
                    "input_usd_per_1m": 15.0,
                    "output_usd_per_1m": 75.0,
                    "cached_input_usd_per_1m": 1.5,
                    "subscription_usd_monthly": 20.0,
                    "estimated_monthly_cad": 28.4,
                    "pricing_verified_at": "2026-12-12",
                    "source_url": "https://example.com/pricing",
                },
                "capabilities": {
                    "context_k": 200,
                    "coding_score": 78.5,
                    "benchmark_name": "SWE-bench Verified",
                    "speed_tok_per_s": 55.0,
                },
                "local_fit": None,
                "release_date": "2026-10-01",
                "is_new_this_week": False,
                "notes": "Primary tier.",
            },
            {
                "id": "provider/model-b",
                "name": "Model B",
                "provider": "Provider",
                "tier": "budget_hands",
                "status": "active",
                "privacy_scope": "public_only",
                "pricing": {
                    "billing_type": "subscription",
                    "input_usd_per_1m": 0.28,
                    "output_usd_per_1m": 0.42,
                    "cached_input_usd_per_1m": None,
                    "subscription_usd_monthly": 10.0,
                    "estimated_monthly_cad": 14.2,
                    "pricing_verified_at": "2026-12-12",
                    "source_url": None,
                },
                "capabilities": {
                    "context_k": 128,
                    "coding_score": 66.0,
                    "benchmark_name": "SWE-bench Verified",
                    "speed_tok_per_s": None,
                },
                "local_fit": None,
                "release_date": "2026-11-15",
                "is_new_this_week": True,
                "notes": "Hands tier.",
            },
            {
                "id": "local/model-c",
                "name": "Model C",
                "provider": "Qwen",
                "tier": "local",
                "status": "watch",
                "privacy_scope": "local_offline",
                "pricing": {
                    "billing_type": "local_hardware",
                    "input_usd_per_1m": None,
                    "output_usd_per_1m": None,
                    "cached_input_usd_per_1m": None,
                    "subscription_usd_monthly": None,
                    "estimated_monthly_cad": 0.0,
                    "pricing_verified_at": "2026-12-12",
                    "source_url": "https://example.com/model",
                },
                "capabilities": {
                    "context_k": 128,
                    "coding_score": None,
                    "benchmark_name": "SWE-bench Verified",
                    "speed_tok_per_s": None,
                },
                "local_fit": {
                    "min_vram_gb": 19,
                    "quantization": "Q4",
                    "fits_current_6gb_vram": False,
                    "fits_mac_mini_24gb": True,
                    "fits_mac_mini_64gb": True,
                    "verdict": "Fits only after upgrade.",
                },
                "release_date": "2026-09-20",
                "is_new_this_week": False,
                "notes": "Watch candidate.",
            },
        ],
        "notable_changes": [
            {
                "date": "2026-12-10",
                "tier": "budget_hands",
                "summary": "Price change.",
                "source_url": "https://example.com/notes",
            }
        ],
        "sources": [
            {"name": "Pricing", "url": "https://example.com/pricing", "checked_at": "2026-12-12"}
        ],
    }


class ValidationTests(unittest.TestCase):
    def test_valid_snapshot_passes(self) -> None:
        publish_radar.validate_radar(radar())

    def test_invalid_snapshots_fail_closed(self) -> None:
        mutations = {
            "schema_version": lambda d: d.__setitem__("schema_version", 2),
            "week": lambda d: d.__setitem__("week", "2026-54"),
            "generated_at": lambda d: d.__setitem__("generated_at", "not-a-date"),
            "fx_zero": lambda d: d.__setitem__("fx_rate_usd_to_cad", 0),
            "action": lambda d: d["decision"].__setitem__("action", "buy"),
            "confidence": lambda d: d["decision"].__setitem__("confidence", "certain"),
            "headline": lambda d: d["decision"].__setitem__("headline", ""),
            "verified": lambda d: d["decision"].__setitem__("verified_by_brain", "yes"),
            "no_models": lambda d: d.__setitem__("models", []),
            "tier": lambda d: d["models"][0].__setitem__("tier", "premium"),
            "status": lambda d: d["models"][0].__setitem__("status", "retired"),
            "privacy": lambda d: d["models"][0].__setitem__("privacy_scope", "public"),
            "billing": lambda d: d["models"][0]["pricing"].__setitem__("billing_type", "free"),
            "negative_price": lambda d: d["models"][0]["pricing"].__setitem__("input_usd_per_1m", -1),
            "source_url": lambda d: d["models"][0]["pricing"].__setitem__("source_url", "javascript:alert(1)"),
            "duplicate_model": lambda d: d["models"].append(copy.deepcopy(d["models"][0])),
            "source_required": lambda d: d["sources"][0].__setitem__("url", ""),
            "change_summary": lambda d: d["notable_changes"][0].__setitem__("summary", ""),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                data = radar()
                mutate(data)
                with self.assertRaises(publish_radar.ConfigError):
                    publish_radar.validate_radar(data)

    def test_load_radar_file_rejects_bad_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(publish_radar.ConfigError):
                publish_radar.load_radar_file(path)

    def test_null_optional_urls_allowed(self) -> None:
        data = radar()
        data["models"][0]["pricing"]["source_url"] = None
        data["notable_changes"][0]["source_url"] = None
        publish_radar.validate_radar(data)


class PrometheusTests(unittest.TestCase):
    def test_emits_expected_metrics_and_timestamp(self) -> None:
        lines = publish_radar.prometheus_lines(radar())
        ts = publish_radar.generated_at_ms(radar())
        self.assertIn(
            f'fleet_radar_model_input_price_usd_per_1m{{provider="Provider",model="provider/model-a",tier="frontier_brain"}} 15 {ts}',
            lines,
        )
        self.assertIn(
            f'fleet_radar_model_output_price_usd_per_1m{{provider="Provider",model="provider/model-a",tier="frontier_brain"}} 75 {ts}',
            lines,
        )
        self.assertIn(
            f'fleet_radar_model_monthly_cost_cad{{provider="Provider",model="provider/model-a",tier="frontier_brain",billing_type="subscription"}} 28.4 {ts}',
            lines,
        )
        self.assertIn(
            f'fleet_radar_model_coding_score{{provider="Provider",model="provider/model-a",tier="frontier_brain",benchmark="SWE-bench Verified"}} 78.5 {ts}',
            lines,
        )
        self.assertIn(
            f'fleet_radar_active_stack_monthly_cad{{role="brain"}} 28.4 {ts}',
            lines,
        )
        self.assertIn(
            f'fleet_radar_active_stack_monthly_cad{{role="total"}} 42.6 {ts}',
            lines,
        )
        self.assertIn(
            f'fleet_radar_recommended_delta_cad{{action="keep"}} 0 {ts}',
            lines,
        )
        self.assertIn(f"fleet_radar_fx_usd_to_cad{{}} 1.42 {ts}", lines)

    def test_null_metrics_are_omitted(self) -> None:
        lines = publish_radar.prometheus_lines(radar())
        self.assertNotIn('fleet_radar_model_input_price_usd_per_1m{provider="Qwen",model="local/model-c"', lines)
        self.assertNotIn('fleet_radar_model_output_price_usd_per_1m{provider="Qwen",model="local/model-c"', lines)
        self.assertNotIn('fleet_radar_model_coding_score{provider="Qwen",model="local/model-c"', lines)
        self.assertIn(
            'fleet_radar_model_monthly_cost_cad{provider="Qwen",model="local/model-c",tier="local",billing_type="local_hardware"} 0',
            lines,
        )
        self.assertEqual(lines, publish_radar.prometheus_lines(radar()), "re-runs must be byte-identical")

    def test_labels_are_escaped(self) -> None:
        data = radar()
        data["models"][0]["provider"] = 'A"B\\C'
        lines = publish_radar.prometheus_lines(data)
        self.assertIn('provider="A\\"B\\\\C"', lines)

    def test_generated_at_ms_matches_file(self) -> None:
        self.assertEqual(publish_radar.generated_at_ms(radar()), 1797174300000)


class CliTests(unittest.TestCase):
    def write_radar(self, directory: str, data: dict) -> Path:
        path = Path(directory) / f"{data['week']}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_dry_run_validates_and_prints_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_radar(tmp, radar())
            out = io.StringIO()
            with redirect_stdout(out):
                code = publish_radar.main(
                    [
                        "--file",
                        str(path),
                        "--url",
                        "https://fleet.example.com",
                        "--vm-url",
                        "http://metrics.example.com:8428",
                        "--dry-run",
                    ]
                )
            self.assertEqual(code, 0)
            text = out.getvalue()
            self.assertIn("week: 2026-W50", text)
            self.assertIn("https://fleet.example.com/api/ingest/radar/2026-W50", text)
            self.assertIn("http://metrics.example.com:8428/api/v1/import/prometheus", text)
            self.assertIn("fleet_radar_fx_usd_to_cad", text)

    def test_invalid_file_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = radar()
            data["decision"]["action"] = "buy"
            path = self.write_radar(tmp, data)
            err = io.StringIO()
            with redirect_stderr(err):
                code = publish_radar.main(["--file", str(path), "--dry-run"])
            self.assertEqual(code, 2)
            self.assertIn("decision.action", err.getvalue())

    def test_push_sends_board_and_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_radar(tmp, radar())
            board_calls = []
            vm_calls = []

            def fake_board(url, payload, token, timeout=15.0, opener=None):
                board_calls.append((url, payload["week"], token, timeout))
                return 200, '{"ok":true}'

            def fake_text(url, body, timeout=15.0, opener=None):
                vm_calls.append((url, body, timeout))
                return 204, ""

            out = io.StringIO()
            with mock.patch.dict(os.environ, {"FLEET_INGEST_TOKEN": "test-token"}), mock.patch.object(
                publish_radar, "post_json", side_effect=fake_board
            ), mock.patch.object(publish_radar, "post_text", side_effect=fake_text), redirect_stdout(out):
                code = publish_radar.main(
                    [
                        "--file",
                        str(path),
                        "--url",
                        "https://fleet.example.com",
                        "--vm-url",
                        "http://metrics.example.com:8428",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertEqual(len(board_calls), 1)
            self.assertEqual(board_calls[0][0], "https://fleet.example.com/api/ingest/radar/2026-W50")
            self.assertEqual(board_calls[0][1], "2026-W50")
            self.assertEqual(board_calls[0][2], "test-token")
            self.assertEqual(len(vm_calls), 1)
            self.assertIn("fleet_radar_active_stack_monthly_cad", vm_calls[0][1])
            self.assertIn("published radar", out.getvalue())

    def test_missing_token_fails_before_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_radar(tmp, radar())
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"FLEET_INGEST_TOKEN": ""}), mock.patch.object(
                publish_radar, "post_json"
            ) as board, redirect_stderr(err):
                code = publish_radar.main(["--file", str(path), "--url", "https://fleet.example.com", "--vm-url", ""])
            self.assertEqual(code, 2)
            self.assertIn("FLEET_INGEST_TOKEN", err.getvalue())
            board.assert_not_called()

    def test_skip_flags_avoid_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_radar(tmp, radar())
            with mock.patch.object(publish_radar, "post_json") as board, mock.patch.object(
                publish_radar, "post_text"
            ) as metrics:
                code = publish_radar.main(["--file", str(path), "--skip-board", "--skip-vm"])
            self.assertEqual(code, 0)
            board.assert_not_called()
            metrics.assert_not_called()

    def test_http_rejection_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_radar(tmp, radar())
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"FLEET_INGEST_TOKEN": "test-token"}), mock.patch.object(
                publish_radar, "post_json", return_value=(401, '{"error":"bad token"}')
            ), redirect_stderr(err):
                code = publish_radar.main(
                    ["--file", str(path), "--url", "https://fleet.example.com", "--skip-vm"]
                )
            self.assertEqual(code, 2)
            self.assertIn("HTTP 401", err.getvalue())


if __name__ == "__main__":
    unittest.main()
