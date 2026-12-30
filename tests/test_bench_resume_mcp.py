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

    @unittest.skipUnless(find_spec("mcp"), "Install mcp to run the stdio benchmark")
    def test_mcp_benchmark_reopens_the_reviewers_original_questions(self):
        self.check_handoff(
            self.run_benchmark(mode=("sent",)), "sent_ms", [5, 4, 2], [1, 3, 1]
        )

    @unittest.skipUnless(find_spec("mcp"), "Install mcp to run the stdio benchmark")
    def test_mcp_benchmark_recovers_direct_replies_by_parent(self):
        report = self.check_handoff(
            self.run_benchmark(mode=("parent",)),
            "by_id_ms",
            [2, 5],
            [1, 1],
            rest=("pending_by_key_ms",),
        )
        self.assertEqual(report["pending_reply_ids"], [5])
        self.assertNotIn("total_ms", report)

    @unittest.skipUnless(find_spec("mcp"), "Install mcp to run the stdio benchmark")
    def test_mcp_benchmark_pages_the_inbox_without_saved_ids(self):
        self.check_handoff(
            self.run_benchmark(mode=("inbox",)),
            "first_page_ms",
            [2, 4, 5],
            [1, 3, 1],
            rest=("next_page_ms", "total_ms"),
        )

    def check_handoff(
        self,
        result,
        first_step,
        reply_ids=(4, 2),
        parents=(3, 1),
        *,
        rest=("inbox_ms", "total_ms"),
    ):
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)["mcp"]
        self.assertEqual(report["completed"], 40)
        self.assertEqual(report["warmups"], 4)
        self.assertEqual(report["reply_ids"], list(reply_ids))
        self.assertEqual(report["reply_to"], list(parents))
        self.assertTrue(report["unchanged"])
        for field in (first_step, *rest):
            self.assertGreaterEqual(report[field]["median"], 0)
            self.assertGreaterEqual(report[field]["p95"], report[field]["median"])
        return report

    async def test_mcp_benchmark_checks_inbox_cursor_and_both_pages(self):
        base = dict(room="demo", role="planner", access="read")
        first = dict(id=2, source="reviewer", to=["planner"], text="OK", reply_to=1)
        second = dict(first, id=4, reply_to=3)
        update = dict(first, id=5, text="Rechecked A.")
        page = dict(base, messages=[first, second], next_after=4)
        tail = dict(base, messages=[update])
        with patch("bench_resume.call", side_effect=[page, tail]) as read:
            _, rows = await _mcp_trial(None, "inbox")
            self.assertEqual(rows, [first, second, update])
            self.assertEqual(read.await_args_list[0].args, (None, "inbox"))
            self.assertEqual(read.await_args_list[0].kwargs, dict(limit=2))
            read.assert_awaited_with(None, "inbox", after=4, limit=2)
        for start, end in (
            (dict(page, next_after=3), tail),
            (dict(page, role="observer"), tail),
            (dict(page, messages=[first, dict(second, reply_to=1)]), tail),
            (page, dict(base, messages=[])),
            (page, dict(base, messages=[second, update])),
            (page, dict(base, messages=[dict(update, text="OK")])),
            (page, dict(tail, next_after=5)),
        ):
            with patch("bench_resume.call", side_effect=[start, end]) as read:
                with self.assertRaises(ValueError):
                    await _mcp_trial(None, "inbox")
                read.assert_awaited_with(
                    None, "inbox", after=start["next_after"], limit=2
                )

    async def test_mcp_benchmark_checks_both_parent_lookups(self):
        base = dict(room="demo", role="planner", access="read")
        fields = dict(source="reviewer", to=["planner"], reply_to=1)
        first = dict(fields, id=2, text="OK")
        unrelated = dict(first, id=4, reply_to=3)
        update = dict(fields, id=5, text="Rechecked A.")
        history = dict(base, messages=[first, update])
        pending = dict(base, messages=[update])
        with patch("bench_resume.call", side_effect=[history, pending]) as read:
            await _mcp_trial(None, "parent")
            self.assertEqual(read.await_args_list[0].args, (None, "inbox"))
            self.assertEqual(read.await_args_list[0].kwargs, dict(replies_to=1))
            read.assert_awaited_with(
                None, "inbox", replies_to_key="question-A", pending_replies=True
            )
        for old, new in (
            (pending, pending),
            (history, history),
            (dict(base, messages=[unrelated, update]), pending),
            (history, dict(base, messages=[unrelated, update])),
            (history, dict(base, messages=[dict(update, reply_to=3)])),
            (history, dict(base, messages=[dict(update, text="OK")])),
            (history, dict(pending, next_after=5)),
        ):
            with patch("bench_resume.call", side_effect=[old, new]):
                with self.assertRaises(ValueError):
                    await _mcp_trial(None, "parent")

    async def test_mcp_benchmark_reads_each_parent_once_without_losing_receipts(self):
        rows = [
            dict(id=5, reply_to=1, recipient="planner", status="pending"),
            dict(id=4, reply_to=3, recipient="planner", status="acknowledged"),
            dict(id=2, reply_to=1, recipient="planner", status="acknowledged"),
        ]
        summary = dict(room="demo", role="reviewer", replies=rows)
        messages = [
            dict(
                id=i,
                source="planner",
                to=["reviewer"],
                reply_to=None,
                text=f"Approve build {label}?",
            )
            for i, label in ((1, "A"), (3, "B"))
        ]
        page = dict(room="demo", role="reviewer", access="read", messages=messages)
        with patch("bench_resume.call", side_effect=[summary, page]) as read:
            _, receipts = await _mcp_trial(None, "sent")
            self.assertEqual(receipts, rows)
            self.assertEqual(read.await_args_list[0].args, (None, "status"))
            self.assertEqual(read.await_args_list[0].kwargs, dict(sent_replies=True))
            read.assert_awaited_with(None, "inbox", only=[1, 3])
        for sent, opened in (
            (dict(summary, replies=rows[:2]), page),
            (
                dict(summary, replies=[dict(rows[0], recipient="other"), *rows[1:]]),
                page,
            ),
            (
                dict(summary, replies=[dict(rows[0], status="answered"), *rows[1:]]),
                page,
            ),
            (summary, dict(page, messages=messages[::-1])),
        ):
            with patch("bench_resume.call", side_effect=[sent, opened]):
                with self.assertRaises(ValueError):
                    await _mcp_trial(None, "sent")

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
