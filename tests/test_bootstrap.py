"""Unit tests for bots/bootstrap.py."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "bots"))

import bootstrap  # noqa: E402


class BootstrapTests(unittest.TestCase):
    def test_dry_run_makes_no_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orca_home = root / ".orca"
            local_bin = root / "bin"
            modal_src = root / "venv-modal"
            modal_src.write_text("#!/bin/sh\n", encoding="utf-8")
            orch_repo = root / "ceo-orchestration"
            orch_repo.mkdir()

            actions = bootstrap.run_bootstrap(
                "chief-of-staff",
                apply=False,
                orca_home=orca_home,
                local_bin=local_bin,
                modal_src=modal_src,
                orchestration_repo=orch_repo,
            )
            self.assertTrue(any(a.status == "planned" for a in actions))
            self.assertFalse(orca_home.exists())
            self.assertFalse(local_bin.exists())

    def test_apply_creates_symlinks_backs_up_soul_and_preserves_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orca_home = root / ".orca"
            local_bin = root / "bin"
            modal_src = root / "venv-modal"
            modal_src.write_text("#!/bin/sh\n", encoding="utf-8")
            orch_repo = root / "ceo-orchestration"
            orch_repo.mkdir()

            bot_dir = orca_home / "bots" / "chief-of-staff"
            bot_dir.mkdir(parents=True)
            # Pre-existing regular SOUL.md should be backed up to SOUL.md.bak
            (bot_dir / "SOUL.md").write_text("old custom soul\n", encoding="utf-8")
            # Pre-existing MEMORY.md should be preserved untouched
            (bot_dir / "MEMORY.md").write_text("existing memory\n", encoding="utf-8")

            actions = bootstrap.run_bootstrap(
                "chief-of-staff",
                apply=True,
                orca_home=orca_home,
                local_bin=local_bin,
                modal_src=modal_src,
                orchestration_repo=orch_repo,
            )
            self.assertTrue((bot_dir / "SOUL.md").is_symlink())
            self.assertEqual(
                (bot_dir / "SOUL.md").resolve(),
                (REPO_ROOT / "bots" / "chief-of-staff" / "SOUL.md").resolve(),
            )
            self.assertTrue((bot_dir / "SOUL.md.bak").is_file())
            self.assertEqual((bot_dir / "SOUL.md.bak").read_text(encoding="utf-8"), "old custom soul\n")
            self.assertEqual((bot_dir / "MEMORY.md").read_text(encoding="utf-8"), "existing memory\n")
            self.assertTrue((bot_dir / "skills" / "ceo-orchestration").is_symlink())
            self.assertTrue((local_bin / "modal").is_symlink())

            # Second apply should be completely idempotent (unchanged)
            second = bootstrap.run_bootstrap(
                "chief-of-staff",
                apply=True,
                orca_home=orca_home,
                local_bin=local_bin,
                modal_src=modal_src,
                orchestration_repo=orch_repo,
            )
            self.assertTrue(all(a.status == "unchanged" for a in second))

    def test_apply_creates_memory_from_template_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orca_home = root / ".orca"
            local_bin = root / "bin"
            orch_repo = root / "ceo-orchestration"
            orch_repo.mkdir()

            bootstrap.run_bootstrap(
                "chief-of-staff",
                apply=True,
                orca_home=orca_home,
                local_bin=local_bin,
                modal_src=root / "missing-modal",
                orchestration_repo=orch_repo,
            )
            mem = orca_home / "bots" / "chief-of-staff" / "MEMORY.md"
            self.assertTrue(mem.is_file())
            self.assertIn("~/codes/agent-fleet", mem.read_text(encoding="utf-8"))

    def test_backup_does_not_overwrite_existing_dot_bak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orca_home = root / ".orca"
            local_bin = root / "bin"
            orch_repo = root / "ceo-orchestration"
            orch_repo.mkdir()

            bot_dir = orca_home / "bots" / "chief-of-staff"
            bot_dir.mkdir(parents=True)
            (bot_dir / "SOUL.md").write_text("second custom soul\n", encoding="utf-8")
            (bot_dir / "SOUL.md.bak").write_text("original first backup\n", encoding="utf-8")

            bootstrap.run_bootstrap(
                "chief-of-staff",
                apply=True,
                orca_home=orca_home,
                local_bin=local_bin,
                modal_src=root / "missing-modal",
                orchestration_repo=orch_repo,
            )
            # Original SOUL.md.bak must be untouched
            self.assertEqual((bot_dir / "SOUL.md.bak").read_text(encoding="utf-8"), "original first backup\n")
            # A new timestamped backup must contain the second custom soul
            timestamped = [p for p in bot_dir.iterdir() if p.name.startswith("SOUL.md.bak.")]
            self.assertEqual(len(timestamped), 1)
            self.assertEqual(timestamped[0].read_text(encoding="utf-8"), "second custom soul\n")


if __name__ == "__main__":
    unittest.main()
