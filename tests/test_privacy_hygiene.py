"""Privacy hygiene checks to ensure no personal/host-specific strings enter tracked files."""

from __future__ import annotations

import getpass
import os
import re
import socket
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

GENERIC_USERS = {
    "root", "runner", "ubuntu", "admin", "user", "username",
    "nobody", "vscode", "codespace", "actions", "build", "ci",
    # "orca" is the product/runtime account name used by the Orca agent host,
    # not a personal identifier; the product name appears throughout this repo.
    "orca",
}
GENERIC_HOSTS = {
    "localhost", "runner", "ubuntu", "docker", "build", "codespace", "host",
}


def _forbidden_patterns(extra_tokens: list[str] | None = None) -> list[tuple[str, re.Pattern[str]]]:
    patterns: list[tuple[str, re.Pattern[str]]] = [
        (
            "abs_home_path",
            re.compile(r"(?<![A-Za-z0-9_])/(?:home|Users)/(?!user/|username/|you/|your-user/|example/)[A-Za-z0-9._-]+/"),
        ),
        (
            "tailscale_cgnat_ip",
            re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
        ),
        (
            "personal_email",
            re.compile(
                r"\b[A-Za-z0-9._%+-]+@(?!example\.(?:com|org|net)\b|users\.noreply\.github\.com\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
            ),
        ),
    ]

    runtime_user = (os.environ.get("USER") or "").strip()
    if not runtime_user:
        try:
            runtime_user = getpass.getuser().strip()
        except Exception:
            runtime_user = ""
    if len(runtime_user) >= 4 and runtime_user.lower() not in GENERIC_USERS:
        patterns.append(("runtime_username", re.compile(re.escape(runtime_user), re.IGNORECASE)))

    try:
        runtime_host = socket.gethostname().split(".")[0].strip()
    except Exception:
        runtime_host = ""
    if len(runtime_host) >= 4 and runtime_host.lower() not in GENERIC_HOSTS:
        patterns.append(("runtime_hostname", re.compile(r"\b" + re.escape(runtime_host) + r"\b", re.IGNORECASE)))

    env_extra = [t.strip() for t in os.environ.get("FLEET_PRIVACY_FORBIDDEN", "").split(",") if t.strip()]
    for idx, tok in enumerate(env_extra + (extra_tokens or [])):
        patterns.append((f"custom_forbidden_{idx}", re.compile(re.escape(tok), re.IGNORECASE)))

    return patterns


def scan_text(text: str, patterns: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    return [label for label, rx in patterns if rx.search(text)]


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
            for label in scan_text(text, patterns):
                violations.append(f"{rel}: matched forbidden pattern '{label}'")

        self.assertEqual(
            violations,
            [],
            "Found personal/host-specific strings in tracked files:\n" + "\n".join(violations),
        )

    def test_scanner_flags_synthetic_leaks(self) -> None:
        patterns = _forbidden_patterns(extra_tokens=["sentinel-private-token"])
        sample_home = "/".join(["", "home", "alice", "secrets"])
        sample_ip = ".".join(["100", "64", "12", "34"])
        sample_email = "@".join(["alice", "private-corp.test"])
        self.assertIn("abs_home_path", scan_text(f"path={sample_home}", patterns))
        self.assertIn("tailscale_cgnat_ip", scan_text(f"host={sample_ip}", patterns))
        self.assertIn("personal_email", scan_text(f"contact {sample_email}", patterns))
        self.assertTrue(
            any(label.startswith("custom_forbidden_") for label in scan_text("project=sentinel-private-token", patterns))
        )
        self.assertEqual(scan_text("contact user@example.com path=/home/user/demo ip=127.0.0.1", patterns), [])


if __name__ == "__main__":
    unittest.main()
