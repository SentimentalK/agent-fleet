"""Unit tests for tools/probe.py."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import time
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
    opencode_status: str = "ok",
    opencode_error: str | None = None,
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
                    "status": opencode_status,
                    "error": opencode_error,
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


class HydrogenPolicyTests(unittest.TestCase):
    HANDS_ROLES = ("coding", "review", "autonomous", "gathering")

    def setUp(self) -> None:
        self.models_cfg = probe.load_yaml(REPO_ROOT / "policy" / "models.yaml")

    def _plan_states(self, accounts: dict) -> dict:
        installed = probe.extract_installed_agents(MOCK_INSTALLED)
        accounts_map = probe.extract_accounts_map(accounts)
        return probe.evaluate_plans(self.models_cfg, installed, accounts_map, {})

    def _assert_hydrogen_hands(self, plan_states: dict, repo_vis: str) -> None:
        for role in self.HANDS_ROLES:
            candidates, _ = probe.resolve_candidates(
                self.models_cfg, plan_states, "pro", role, repo_vis, active_cooldowns={}
            )
            self.assertTrue(candidates, f"{repo_vis}/{role}")
            self.assertEqual((candidates[0]["plan"], candidates[0]["model"]), ("Antigravity", "gemini-4-hydrogen"), f"{repo_vis}/{role}")
            models = [c["model"] for c in candidates]
            self.assertNotIn("gemini-4-neon", models, f"{repo_vis}/{role}")
            self.assertLess(models.index("gemini-4-hydrogen"), models.index("gemini-4-carbon"), f"{repo_vis}/{role}")
            if "claude-sonnet-5-5" in models:
                self.assertLess(models.index("gemini-4-hydrogen"), models.index("claude-sonnet-5-5"), f"{repo_vis}/{role}")

    def test_pro_hands_roles_use_hydrogen_on_private_repo(self) -> None:
        plan_states = self._plan_states(make_accounts_payload(claude_ok=False))
        self._assert_hydrogen_hands(plan_states, "private")

    def test_pro_hands_roles_use_hydrogen_when_opencode_go_503(self) -> None:
        accounts = make_accounts_payload(
            claude_ok=False,
            opencode_status="error",
            opencode_error="HTTP 503 Service Unavailable",
        )
        plan_states = self._plan_states(accounts)
        self.assertFalse(plan_states["OpenCode Go"]["available"])
        self._assert_hydrogen_hands(plan_states, "public")

    def test_frontier_roles_keep_neon_and_no_hydrogen(self) -> None:
        plan_states = self._plan_states(make_accounts_payload(claude_ok=False))
        cases = [
            ("brain", "coding"),
            ("brain", "Conductor"),
            ("brain", "research"),
            ("brain", "design"),
            ("pro", "Conductor"),
            ("pro", "research"),
            ("pro", "design"),
        ]
        for profile, role in cases:
            candidates, _ = probe.resolve_candidates(
                self.models_cfg, plan_states, profile, role, "private", active_cooldowns={}
            )
            self.assertTrue(candidates, f"{profile}/{role}")
            self.assertIn(
                (candidates[0]["plan"], candidates[0]["model"]),
                (("Antigravity", "claude-opus-5-5"), ("Antigravity", "gemini-4-neon")),
                f"{profile}/{role}",
            )
            models = [c["model"] for c in candidates]
            self.assertIn("gemini-4-neon", models, f"{profile}/{role}")
            self.assertNotIn("gemini-4-hydrogen", models, f"{profile}/{role}")
        brain_coding, _ = probe.resolve_candidates(
            self.models_cfg, plan_states, "brain", "coding", "private", active_cooldowns={}
        )
        self.assertEqual((brain_coding[0]["plan"], brain_coding[0]["model"]), ("Antigravity", "gemini-4-neon"))

    def test_cli_transient_outage_warns_wait_and_retry_json_and_text(self) -> None:
        accounts = make_accounts_payload(
            claude_ok=False,
            opencode_status="error",
            opencode_error="HTTP 503 Service Unavailable",
        )
        for argv, as_json in (
            (["--profile", "lite", "--task-nature", "implement", "--repo", "public", "--json"], True),
            (["--profile", "lite", "--task-nature", "implement", "--repo", "public"], False),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                buf = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                    mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                    mock.patch.object(
                        probe,
                        "run_orca_json",
                        side_effect=[(MOCK_INSTALLED, None), (accounts, None)],
                    ),
                    redirect_stdout(buf),
                ):
                    rc = probe.main(argv)
            self.assertEqual(rc, 1)
            out = buf.getvalue()
            if as_json:
                data = json.loads(out)
                self.assertEqual(data["candidates"], [])
                warnings = " ".join(data["routing_warnings"])
            else:
                warnings = out
                self.assertIn("note:", out)
            for needle in ("503", "wait-and-retry", "gemini-4-hydrogen", "gemini-4-neon"):
                self.assertIn(needle, warnings)

    def test_models_policy_constraints_include_outage_and_hydrogen_rules(self) -> None:
        constraints = " ".join(self.models_cfg.get("constraints") or [])
        self.assertIn("503", constraints)
        self.assertIn("wait-and-retry", constraints)
        self.assertIn("gemini-4-hydrogen", constraints)
        self.assertIn("gemini-4-neon", constraints)


class WeeklyReserveTests(unittest.TestCase):
    NOW_MS = 1_800_000_000_000
    HOUR_MS = 3_600_000

    def setUp(self) -> None:
        self.models_cfg = probe.load_yaml(REPO_ROOT / "policy" / "models.yaml")

    def _ag_rate_limits(self, **overrides):
        resets = self.NOW_MS + 96 * self.HOUR_MS
        rate_limits = {
            "claude": {
                "provider": "claude",
                "status": "error",
                "error": "Sign in again to use this account.",
                "session": None,
                "weekly": None,
            },
            "opencodeGo": {
                "provider": "opencode-go",
                "status": "ok",
                "session": {"usedPercent": 0, "windowMinutes": 300, "resetsAt": self.NOW_MS + self.HOUR_MS},
                "weekly": {"usedPercent": 14, "windowMinutes": 10080, "resetsAt": resets},
                "monthly": {"usedPercent": 8, "windowMinutes": 43200, "resetsAt": self.NOW_MS + 30 * self.HOUR_MS},
            },
            "antigravity": {
                "provider": "antigravity",
                "status": "ok",
                "session": {"usedPercent": 10, "windowMinutes": 300, "resetsAt": self.NOW_MS + self.HOUR_MS},
                "weekly": {"usedPercent": 82, "windowMinutes": 10080, "resetsAt": resets},
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "group": "Gemini Models",
                        "windowName": "weekly",
                        "usedPercent": 82,
                        "windowMinutes": 10080,
                        "resetsAt": resets,
                    },
                    {
                        "id": "gemini-5h",
                        "group": "Gemini Models",
                        "windowName": "session",
                        "usedPercent": 10,
                        "windowMinutes": 300,
                        "resetsAt": self.NOW_MS + self.HOUR_MS,
                    },
                    {
                        "id": "3p-weekly",
                        "group": "Claude and GPT models",
                        "windowName": "weekly",
                        "usedPercent": 0,
                        "windowMinutes": 10080,
                        "resetsAt": resets,
                    },
                    {
                        "id": "3p-5h",
                        "group": "Claude and GPT models",
                        "windowName": "session",
                        "usedPercent": 0,
                        "windowMinutes": 300,
                        "resetsAt": self.NOW_MS + self.HOUR_MS,
                    },
                ],
            },
        }
        for plan_key, bucket_id, value in overrides.get("buckets", []):
            for bucket in rate_limits[plan_key]["buckets"]:
                if bucket["id"] == bucket_id:
                    bucket["usedPercent"] = value
        if "weekly_resets" in overrides:
            rate_limits["antigravity"]["weekly"]["resetsAt"] = overrides["weekly_resets"]
        if "gemini_weekly_resets" in overrides:
            for bucket in rate_limits["antigravity"]["buckets"]:
                if bucket["id"] == "gemini-weekly":
                    if overrides["gemini_weekly_resets"] is None:
                        bucket.pop("resetsAt", None)
                    else:
                        bucket["resetsAt"] = overrides["gemini_weekly_resets"]
        if "tp_weekly_resets" in overrides:
            for bucket in rate_limits["antigravity"]["buckets"]:
                if bucket["id"] == "3p-weekly":
                    bucket["resetsAt"] = overrides["tp_weekly_resets"]
        if "gemini_weekly_pct" in overrides:
            for bucket in rate_limits["antigravity"]["buckets"]:
                if bucket["id"] == "gemini-weekly":
                    bucket["usedPercent"] = overrides["gemini_weekly_pct"]
        if "tp_weekly_pct" in overrides:
            for bucket in rate_limits["antigravity"]["buckets"]:
                if bucket["id"] == "3p-weekly":
                    bucket["usedPercent"] = overrides["tp_weekly_pct"]
        return rate_limits

    def _payload(self, rate_limits):
        return {"ok": True, "result": {"rateLimits": rate_limits}}

    def _run_cli(self, argv, rate_limits):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                mock.patch.object(
                    probe,
                    "run_orca_json",
                    side_effect=[(MOCK_INSTALLED, None), (self._payload(rate_limits), None)],
                ),
                redirect_stdout(buf),
            ):
                rc = probe.main(argv)
        return rc, buf.getvalue()

    def test_usage_windows_preserves_resets_at_and_window_minutes(self) -> None:
        rate_limits = self._ag_rate_limits()
        states = probe.evaluate_plans(
            self.models_cfg,
            {"omp", "antigravity"},
            rate_limits,
            {},
            now_ms=self.NOW_MS,
        )
        opencode = states["OpenCode Go"]
        self.assertEqual(opencode["usage"], {"session": 0.0, "weekly": 14.0, "monthly": 8.0})
        self.assertEqual(opencode["usage_windows"]["session"]["windowMinutes"], 300)
        self.assertEqual(opencode["usage_windows"]["session"]["resetsAt"], self.NOW_MS + self.HOUR_MS)
        self.assertEqual(opencode["usage_windows"]["weekly"]["usedPercent"], 14.0)
        self.assertEqual(opencode["usage_windows"]["weekly"]["resetsAt"], self.NOW_MS + 96 * self.HOUR_MS)
        ag = states["Antigravity"]
        self.assertEqual(ag["usage_windows"]["weekly"]["windowMinutes"], 10080)
        self.assertEqual(ag["usage_windows"]["weekly"]["resetsAt"], self.NOW_MS + 96 * self.HOUR_MS)

    def test_reserve_buffer_blocks_82_percent_when_reset_over_24h_away(self) -> None:
        rate_limits = self._ag_rate_limits(gemini_weekly_pct=82)
        states = probe.evaluate_plans(
            self.models_cfg,
            {"antigravity", "omp"},
            rate_limits,
            {},
            now_ms=self.NOW_MS,
        )
        gemini = states["Antigravity"]["bucket_groups"]["gemini"]
        self.assertTrue(gemini["exhausted"])
        self.assertTrue(gemini["reserve_held"])
        self.assertEqual(gemini["reserve_buffer"]["effective_threshold"], 80)
        self.assertEqual(gemini["reserve_buffer"]["buffer_percent"], 20)
        self.assertAlmostEqual(gemini["reserve_buffer"]["hours_to_reset"], 96.0, places=1)

        candidates, skipped = probe.resolve_candidates(
            self.models_cfg, states, "pro", "Master", "private", active_cooldowns={}
        )
        self.assertNotIn("gemini-4-neon", [c["model"] for c in candidates])
        gemini_skips = [s["reason"] for s in skipped if "gemini-4-neon" in s["entry"]]
        self.assertTrue(gemini_skips)
        self.assertIn("bucket 'gemini' held by weekly reserve buffer", gemini_skips[0])
        self.assertIn("82.0% >= 80%", gemini_skips[0])
        self.assertIn("> 24h until reset", gemini_skips[0])

    def test_reserve_buffer_allows_75_percent_when_reset_over_24h_away(self) -> None:
        rate_limits = self._ag_rate_limits(gemini_weekly_pct=75)
        states = probe.evaluate_plans(
            self.models_cfg,
            {"antigravity", "omp"},
            rate_limits,
            {},
            now_ms=self.NOW_MS,
        )
        gemini = states["Antigravity"]["bucket_groups"]["gemini"]
        self.assertFalse(gemini["exhausted"])
        self.assertFalse(gemini["reserve_held"])
        candidates, _ = probe.resolve_candidates(
            self.models_cfg, states, "pro", "Master", "private", active_cooldowns={}
        )
        self.assertIn("gemini-4-neon", [c["model"] for c in candidates])

    def test_reserve_buffer_releases_within_24h_of_reset(self) -> None:
        resets = self.NOW_MS + 12 * self.HOUR_MS
        rate_limits = self._ag_rate_limits(gemini_weekly_pct=88, gemini_weekly_resets=resets)
        decision = probe.evaluate_weekly_reserve(
            self.models_cfg,
            "pro",
            "gemini-weekly",
            {"usedPercent": 88, "windowMinutes": 10080, "resetsAt": resets},
            95,
            now_ms=self.NOW_MS,
        )
        self.assertFalse(decision["active"])
        self.assertEqual(decision["effective_threshold"], 95)
        self.assertAlmostEqual(decision["hours_to_reset"], 12.0, places=1)

        states = probe.evaluate_plans(
            self.models_cfg,
            {"antigravity", "omp"},
            rate_limits,
            {},
            now_ms=self.NOW_MS,
        )
        gemini = states["Antigravity"]["bucket_groups"]["gemini"]
        self.assertFalse(gemini["exhausted"])
        self.assertFalse(gemini["reserve_held"])
        candidates, _ = probe.resolve_candidates(
            self.models_cfg, states, "pro", "Master", "private", active_cooldowns={}
        )
        self.assertIn("gemini-4-neon", [c["model"] for c in candidates])

    def test_reserve_buffer_missing_resets_at_falls_back_to_base_threshold(self) -> None:
        rate_limits = self._ag_rate_limits(gemini_weekly_pct=88, gemini_weekly_resets=None)
        states = probe.evaluate_plans(
            self.models_cfg,
            {"antigravity", "omp"},
            rate_limits,
            {},
            now_ms=self.NOW_MS,
        )
        gemini = states["Antigravity"]["bucket_groups"]["gemini"]
        self.assertFalse(gemini["exhausted"])
        self.assertFalse(gemini["reserve_held"])

        decision = probe.evaluate_weekly_reserve(
            self.models_cfg,
            "pro",
            "gemini-weekly",
            {"usedPercent": 88, "windowMinutes": 10080},
            95,
            now_ms=self.NOW_MS,
        )
        self.assertEqual(
            decision,
            {"active": False, "effective_threshold": 95, "buffer_percent": 20, "hours_to_reset": None},
        )

        rate_limits_exhausted = self._ag_rate_limits(gemini_weekly_pct=96, gemini_weekly_resets=None)
        states_exhausted = probe.evaluate_plans(
            self.models_cfg,
            {"antigravity", "omp"},
            rate_limits_exhausted,
            {},
            now_ms=self.NOW_MS,
        )
        gemini_exhausted = states_exhausted["Antigravity"]["bucket_groups"]["gemini"]
        self.assertTrue(gemini_exhausted["exhausted"])
        self.assertFalse(gemini_exhausted["reserve_held"])

    def test_monthly_window_never_uses_weekly_reserve_buffer(self) -> None:
        resets = self.NOW_MS + 20 * 24 * self.HOUR_MS
        rate_limits = {
            "claude": {
                "provider": "claude",
                "status": "ok",
                "session": {
                    "usedPercent": 10,
                    "windowMinutes": 300,
                    "resetsAt": self.NOW_MS + self.HOUR_MS,
                },
                "weekly": {
                    "usedPercent": 20,
                    "windowMinutes": 10080,
                    "resetsAt": self.NOW_MS + 96 * self.HOUR_MS,
                },
                "monthly": {
                    "usedPercent": 85.0,
                    "windowMinutes": 43200,
                    "resetsAt": resets,
                },
            }
        }
        states = probe.evaluate_plans(
            self.models_cfg,
            {"claude"},
            rate_limits,
            {},
            now_ms=self.NOW_MS,
        )
        plan = states["Claude"]
        self.assertEqual(plan["account_status"], "ok")
        self.assertFalse(plan["reserve_held"])
        decision = probe.evaluate_weekly_reserve(
            self.models_cfg,
            "pro",
            "monthly",
            {"usedPercent": 85.0, "windowMinutes": 43200, "resetsAt": resets},
            95,
            now_ms=self.NOW_MS,
        )
        self.assertFalse(decision["active"])
        self.assertEqual(decision["effective_threshold"], 95)

    def test_normal_exhaustion_dominates_reserve_held_bucket_in_same_group(self) -> None:
        rate_limits = self._ag_rate_limits(gemini_weekly_pct=82, tp_weekly_pct=82)
        for bucket in rate_limits["antigravity"]["buckets"]:
            if bucket["id"] == "gemini-5h":
                bucket["usedPercent"] = 98
        states = probe.evaluate_plans(
            self.models_cfg,
            {"antigravity", "omp"},
            rate_limits,
            {},
            now_ms=self.NOW_MS,
        )
        gemini = states["Antigravity"]["bucket_groups"]["gemini"]
        self.assertTrue(gemini["exhausted"])
        self.assertFalse(gemini["reserve_held"])
        self.assertNotIn("reserve_buffer", gemini)
        self.assertEqual(states["Antigravity"]["account_status"], "exhausted")
        self.assertFalse(states["Antigravity"]["reserve_held"])
        reasons = "; ".join(states["Antigravity"]["reasons"])
        self.assertIn("all buckets exhausted", reasons)
        self.assertNotIn("held by weekly reserve buffer", reasons)

    def test_brain_profile_returns_zero_candidates_when_all_pro_weekly_buckets_held(self) -> None:
        rate_limits = self._ag_rate_limits(gemini_weekly_pct=85, tp_weekly_pct=85)
        states = probe.evaluate_plans(
            self.models_cfg,
            {"antigravity", "omp"},
            rate_limits,
            {},
            now_ms=self.NOW_MS,
        )
        self.assertFalse(states["Antigravity"]["available"])
        self.assertEqual(states["Antigravity"]["account_status"], "exhausted")
        candidates, skipped = probe.resolve_candidates(
            self.models_cfg, states, "brain", "Conductor", "public", active_cooldowns={}
        )
        self.assertEqual(candidates, [])
        self.assertFalse(any(c["plan"] == "OpenCode Go" for c in candidates))
        self.assertTrue(any("held by weekly reserve buffer" in s["reason"] or "weekly reserve buffer" in s["reason"] for s in skipped))

        # CLI fails closed with exit 1, never degrading brain to lite.
        resets = int(time.time() * 1000) + 96 * self.HOUR_MS
        live_rate_limits = self._ag_rate_limits(
            gemini_weekly_pct=85,
            tp_weekly_pct=85,
            gemini_weekly_resets=resets,
            tp_weekly_resets=resets,
        )
        rc, out = self._run_cli(
            ["--cognitive-tier", "brain", "--role", "Conductor", "--repo", "public", "--json"],
            live_rate_limits,
        )
        self.assertEqual(rc, 1)
        data = json.loads(out)
        self.assertEqual(data["profile"], "brain")
        self.assertEqual(data["candidates"], [])
        self.assertFalse(any(c["plan"] == "OpenCode Go" for c in data["candidates"]))

    def test_ignore_reserve_and_explicit_threshold_bypass_reserve_buffer(self) -> None:
        resets = int(time.time() * 1000) + 96 * self.HOUR_MS
        rate_limits = self._ag_rate_limits(gemini_weekly_pct=82, gemini_weekly_resets=resets)
        rc, out = self._run_cli(
            ["--profile", "pro", "--role", "Master", "--repo", "private", "--ignore-reserve", "--json"],
            rate_limits,
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIn("gemini-4-neon", [c["model"] for c in data["candidates"]])

        rc2, out2 = self._run_cli(
            ["--profile", "pro", "--role", "Master", "--repo", "private", "--threshold", "95", "--json"],
            rate_limits,
        )
        self.assertEqual(rc2, 0)
        data2 = json.loads(out2)
        self.assertIn("gemini-4-neon", [c["model"] for c in data2["candidates"]])

        without_bypass, out3 = self._run_cli(
            ["--profile", "pro", "--role", "Master", "--repo", "private", "--json"],
            rate_limits,
        )
        self.assertEqual(without_bypass, 0)
        data3 = json.loads(out3)
        self.assertNotIn("gemini-4-neon", [c["model"] for c in data3["candidates"]])


class LatestModelResolutionTests(unittest.TestCase):
    BASE = "opencode-go/deepseek-v4.1-flash"

    def setUp(self) -> None:
        probe.clear_model_catalog_cache()
        self.models_cfg = probe.load_yaml(REPO_ROOT / "policy" / "models.yaml")
        installed = probe.extract_installed_agents(MOCK_INSTALLED)
        accounts = probe.extract_accounts_map(make_accounts_payload(claude_ok=False))
        self.plan_states = probe.evaluate_plans(self.models_cfg, installed, accounts, {})

    def tearDown(self) -> None:
        probe.clear_model_catalog_cache()

    def _public_candidates(self, catalog: dict):
        candidates, _ = probe.resolve_candidates(
            self.models_cfg,
            self.plan_states,
            "lite",
            "coding",
            "public",
            active_cooldowns={},
            model_catalog_lookup=lambda agent: catalog,
        )
        return candidates

    def test_undated_rolling_alias_keeps_live_display_name(self) -> None:
        candidates = self._public_candidates({self.BASE: "DeepSeek V4.1 Flash 1214"})
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["model"], self.BASE)
        self.assertEqual(candidate["model_display_name"], "DeepSeek V4.1 Flash 1214")
        self.assertNotIn("resolved_from", candidate)
        self.assertEqual(
            candidate["args"], f"--agent omp --model {self.BASE} --effort high"
        )

    def test_newer_dated_sibling_upgrades_rolling_alias(self) -> None:
        catalog = {
            self.BASE: "DeepSeek V4.1 Flash 1017",
            f"{self.BASE}-1214": "DeepSeek V4.1 Flash 1214",
        }
        candidate = self._public_candidates(catalog)[0]
        self.assertEqual(candidate["model"], f"{self.BASE}-1214")
        self.assertEqual(candidate["model_display_name"], "DeepSeek V4.1 Flash 1214")
        self.assertEqual(candidate["resolved_from"], self.BASE)
        self.assertIn(f"--model {self.BASE}-1214", candidate["args"])

    def test_colon_dated_sibling_also_upgrades(self) -> None:
        catalog = {
            self.BASE: "DeepSeek V4.1 Flash 1017",
            f"{self.BASE}:20261214": "DeepSeek V4.1 Flash 1214",
        }
        candidate = self._public_candidates(catalog)[0]
        self.assertEqual(candidate["model"], f"{self.BASE}:20261214")
        self.assertEqual(candidate["resolved_from"], self.BASE)

    def test_older_or_equal_dated_sibling_keeps_rolling_alias(self) -> None:
        catalog = {
            self.BASE: "DeepSeek V4.1 Flash 1214",
            f"{self.BASE}-1017": "DeepSeek V4.1 Flash 1017",
            f"{self.BASE}-1214": "DeepSeek V4.1 Flash 1214",
        }
        candidate = self._public_candidates(catalog)[0]
        self.assertEqual(candidate["model"], self.BASE)
        self.assertEqual(candidate["model_display_name"], "DeepSeek V4.1 Flash 1214")
        self.assertNotIn("resolved_from", candidate)

    def test_unrelated_suffixes_are_strictly_ignored(self) -> None:
        catalog = {self.BASE: "DeepSeek V4.1 Flash 1017"}
        for suffix in (
            "-fast",
            "-free",
            "-vision-exp",
            "-thinking",
            "-uncensored",
            "-abliterated",
            "-free-1214",
            "-thinking-9999",
        ):
            catalog[self.BASE + suffix] = f"DeepSeek V4.1 Flash {suffix}"
        candidate = self._public_candidates(catalog)[0]
        self.assertEqual(candidate["model"], self.BASE)
        self.assertEqual(candidate["model_display_name"], "DeepSeek V4.1 Flash 1017")
        self.assertNotIn("resolved_from", candidate)

    def test_graceful_fallback_when_catalog_fails_or_times_out(self) -> None:
        with mock.patch.object(
            probe, "run_orca_json", return_value=(None, "timeout after 1.5s")
        ):
            catalog = probe.model_catalog_for_agent("omp", orca_cmd="orca-ide")
        self.assertEqual(catalog, {})
        self.assertEqual(probe.resolve_latest_model(self.BASE, catalog), (self.BASE, None, None))

        probe.clear_model_catalog_cache()
        with mock.patch.object(
            probe, "run_orca_json", side_effect=TimeoutError("timed out")
        ):
            catalog = probe.model_catalog_for_agent("omp", orca_cmd="orca-ide")
        self.assertEqual(catalog, {})
        self.assertEqual(probe.resolve_latest_model(self.BASE, catalog), (self.BASE, None, None))

        probe.clear_model_catalog_cache()
        with mock.patch.object(probe, "run_orca_json") as mocked:
            catalog = probe.model_catalog_for_agent("omp", orca_cmd="")
        self.assertEqual(catalog, {})
        mocked.assert_not_called()
        self.assertEqual(probe.resolve_latest_model(self.BASE, catalog), (self.BASE, None, None))

    def test_catalog_answered_once_per_agent(self) -> None:
        payload = {
            "ok": True,
            "result": {
                "models": [{"id": self.BASE, "label": "DeepSeek V4.1 Flash 1214"}]
            },
        }
        with mock.patch.object(
            probe, "run_orca_json", return_value=(payload, None)
        ) as mocked:
            first = probe.model_catalog_for_agent("omp", orca_cmd="orca-ide")
            second = probe.model_catalog_for_agent("omp", orca_cmd="orca-ide")
        self.assertEqual(first, second)
        self.assertEqual(first, {self.BASE: "DeepSeek V4.1 Flash 1214"})
        mocked.assert_called_once()
        args, kwargs = mocked.call_args
        self.assertEqual(args[:4], ("orca-ide", "agent", "models", "--agent"))
        self.assertEqual(args[4], "omp")
        self.assertEqual(kwargs.get("timeout"), probe.MODEL_CATALOG_TIMEOUT)

    def _run_cli(self, argv, catalog_payload):
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
                mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
                mock.patch.object(
                    probe,
                    "run_orca_json",
                    side_effect=[
                        (MOCK_INSTALLED, None),
                        (make_accounts_payload(claude_ok=False), None),
                        (catalog_payload, None),
                    ],
                ),
                redirect_stdout(buf),
            ):
                rc = probe.main(argv)
        return rc, buf.getvalue()

    def test_cli_json_and_text_surface_display_name_and_upgrade(self) -> None:
        catalog_payload = {
            "ok": True,
            "result": {
                "models": [
                    {"id": self.BASE, "label": "DeepSeek V4.1 Flash 1017"},
                    {"id": f"{self.BASE}-1214", "label": "DeepSeek V4.1 Flash 1214"},
                ]
            },
        }
        rc, out = self._run_cli(
            ["--profile", "lite", "--role", "Master", "--repo", "public", "--json"],
            catalog_payload,
        )
        self.assertEqual(rc, 0)
        candidate = json.loads(out)["candidates"][0]
        self.assertEqual(candidate["model"], f"{self.BASE}-1214")
        self.assertEqual(candidate["model_display_name"], "DeepSeek V4.1 Flash 1214")
        self.assertEqual(candidate["resolved_from"], self.BASE)

        probe.clear_model_catalog_cache()
        rc_text, out_text = self._run_cli(
            ["--profile", "lite", "--role", "Master", "--repo", "public"], catalog_payload
        )
        self.assertEqual(rc_text, 0)
        self.assertIn('label="DeepSeek V4.1 Flash 1214"', out_text)


if __name__ == "__main__":
    unittest.main()
