"""Offline file exchanges using a fresh mailbox and private folder per test."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from file_drop import (
    CollectionError,
    ExportUnavailable,
    exchange,
    mailbox,
    read_file,
    read_one,
)
from mail_check import isolated_env


class FileDropTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "room.db"
        mailbox(self.db, "create", "desk", "lead", "writer", "reviewer")
        self.question = "可以发布了吗？"
        self.mid = self.send("first")
        export = exchange(self.db, "desk", "writer", self.mid, self.root, "export")
        self.box = Path(export["folder"])
        self.assertEqual(self.box.parent, self.root.resolve())
        self.reply = self.box / "reply.json"
        question = json.loads((self.box / "question.json").read_text(encoding="utf8"))
        self.assertEqual(question["question"], self.question)
        self.answer = {"ticket": question["ticket"], "reply": "Ready 🌱"}
        self.write(self.answer)

    def send(self, key):
        return mailbox(
            self.db,
            "send",
            "desk",
            "--from",
            "lead",
            "--to",
            "writer",
            "reviewer",
            "--key",
            key,
            body=self.question,
        )["id"]

    def write(self, value):
        self.reply.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")

    def collect(self, role="writer", mid=None, **options):
        return exchange(
            self.db, "desk", role, mid or self.mid, self.box, "collect", **options
        )

    def retry_export(self, parent=None):
        return exchange(
            self.db, "desk", "writer", self.mid, parent or self.root, "export"
        )

    def test_retry_checks_original_question_without_reading_or_replacing_reply(self):
        path = self.box / "question.json"
        original = path.read_bytes()
        data = json.loads(original)
        reply = self.reply.read_bytes()
        before = self.db.read_bytes()
        with patch("file_drop.read_file", wraps=read_file) as reads:
            self.assertEqual(
                self.retry_export(),
                {"folder": str(self.box), "status": "already_prepared"},
            )
            reads.assert_called_once_with(path)
        for bad in (
            json.dumps(dict(data, question="Different")).encode(),
            json.dumps(dict(data, ticket="wrong")).encode(),
            json.dumps(dict(data, extra=True)).encode(),
            b'{"ticket":"ignored",' + original[1:],
            b"\xff",
            b"[" * 1200 + b"]" * 1200,
            original.ljust(16385, b" "),
        ):
            path.write_bytes(bad)
            for operation in (self.retry_export, self.collect):
                with (
                    self.subTest(size=len(bad), action=operation.__name__),
                    self.assertRaises(ValueError),
                ):
                    operation()
            self.assertEqual(path.read_bytes(), bad)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(self.reply.read_bytes(), reply)
        path.write_bytes(original)
        self.assertEqual(self.retry_export()["folder"], str(self.box))
        first = self.collect()
        self.assertFalse(first["duplicate"])
        self.assertEqual(self.collect(), dict(id=first["id"], duplicate=True))

    def test_retry_uses_original_parent_and_rejects_a_moved_folder(self):
        other = self.root / "other"
        other.mkdir()
        before = self.db.read_bytes()
        with patch("file_drop.read_file", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                self.retry_export(other)
            moved = self.box.rename(other / self.box.name)
            with self.assertRaises(ValueError):
                self.retry_export()
            self.assertFalse(self.box.exists())
            self.assertEqual(list(other.iterdir()), [moved])
            moved.rename(self.box)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(self.retry_export()["status"], "already_prepared")

    def test_retry_rejects_symlinks_to_intact_question_or_folder(self):
        path = self.box / "question.json"
        saved = path.rename(self.root / "saved.json")
        try:
            path.symlink_to(saved)
        except (OSError, NotImplementedError):
            self.skipTest("File symlinks are unavailable")
        with self.assertRaises(ValueError):
            self.retry_export()
        path.unlink()
        saved.rename(path)
        moved = self.box.rename(self.root / "moved")
        self.box.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.retry_export()

    def cli(self, action, *options, mid=None):
        script = Path(__file__).resolve().parents[1] / "file_drop.py"
        command = [
            sys.executable,
            "-I",
            "-B",
            "-S",
            str(script),
            "--db",
            str(self.db),
            action,
            "desk",
            "writer",
            str(self.mid if mid is None else mid),
            str(self.root if action == "export" else self.box),
            *options,
        ]
        return subprocess.run(
            command,
            cwd=self.root,
            env=isolated_env(self.root.resolve()),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )

    def test_cli_rejects_repeated_database_before_export_or_collect(self):
        before = self.db.read_bytes()
        other = self.root / "second.db"
        other.write_bytes(before)
        for action in ("export", "collect"):
            with self.subTest(action=action):
                result = self.cli(action, "--db", str(other))
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)
                self.assertIn(b"--db", result.stderr.splitlines()[-1])
                for marker in (b"room.db", b"second.db", b"Traceback"):
                    self.assertNotIn(marker, result.stderr)
                self.assertEqual(self.db.read_bytes(), before)
                self.assertEqual(other.read_bytes(), before)

    def test_cli_retry_preserves_binding_and_reports_only_the_failed_step(self):
        before = self.db.read_bytes()
        for part, target in (
            ("question", self.box / "question.json"),
            ("folder", self.box),
        ):
            saved = target.rename(self.root / f"saved-{part}")
            result = self.cli("export")
            self.assertEqual(result.returncode, 1)
            self.assertFalse(result.stdout)
            report = json.loads(result.stderr)
            self.assertEqual(report["code"], f"export_{part}_unavailable")
            self.assertIn("reply.json", report["hint"])
            for private in (
                str(self.box),
                str(self.root),
                self.answer["ticket"],
                self.question,
                self.answer["reply"],
            ):
                self.assertNotIn(private, str(report))
            self.assertFalse(target.exists())
            saved.rename(target)
        retry = self.cli("export")
        self.assertEqual(retry.returncode, 0)
        self.assertFalse(retry.stderr)
        self.assertEqual(
            json.loads(retry.stdout),
            dict(folder=str(self.box), status="already_prepared"),
        )
        self.assertEqual(self.db.read_bytes(), before)

    def assert_collect_error(self, code, *options):
        before = self.db.read_bytes()
        result = self.cli("collect", *options)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        report = json.loads(result.stderr)
        self.assertEqual(set(report), {"code", "error", "hint"})
        self.assertEqual(report["code"], code)
        for private in (
            str(self.root),
            self.box.name,
            self.question,
            *self.answer.values(),
        ):
            self.assertNotIn(private, str(report))
        self.assertEqual(before, self.db.read_bytes())

    def test_cli_wait_expires_without_delivery_and_leaves_the_folder_usable(self):
        staged = self.reply.rename(self.root / "staged.json")
        self.assert_collect_error("reply_timeout", "--wait", "1")
        self.assertFalse(self.reply.exists())
        self.assert_collect_error("reply_pending")
        staged.rename(self.reply)
        for duplicate in (False, True):
            result = self.cli("collect", "--wait", "240")
            self.assertEqual(result.returncode, 0)
            self.assertFalse(result.stderr)
            self.assertEqual(
                json.loads(result.stdout), dict(id=self.mid + 1, duplicate=duplicate)
            )

    def test_wait_is_explicit_and_bounded_before_mailbox_access(self):
        for action, seconds in (
            ("export", "1"),
            ("collect", "0"),
            ("collect", "-1"),
            ("collect", "241"),
            ("collect", "1.5"),
            ("collect", "inf"),
        ):
            with self.subTest(seconds=seconds):
                result = self.cli(action, "--wait", seconds)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)
        with patch("file_drop.mailbox") as calls:
            for wait in (0, True, 241, 1.5):
                with self.assertRaises(ValueError):
                    self.collect(wait=wait)
            calls.assert_not_called()

    def test_if_unanswered_requires_a_boolean_before_mailbox_access(self):
        with patch("file_drop.mailbox") as calls:
            for action, folder in (("export", self.root), ("collect", self.box)):
                args = (self.db, "desk", "writer", self.mid, folder, action)
                for flag in (None, 0, 1, "false"):
                    with (
                        self.subTest(action=action, flag=flag),
                        self.assertRaises(ValueError),
                    ):
                        exchange(*args, if_unanswered=flag)
            calls.assert_not_called()

    def assert_no_new_export(self, mid, code):
        before = self.db.read_bytes()
        entries = set(self.root.iterdir())
        result = self.cli("export", "--if-unanswered", mid=mid)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        self.assertEqual(json.loads(result.stderr), CollectionError(code).report)
        self.assertEqual(set(self.root.iterdir()), entries)
        self.assertEqual(self.db.read_bytes(), before)

    def test_guarded_new_export_skips_a_manual_answer_but_plain_export_allows_it(self):
        mid = self.send("second")
        args = ("reply", "desk", str(mid), "--as", "writer", "--key", "manual")
        mailbox(self.db, *args, body=self.answer["reply"])
        self.assert_no_new_export(mid, "reply_already_recorded")
        plain = self.cli("export", mid=mid)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(json.loads(plain.stdout)["status"], "prepared")

    def test_guarded_export_checks_only_this_recipient_and_question(self):
        self.collect()
        args = (self.db, "desk", "reviewer", self.mid, self.root, "export")
        other = exchange(*args, if_unanswered=True)
        self.assertEqual(other["status"], "prepared")
        mid = self.send("second")
        mailbox(self.db, "ack", "desk", str(mid), "--as", "writer")
        result = self.cli("export", "--if-unanswered", mid=mid)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "prepared")
        states = mailbox(self.db, "status", "desk", str(mid))["recipients"]
        self.assertEqual(states, {"writer": "acknowledged", "reviewer": "pending"})

    def test_guarded_export_still_verifies_an_existing_handoff_after_answer(self):
        self.collect()
        result = self.cli("export", "--if-unanswered")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = dict(folder=str(self.box), status="already_prepared")
        self.assertEqual(json.loads(result.stdout), expected)
        (self.box / "question.json").write_bytes(b"{}")
        failed = self.cli("export", "--if-unanswered")
        self.assertEqual(failed.returncode, 1)
        self.assertFalse(failed.stdout)
        self.assertEqual(
            json.loads(failed.stderr)["code"], "export_question_unavailable"
        )

    def test_guarded_export_rejects_an_answered_receipt_without_a_reply(self):
        mid = self.send("second")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "UPDATE deliveries SET status='answered' WHERE message=? AND role='writer'",
                (mid,),
            )
        self.assert_no_new_export(mid, "export_unconfirmed")

    def test_guarded_export_rechecks_after_the_inbox_read(self):
        def race(local, room, role, mid):
            message = read_one(local, room, role, mid)
            local("reply", room, str(mid), "--as", role, "--key=earlier", body="Done")
            return message

        args = (self.db, "desk", "reviewer", self.mid, self.root, "export")
        with (
            patch("file_drop.read_one", new=race),
            patch("file_drop.tempfile.mkdtemp", side_effect=AssertionError),
            self.assertRaises(CollectionError) as caught,
        ):
            exchange(*args, if_unanswered=True)
        self.assertEqual(caught.exception.report["code"], "reply_already_recorded")

    def test_rejected_export_binding_does_not_leave_a_second_question(self):
        mid = self.send("second")
        args = (self.db, "desk", "writer", mid, self.root, "export")
        entries = set(self.root.iterdir())
        before = self.db.read_bytes()
        with patch("file_drop.secrets.token_hex", return_value=self.answer["ticket"]):
            for guarded in (True, False):
                with self.assertRaises(sqlite3.IntegrityError):
                    exchange(*args, if_unanswered=guarded)
                self.assertEqual(set(self.root.iterdir()), entries)
                self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(self.retry_export()["folder"], str(self.box))
        result = exchange(*args, if_unanswered=True)
        self.assertEqual(result["status"], "prepared")
        added = {p.resolve() for p in set(self.root.iterdir()) - entries}
        self.assertEqual(added, {Path(result["folder"])})

    def test_guarded_collect_checks_once_and_replays_only_a_matching_file(self):
        staged = self.reply.rename(self.root / "staged.json")
        with (
            patch("file_drop.sleep", side_effect=AssertionError),
            self.assertRaises(CollectionError) as caught,
        ):
            self.collect(if_unanswered=True)
        self.assertEqual(caught.exception.report["code"], "reply_pending")
        self.assert_collect_error("reply_pending", "--if-unanswered")
        self.reply.write_bytes(b"{")
        self.assert_collect_error("reply_invalid", "--if-unanswered")
        staged.replace(self.reply)

        for extra, duplicate in (([], False), ([], True), (["--wait", "1"], True)):
            result = self.cli("collect", "--if-unanswered", *extra)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(result.stdout), dict(id=self.mid + 1, duplicate=duplicate)
            )
        self.write(dict(self.answer, reply="Changed"))
        self.assert_collect_error("collection_unconfirmed", "--if-unanswered")
        self.reply.unlink()
        self.assert_collect_error("reply_already_recorded", "--if-unanswered")

    def test_wait_for_delayed_reply_releases_locks_and_reads_inbox_once(self):
        staged = self.reply.rename(self.root / "staged.json")
        pauses = []

        def publish(delay):
            self.assertGreater(delay, 0)
            pauses.append(delay)
            with closing(sqlite3.connect(self.db, timeout=0)) as conn, conn:
                conn.execute("BEGIN EXCLUSIVE")
            if len(pauses) == 1:
                mailbox(self.db, "ack", "desk", str(self.mid), "--as", "writer")
            else:
                staged.rename(self.reply)

        with (
            patch("file_drop.sleep", side_effect=publish),
            patch("file_drop.mailbox", wraps=mailbox) as calls,
        ):
            first = self.collect(wait=3)
        self.assertEqual(len(pauses), 2)
        self.assertEqual([c.args[1] for c in calls.call_args_list], ["inbox", "reply"])
        self.assertFalse(first["duplicate"])
        self.assertEqual(self.collect(), dict(first, duplicate=True))

    def test_wait_does_not_collect_after_deadline_even_with_a_valid_file(self):
        staged = self.reply.rename(self.root / "staged.json")
        before = self.db.read_bytes()
        now = 0

        def wake(delay):
            nonlocal now
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, 1 - now)
            now += delay
            if now == 1:
                staged.rename(self.reply)

        with (
            patch("file_drop.monotonic", side_effect=lambda: now),
            patch("file_drop.sleep", side_effect=wake),
            self.assertRaises(CollectionError) as caught,
        ):
            self.collect(wait=1)
        self.assertEqual(caught.exception.report["code"], "reply_timeout")
        self.assertTrue(self.reply.exists())

        def slow_read(*_):
            nonlocal now
            now += 1
            return self.answer["reply"]

        with (
            patch("file_drop.monotonic", side_effect=lambda: now),
            patch("file_drop._read_reply", side_effect=slow_read),
            self.assertRaises(CollectionError) as caught,
        ):
            self.collect(wait=1)
        self.assertEqual(caught.exception.report["code"], "reply_timeout")
        self.assertEqual(self.db.read_bytes(), before)

    def test_wait_stops_on_invalid_reply_or_changed_handoff(self):
        before = self.db.read_bytes()
        self.reply.write_bytes(b"{")
        with (
            patch("file_drop.sleep", side_effect=AssertionError),
            self.assertRaises(CollectionError) as caught,
        ):
            self.collect(wait=3)
        self.assertEqual(caught.exception.report["code"], "reply_invalid")
        self.reply.unlink()

        def replace_question(_):
            self.write(self.answer)
            (self.box / "question.json").write_bytes(b"{}")

        with (
            patch("file_drop.sleep", side_effect=replace_question),
            self.assertRaises(ExportUnavailable) as caught,
        ):
            self.collect(wait=3)
        self.assertEqual(caught.exception.report["code"], "export_question_unavailable")
        self.assertEqual(self.db.read_bytes(), before)

    def test_wait_rechecks_receipt_and_binding_when_the_file_appears(self):
        self.reply.unlink()

        def change_ticket(_):
            self.write(self.answer)
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("UPDATE exports SET ticket='changed'")

        with (
            patch("file_drop.sleep", side_effect=change_ticket),
            self.assertRaises(CollectionError) as caught,
        ):
            self.collect(wait=3)
        self.assertEqual(caught.exception.report["code"], "collection_unconfirmed")
        self.assertEqual(
            mailbox(self.db, "inbox", "desk", "--as", "lead")["messages"], []
        )

    def test_wait_stops_if_the_recipient_answers_elsewhere_before_arrival(self):
        staged = self.reply.rename(self.root / "staged.json")

        def answer_elsewhere(_):
            mailbox(
                self.db,
                "reply",
                "desk",
                str(self.mid),
                "--as",
                "writer",
                "--key",
                "direct",
                body="Already handled",
            )
            staged.rename(self.reply)

        with (
            patch("file_drop.sleep", side_effect=answer_elsewhere),
            self.assertRaises(CollectionError) as caught,
        ):
            self.collect(wait=3)
        self.assertEqual(caught.exception.report["code"], "reply_already_recorded")
        answers = mailbox(
            self.db, "inbox", "desk", "--as", "lead", "--replies-to-key", "first"
        )
        self.assertEqual([m["text"] for m in answers["messages"]], ["Already handled"])

    def test_guarded_reply_never_treats_uncertain_output_as_an_existing_answer(self):
        report = CollectionError("reply_already_recorded").report
        exact = json.dumps(report) + "\n"
        for rc, stdout, stderr in (
            (1, "", json.dumps(dict(code=report["code"]))),
            (1, "", json.dumps(dict(report, hint="private log")) + "\n"),
            (1, "", exact + "private log"),
            (1, "", '{"code":"bad",' + exact[1:]),
            (1, "extra", exact),
            (2, "", exact),
        ):
            with (
                self.subTest(rc=rc, stderr=stderr),
                patch(
                    "file_drop.subprocess.run",
                    return_value=subprocess.CompletedProcess([], rc, stdout, stderr),
                ),
                self.assertRaises(ValueError) as caught,
            ):
                mailbox(
                    self.db,
                    "reply",
                    "desk",
                    str(self.mid),
                    "--as",
                    "writer",
                    "--key=answer",
                    "--if-unanswered",
                    body="Test",
                )
            self.assertNotIsInstance(caught.exception, CollectionError)
            self.assertNotIn("private log", str(caught.exception))

    def test_only_an_exact_guarded_reply_failure_confirms_no_transaction(self):
        report = CollectionError("reply_not_started").report
        exact = json.dumps(report) + "\n"
        args = ("reply", "desk", str(self.mid), "--as", "writer", "--key=a")
        guarded = (*args, "--if-unanswered")
        with patch(
            "file_drop.subprocess.run",
            return_value=subprocess.CompletedProcess([], 1, "", exact),
        ):
            with self.assertRaises(CollectionError) as caught:
                mailbox(self.db, *guarded, body="Test")
            self.assertEqual(caught.exception.report, report)
        for command, rc, stdout, stderr in (
            (args, 1, "", exact),
            (("send", "--if-unanswered"), 1, "", exact),
            (guarded, 1, "", exact + "private"),
            (guarded, 1, "", json.dumps({"code": "reply_not_started"}) + "\n"),
            (guarded, 1, "partial", exact),
            (guarded, 2, "", exact),
        ):
            with (
                self.subTest(command=command, rc=rc, stderr=stderr),
                patch(
                    "file_drop.subprocess.run",
                    return_value=subprocess.CompletedProcess([], rc, stdout, stderr),
                ),
                self.assertRaises(ValueError) as error,
            ):
                mailbox(self.db, *command, body="Test")
            self.assertNotIsInstance(error.exception, CollectionError)
            self.assertNotIn("private", str(error.exception))

    def assert_guarded_at_commit(self, **collect_options):
        def race(db, action, *args, **options):
            if action == "reply":
                mailbox(
                    db,
                    "reply",
                    "desk",
                    str(self.mid),
                    "--as",
                    "writer",
                    "--key",
                    "earlier",
                    body=self.answer["reply"],
                )
            return mailbox(db, action, *args, **options)

        with (
            patch("file_drop.mailbox", new=race),
            self.assertRaises(CollectionError) as caught,
        ):
            self.collect(**collect_options)
        self.assertEqual(caught.exception.report["code"], "reply_already_recorded")
        answers = mailbox(
            self.db, "inbox", "desk", "--as", "lead", "--replies-to-key", "first"
        )
        self.assertEqual(
            [m["text"] for m in answers["messages"]], [self.answer["reply"]]
        )

    def test_wait_with_an_existing_file_checks_for_another_reply_at_commit(self):
        self.assert_guarded_at_commit(wait=3)
        self.assert_collect_error("reply_already_recorded", "--wait", "1")

    def test_immediate_guard_stops_a_second_answer_but_plain_collect_allows_it(self):
        self.assert_guarded_at_commit(if_unanswered=True)
        self.assert_collect_error("reply_already_recorded", "--if-unanswered")
        plain = self.cli("collect")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(
            json.loads(plain.stdout), dict(id=self.mid + 2, duplicate=False)
        )

    def test_cli_waits_only_for_an_unanswered_role_with_an_intact_export(self):
        staged = self.reply.rename(self.root / "staged.json")
        # Another recipient has already answered the very same original.
        mailbox(
            self.db,
            "reply",
            "desk",
            str(self.mid),
            "--as",
            "reviewer",
            "--key",
            "review",
            body="Separate answer",
        )
        self.assert_collect_error("reply_pending")
        mailbox(self.db, "ack", "desk", str(self.mid), "--as", "writer")
        self.assert_collect_error("reply_pending")
        question = self.box / "question.json"
        saved = question.rename(self.root / "saved.json")
        self.assert_collect_error("export_question_unavailable")
        saved.rename(question)
        staged.rename(self.reply)
        first = json.loads(self.cli("collect", "--if-unanswered").stdout)
        self.assertFalse(first["duplicate"])
        self.assertEqual(
            json.loads(self.cli("collect").stdout), dict(first, duplicate=True)
        )
        self.reply.rename(staged)
        self.assert_collect_error("reply_already_recorded")
        self.assertFalse(self.reply.exists())
        answers = mailbox(
            self.db, "inbox", "desk", "--as", "lead", "--replies-to-key", "first"
        )
        self.assertEqual(
            [row["source"] for row in answers["messages"]], ["reviewer", "writer"]
        )

    def test_cli_bad_reply_is_never_a_signal_to_wait(self):
        saved = self.reply.rename(self.root / "saved-reply.json")
        self.reply.mkdir()
        self.assert_collect_error("reply_invalid")
        self.reply.rmdir()
        saved.rename(self.reply)
        for bad in (
            b"{",
            b"\xff",
            b"[" * 1200 + b"]" * 1200,
            json.dumps(dict(self.answer, ticket="other")).encode(),
            json.dumps(dict(self.answer, reply=" ")).encode(),
            json.dumps(dict(self.answer, reply="x" * 2001)).encode(),
        ):
            with self.subTest(size=len(bad)):
                self.reply.write_bytes(bad)
                self.assert_collect_error("reply_invalid")
                self.assertEqual(self.reply.read_bytes(), bad)

    def test_dangling_reply_link_is_not_pending(self):
        self.reply.rename(self.root / "saved-reply.json")
        try:
            self.reply.symlink_to(self.root / "not-written")
        except (OSError, NotImplementedError):
            self.skipTest("File symlinks are unavailable")
        self.assert_collect_error("reply_invalid")

    def test_unreadable_or_disappearing_file_never_means_pending(self):
        for failure in (
            PermissionError("private path"),
            FileNotFoundError("after probe"),
        ):
            with (
                self.subTest(failure=failure),
                patch(
                    "file_drop.read_file",
                    side_effect=[read_file(self.box / "question.json"), failure],
                ),
                self.assertRaises(CollectionError) as caught,
            ):
                self.collect()
            self.assertEqual(caught.exception.report["code"], "reply_unavailable")
            self.assertNotIn(str(failure), str(caught.exception.report))

    def test_missing_file_rechecks_folder_and_binding_before_waiting(self):
        def move_folder(*_):
            self.box.rename(self.root / "parked")

        with (
            patch("file_drop._read_reply", new=move_folder),
            self.assertRaises(ExportUnavailable),
        ):
            self.collect()
        (self.root / "parked").rename(self.box)

        def change_binding(*_):
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("UPDATE exports SET ticket='changed'")

        with (
            patch("file_drop._read_reply", new=change_binding),
            self.assertRaises(CollectionError) as caught,
        ):
            self.collect()
        self.assertEqual(caught.exception.report["code"], "collection_unconfirmed")

    def test_conflicting_collect_does_not_signal_wait_or_replace_answer(self):
        first = self.collect()
        self.write(dict(self.answer, reply="Changed"))
        self.assert_collect_error("collection_unconfirmed")
        self.write(self.answer)
        self.assertEqual(self.collect(), dict(first, duplicate=True))

    def test_reply_is_addressed_once_and_changed_replay_fails(self):
        first = self.collect()
        self.assertFalse(first["duplicate"])
        again = self.collect()
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["id"], first["id"])
        self.write(dict(self.answer, reply="Changed"))
        with self.assertRaises(ValueError):
            self.collect()
        replies = mailbox(self.db, "inbox", "desk", "--as", "lead")["messages"]
        self.assertEqual(
            replies,
            [
                {
                    "id": first["id"],
                    "source": "writer",
                    "to": ["lead"],
                    "text": self.answer["reply"],
                    "reply_to": self.mid,
                }
            ],
        )
        states = mailbox(self.db, "status", "desk", str(self.mid))["recipients"]
        self.assertEqual(states, {"writer": "answered", "reviewer": "pending"})

    def test_ticket_is_bound_to_exact_recipient_and_message(self):
        # Both recipients genuinely received both questions, with identical bodies.
        other = self.send("second")
        for role, mid in [
            ("reviewer", self.mid),
            ("writer", other),
            ("reviewer", other),
        ]:
            with self.subTest(role=role, mid=mid), self.assertRaises(ValueError):
                self.collect(role, mid)
        self.assertEqual(
            mailbox(self.db, "inbox", "desk", "--as", "lead")["messages"], []
        )
        self.assertFalse(self.collect()["duplicate"])

    def test_export_and_collect_read_only_the_selected_group_question(self):
        self.question = "Later question"
        later = self.send("later")
        fetched = []

        def observed(db, action, *args, **kwargs):
            result = mailbox(db, action, *args, **kwargs)
            if action == "inbox":
                fetched.append([row["id"] for row in result["messages"]])
            return result

        with patch("file_drop.mailbox", observed):
            again = exchange(self.db, "desk", "writer", self.mid, self.root, "export")
            self.assertEqual(again["status"], "already_prepared")
            self.assertFalse(self.collect()["duplicate"])
            self.assertTrue(self.collect()["duplicate"])
        self.assertEqual(fetched, [[self.mid]] * 3)
        states = mailbox(self.db, "status", "desk", str(later))["recipients"]
        self.assertEqual(states, {"writer": "pending", "reviewer": "pending"})

    def test_sender_cannot_export_or_reply_to_own_message(self):
        for action, folder in [("export", self.root), ("collect", self.box)]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                exchange(self.db, "desk", "lead", self.mid, folder, action)

    def test_wrong_ticket_and_malformed_answers_are_rejected(self):
        token = self.answer["ticket"]
        wrong = ("0" if token[0] != "0" else "1") + token[1:]
        for bad in [
            dict(self.answer, ticket=wrong),
            dict(self.answer, reply=123),
            dict(self.answer, reply="Ready\n"),
            dict(self.answer, reply="Ready\r\n"),
            dict(self.answer, extra=True),
            {"ticket": token},
            [self.answer],
        ]:
            self.write(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.collect()
        self.assertEqual(
            mailbox(self.db, "inbox", "desk", "--as", "lead")["messages"], []
        )

    def test_oversized_file_even_when_valid_json(self):
        # Whitespace padding isolates the file size check from the message length limit.
        self.reply.write_bytes(json.dumps(self.answer).encode().ljust(16385, b" "))
        with self.assertRaises(ValueError):
            self.collect()

    def test_reject_ambiguous_fields_before_delivery(self):
        question = self.box / "question.json"
        for path, field in (
            (question, '"extra":true'),
            (question, '"question":"Other question"'),
            (question, '"ticket":"different"'),
            (self.reply, '"ticket":"different"'),
            (self.reply, r'"repl\u0079":"Other answer"'),
        ):
            original = path.read_text(encoding="utf8")
            # The last value is valid, so accepting it would hide the first field.
            path.write_text("{" + field + "," + original[1:], encoding="utf8")
            with (
                self.subTest(file=path.name, field=field),
                self.assertRaises(ValueError),
            ):
                self.collect()
            path.write_text(original, encoding="utf8")
        self.assertEqual(
            mailbox(self.db, "inbox", "desk", "--as", "lead")["messages"], []
        )
        self.assertFalse(self.collect()["duplicate"])

    def test_nested_duplicate_even_with_a_custom_hook(self):
        self.reply.write_text('{"message":{"text":"x","text":"x"}}', encoding="utf8")
        for hook in (None, dict):
            with self.subTest(hook=hook), self.assertRaises(ValueError):
                read_file(self.reply, object_pairs_hook=hook)

    def test_symlinked_reply_is_rejected(self):
        target = self.reply.rename(self.root / "other.json")
        try:
            self.reply.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("File symlinks are unavailable")
        with self.assertRaises(ValueError):
            self.collect()
