"""Confidentiality-aware fail-closed repo visibility gate tests."""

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

import probe  # noqa: E402

MOCK_INSTALLED = {
    "ok": True,
    "result": {"agents": [{"id": "claude"}, {"id": "omp"}, {"id": "antigravity"}, {"id": "cursor"}]},
}

MOCK_ACCOUNTS = {
    "ok": True,
    "result": {
        "rateLimits": {
            "claude": {"provider": "claude", "status": "error", "error": "Sign in again.", "session": None},
            "opencodeGo": {
                "provider": "opencode-go",
                "status": "ok",
                "session": {"usedPercent": 0},
                "weekly": {"usedPercent": 14},
            },
            "antigravity": {
                "provider": "antigravity",
                "status": "ok",
                "session": {"usedPercent": 10},
                "weekly": {"usedPercent": 34},
                "buckets": [
                    {"id": "gemini-weekly", "group": "Gemini Models", "usedPercent": 34},
                    {"id": "gemini-5h", "group": "Gemini Models", "usedPercent": 10},
                    {"id": "3p-weekly", "group": "Claude and GPT models", "usedPercent": 0},
                    {"id": "3p-5h", "group": "Claude and GPT models", "usedPercent": 0},
                ],
            },
        }
    },
}

EXEMPTION_YAML = """
repos:
  "owner/example-game-tool":
    visibility: private
    allow_public_models: true
    reason: "Non-confidential game tool explicitly exempted by owner"
"""

CONFIDENTIAL_YAML = """
repos:
  "owner/private-paper":
    visibility: private
    confidential: true
    allow_public_models: false
    reason: "Personal paper; strictly confidential"
"""

ALLOW_FALSE_YAML = """
repos:
  "owner/private-paper":
    visibility: private
    allow_public_models: false
    reason: "Blocked by explicit allow_public_models: false"
"""

PATTERN_YAML = """
confidential_patterns:
  - "*lifeos*"
"""

MOCK_COMPUTE = {
    "local": {"host": "testhost", "status": "ok", "detail": ""},
    "instabox": {"status": "missing", "detail": "instabox CLI not found"},
    "modal": {"status": "missing", "detail": "modal CLI not found"},
    "host_telemetry": {"status": "ok", "detail": ""},
    "infisical": {"status": "ok", "detail": ""},
    "gh": {"status": "ok", "detail": ""},
}


