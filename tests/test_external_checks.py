"""Offline checks for the opt-in benchmark runners. No server or SDK needed."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mail_check import isolated_env


class ExternalCheckTest(unittest.TestCase):
    def test_missing_tools_stop_without_using_an_existing_mailbox(self):
        project = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            marker = root / "demo.db"
            marker.write_bytes(b"untouched")
            for name, arguments, hint in (
                ("check_inspector.py", ["missing"], "Inspector"),
                ("check_agent_card.py", ["missing", "missing"], "TCK"),
            ):
                with self.subTest(name=name):
                    result = subprocess.run(
                        [sys.executable, "-B", "-S", project / name, *arguments],
                        cwd=root,
                        env=isolated_env(root),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        encoding="utf8",
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(hint, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertNotIn(str(root), result.stderr)
                    self.assertFalse(result.stdout)
                    self.assertEqual(list(root.iterdir()), [marker])
                    self.assertEqual(marker.read_bytes(), b"untouched")
