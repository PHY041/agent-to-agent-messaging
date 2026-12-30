"""Check the optional stdio handoff benchmark without timing thresholds."""

from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bench_resume import _mcp_trial
from mail_check import isolated_env


class ResumeBenchmarkTest(unittest.IsolatedAsyncioTestCase):
    def run_benchmark(self, *args, mode=()):
        script = Path(__file__).resolve().parents[1] / "bench_resume.py"
        with TemporaryDirectory() as tmp:
            return subprocess.run(
                [sys.executable, "-B", *args, str(script), "--mcp", *mode],
                env=isolated_env(Path(tmp).resolve()),
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=90,
            )

    def test_mcp_benchmark_missing_sdk(self):
        result = self.run_benchmark("-S")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("requirements-mcp.txt", result.stderr)

    @unittest.skipUnless(find_spec("mcp"), "Install mcp to run the stdio benchmark")
    def test_mcp_benchmark_measures_a_verified_handoff(self):
        self.check_handoff(self.run_benchmark(), "resume_ms")

    @unittest.skipUnless(find_spec("mcp"), "Install mcp to run the stdio benchmark")
    def test_mcp_benchmark_recovers_acknowledged_answers_by_id(self):
        self.check_handoff(self.run_benchmark(mode=("status",)), "status_ms")

    def check_handoff(self, result, first_step):
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)["mcp"]
        self.assertEqual(report["completed"], 40)
        self.assertEqual(report["warmups"], 4)
        self.assertEqual(report["reply_ids"], [4, 2])
        self.assertEqual(report["reply_to"], [3, 1])
        self.assertTrue(report["unchanged"])
        for field in (first_step, "inbox_ms", "total_ms"):
            self.assertGreaterEqual(report[field]["median"], 0)
            self.assertGreaterEqual(report[field]["p95"], report[field]["median"])

    async def test_mcp_benchmark_rejects_mismatched_receipts(self):
        rows = [
            dict(
                id=i,
                recipients={"reviewer": "answered"},
                reply_ids={"reviewer": [i + 1]},
            )
            for i in (3, 1)
        ]
        answers = [
            dict(id=i, source="reviewer", reply_to=i - 1, to=["planner"], text="OK")
            for i in (4, 2)
        ]
        page = dict(room="demo", role="planner", access="read", messages=answers)
        for first in (
            dict(rows[0], id=1),
            dict(rows[0], reply_ids={"reviewer": [2]}),
            dict(rows[0], recipients={"reviewer": "pending"}),
            dict(rows[0], text="Private"),
        ):
            summary = dict(statuses=[first, rows[1]])
            with patch("bench_resume.call", side_effect=[summary, page]) as read:
                with self.assertRaises(ValueError):
                    await _mcp_trial(None, "status")
                self.assertEqual(read.await_args_list[0].args, (None, "status"))
                self.assertEqual(
                    read.await_args_list[0].kwargs,
                    dict(message_ids=[3, 1], details=True),
                )

    async def test_mcp_benchmark_rejects_wrong_parent_and_extra_metadata(self):
        replies = [dict(id=i, source="reviewer", reply_to=i - 1) for i in (4, 2)]
        summary = dict(
            room="demo",
            role="planner",
            incoming=[],
            waiting_on=[],
            replies=replies,
            totals=dict(incoming=0, waiting_on=0, replies=2),
        )
        messages = [dict(r, to=["planner"], text="OK") for r in replies]
        page = dict(room="demo", role="planner", access="read", messages=messages)
        wrong = [dict(messages[0], reply_to=1), messages[1]]
        for view, answer in (
            (dict(summary, text="Private"), page),
            (summary, dict(page, messages=wrong)),
            (summary, dict(page, messages=messages[::-1])),
            (summary, dict(page, messages=[messages[0], dict(messages[1], text="No")])),
        ):
            with patch("bench_resume.call", side_effect=[view, answer]) as read:
                with self.assertRaises(ValueError):
                    await _mcp_trial(None)
                read.assert_awaited_with(None, "inbox", only=[4, 2])