def run_probe(argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        tempfile.TemporaryDirectory() as state_dir,
        mock.patch.dict(os.environ, {"FLEET_STATE_DIR": state_dir}),
        mock.patch.object(probe, "resolve_orca", return_value="orca-ide"),
        mock.patch.object(
            probe,
            "run_orca_json",
            side_effect=[(MOCK_INSTALLED, None), (MOCK_ACCOUNTS, None)],
        ),
        mock.patch.object(probe, "probe_compute_and_auth", return_value=MOCK_COMPUTE),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        rc = probe.main(argv)
    return rc, stdout.getvalue(), stderr.getvalue()


class VisibilityGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo_path = Path(self.tmp.name) / "checkout"
        self.repo_path.mkdir()

    def test_confidential_repo_blocks_deepseek(self) -> None:
        for yaml_text in (CONFIDENTIAL_YAML, ALLOW_FALSE_YAML):
            registry = Path(self.tmp.name) / "repos.local.yaml"
            registry.write_text(yaml_text, encoding="utf-8")
            with (
                mock.patch.object(probe, "git_origin_slug", return_value=("owner/private-paper", "")),
                mock.patch.object(probe, "lookup_gh_visibility", side_effect=AssertionError("registry visibility must not need gh")),
            ):
                rc, out, _ = run_probe(
                    [
                        "--repo-path",
                        str(self.repo_path),
                        "--repos-policy",
                        str(registry),
                        "--cognitive-tier",
                        "hands",
                        "--task-nature",
                        "implement",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            data = json.loads(out)
            self.assertEqual(data["repo"], "private")
            self.assertEqual(data["repo_visibility"], "private")
            self.assertEqual(data["visibility_source"], "confidential_blocked")
            self.assertEqual(data["profile"], "pro")
            self.assertFalse(any(c["plan"] == "OpenCode Go" for c in data["candidates"]))
            skipped = {s["entry"]: s["reason"] for s in data["skipped"]}
            self.assertIn("OpenCode Go / opencode-go/deepseek-v4.1-flash", skipped)
            self.assertIn("private repo", skipped["OpenCode Go / opencode-go/deepseek-v4.1-flash"])

    def test_lifeos_confidential_entry_blocks_deepseek(self) -> None:
        registry = Path(self.tmp.name) / "repos.local.yaml"
        registry.write_text(
            "repos:\n"
            "  \"owner/LifeOS\":\n"
            "    visibility: private\n"
            "    confidential: true\n"
            "    allow_public_models: false\n"
            "    reason: \"Personal memory / privacy repo\"\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/LifeOS", "")),
            mock.patch.object(probe, "lookup_gh_visibility", side_effect=AssertionError("registry visibility must not need gh")),
        ):
            rc, out, _ = run_probe(
                [
                    "--repo-path",
                    str(self.repo_path),
                    "--repos-policy",
                    str(registry),
                    "--cognitive-tier",
                    "hands",
                    "--task-nature",
                    "implement",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "private")
        self.assertEqual(data["repo_visibility"], "private")
        self.assertEqual(data["visibility_source"], "confidential_blocked")
        self.assertEqual(data["profile"], "pro")
        self.assertFalse(any(c["plan"] == "OpenCode Go" for c in data["candidates"]))
        self.assertTrue(any(c["plan"] == "Antigravity" for c in data["candidates"]))

    def test_confidential_pattern_blocks_deepseek(self) -> None:
        registry = Path(self.tmp.name) / "repos.local.yaml"
        registry.write_text(PATTERN_YAML, encoding="utf-8")
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/LifeOS", "")),
            mock.patch.object(probe, "lookup_gh_visibility", return_value=(True, "gh visibility=private")),
        ):
            rc, out, _ = run_probe(
                [
                    "--repo-path",
                    str(self.repo_path),
                    "--repos-policy",
                    str(registry),
                    "--cognitive-tier",
                    "hands",
                    "--task-nature",
                    "implement",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "private")
        self.assertEqual(data["visibility_source"], "confidential_blocked")
        self.assertFalse(any(c["plan"] == "OpenCode Go" for c in data["candidates"]))
        self.assertIn("matched confidential pattern", data["visibility_detail"])

    def test_ordinary_private_repo_defaults_allow_deepseek_for_hands(self) -> None:
        registry = Path(self.tmp.name) / "repos.local.yaml"
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/private-tool", "")),
            mock.patch.object(probe, "lookup_gh_visibility", return_value=(True, "gh visibility=private")),
        ):
            rc, out, _ = run_probe(
                [
                    "--repo-path",
                    str(self.repo_path),
                    "--repos-policy",
                    str(registry),
                    "--cognitive-tier",
                    "hands",
                    "--task-nature",
                    "implement",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "public")
        self.assertEqual(data["repo_visibility"], "private")
        self.assertEqual(data["visibility_source"], "default_allow")
        self.assertEqual(data["profile"], "lite")
        self.assertEqual(data["candidates"][0]["plan"], "OpenCode Go")
        self.assertEqual(data["candidates"][0]["model"], "opencode-go/deepseek-v4.1-flash")

    def test_ordinary_private_brain_still_routes_to_brain(self) -> None:
        registry = Path(self.tmp.name) / "repos.local.yaml"
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/private-tool", "")),
            mock.patch.object(probe, "lookup_gh_visibility", return_value=(True, "gh visibility=private")),
        ):
            rc, out, _ = run_probe(
                [
                    "--repo-path",
                    str(self.repo_path),
                    "--repos-policy",
                    str(registry),
                    "--cognitive-tier",
                    "brain",
                    "--role",
                    "Master",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["visibility_source"], "default_allow")
        self.assertEqual(data["profile"], "brain")
        self.assertFalse(any(c["plan"] == "OpenCode Go" for c in data["candidates"]))

    def test_owner_exemption_unlocks_public_models_but_keeps_private_visibility(self) -> None:
        registry = Path(self.tmp.name) / "repos.local.yaml"
        registry.write_text(EXEMPTION_YAML, encoding="utf-8")
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/example-game-tool", "")),
            mock.patch.object(probe, "lookup_gh_visibility", side_effect=AssertionError("exemption must not need gh")),
        ):
            rc, out, _ = run_probe(
                [
                    "--repo-path",
                    str(self.repo_path),
                    "--repos-policy",
                    str(registry),
                    "--role",
                    "Master",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "public")
        self.assertEqual(data["repo_visibility"], "private")
        self.assertEqual(data["visibility_source"], "local_exemption")
        self.assertEqual(data["profile"], "lite")
        self.assertEqual(data["candidates"][0]["plan"], "OpenCode Go")
        self.assertEqual(data["candidates"][0]["model"], "opencode-go/deepseek-v4.1-flash")

    def test_explicit_public_conflicts_with_private_repo_path(self) -> None:
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/confidential-paper", "")),
            mock.patch.object(probe, "lookup_gh_visibility", return_value=(True, "gh visibility=private")),
        ):
            rc, out, err = run_probe(
                ["--repo", "public", "--repo-path", str(self.repo_path), "--role", "Master", "--json"]
            )
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("--repo public", err)
        self.assertIn("private", err)
        self.assertIn("gh_verified", err)

    def test_unverified_ordinary_repo_reports_private_default_allow(self) -> None:
        # Missing GitHub origin remote: visibility stays private, ordinary repo default-allows.
        with mock.patch.object(probe, "git_origin_slug", return_value=(None, "no GitHub origin remote")):
            rc, out, _ = run_probe(
                ["--repo-path", str(self.repo_path), "--cognitive-tier", "hands", "--task-nature", "implement", "--json"]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "public")
        self.assertEqual(data["repo_visibility"], "private")
        self.assertEqual(data["visibility_source"], "default_allow")
        self.assertEqual(data["candidates"][0]["plan"], "OpenCode Go")
        self.assertIn("no GitHub origin remote", data["visibility_detail"])

        # GitHub remote present but gh unavailable/failing: still private + default_allow.
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/example", "")),
            mock.patch.object(probe, "lookup_gh_visibility", return_value=(None, "gh CLI not found")),
        ):
            rc, out, _ = run_probe(["--repo-path", str(self.repo_path), "--role", "Master", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "public")
        self.assertEqual(data["repo_visibility"], "private")
        self.assertEqual(data["visibility_source"], "default_allow")
        self.assertIn("gh CLI not found", data["visibility_detail"])

    def test_public_repo_via_gh_routes_normally(self) -> None:
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/public-tool", "")),
            mock.patch.object(probe, "lookup_gh_visibility", return_value=(False, "gh visibility=public")),
        ):
            rc, out, _ = run_probe(["--repo-path", str(self.repo_path), "--role", "Master", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "public")
        self.assertEqual(data["repo_visibility"], "public")
        self.assertEqual(data["visibility_source"], "gh_verified")
        self.assertEqual(data["profile"], "lite")
        self.assertEqual(data["candidates"][0]["plan"], "OpenCode Go")

    def test_legacy_repo_flag_sources_are_reported(self) -> None:
        rc, out, _ = run_probe(["--role", "Master", "--repo", "public", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["visibility_source"], "explicit_flag")
        self.assertEqual(data["repo_visibility"], "public")

        rc, out, _ = run_probe(["--role", "Master", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "public")
        self.assertEqual(data["visibility_source"], "default_public_legacy")

    def test_all_mode_with_repo_path_reports_visibility(self) -> None:
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/private-tool", "")),
            mock.patch.object(probe, "lookup_gh_visibility", return_value=(True, "gh visibility=private")),
        ):
            rc, out, _ = run_probe(["--all", "--repo-path", str(self.repo_path), "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["repo"], "public")
        self.assertEqual(data["repo_visibility"], "private")
        self.assertEqual(data["visibility_source"], "default_allow")
        self.assertEqual(data["repo_path"], str(self.repo_path.resolve()))
        self.assertEqual(data["visibility_detail"], "gh visibility=private")
        self.assertIn("installed_agents", data)
        self.assertIn("compute", data)

    def test_text_output_reports_policy_reason(self) -> None:
        registry = Path(self.tmp.name) / "repos.local.yaml"
        registry.write_text(CONFIDENTIAL_YAML, encoding="utf-8")
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/private-paper", "")),
            mock.patch.object(probe, "lookup_gh_visibility", side_effect=AssertionError("registry visibility must not need gh")),
        ):
            rc, out, _ = run_probe(
                [
                    "--repo-path",
                    str(self.repo_path),
                    "--repos-policy",
                    str(registry),
                    "--cognitive-tier",
                    "hands",
                    "--task-nature",
                    "implement",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("visibility=private(confidential_blocked)", out)

        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/private-tool", "")),
            mock.patch.object(probe, "lookup_gh_visibility", return_value=(True, "gh visibility=private")),
        ):
            rc, out, _ = run_probe(
                [
                    "--repo-path",
                    str(self.repo_path),
                    "--repos-policy",
                    str(registry),
                    "--cognitive-tier",
                    "hands",
                    "--task-nature",
                    "implement",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("visibility=private(default_allow)", out)

    def test_all_mode_prints_exemption_metadata(self) -> None:
        registry = Path(self.tmp.name) / "repos.local.yaml"
        registry.write_text(EXEMPTION_YAML, encoding="utf-8")
        with (
            mock.patch.object(probe, "git_origin_slug", return_value=("owner/example-game-tool", "")),
            mock.patch.object(probe, "lookup_gh_visibility", side_effect=AssertionError("exemption must not need gh")),
        ):
            rc, out, _ = run_probe(
                ["--all", "--repo-path", str(self.repo_path), "--repos-policy", str(registry)]
            )
        self.assertEqual(rc, 0)
        self.assertIn("repo: public visibility=private source=local_exemption", out)
        self.assertIn(str(self.repo_path.resolve()), out)
        self.assertIn("Non-confidential game tool", out)

    def test_all_mode_rejects_missing_repo_path(self) -> None:
        missing = Path(self.tmp.name) / "absent"
        rc, out, err = run_probe(["--all", "--repo-path", str(missing)])
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("not a directory", err)

    def test_unexpected_repo_value_fails_closed_for_public_only(self) -> None:
        models_cfg = probe.load_yaml(REPO_ROOT / "policy" / "models.yaml")
        installed = probe.extract_installed_agents(MOCK_INSTALLED)
        accounts = probe.extract_accounts_map(MOCK_ACCOUNTS)
        plan_states = probe.evaluate_plans(models_cfg, installed, accounts, {})
        candidates, skipped = probe.resolve_candidates(
            models_cfg, plan_states, "lite", "Master", "unexpected", active_cooldowns={}
        )
        self.assertEqual(candidates, [])
        self.assertTrue(any("OpenCode Go" in s["entry"] and "disallowed for private repo" in s["reason"] for s in skipped))


class RemoteParsingTests(unittest.TestCase):
    def test_github_remote_forms(self) -> None:
        at = "@"
        cases = {
            f"git{at}github.com:owner/repo.git": "owner/repo",
            f"ssh://git{at}github.com/owner/repo.git": "owner/repo",
            "github.com:owner/repo.git": "owner/repo",
            "ssh://github.com/owner/repo": "owner/repo",
            "https://github.com/owner/repo": "owner/repo",
            "https://github.com/owner/repo.git/": "owner/repo",
        }
        for remote, slug in cases.items():
            self.assertEqual(probe.repo_slug_from_remote(remote), slug, remote)
        self.assertIsNone(probe.repo_slug_from_remote(f"git{at}gitlab.com:owner/repo.git"))
        self.assertIsNone(probe.repo_slug_from_remote(""))
        self.assertIsNone(probe.repo_slug_from_remote("not-a-url"))

    def test_path_keyed_registry_entry_matches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "checkout"
            repo.mkdir()
            registry = {str(repo): {"visibility": "private", "allow_public_models": True}}
            entry = probe.find_repo_entry(registry, repo.resolve(), None)
            self.assertIsNotNone(entry)

    def test_gh_lookup_fails_closed_without_gh(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
            mock.patch.object(probe.shutil, "which", return_value=None),
        ):
            is_private, detail = probe.lookup_gh_visibility("owner/repo", now=1_700_000_000.0)
        self.assertIsNone(is_private)
        self.assertIn("gh CLI not found", detail)

    def test_gh_visibility_cache_reuses_result_within_ttl(self) -> None:
        payload = '{"isPrivate": true, "visibility": "private"}'
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}),
            mock.patch.object(probe.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(probe, "_run_quick", return_value=(0, payload, "")) as run,
        ):
            first = probe.lookup_gh_visibility("owner/repo", now=1_700_000_000.0)
            second = probe.lookup_gh_visibility("owner/repo", now=1_700_000_100.0)
            stale = probe.lookup_gh_visibility("owner/repo", now=1_700_004_000.0)
        self.assertEqual(first, (True, "gh visibility=private"))
        self.assertEqual(second, (True, "cached gh repo view"))
        self.assertTrue(stale[0])
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
