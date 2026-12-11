"""Unit tests for tools/cooldown.py."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import cooldown  # noqa: E402


class CooldownTests(unittest.TestCase):
    def test_set_list_expire_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            t0 = 1_700_000_000.0
            entry = cooldown.set_cooldown(
                "Antigravity / gemini-4-neon",
                600,
                "HTTP 429",
                now=t0,
                state_dir=state_dir,
            )
            self.assertEqual(entry["remaining_seconds"], 600)

            active = cooldown.load_cooldowns(now=t0 + 100, state_dir=state_dir)
            self.assertIn("Antigravity / gemini-4-neon", active)
            self.assertEqual(active["Antigravity / gemini-4-neon"]["remaining_seconds"], 500)

            # Matching by plan+model, model, bucket, plan
            self.assertIsNotNone(
                cooldown.matching_cooldown("Antigravity", model_id="gemini-4-neon", active_entries=active)
            )
            self.assertIsNone(
                cooldown.matching_cooldown("Antigravity", model_id="claude-opus-5-5", active_entries=active)
            )

            # Expired entries are auto-pruned on read
            after_expiry = cooldown.load_cooldowns(now=t0 + 601, state_dir=state_dir)
            self.assertEqual(after_expiry, {})

            # Set two entries and test single clear + clear_all
            cooldown.set_cooldown("Claude", 300, "429", now=t0, state_dir=state_dir)
            cooldown.set_cooldown("Antigravity:gemini", 300, "429", now=t0, state_dir=state_dir)
            removed = cooldown.clear_cooldown("claude", now=t0 + 1, state_dir=state_dir)
            self.assertEqual(removed, ["Claude"])
            remaining = cooldown.load_cooldowns(now=t0 + 1, state_dir=state_dir)
            self.assertEqual(list(remaining.keys()), ["Antigravity:gemini"])

            self.assertIsNotNone(
                cooldown.matching_cooldown(
                    "Antigravity",
                    model_id="gemini-4-neon",
                    bucket="gemini",
                    active_entries=remaining,
                )
            )
            removed_all = cooldown.clear_cooldown(clear_all=True, now=t0 + 2, state_dir=state_dir)
            self.assertEqual(removed_all, ["Antigravity:gemini"])
            self.assertEqual(cooldown.load_cooldowns(now=t0 + 2, state_dir=state_dir), {})

    def test_cli_roundtrip_with_env_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}), redirect_stdout(buf):
                self.assertEqual(
                    cooldown.main(["set", "OpenCode Go", "--seconds", "120", "--reason", "rate limit", "--json"]),
                    0,
                )
                self.assertTrue((Path(tmp) / "cooldown.json").is_file())
                self.assertEqual(cooldown.main(["list", "--json"]), 0)
                self.assertEqual(cooldown.main(["clear", "--all", "--json"]), 0)
                self.assertEqual(cooldown.load_cooldowns(), {})

    def test_default_state_dir_is_main_checkout_runtime(self) -> None:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        common = Path(proc.stdout.strip())
        if not common.is_absolute():
            common = REPO_ROOT / common
        expected = common.resolve().parent / ".runtime"
        with mock.patch.dict(os.environ, {"FLEET_STATE_DIR": ""}):
            self.assertEqual(cooldown.default_state_dir(), expected)
            self.assertEqual(cooldown.state_path(), expected / "cooldown.json")

    def test_default_state_dir_resolves_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main_root = Path(tmp) / "main"
            main_root.mkdir()
            (main_root / ".git").mkdir()
            git_dir = main_root / ".git" / "worktrees" / "feature"
            git_dir.mkdir(parents=True)
            (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
            worktree = Path(tmp) / "feature"
            worktree.mkdir()
            (worktree / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")

            self.assertEqual(cooldown.default_state_dir(main_root), main_root / ".runtime")
            self.assertEqual(cooldown.default_state_dir(worktree), main_root / ".runtime")


if __name__ == "__main__":
    unittest.main()
