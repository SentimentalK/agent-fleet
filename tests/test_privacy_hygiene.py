"""Privacy hygiene checks to ensure no personal/host-specific strings enter tracked files."""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _forbidden_patterns() -> list[tuple[str, re.Pattern[str]]]:
    # Constructed dynamically so this test file itself never contains literal sensitive tokens.
    tokens = [
        ("username", "senti" + "mentalk"),
        ("tailscale_ip", "100.74." + "236.75"),
        ("email_prefix", "kevin" + "xu"),
        ("infisical_project", "lifeos-" + "sensitive"),
        ("k3s_node_0", "mt" + "l0"),
        ("k3s_node_1", "mt" + "l1"),
        ("k3s_node_2", "mt" + "l2"),
    ]
    patterns = [(label, re.compile(re.escape(tok), re.IGNORECASE)) for label, tok in tokens]
    patterns.append(("host_name", re.compile(r"\b" + "om" + "en" + r"\b", re.IGNORECASE)))
    patterns.append(("tailscale_cgnat_ip", re.compile(r"\b100\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")))
    return patterns


class PrivacyHygieneTests(unittest.TestCase):
    def test_no_personal_or_host_strings_in_tracked_files(self) -> None:
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        tracked = [REPO_ROOT / line.strip() for line in proc.stdout.splitlines() if line.strip()]
        self.assertTrue(tracked, "expected tracked files in repository")

        patterns = _forbidden_patterns()
        violations: list[str] = []
        for path in tracked:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            rel = path.relative_to(REPO_ROOT)
            for label, rx in patterns:
                if rx.search(text):
                    violations.append(f"{rel}: matched forbidden pattern '{label}'")

        self.assertEqual(violations, [], "Found personal/host-specific strings in tracked files:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
