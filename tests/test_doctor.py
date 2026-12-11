"""Unit tests for tools/doctor.py."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import doctor  # noqa: E402
import probe  # noqa: E402


def _healthy_plan_states() -> dict:
    return {
        "Antigravity": {
            "name": "Antigravity",
            "tier": "pro",
            "available": True,
            "reasons": [],
            "usage": {"session": 10, "weekly": 20},
            "bucket_groups": {
                "gemini": {"usage": {"gemini-5h": 10, "gemini-weekly": 20}, "max_used_percent": 20, "exhausted": False},
                "3p": {"usage": {"3p-5h": 0, "3p-weekly": 0}, "max_used_percent": 0, "exhausted": False},
            },
        },
        "Claude": {
            "name": "Claude",
            "tier": "pro",
            "available": True,
            "reasons": [],
            "usage": {"session": 5, "weekly": 10},
            "bucket_groups": {},
        },
    }


def _healthy_compute() -> dict:
    return {
        "local": {"host": "workstation-1", "status": "ok"},
        "instabox": {"installed": True, "status": "ok", "detail": "1 running / 1 total"},
        "modal": {"installed": True, "on_path": True, "status": "ok", "detail": "modal 1.6.3"},
        "host_telemetry": {"url": "http://192.0.2.10:30428/health", "status": "ok", "detail": "HTTP 200"},
        "infisical": {"installed": True, "authenticated": True, "status": "ok", "detail": "authenticated"},
        "gh": {"installed": True, "authenticated": True, "status": "ok", "detail": "Logged in"},
    }


class DoctorTests(unittest.TestCase):
    def test_healthy_quiet_ok_exits_0_with_empty_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orca_home = Path(tmp) / ".orca"
            bot_dir = orca_home / "bots" / "chief-of-staff"
            (bot_dir / "skills").mkdir(parents=True)
            (bot_dir / "SOUL.md").symlink_to((REPO_ROOT / "bots" / "chief-of-staff" / "SOUL.md").resolve())
            fake_orch = Path(tmp) / "ceo-orchestration"
            fake_orch.mkdir()
            (bot_dir / "skills" / "ceo-orchestration").symlink_to(fake_orch)

            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                mock.patch.object(probe, "run_orca_json", return_value=({}, None)),
                mock.patch.object(probe, "evaluate_plans", return_value=_healthy_plan_states()),
                mock.patch.object(probe, "probe_compute_and_auth", return_value=_healthy_compute()),
                redirect_stdout(buf),
            ):
                rc = doctor.main(["--orca-home", str(orca_home), "--quiet-ok"])

            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue(), "")

    def test_anomalies_report_warnings_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orca_home = Path(tmp) / ".orca"
            bot_dir = orca_home / "bots" / "chief-of-staff"
            (bot_dir / "skills").mkdir(parents=True)
            # Broken symlink -> error
            (bot_dir / "SOUL.md").symlink_to(Path(tmp) / "nonexistent-soul.md")

            plans = _healthy_plan_states()
            plans["Claude"]["available"] = False
            plans["Claude"]["reasons"] = ["account unavailable: Sign in again"]
            plans["Antigravity"]["bucket_groups"]["gemini"]["max_used_percent"] = 92

            compute = _healthy_compute()
            compute["host_telemetry"] = {"url": "http://192.0.2.10:30428/health", "status": "unreachable", "detail": "timeout"}
            compute["modal"]["status"] = "fallback_only"

            report = doctor.evaluate_doctor(
                orca_home=orca_home,
                bots_dir=REPO_ROOT / "bots",
                plan_states=plans,
                active_cooldowns={"Antigravity / gemini-4-neon": {"target": "Antigravity / gemini-4-neon", "remaining_seconds": 120, "reason": "429"}},
                compute=compute,
            )
            self.assertEqual(report["exit_code"], 2)
            self.assertGreaterEqual(report["summary"]["errors"], 1)
            self.assertGreaterEqual(report["summary"]["warnings"], 4)
            categories = {i["category"] for i in report["issues"]}
            self.assertTrue({"bots", "models", "cooldown", "compute", "telemetry"}.issubset(categories))

            # Verify JSON CLI output on non-zero
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                mock.patch.object(probe, "run_orca_json", return_value=({}, None)),
                mock.patch.object(probe, "evaluate_plans", return_value=plans),
                mock.patch.object(probe, "probe_compute_and_auth", return_value=compute),
                redirect_stdout(buf),
            ):
                rc = doctor.main(["--orca-home", str(orca_home), "--quiet-ok", "--json"])
            self.assertEqual(rc, 2)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], "error")

    def test_unset_telemetry_not_configured_is_not_a_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orca_home = Path(tmp) / ".orca"
            bot_dir = orca_home / "bots" / "chief-of-staff"
            (bot_dir / "skills").mkdir(parents=True)
            (bot_dir / "SOUL.md").symlink_to((REPO_ROOT / "bots" / "chief-of-staff" / "SOUL.md").resolve())
            fake_orch = Path(tmp) / "ceo-orchestration"
            fake_orch.mkdir()
            (bot_dir / "skills" / "ceo-orchestration").symlink_to(fake_orch)

            compute = _healthy_compute()
            compute["host_telemetry"] = {
                "url": None,
                "status": "not_configured",
                "detail": "telemetry.vm_url not set",
            }
            report = doctor.evaluate_doctor(
                orca_home=orca_home,
                bots_dir=REPO_ROOT / "bots",
                plan_states=_healthy_plan_states(),
                active_cooldowns={},
                compute=compute,
            )
            self.assertEqual(report["exit_code"], 0)
            self.assertEqual(report["issues"], [])

    def test_missing_or_invalid_policy_exits_2_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.yaml"
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc = doctor.main(["--models-policy", str(missing)])
            self.assertEqual(rc, 2)
            self.assertIn("failed to load policy", err_buf.getvalue())

            bad_yaml = Path(tmp) / "bad.yaml"
            bad_yaml.write_text("plans: [unclosed\n", encoding="utf-8")
            err_buf2 = io.StringIO()
            with mock.patch("sys.stderr", err_buf2):
                rc2 = doctor.main(["--models-policy", str(bad_yaml)])
            self.assertEqual(rc2, 2)
            self.assertIn("failed to load policy", err_buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
