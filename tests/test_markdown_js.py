"""Runs the dashboard/web/markdown.js regression suite under `node --test`."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
MARKDOWN_JS = REPO_ROOT / "dashboard" / "web" / "markdown.js"


@unittest.skipUnless(NODE, "node is not installed; JS test skipped")
class MarkdownJsTests(unittest.TestCase):
    def test_markdown_js_suite_passes(self) -> None:
        proc = subprocess.run(
            [NODE, "--test", str(REPO_ROOT / "dashboard" / "web" / "markdown.test.js")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class MarkdownJsSourceTests(unittest.TestCase):
    def test_markdown_js_has_no_html_injection_sinks(self) -> None:
        source = MARKDOWN_JS.read_text(encoding="utf-8")
        for pattern in (
            r"\.innerHTML\b",
            r"\.outerHTML\b",
            r"\binsertAdjacentHTML\b",
            r"document\.write\b",
            r"\beval\s*\(",
            r"\bnew\s+Function\b",
        ):
            self.assertNotRegex(source, pattern)


if __name__ == "__main__":
    unittest.main()
