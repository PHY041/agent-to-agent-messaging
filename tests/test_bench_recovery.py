"""Exercise the published recovery challenge with real CLI processes."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from bench_recovery import _score
from mail_check import isolated_env


class RecoveryBenchmarkTest(unittest.TestCase):
    def test_eight_reviewers_recover_three_lost_results_without_extra_replies(self):
        script = Path(__file__).resolve().parents[1] / "bench_recovery.py"
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            marker = home / "demo.db"
            marker.write_bytes(b"untouched")
            child = subprocess.run(
                [sys.executable, "-B", "-S", script],
                cwd=home,
                env=isolated_env(home),
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=90,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(child.stderr, b"")
            self.assertEqual(marker.read_bytes(), b"untouched")
            self.assertEqual(list(home.iterdir()), [marker])
            report = json.loads(child.stdout)
        self.assertEqual((report["questions"], report["lost_results"]), (8, 3))
        self.assertEqual(report["scope"], "local_cli")
        expected = {
            "fresh_key": (3, 0),
            "same_key": (0, 3),
            "fresh_key_guarded": (0, 3),
        }
        self.assertEqual(report["policies"].keys(), expected.keys())
        for name, (extra, recovered) in expected.items():
            result = report["policies"][name]
            self.assertGreaterEqual(result["retry_ms"], 0)
            self.assertEqual(result["answered"], 8)
            self.assertEqual(result["extra_replies"], extra)
            self.assertEqual(result["recovered_ids"], recovered)

    def test_duplicate_cannot_hide_a_missing_or_misdirected_answer(self):
        parents = {"one": 1, "two": 2}
        answer = dict(source="one", reply_to=1, to=["lead"], text="Checked by one")
        self.assertEqual(_score([answer, answer], parents), (1, 1))
        for change in (
            dict(reply_to=2),
            dict(to=["two"]),
            dict(source="two"),
            dict(text="other"),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                _score([answer | change], parents)
