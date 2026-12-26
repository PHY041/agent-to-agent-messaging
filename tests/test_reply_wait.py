"""Bounded direct-reply reads against a disposable mailbox."""

from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import link


class ReplyWaitTest(unittest.TestCase):
    inbox = "inbox review --as lead"
    question = "send review --from lead --to dev --key original"
    reply = "reply review 1 --as dev --key"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "review.db"
        self.call("create review lead dev docs")
        self.call(self.question, "Ready?")

    def invoke(self, command):
        link.main(["--db", str(self.db), *command.split()])

    def call(self, command, text=""):
        with (
            patch("sys.stdin", io.StringIO(text)),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.invoke(command)
        return json.loads(out.getvalue())

    def assert_failure(self, options, code):
        with (
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(link.CliError) as caught,
        ):
            self.invoke(f"{self.inbox} {options}")
        self.assertEqual(output.getvalue(), "")
        report = caught.exception.report
        self.assertEqual(report["code"], code)
        for private in (str(self.db), "private-key", "Other mailbox"):
            self.assertNotIn(private, str(report))

    def test_wait_releases_locks_and_ignores_old_and_unrelated_answers(self):
        self.call(f"{self.reply} start", "Started")
        self.call("send review --from lead --to dev --key other", "Other?")
        query = f"{self.inbox} --replies-to-key original --after 2 --limit 1"
        with patch("link.sleep", side_effect=AssertionError):
            self.assertEqual(self.call(query)["messages"], [])

        def publish(delay):
            self.assertGreater(delay, 0)
            with closing(sqlite3.connect(self.db, timeout=0)) as writer, writer:
                writer.execute("BEGIN EXCLUSIVE")
            if pause.call_count == 1:
                self.call("reply review 3 --as dev --key noise", "Unrelated")
            else:
                self.assertEqual(pause.call_count, 2)
                self.call(f"{self.reply} done", "Done")
                self.call("ack review 5 --as lead")
                self.call(f"{self.reply} detail", "Details")
                self.call("send review --from dev --to lead --key note", "Note")

        with patch("link.sleep", side_effect=publish) as pause:
            page = self.call(query + " --wait 30")
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(page["next_after"], 5)
        self.assertEqual(page, self.call(query))
        before = self.db.read_bytes()
        with patch("link.sleep", side_effect=AssertionError):
            tail = self.call(
                f"{self.inbox} --replies-to 1 --after 5 --limit 1 --wait 240"
            )
        self.assertEqual(tail, self.call(f"{self.inbox} --only 6"))
        self.assertEqual(self.db.read_bytes(), before)
        statuses = self.call("statuses review 4 5 6 7 --as dev")["statuses"]
        self.assertEqual(
            [row["recipients"]["lead"] for row in statuses],
            ["pending", "acknowledged", "pending", "pending"],
        )

    def test_replies_from_scopes_the_wait_page_and_lookahead(self):
        self.call("send review --from lead --to dev docs --key group", "Ready?")
        query = f"{self.inbox} --replies-to-key group --replies-from docs --limit 1"
        self.assertEqual(self.call(query)["messages"], [])

        def publish(_):
            if pause.call_count == 1:
                self.call("reply review 2 --as dev --key start", "Started")
                # A reader filtering in Python would fail to decode this other reply.
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute(
                        "UPDATE messages SET body=CAST(x'FF' AS TEXT) WHERE id=3"
                    )
                return
            self.assertEqual(pause.call_count, 2)
            self.call("reply review 2 --as docs --key ready", "Ready")
            self.call("ack review 4 --as lead")
            self.call("reply review 2 --as docs --key note", "Details")
            self.call("reply review 2 --as dev --key done", "Done")

        with patch("link.sleep", side_effect=publish) as pause:
            first = self.call(query + " --wait 30")
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(first, dict(self.call(f"{self.inbox} --only 4"), next_after=4))
        tail = self.call(
            f"{self.inbox} --replies-to 2 --replies-from docs --after 4 --limit 1"
        )
        self.assertEqual(tail, self.call(f"{self.inbox} --only 5"))
        for mid, state in (
            (3, "pending"),
            (4, "acknowledged"),
            (5, "pending"),
            (6, "pending"),
        ):
            self.assertEqual(
                self.call(f"status review {mid}")["recipients"]["lead"], state
            )

    def test_pending_parent_wait_skips_handled_mail_and_other_recipients(self):
        self.call("send review --from lead --to dev docs --key group", "Ready?")
        self.call("reply review 2 --as docs --key first", "Draft")
        self.call("ack review 3 --as lead")
        query = (
            f"{self.inbox} --pending-replies --replies-to-key group --replies-from docs"
        )

        def publish(_):
            if pause.call_count == 1:
                self.call("reply review 2 --as dev --key other", "Other recipient")
            else:
                self.assertEqual(pause.call_count, 2)
                self.call("reply review 2 --as docs --key ready", "Done")

        with patch("link.sleep", side_effect=publish) as pause:
            page = self.call(f"{query} --wait 30")
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(page, self.call(f"{self.inbox} --only 5"))
        self.assertEqual(self.call(query), page)

    def test_pending_parent_rejects_a_stale_receipt_before_reading_any_body(self):
        self.call(f"{self.reply} first", "Valid pending reply")
        self.call(f"{self.reply} second", "Answered reply")
        self.call("reply review 3 --as lead --key follow", "Details?")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE deliveries SET status='pending' WHERE message=3")
        with self.assert_no_body_reads():
            self.assert_failure(
                "--replies-to 1 --pending-replies", "lookup_unavailable"
            )

    @contextmanager
    def assert_no_body_reads(self):
        statements = []
        connect = sqlite3.connect

        def trace(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch("sqlite3.connect", side_effect=trace):
            yield
        self.assertFalse(any("body" in sql.lower() for sql in statements))

    def test_replies_from_requires_the_sender_and_an_addressed_recipient(self):
        self.call("send review --from dev --to docs --key private-key", "Other mailbox")
        with (
            patch("link.sleep", side_effect=AssertionError),
            self.assert_no_body_reads(),
        ):
            for parent in (
                "--replies-to 1",
                "--replies-to-key original --wait 1",
                "--replies-to 2",
                "--pending-replies --replies-to 1",
                "--pending-replies --replies-to 2",
            ):
                self.assert_failure(
                    f"{parent} --replies-from docs", "lookup_unavailable"
                )
            self.assert_failure(
                "--replies-to-key private-key --replies-from docs --wait 1",
                "lookup_not_found",
            )
            self.assert_failure(
                "--pending-replies --replies-to-key private-key", "lookup_not_found"
            )

    def test_replies_from_requires_one_parent_and_one_role(self):
        parent = "--replies-to 1"
        for options in (
            "",
            f"{parent} --replies-to-key original",
            f"{parent} --only 1",
            f"{parent} --ids 1",
            f"{parent} --unanswered",
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.call(f"{self.inbox} {options} --replies-from dev")
        self.assert_failure(
            f"{parent} --replies-from dev --replies-from docs", "repeated_selector"
        )

    def test_saved_wait_times_out_after_an_ack_and_history_still_works(self):
        with redirect_stdout(io.StringIO()) as out:
            self.invoke("resume review --as lead --explain")
        [saved] = [
            line.split(" | ")[-1]
            for line in out.getvalue().splitlines()
            if " | inbox " in line and "--wait" in line
        ]
        self.call(f"{self.reply} draft", "Draft")
        self.call("ack review 2 --as lead")
        before = self.db.read_bytes()

        def advance(_):
            clock.return_value += 30

        with (
            patch("link.monotonic", return_value=0) as clock,
            patch("link.sleep", side_effect=advance),
        ):
            self.assert_failure(saved.removeprefix(self.inbox), "reply_timeout")

        history = saved.removesuffix(" --pending-replies --wait 30")
        with patch("link.sleep", side_effect=AssertionError):
            self.assertEqual(self.call(history), self.call(f"{self.inbox} --only 2"))
        self.assertEqual(self.db.read_bytes(), before)
        self.call(f"{self.reply} final", "Final")
        self.assertEqual(self.call(saved), self.call(f"{self.inbox} --only 3"))

    def test_timeout_leaves_late_reply_for_the_same_query(self):
        now = 0

        def wake(delay):
            nonlocal now
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, 1 - now)
            now += delay
            if now == 1:
                self.call(f"{self.reply} late", "Late")

        with (
            patch("link.monotonic", side_effect=lambda: now),
            patch("link.sleep", side_effect=wake),
        ):
            self.assert_failure("--replies-to 1 --wait 1", "reply_timeout")
        self.assertEqual(now, 1)
        self.assertEqual(
            self.call(f"{self.inbox} --replies-to 1"),
            self.call(f"{self.inbox} --only 2"),
        )
        self.assertEqual(
            self.call("status review 2")["recipients"], {"lead": "pending"}
        )

    def test_missing_sender_key_fails_without_sleeping(self):
        self.call("send review --from dev --to lead --key private-key", "Private")
        with patch("link.sleep", side_effect=AssertionError):
            self.assert_failure(
                "--replies-to-key private-key --wait 1", "lookup_not_found"
            )

    def test_wait_rejects_a_key_reassigned_to_a_different_parent(self):
        self.call("send review --from lead --to dev --key other", "Other?")
        self.call("reply review 2 --as dev --key done", "Other mailbox")

        def reassign(_):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE messages SET token='retired' WHERE id=1")
                db.execute("UPDATE messages SET token='original' WHERE id=2")

        with patch("link.sleep", side_effect=reassign) as pause:
            self.assert_failure(
                "--replies-to-key original --wait 1", "lookup_unavailable"
            )
        pause.assert_called_once()

    def test_wait_discards_a_page_that_finishes_at_the_deadline(self):
        self.call(f"{self.reply} done", "Other mailbox")
        now = 0
        read = link.read_messages

        def slow_read(*args):
            nonlocal now
            page = read(*args)
            now += 1
            return page

        with (
            patch("link.monotonic", side_effect=lambda: now),
            patch("link.read_messages", side_effect=slow_read),
            patch("link.sleep", side_effect=AssertionError),
        ):
            self.assert_failure("--replies-to 1 --wait 1", "reply_timeout")
        self.assertEqual(
            self.call("status review 2")["recipients"], {"lead": "pending"}
        )

    def test_wait_stops_when_the_mailbox_disappears_or_is_replaced(self):
        def replace(_):
            self.db.rename(saved)
            if recreate:
                self.call("create review lead dev docs")
                self.call(self.question, "Different question")
                self.call(f"{self.reply} found", "Other mailbox")

        saved = self.db.with_suffix(".saved")
        for recreate in (False, True):
            with (
                self.subTest(recreate=recreate),
                patch("link.sleep", side_effect=replace) as pause,
            ):
                self.assert_failure(
                    "--replies-to-key original --wait 1", "lookup_unavailable"
                )
                pause.assert_called_once()
                self.assertEqual(self.db.exists(), recreate)
            if saved.exists():
                saved.replace(self.db)

    def test_wait_requires_one_parent_and_one_bounded_duration(self):
        parent = "--replies-to 1"
        for options in (
            "",
            f"{parent} --replies-to-key original",
            f"{parent} --only 1",
            f"{parent} --ids 1",
            f"{parent} --unanswered",
            f"{parent} --limit 0",
            f"{parent} --after -1",
        ):
            with (
                self.subTest(options=options),
                patch("link.sleep", side_effect=AssertionError),
                self.assertRaises(ValueError),
            ):
                self.call(f"{self.inbox} {options} --wait 1")
        self.assert_failure(f"{parent} --wait 2 --wait 1", "repeated_selector")
        for invalid in (0, -1, 241, 1.5, "private-key"):
            with (
                self.subTest(invalid=invalid),
                redirect_stderr(io.StringIO()) as err,
                self.assertRaises(SystemExit) as stopped,
            ):
                self.call(f"{self.inbox} {parent} --wait={invalid}")
            self.assertEqual(stopped.exception.code, 2)
            self.assertNotIn("private-key", err.getvalue())
