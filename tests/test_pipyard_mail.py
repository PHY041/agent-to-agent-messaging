"""Import synthetic saved reviews into a disposable local mailbox."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

import link
from mail_check import isolated_env
from pipyard_mail import (
    PipyardImportBusy,
    demo,
    pin_exchange,
    resume_exchange,
    save_exchange,
)


class SavedReviewTest(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        root = Path(home.name)
        env = patch.dict(os.environ, isolated_env(root), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.db = root / "work.db"
        self.mail("create work lead desk")
        self.ticket = dict(
            provider="worker",
            id=str(uuid4()),
            receipt="a" * 32,
            key="b" * 32,
            text="Ready? 🌱",
        )
        self.address = (self.db, "work", "lead", "desk")
        self.generation = "e" * 32
        self.saved = dict(self.ticket, status="answered", reply="Ready.")

    def mail(self, command):
        args = link.cli().parse_args(["--db", str(self.db), *command.split()])
        return link.run_mailbox_command(args)

    def save(self, ticket=None, **changes):
        ticket = self.ticket if ticket is None else ticket
        saved = dict(ticket, status="answered", reply="Ready.") | changes
        return save_exchange(self.db, "work", "lead", "desk", ticket, saved)

    def pin(self):
        return pin_exchange(*self.address, self.ticket, generation=self.generation)

    def resume(self, pin, saved):
        return resume_exchange(*self.address, pin, saved, generation=self.generation)

    def test_restart_from_json_pin_preserves_acknowledgement(self):
        before = self.db.read_bytes()
        pin = json.loads(json.dumps(self.pin()))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(set(pin), {"key", "binding"})
        self.assertEqual(pin["key"], self.ticket["key"])
        self.assertIsInstance(pin["binding"], str)
        self.assertTrue(pin["binding"])
        for raw in (*self.ticket.values(), self.generation, *map(str, self.address)):
            self.assertNotIn(raw, pin["binding"])
        first = self.resume(pin, self.saved)
        self.assertEqual(first, dict(question_id=1, reply_id=2, duplicate=False))
        self.mail("ack work 2 --as lead")
        replay = self.resume(pin, self.saved)
        self.assertEqual(replay, dict(first, duplicate=True))
        self.assertEqual(
            self.mail("status work 2")["recipients"], {"lead": "acknowledged"}
        )

    def test_resume_requires_original_entry_and_complete_answer(self):
        before = self.db.read_bytes()
        pin = self.pin()
        for saved in (
            None,
            {},
            dict(self.saved, id=str(uuid4())),
            dict(self.saved, receipt="c" * 32),
            dict(self.saved, key="d" * 32),
            dict(self.saved, text="Different"),
            dict(self.saved, status="pending"),
            dict(self.saved, extra="unknown"),
            dict(self.saved, reply=""),
        ):
            with self.subTest(saved=saved), self.assertRaises(ValueError):
                self.resume(pin, saved)
        for bad in (
            None,
            {},
            dict(pin, extra="unknown"),
            dict(pin, binding=None),
            dict(pin, binding="0" * len(pin["binding"])),
            dict(pin, key="d" * 32),
        ):
            with self.subTest(pin=bad), self.assertRaises(ValueError):
                self.resume(bad, self.saved)
        with self.assertRaises(ValueError):
            self.resume(dict(pin, key="d" * 32), dict(self.saved, key="d" * 32))
        self.assertEqual(self.db.read_bytes(), before)

    def test_pin_requires_same_active_generation_and_destination(self):
        self.mail("create other lead desk")
        before = self.db.read_bytes()
        other = self.db.with_name("other.db")
        other.write_bytes(before)
        pin = self.pin()
        invalid = (None, "", "E" * 32, "e" * 31)
        for gen in invalid:
            with self.subTest(pin=gen), self.assertRaises(ValueError):
                pin_exchange(*self.address, self.ticket, generation=gen)
        for gen in (*invalid, "f" * 32):
            with self.subTest(resume=gen), self.assertRaises(ValueError):
                resume_exchange(*self.address, pin, self.saved, generation=gen)
        for address in (
            (self.db, "other", "lead", "desk"),
            (self.db, "work", "desk", "lead"),
            (other, "work", "lead", "desk"),
        ):
            with self.subTest(address=address), self.assertRaises(ValueError):
                resume_exchange(*address, pin, self.saved, generation=self.generation)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(other.read_bytes(), before)

    def test_file_replaced_just_before_opening_the_writer(self):
        pin = self.pin()
        before = self.db.read_bytes()
        replacement = self.db.with_name("restored.db")
        replacement.write_bytes(before)

        def restore_then_open(args):
            os.replace(replacement, self.db)
            return link.mailbox_transaction(args)

        with patch("pipyard_mail.mailbox_transaction", restore_then_open):
            with self.assertRaises(ValueError):
                self.resume(pin, self.saved)
        self.assertEqual(self.db.read_bytes(), before)

    def test_demo_recovers_only_the_first_pair_in_a_disposable_room(self):
        before = self.db.read_bytes()
        report = demo()
        self.assertEqual(
            report["first"], dict(question_id=1, reply_id=2, duplicate=False)
        )
        self.assertEqual(
            report["second"], dict(question_id=3, reply_id=4, duplicate=False)
        )
        self.assertEqual(report["recovered"], dict(report["first"], duplicate=True))
        self.assertEqual(self.db.read_bytes(), before)

    def test_replay_preserves_acknowledged_reply(self):
        first = self.save()
        self.assertEqual(first, dict(question_id=1, reply_id=2, duplicate=False))
        self.assertEqual(
            self.mail("thread work")["messages"],
            [
                dict(id=1, source="lead", to=["desk"], text="Ready? 🌱", reply_to=None),
                dict(id=2, source="desk", to=["lead"], text="Ready.", reply_to=1),
            ],
        )
        self.mail("ack work 2 --as lead")
        self.assertEqual(self.save(), dict(first, duplicate=True))
        self.assertEqual(self.mail("status work 1")["recipients"], {"desk": "answered"})
        self.assertEqual(
            self.mail("status work 2")["recipients"], {"lead": "acknowledged"}
        )

    @contextmanager
    def blocked(self, mode):
        connect = sqlite3.connect

        def immediate(*args, **kwargs):
            return connect(*args, **(kwargs | {"timeout": 0}))

        with closing(connect(self.db)) as blocker:
            blocker.execute("PRAGMA journal_mode=DELETE")
            blocker.execute(f"BEGIN {mode}")
            # A reader allows both inserts but prevents the writer from committing.
            blocker.execute("SELECT * FROM rooms").fetchall()
            with patch("link.sqlite3.connect", immediate):
                yield

    def assert_busy(self, call):
        with self.assertRaises(sqlite3.OperationalError) as caught:
            call()
        exc = caught.exception
        self.assertIsInstance(exc, PipyardImportBusy)
        self.assertEqual(exc.report["code"], "pipyard_import_busy")
        self.assertIn("unconfirmed", exc.report["error"])
        self.assertIn("Do not resend", exc.report["hint"])
        self.assertIn("Retry only the local import", exc.report["hint"])
        self.assertIn(exc.report["hint"], str(exc))
        for private in (*self.ticket.values(), self.saved["reply"], str(self.db)):
            self.assertNotIn(private, json.dumps(exc.report, ensure_ascii=False))
        return exc

    def test_busy_first_write_and_busy_commit_are_safe_to_retry_locally(self):
        for mode in ("IMMEDIATE", "DEFERRED"):
            with (
                self.subTest(mode=mode),
                self.blocked(mode),
                patch("pipyard_mail.handle", wraps=link.handle) as handle,
            ):
                exc = self.assert_busy(self.save)
                actions = [call.args[1].action for call in handle.call_args_list]
                if mode == "DEFERRED":
                    self.assertEqual(actions[-2:], ["send", "reply"])
                else:
                    self.assertNotIn("send", actions)
                if hasattr(sqlite3, "SQLITE_BUSY"):
                    self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                    self.assertEqual(exc.sqlite_errorname, "SQLITE_BUSY")
            self.assertFalse(self.mail("thread work")["messages"])
        self.assertEqual(self.save(), dict(question_id=1, reply_id=2, duplicate=False))

    def test_busy_read_leaves_acknowledged_pair_alone(self):
        pin = self.pin()
        first = self.resume(pin, self.saved)
        self.mail("ack work 2 --as lead")
        with (
            self.blocked("EXCLUSIVE"),
            patch("pipyard_mail.mailbox_transaction", side_effect=AssertionError),
        ):
            self.assert_busy(lambda: self.resume(pin, self.saved))
        self.assertEqual(self.resume(pin, self.saved), dict(first, duplicate=True))
        self.assertEqual(
            self.mail("status work 2")["recipients"], {"lead": "acknowledged"}
        )
        self.assertEqual(len(self.mail("thread work")["messages"]), 2)

    def test_busy_before_pinning_is_not_an_import(self):
        with self.blocked("EXCLUSIVE"):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.pin()
        self.assertNotIsInstance(caught.exception, PipyardImportBusy)

    def test_busy_codes_take_precedence_over_message_text(self):
        extended = sqlite3.OperationalError("private diagnostic")
        extended.sqlite_errorcode = 517
        extended.sqlite_errorname = "SQLITE_BUSY_SNAPSHOT"
        with patch("pipyard_mail.read_snapshot", side_effect=extended):
            exc = self.assert_busy(self.save)
        self.assertEqual(exc.sqlite_errorcode, 517)
        self.assertEqual(exc.sqlite_errorname, "SQLITE_BUSY_SNAPSHOT")
        self.assertNotIn("private diagnostic", str(exc))
        self.assertTrue(exc.__suppress_context__)

        locked = sqlite3.OperationalError("database is locked")
        locked.sqlite_errorcode = 6
        for other in (
            locked,
            sqlite3.OperationalError("database table is locked"),
            sqlite3.OperationalError("database is locked: other error"),
            sqlite3.OperationalError("disk I/O error"),
            sqlite3.IntegrityError("database is locked"),
        ):
            with (
                self.subTest(error=other),
                patch("pipyard_mail.read_snapshot", side_effect=other),
            ):
                with self.assertRaises(sqlite3.Error) as caught:
                    self.save()
                self.assertIs(caught.exception, other)
        with patch(
            "pipyard_mail.read_snapshot",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assert_busy(self.save)

    def test_replay_recovers_receipt_during_an_unrelated_write(self):
        pin = self.pin()
        first = self.resume(pin, self.saved)
        self.mail("ack work 2 --as lead")
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO rooms VALUES (?, ?)", ("other", '["a","b"]'))
            with patch("pipyard_mail.mailbox_transaction", side_effect=AssertionError):
                expected = dict(first, duplicate=True)
                self.assertEqual(self.resume(pin, self.saved), expected)
                self.assertEqual(self.save(), expected)
                with self.assertRaises(ValueError):
                    self.save(reply="Changed")
                with self.assertRaises(ValueError):
                    self.resume(dict(pin, binding="wrong"), self.saved)
                with self.assertRaises(ValueError):
                    self.save(dict(self.ticket, key="d" * 32))
                with self.assertRaises(ValueError):
                    self.save(dict(self.ticket, receipt="c" * 32))
            self.assertTrue(writer.in_transaction)
            writer.commit()
        self.assertEqual(len(self.mail("thread work")["messages"]), 2)
        self.assertEqual(
            self.mail("status work 2")["recipients"], {"lead": "acknowledged"}
        )

    def test_uncertain_lookup_never_falls_back_to_a_write(self):
        error = link.CliError(link.LOOKUP_UNAVAILABLE)
        with (
            patch("pipyard_mail.handle", side_effect=error),
            patch("pipyard_mail.mailbox_transaction", side_effect=AssertionError),
        ):
            with self.assertRaises(link.CliError) as caught:
                self.save()
        self.assertIs(caught.exception, error)
        self.assertFalse(self.mail("thread work")["messages"])

    def test_replay_stops_when_the_mailbox_is_replaced_before_reading(self):
        self.save()
        copy = self.db.with_name("other.db")
        copy.write_bytes(self.db.read_bytes())

        def restore_then_read(path):
            os.replace(copy, path)
            return link.read_snapshot(path)

        with patch("pipyard_mail.read_snapshot", restore_then_read):
            with self.assertRaisesRegex(ValueError, "Mailbox changed"):
                self.save()

    def test_replay_rejects_a_conflicting_parent_or_unanswered_original(self):
        self.save()
        other = dict(self.ticket, receipt="c" * 32, key="d" * 32)
        self.save(other)
        with self.assertRaises(ValueError):
            self.save(dict(self.ticket, key=other["key"]))
        with closing(sqlite3.connect(self.db)) as writer, writer:
            writer.execute("UPDATE deliveries SET status='pending' WHERE message=1")
        with self.assertRaises(ValueError):
            self.save()
        self.assertEqual(self.save(other)["reply_id"], 4)

    def test_replay_uses_the_original_pair_after_followups(self):
        first = self.save()
        for parent, role in ((1, "desk"), (2, "lead")):
            cmd = f"reply work {parent} --as {role} --key extra-{parent}"
            args = link.cli().parse_args(["--db", str(self.db), *cmd.split()])
            args.text = "Follow-up"
            link.run_mailbox_command(args)
        self.assertEqual(self.save(), dict(first, duplicate=True))
        self.assertEqual(len(self.mail("thread work")["messages"]), 4)

    def test_another_import_can_commit_between_miss_and_write(self):
        @contextmanager
        def import_first(args):
            with patch("pipyard_mail.mailbox_transaction", link.mailbox_transaction):
                self.assertFalse(self.save()["duplicate"])
                self.mail("ack work 2 --as lead")
            with link.mailbox_transaction(args) as conn:
                yield conn

        with patch("pipyard_mail.mailbox_transaction", import_first):
            self.assertEqual(
                self.save(), dict(question_id=1, reply_id=2, duplicate=True)
            )
        self.assertEqual(
            self.mail("status work 2")["recipients"], {"lead": "acknowledged"}
        )

    def test_new_receipt_for_identical_text_gets_its_own_pair(self):
        self.save()
        other = dict(self.ticket, receipt="c" * 32, key="d" * 32)
        self.assertEqual(
            self.save(other), dict(question_id=3, reply_id=4, duplicate=False)
        )
        self.assertEqual(self.save()["reply_id"], 2)
        self.assertEqual(self.save(other)["reply_id"], 4)

    def test_provider_formats_and_text_limits(self):
        formats = {"codex": "d" * 16, "claude": "e" * 12 + ":" + "1" * 15}
        for provider, receipt in formats.items():
            ticket = dict(self.ticket, provider=provider, receipt=receipt)
            ticket.update(key=uuid4().hex, text="q" * 500)
            self.assertFalse(self.save(ticket, reply="r" * 2000)["duplicate"])

    def test_saved_result_must_match_the_original_ticket(self):
        before = self.db.read_bytes()
        for change in (
            dict(provider="codex"),
            dict(id=str(uuid4())),
            dict(receipt="c" * 32),
            dict(key="d" * 32),
            dict(text="Different"),
            dict(status="pending"),
            dict(command="extra"),
            dict(reply=" "),
            dict(reply="a\nb"),
            dict(reply="r" * 2001),
            dict(reply=None),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.save(**change)
        self.assertEqual(self.db.read_bytes(), before)

    def test_invalid_even_if_both_inputs_agree(self):
        before = self.db.read_bytes()
        for change in (
            dict(provider="other"),
            dict(id="not-a-uuid"),
            dict(id="A" * 8 + self.ticket["id"][8:]),
            dict(key="G" * 32),
            dict(receipt="a" * 16),
            dict(provider="codex"),
            dict(provider="claude", receipt="a" * 12 + ":" + "1" * 16),
            dict(provider="claude", receipt="a" * 12 + ":١"),
            dict(command="extra"),
            dict(text="  /help"),
            dict(text=" !run"),
            dict(text=" "),
            dict(text="a\tb"),
            dict(text="q" * 501),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.save(dict(self.ticket, **change))
        self.assertEqual(self.db.read_bytes(), before)

    def test_unknown_or_repeated_role_is_rejected(self):
        saved = dict(self.ticket, status="answered", reply="Ready.")
        before = self.db.read_bytes()
        addresses = ("other lead desk", "work lead lead", "work x desk", "work lead x")
        for address in addresses:
            with self.subTest(address=address), self.assertRaises(ValueError):
                save_exchange(self.db, *address.split(), self.ticket, saved)
        self.assertEqual(self.db.read_bytes(), before)

    def test_replay_cannot_change_reply_receipt_or_retry_key(self):
        self.save()
        before = self.db.read_bytes()
        with self.assertRaises(ValueError):
            self.save(reply="Changed")
        with self.assertRaises(ValueError):
            self.save(dict(self.ticket, key="d" * 32))
        with self.assertRaises(ValueError):
            self.save(dict(self.ticket, receipt="c" * 32))
        self.assertEqual(self.db.read_bytes(), before)

    def test_simultaneous_imports_commit_once(self):
        start = Barrier(3, timeout=10)

        def save(_):
            start.wait()
            return self.save()

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(save, range(3)))
        first = dict(question_id=1, reply_id=2, duplicate=False)
        self.assertCountEqual(results, [first] + [dict(first, duplicate=True)] * 2)
        self.assertEqual(len(self.mail("thread work")["messages"]), 2)

    def test_reply_failure_rolls_back_question_and_delivery(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                """CREATE TRIGGER reject_reply BEFORE INSERT ON messages
                   WHEN NEW.reply_to IS NOT NULL
                   BEGIN SELECT RAISE(ABORT, 'reply refused'); END"""
            )
            with self.assertRaises((sqlite3.IntegrityError, ValueError)):
                self.save()
            for table in ("messages", "deliveries"):
                self.assertEqual(db.execute(f"SELECT * FROM {table}").fetchall(), [])
            db.execute("DROP TRIGGER reject_reply")
        self.assertEqual(self.save(), dict(question_id=1, reply_id=2, duplicate=False))
