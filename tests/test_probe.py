"""Unit tests for tools/probe.py."""

from __future__ import annotations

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

import cooldown  # noqa: E402
import probe  # noqa: E402


MOCK_INSTALLED = {
    "ok": True,
    "result": {
        "agents": [
            {"id": "claude"},
            {"id": "omp"},
            {"id": "antigravity"},
            {"id": "cursor"},
        ]
    },
}


def make_accounts_payload(
    *,
    claude_ok: bool = False,
    gemini_5h: int = 10,
    gemini_weekly: int = 34,
    tp_5h: int = 0,
    tp_weekly: int = 0,
    opencode_weekly: int = 14,
) -> dict:
    return {
        "ok": True,
        "result": {
            "rateLimits": {
                "claude": {
                    "provider": "claude",
                    "status": "ok" if claude_ok else "error",
                    "error": None if claude_ok else "Sign in again to use this account.",
                    "session": {"usedPercent": 12} if claude_ok else None,
                    "weekly": {"usedPercent": 20} if claude_ok else None,
                },
                "opencodeGo": {
                    "provider": "opencode-go",
                    "status": "ok",
                    "session": {"usedPercent": 0},
                    "weekly": {"usedPercent": opencode_weekly},
                    "monthly": {"usedPercent": 8},
                },
                "antigravity": {
                    "provider": "antigravity",
                    "status": "ok",
                    "session": {"usedPercent": gemini_5h},
                    "weekly": {"usedPercent": gemini_weekly},
                    "buckets": [
                        {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": gemini_weekly},
                        {"id": "gemini-5h", "group": "Gemini Models", "usedPercent": gemini_5h},
                        {"id": "3p-weekly", "group": "Claude and GPT models", "usedPercent": tp_weekly},
                        {"id": "3p-5h", "group": "Claude and GPT models", "usedPercent": tp_5h},
                    ],
                },
                "cursor": {
                    "provider": "cursor",
                    "status": "ok",
                    "monthly": {"usedPercent": 0},
                },
            }
        },
    }


class ProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.models_cfg = probe.load_yaml(REPO_ROOT / "policy" / "models.yaml")

    def test_private_repo_selects_antigravity_and_excludes_public_only(self) -> None:
        installed = probe.extract_installed_agents(MOCK_INSTALLED)
        accounts = probe.extract_accounts_map(make_accounts_payload(claude_ok=False))
        plan_states = probe.evaluate_plans(self.models_cfg, installed, accounts, {})

        # Verify Antigravity multi-bucket parsing
        ag = plan_states["Antigravity"]
        self.assertTrue(ag["available"])
        self.assertEqual(ag["usage"], {"session": 10, "weekly": 34})
        self.assertEqual(ag["bucket_groups"]["gemini"]["usage"], {"gemini-5h": 10, "gemini-weekly": 34})
        self.assertEqual(ag["bucket_groups"]["3p"]["usage"], {"3p-5h": 0, "3p-weekly": 0})

        candidates, skipped = probe.resolve_candidates(
            self.models_cfg, plan_states, "pro", "Master", "private", active_cooldowns={}
        )
        self.assertGreaterEqual(len(candidates), 2)
        self.assertEqual(candidates[0]["plan"], "Antigravity")
        self.assertEqual(candidates[0]["model"], "claude-opus-5-5")
        self.assertEqual(candidates[1]["model"], "gemini-4-neon")
        # OpenCode Go MUST be skipped for private repo
        skipped_entries = {s["entry"]: s["reason"] for s in skipped}
        self.assertIn("OpenCode Go / opencode-go/deepseek-v4.1-flash", skipped_entries)
        self.assertIn("private repo", skipped_entries["OpenCode Go / opencode-go/deepseek-v4.1-flash"])

    def test_bucket_exhaustion_only_skips_exhausted_bucket(self) -> None:
        installed = probe.extract_installed_agents(MOCK_INSTALLED)
        accounts = probe.extract_accounts_map(
            make_accounts_payload(claude_ok=False, gemini_5h=98, gemini_weekly=40, tp_5h=0, tp_weekly=5)
        )
        plan_states = probe.evaluate_plans(self.models_cfg, installed, accounts, {})
        # Antigravity plan stays available because 3p bucket is healthy
        self.assertTrue(plan_states["Antigravity"]["available"])
        self.assertTrue(plan_states["Antigravity"]["bucket_groups"]["gemini"]["exhausted"])
        self.assertFalse(plan_states["Antigravity"]["bucket_groups"]["3p"]["exhausted"])

        candidates, skipped = probe.resolve_candidates(
            self.models_cfg, plan_states, "pro", "Master", "private", active_cooldowns={}
        )
        models = [c["model"] for c in candidates]
        self.assertEqual(models, ["claude-opus-5-5"])
        self.assertTrue(any("gemini-4-neon" in s["entry"] and "exhausted" in s["reason"] for s in skipped))

    def test_cooldown_filtering_skips_cooled_down_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            t0 = 1_700_000_000.0
            cooldown.set_cooldown("Antigravity / claude-opus-5-5", 300, "HTTP 429", now=t0, state_dir=state_dir)
            active_cd = cooldown.load_cooldowns(now=t0 + 10, state_dir=state_dir)

            installed = probe.extract_installed_agents(MOCK_INSTALLED)
            accounts = probe.extract_accounts_map(make_accounts_payload(claude_ok=False))
            plan_states = probe.evaluate_plans(self.models_cfg, installed, accounts, active_cd)

            candidates, skipped = probe.resolve_candidates(
                self.models_cfg, plan_states, "pro", "Master", "private", active_cooldowns=active_cd
            )
            self.assertEqual([c["model"] for c in candidates], ["gemini-4-neon"])
            self.assertTrue(
                any("claude-opus-5-5" in s["entry"] and "cooldown" in s["reason"] for s in skipped)
            )

    def test_cli_exits_1_when_zero_candidates_on_lite_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                mock.patch.object(
                    probe,
                    "run_orca_json",
                    side_effect=[(MOCK_INSTALLED, None), (make_accounts_payload(claude_ok=False), None)],
                ),
                redirect_stdout(buf),
            ):
                rc = probe.main(["--profile", "lite", "--role", "Master", "--repo", "private", "--json"])
            self.assertEqual(rc, 1)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["candidates"], [])
            self.assertTrue(len(data["skipped"]) >= 1)

    def test_default_profile_public_uses_lite_and_private_uses_pro(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                mock.patch.object(
                    probe,
                    "run_orca_json",
                    side_effect=[(MOCK_INSTALLED, None), (make_accounts_payload(claude_ok=False), None)],
                ),
                redirect_stdout(pub_buf),
            ):
                rc_pub = probe.main(["--role", "Master", "--repo", "public", "--json"])
            self.assertEqual(rc_pub, 0)
            pub_data = json.loads(pub_buf.getvalue())
            self.assertEqual(pub_data["profile"], "lite")
            self.assertEqual(pub_data["candidates"][0]["plan"], "OpenCode Go")
            self.assertEqual(pub_data["candidates"][0]["model"], "opencode-go/deepseek-v4.1-flash")

            priv_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                mock.patch.object(
                    probe,
                    "run_orca_json",
                    side_effect=[(MOCK_INSTALLED, None), (make_accounts_payload(claude_ok=False), None)],
                ),
                redirect_stdout(priv_buf),
            ):
                rc_priv = probe.main(["--role", "Master", "--repo", "private", "--json"])
            self.assertEqual(rc_priv, 0)
            priv_data = json.loads(priv_buf.getvalue())
            self.assertEqual(priv_data["profile"], "pro")
            self.assertEqual(priv_data["candidates"][0]["plan"], "Antigravity")
            self.assertTrue(
                any("OpenCode Go" in s["entry"] and "private repo" in s["reason"] for s in priv_data["skipped"])
            )

    def test_local_yaml_deep_merge_overlay_and_unset_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_path = Path(tmp) / "compute.yaml"
            base_path.write_text(
                (REPO_ROOT / "policy" / "compute.yaml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            # Without local overlay, vm_url is unset -> not_configured
            base_cfg = probe.load_yaml(base_path)
            tel_unset = probe.probe_telemetry(base_cfg)
            self.assertEqual(tel_unset["status"], "not_configured")
            self.assertIsNone(tel_unset["url"])

            # With compute.local.yaml, nested keys deep-merge without wiping sibling fields
            local_path = Path(tmp) / "compute.local.yaml"
            local_path.write_text(
                "environments:\n"
                "  local:\n"
                "    host: custom-box\n"
                "telemetry:\n"
                "  vm_url: http://192.0.2.42:30428\n",
                encoding="utf-8",
            )
            merged_cfg = probe.load_yaml(base_path)
            self.assertEqual(merged_cfg["environments"]["local"]["host"], "custom-box")
            # Sibling keys preserved from base
            self.assertIn("role", merged_cfg["environments"]["local"])
            self.assertIn("instabox", merged_cfg["environments"])
            self.assertEqual(merged_cfg["telemetry"]["vm_url"], "http://192.0.2.42:30428")
            self.assertEqual(merged_cfg["telemetry"]["health_path"], "/health")

    def test_malformed_orca_json_and_non_numeric_usage_degrade_cleanly(self) -> None:
        # Review finding #1: result is a list instead of dict
        self.assertIsNone(probe.extract_installed_agents({"ok": True, "result": []}))
        self.assertEqual(probe.extract_accounts_map({"ok": True, "result": []}), {})

        # Review finding #2: bool and string usedPercent do not raise TypeError
        accounts = {
            "opencodeGo": {
                "status": "ok",
                "session": {"usedPercent": True},
                "weekly": {"usedPercent": "99"},
                "monthly": {"usedPercent": 12},
            }
        }
        plan_states = probe.evaluate_plans(self.models_cfg, {"omp"}, accounts, {})
        self.assertTrue(plan_states["OpenCode Go"]["available"])
        self.assertEqual(plan_states["OpenCode Go"]["usage"], {"monthly": 12.0})

    def test_missing_or_malformed_buckets_fallback_and_fail_closed(self) -> None:
        # Review finding #3a: Antigravity omits buckets but top-level session is 100% -> exhausted
        accounts_exhausted = {
            "antigravity": {
                "status": "ok",
                "session": {"usedPercent": 100},
                "weekly": {"usedPercent": 50},
                "buckets": None,
            }
        }
        states = probe.evaluate_plans(self.models_cfg, {"antigravity"}, accounts_exhausted, {})
        self.assertFalse(states["Antigravity"]["available"])
        self.assertEqual(states["Antigravity"]["account_status"], "exhausted")

        # Review finding #3b: Antigravity has neither valid buckets nor top-level usage -> fail closed
        accounts_empty = {
            "antigravity": {
                "status": "ok",
                "session": {"usedPercent": "invalid"},
                "buckets": [{"id": "gemini-5h", "usedPercent": False}],
            }
        }
        states_empty = probe.evaluate_plans(self.models_cfg, {"antigravity"}, accounts_empty, {})
        self.assertFalse(states_empty["Antigravity"]["available"])
        self.assertEqual(states_empty["Antigravity"]["account_status"], "unavailable")

    def test_malformed_telemetry_urls_do_not_crash(self) -> None:
        # Review finding #4: invalid scheme and invalid port
        res_scheme = probe.probe_telemetry({"telemetry": {"vm_url": "foo"}})
        self.assertEqual(res_scheme["status"], "error")

        res_port = probe.probe_telemetry({"telemetry": {"vm_url": "http://192.0.2.10:bad"}})
        self.assertIn(res_port["status"], ("error", "unreachable"))

    def test_failed_orca_probes_fail_closed(self) -> None:
        # Review finding #7: when Orca probes fail, no plan is falsely reported available
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value=None),
                redirect_stdout(buf),
            ):
                rc = probe.main(["--role", "Master", "--repo", "private", "--json"])
            self.assertEqual(rc, 1)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["candidates"], [])
            self.assertTrue(len(data["probe_warnings"]) >= 1)


class TwoAxisRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.models_cfg = probe.load_yaml(REPO_ROOT / "policy" / "models.yaml")

    def _run(self, argv, accounts=None):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                mock.patch.object(
                    probe,
                    "run_orca_json",
                    side_effect=[(MOCK_INSTALLED, None), (accounts or make_accounts_payload(claude_ok=False), None)],
                ),
                redirect_stdout(buf),
            ):
                rc = probe.main(argv)
        return rc, buf.getvalue()

    def test_matrix_public_hands_is_lite(self) -> None:
        rc, out = self._run(["--cognitive-tier", "hands", "--role", "Master", "--repo", "public", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["profile"], "lite")
        self.assertEqual(data["profile_source"], "matrix")
        self.assertEqual(data["cognitive_tier"], "hands")
        self.assertEqual(data["candidates"][0]["plan"], "OpenCode Go")

    def test_matrix_public_brain_is_frontier(self) -> None:
        rc, out = self._run(["--cognitive-tier", "brain", "--role", "Conductor", "--repo", "public", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["profile"], "brain")
        self.assertEqual((data["candidates"][0]["plan"], data["candidates"][0]["model"]), ("Antigravity", "claude-opus-5-5"))
        self.assertFalse(any(c["plan"] == "OpenCode Go" for c in data["candidates"]))

    def test_matrix_private_hands_is_pro_without_public_only(self) -> None:
        rc, out = self._run(["--cognitive-tier", "hands", "--role", "coding", "--repo", "private", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["profile"], "pro")
        self.assertTrue(data["candidates"])
        self.assertFalse(any(c["plan"] == "OpenCode Go" for c in data["candidates"]))
        skipped_entries = {s["entry"]: s["reason"] for s in data["skipped"]}
        self.assertIn("OpenCode Go / opencode-go/deepseek-v4.1-flash", skipped_entries)
        self.assertIn("private repo", skipped_entries["OpenCode Go / opencode-go/deepseek-v4.1-flash"])

    def test_matrix_private_brain_is_frontier(self) -> None:
        rc, out = self._run(["--cognitive-tier", "brain", "--role", "Master", "--repo", "private", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["profile"], "brain")
        self.assertEqual(data["candidates"][0]["plan"], "Antigravity")

    def test_task_nature_research_routes_to_brain(self) -> None:
        rc, out = self._run(["--task-nature", "research", "--repo", "public", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["profile"], "brain")
        self.assertEqual(data["role"], "调研")
        self.assertEqual(data["cognitive_tier"], "brain")
        self.assertEqual(data["cognitive_tier_source"], "task_nature")
        self.assertEqual(data["task_nature"], "research")

    def test_task_nature_gathering_routes_to_lite(self) -> None:
        rc, out = self._run(["--task-nature", "gathering", "--repo", "public", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["profile"], "lite")
        self.assertEqual(data["role"], "采集")
        self.assertEqual(data["candidates"][0]["plan"], "OpenCode Go")

    def test_role_research_infers_brain(self) -> None:
        rc, out = self._run(["--role", "research", "--repo", "public", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["profile"], "brain")
        self.assertEqual(data["cognitive_tier"], "brain")
        self.assertEqual(data["cognitive_tier_source"], "role")
        self.assertIsNone(data["task_nature"])

    def test_legacy_invocations_unchanged(self) -> None:
        installed = probe.extract_installed_agents(MOCK_INSTALLED)
        accounts = probe.extract_accounts_map(make_accounts_payload(claude_ok=False))
        plan_states = probe.evaluate_plans(self.models_cfg, installed, accounts, {})
        cases = [
            (["--role", "Master", "--repo", "public"], None, "Master", "public"),
            (["--role", "Master", "--repo", "private"], None, "Master", "private"),
            (["--profile", "pro", "--role", "Master", "--repo", "public"], "pro", "Master", "public"),
            (["--profile", "lite", "--role", "coding", "--repo", "public"], "lite", "coding", "public"),
        ]
        for argv, profile, role, repo in cases:
            rc, out = self._run(argv + ["--json"])
            self.assertEqual(rc, 0, argv)
            data = json.loads(out)
            expected_profile = probe.resolve_profile_name(self.models_cfg, profile, repo)
            expected_candidates, _ = probe.resolve_candidates(
                self.models_cfg, plan_states, profile, role, repo, active_cooldowns={}
            )
            self.assertEqual(data["profile"], expected_profile)
            self.assertIsNone(data["cognitive_tier"])
            self.assertIn(data["profile_source"], ("explicit", "repo_default"))
            self.assertEqual(data["routing_warnings"], [])
            self.assertEqual(
                [(c["plan"], c["model"]) for c in data["candidates"]],
                [(c["plan"], c["model"]) for c in expected_candidates],
            )

        rc, out = self._run(["--role", "Master", "--repo", "public"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines()[0], "profile=lite role=Master repo=public")

    def test_explicit_profile_overrides_matrix_with_warning(self) -> None:
        rc, out = self._run(
            ["--profile", "lite", "--cognitive-tier", "brain", "--role", "Master", "--repo", "public", "--json"]
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["profile"], "lite")
        self.assertEqual(data["profile_source"], "explicit")
        self.assertEqual(len(data["routing_warnings"]), 1)

    def test_private_never_selects_public_only_any_profile_role(self) -> None:
        installed = probe.extract_installed_agents(MOCK_INSTALLED)
        accounts = probe.extract_accounts_map(make_accounts_payload(claude_ok=False))
        plan_states = probe.evaluate_plans(self.models_cfg, installed, accounts, {})
        plans = self.models_cfg["plans"]
        for profile_name, profile in self.models_cfg["profiles"].items():
            for role in (profile.get("routing") or {}):
                candidates, _ = probe.resolve_candidates(
                    self.models_cfg, plan_states, profile_name, role, "private", active_cooldowns={}
                )
                for c in candidates:
                    self.assertEqual(plans[c["plan"]]["allowed_repos"], "all", f"{profile_name}/{role}")

    def test_brain_fails_closed_without_frontier_quota(self) -> None:
        accounts = make_accounts_payload(claude_ok=False, gemini_5h=99, tp_5h=99)
        rc, out = self._run(
            ["--cognitive-tier", "brain", "--role", "Conductor", "--repo", "public", "--json"], accounts=accounts
        )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["candidates"], [])
        self.assertFalse(any(c["plan"] == "OpenCode Go" for c in data["candidates"]))

    def test_invalid_inputs_exit_2(self) -> None:
        with redirect_stderr(io.StringIO()):
            rc, _ = self._run(["--task-nature", "nonsense", "--repo", "public"])
            self.assertEqual(rc, 2)
            rc, _ = self._run(["--cognitive-tier", "brain", "--repo", "public"])
            self.assertEqual(rc, 2)

    def test_policy_integrity(self) -> None:
        profiles = self.models_cfg["profiles"]
        for tier_map in (self.models_cfg.get("profile_matrix") or {}).values():
            for profile_name in tier_map.values():
                self.assertIn(profile_name, profiles)
        for nature, cfg in (self.models_cfg.get("task_natures") or {}).items():
            role = cfg["role"]
            for profile_name, profile in profiles.items():
                routing = profile.get("routing") or {}
                probe.resolve_role_name(self.models_cfg, routing, role)
        self.assertNotIn("lite", profiles["brain"]["allowed_tiers"])


if __name__ == "__main__":
    unittest.main()
