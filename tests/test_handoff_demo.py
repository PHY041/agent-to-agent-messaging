"""Verify the account-free first run including no access to caller mail."""

from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest

from handoff_demo import run_demo
from link import main


class DemoTest(unittest.TestCase):
    def test_standalone_without_site_packages(self):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-S",
                str(Path(__file__).resolve().parents[1] / "link.py"),
                "demo",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=25,
            check=True,
        )
        report = json.loads(result.stdout)
        self.assertEqual(report["retry"], "deduplicated")
        self.assertEqual(
            report["resume"]["totals"], dict(incoming=1, waiting_on=1, replies=1)
        )
        self.assertNotIn("text", json.dumps(report["resume"]))
        self.assertEqual(report["selected_reply"]["reply_to"], 1)
        self.assertNotIn("json_bytes", report)

    def test_resume_measures_actual_outputs(self):
        report = run_demo(100)
        sizes = report["json_bytes"]
        self.assertEqual(sizes["prior_acknowledged_replies"], 100)
        self.assertLess(sizes["resume_and_one_reply"], sizes["full_inbox"])
        self.assertEqual(report["selected_reply"]["reply_to"], 201)
        self.assertEqual(report["resume"]["totals"]["replies"], 1)

    def test_demo_rejects_database_and_out_of_range_history(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["--db", "private.db", "demo"])
        for count in [-1, 501]:
            with self.assertRaises(ValueError):
                run_demo(count)
