"""CLI smoke tests for b2b-travel-booking-engine."""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path

from src.cli import main


class TestCli(unittest.TestCase):
    def test_demo_main_output(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["demo"])
        output = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("Arabian Horizon Travels LLC", output)
        self.assertIn("Blocked as expected", output)
        self.assertIn("Idempotent Replay=True", output)
        self.assertIn("# B2B Tax Invoice:", output)

    def test_cli_module_subprocess(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, "-m", "src.cli", "demo"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("Final Wallet Balance", proc.stdout)


if __name__ == "__main__":
    unittest.main()
