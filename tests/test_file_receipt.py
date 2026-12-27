"""Recover a file handoff receipt from the mailbox after the folder is gone."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import file_drop
from mail_check import isolated_env, isolated_mailbox


class FileReceiptTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db = self.root / "demo.db"
        self.local = isolated_mailbox(self.root)
        self.local("create", "demo", "lead", "dev", "docs")
        self.mid = self.send("question")
        self.address = (self.db, "demo", "dev", self.mid)
        export = file_drop.exchange(*self.address, self.root, "export")
        self.box = Path(export["folder"])

    def send(self, key):
        args = ("send", "demo", "--from", "lead", "--to", "dev", "docs")
        return self.local(*args, "--key", key, body="Private question")["id"]

    def reply(self, key, role="dev", mid=None):
        args = ("reply", "demo", str(mid or self.mid), "--as", role)
        return self.local(*args, "--key", key, body="Private answer")["id"]

    def cli(self, *extra, action="status"):
        script = Path(file_drop.__file__).resolve()
        command = [sys.executable, "-B", "-I", "-S", script, "--db", self.db]
        return subprocess.run(
            [*command, action, "demo", "dev", str(self.mid), *extra],
            cwd=self.root,
            env=isolated_env(self.root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_only_this_recipient_and_parent_count(self):
        self.reply(f"file:{self.mid}", role="docs")
        self.reply("different", mid=self.send("other"))
        expected = dict(
            message_id=self.mid,
            delivery="pending",
            reply_ids=[],
            file_key_reply_id=None,
        )
        self.assertEqual(file_drop.collection_status(*self.address), expected)
        self.local("ack", "demo", str(self.mid), "--as", "dev")
        expected.update(delivery="acknowledged")
        self.assertEqual(file_drop.collection_status(*self.address), expected)
        expected.update(delivery="answered", reply_ids=[self.reply("ordinary")])
        self.assertEqual(file_drop.collection_status(*self.address), expected)

    def test_recover_file_key_and_followup_after_moving_export(self):
        question = json.loads((self.box / "question.json").read_text(encoding="utf8"))
        answer = dict(ticket=question["ticket"], reply="Private answer")
        (self.box / "reply.json").write_text(json.dumps(answer), encoding="utf8")
        receipt = file_drop.exchange(
            *self.address, self.box, "collect", if_unanswered=True
        )
        rid = receipt["id"]
        followup = self.reply("followup")
        self.box.rename(self.root / "archive")
        before = self.db.read_bytes()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            dict(
                message_id=self.mid,
                delivery="answered",
                reply_ids=[rid, followup],
                file_key_reply_id=rid,
            ),
        )
        self.assertFalse(self.box.exists())
        self.assertEqual(self.db.read_bytes(), before)

    def test_one_read_only_metadata_snapshot(self):
        self.reply(f"file:{self.mid}")
        connect = sqlite3.connect
        private = {"body", "ticket", "directory"}
        transactions = []

        def authorize(action, table, column, *_):
            if action == sqlite3.SQLITE_TRANSACTION:
                transactions.append(table)
            if action == sqlite3.SQLITE_READ and column in private:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def checked(database, **kwargs):
            self.assertIn("mode=ro", database)
            self.assertTrue(kwargs["uri"])
            conn = connect(database, **kwargs)
            conn.set_authorizer(authorize)
            return conn

        with (
            patch("file_drop.sqlite3.connect", side_effect=checked) as opened,
            patch("file_drop.read_file", side_effect=AssertionError),
            patch("file_drop.mailbox", side_effect=AssertionError),
        ):
            status = file_drop.collection_status(*self.address)
        self.assertEqual(status["delivery"], "answered")
        opened.assert_called_once()
        self.assertEqual(transactions.count("BEGIN"), 1)

    def test_only_exported_addresses_allow_receipts(self):
        for room, role, mid in (
            ("demo", "docs", self.mid),
            ("other", "dev", self.mid),
            ("demo", "lead", self.mid),
            ("demo", "dev", self.send("unexported")),
            ("demo", "dev", True),
            ("demo", "dev", 2**63),
        ):
            with self.subTest(room=room, role=role, mid=mid):
                with self.assertRaises(file_drop.CollectionError) as caught:
                    file_drop.collection_status(self.db, room, role, mid)
                self.assertEqual(caught.exception.report["code"], "receipt_unavailable")

    def assert_unavailable(self):
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        self.assertEqual(
            json.loads(result.stderr),
            file_drop.CollectionError("receipt_unavailable").report,
        )

    def test_wrong_parent_file_key_is_ambiguous_even_with_an_ordinary_reply(self):
        self.reply("ordinary")
        self.reply(f"file:{self.mid}", mid=self.send("other"))
        self.assert_unavailable()

    def test_ambiguous_file_key_in_a_damaged_mailbox_is_never_guessed(self):
        key = f"file:{self.mid}"
        self.reply(key)
        other = self.reply("other")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            # Simulate a restored table that lost its uniqueness constraint.
            conn.execute("CREATE TABLE saved AS SELECT * FROM messages")
            conn.execute("DROP TABLE messages")
            conn.execute("ALTER TABLE saved RENAME TO messages")
            conn.execute("UPDATE messages SET token=? WHERE id=?", (key, other))
        self.assert_unavailable()

    def test_reply_addressed_to_another_recipient_is_not_a_receipt(self):
        rid = self.reply(f"file:{self.mid}")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE deliveries SET role='docs' WHERE message=?", (rid,))
        self.assert_unavailable()

    def test_inconsistent_delivery_and_missing_database(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE deliveries SET status='answered' WHERE role='dev'")
        self.assert_unavailable()
        self.db.rename(self.root / "saved.db")
        self.assert_unavailable()
        self.assertFalse(self.db.exists())

    def test_only_export_and_collect_require_a_directory(self):
        for action, extra in (
            ("export", []),
            ("collect", []),
            ("status", [str(self.box)]),
            ("status", ["--wait", "1"]),
            ("status", ["--if-unanswered"]),
        ):
            with self.subTest(action=action, extra=extra):
                result = self.cli(*extra, action=action)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)

    def test_collect_still_accepts_flags_before_the_directory(self):
        result = self.cli("--if-unanswered", str(self.box), action="collect")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        self.assertEqual(json.loads(result.stderr)["code"], "reply_pending")
