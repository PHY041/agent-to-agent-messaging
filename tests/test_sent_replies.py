"""Recover a role's outgoing replies after losing both IDs and retry keys."""

from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import link
from file_drop import mailbox_command
from handoff_demo import _history
from mail_check import isolated_env, isolated_mailbox


def receipt(rid, parent, status, recipient="planner"):
    return dict(id=rid, reply_to=parent, recipient=recipient, status=status)


class SentRepliesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "demo.db"
        self.local = isolated_mailbox(self.root)
        self.local("create", "demo", "planner", "reviewer", "editor")
        self.address = ("sent-replies", "demo", "--as", "reviewer")

    def question(self, room="demo"):
        args = ("send", room, "--from", "planner", "--to", "reviewer", "editor")
        return self.local(*args, "--key", "draft", body="Review this?")["id"]

    def reply(self, mid, key, role="reviewer", room="demo"):
        args = ("reply", room, str(mid), "--as", role, "--key", key)
        return self.local(*args, body="Private answer")["id"]

    def assert_rejected(self, *args):
        result = subprocess.run(
            mailbox_command(self.db, "sent-replies", "demo", *args),
            cwd=self.root,
            env=isolated_env(self.root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )
        self.assertIn(result.returncode, (1, 2))
        self.assertFalse(result.stdout)
        self.assertNotIn(b"Traceback", result.stderr)

    def test_restart_shows_only_this_roles_replies_and_recipient_receipts(self):
        mid = self.question()
        saved = self.reply(mid, "saved")
        self.local("ack", "demo", str(saved), "--as", "planner")
        self.reply(mid, "other", role="editor")
        self.local("create", "other", "planner", "reviewer", "editor")
        self.reply(self.question("other"), "saved", room="other")
        note = ("send", "demo", "--from", "reviewer", "--to", "editor")
        self.local(*note, "--key", "note", body="Separate question")
        before = self.db.read_bytes()
        self.assertEqual(
            self.local(*self.address),
            dict(
                room="demo",
                role="reviewer",
                replies=[receipt(saved, mid, "acknowledged")],
            ),
        )
        self.assertEqual(self.db.read_bytes(), before)

    def test_followups_show_the_immediate_parent_and_destination(self):
        mid = self.question()
        first = self.reply(mid, "first")
        second = self.reply(mid, "second")
        followup = self.reply(first, "followup", role="planner")
        self.assertEqual(
            self.local(*self.address)["replies"],
            [receipt(second, mid, "pending"), receipt(first, mid, "answered")],
        )
        self.assertEqual(
            self.local("sent-replies", "demo", "--as", "planner")["replies"],
            [receipt(followup, first, "pending", "reviewer")],
        )

    def test_newer_reply_does_not_shift_the_next_page(self):
        _history(self.db, 21)
        first = self.local(*self.address)
        self.assertEqual([r["id"] for r in first["replies"]], list(range(42, 2, -2)))
        self.assertEqual(first["next_before"], 4)
        newest = self.reply(1, "later")
        last = self.local(
            *self.address, "--before", str(first["next_before"]), "--limit", "1"
        )
        self.assertEqual(last["replies"], [receipt(2, 1, "acknowledged")])
        self.assertNotIn("next_before", last)
        self.assertEqual(self.local(*self.address, "--before", "2")["replies"], [])
        self.assertEqual(
            self.local(*self.address, "--limit", "100")["replies"][0]["id"], newest
        )

    def test_requires_an_unambiguous_address_and_matching_cursor(self):
        mid = self.question()
        own = self.reply(mid, "answer")
        other = self.reply(mid, "editor", role="editor")
        self.local("create", "other", "planner", "reviewer", "editor")
        outside = self.reply(self.question("other"), "answer", room="other")
        self.assert_rejected()
        self.assert_rejected("--as", "unknown")
        for option in (
            ("--limit", "0"),
            ("--limit", "101"),
            ("--limit", "1", "--limit", "2"),
            ("--as", "editor"),
            ("--before", str(own), "--before", str(own)),
        ):
            with self.subTest(option=option):
                self.assert_rejected("--as", "reviewer", *option)
        for cursor in (mid, other, outside, 0, 999, 2**63):
            with self.subTest(cursor=cursor):
                self.assert_rejected("--as", "reviewer", "--before", str(cursor))

    def test_damaged_older_receipt_rejects_the_whole_page(self):
        _history(self.db, 2)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM deliveries WHERE message=2")
        self.assert_rejected("--as", "reviewer")

    def test_only_the_recipient_can_substantiate_an_answered_receipt(self):
        first = self.reply(self.question(), "first")
        child = self.reply(first, "followup", role="planner")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE messages SET source='editor' WHERE id=?", (child,))
        self.assert_rejected("--as", "reviewer")

    def test_cross_room_parent_rejects_the_whole_page(self):
        _history(self.db, 1)
        self.local("create", "other", "planner", "reviewer", "editor")
        outside = self.question("other")
        self.reply(outside, "answer", room="other")
        rid = self.reply(1, "later")
        self.reply(1, "latest")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE messages SET reply_to=? WHERE id=?", (outside, rid))
        self.assert_rejected("--as", "reviewer")

    def test_one_read_only_snapshot_without_bodies_or_keys(self):
        _history(self.db, 2)
        connect = sqlite3.connect
        transactions = []

        def authorize(action, table, column, *_):
            if action == sqlite3.SQLITE_TRANSACTION:
                transactions.append(table)
            if action in (
                sqlite3.SQLITE_INSERT,
                sqlite3.SQLITE_UPDATE,
                sqlite3.SQLITE_DELETE,
            ):
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_READ and column in ("body", "token"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def checked(database, **kwargs):
            self.assertTrue(kwargs["uri"])
            self.assertIn("mode=ro", database)
            conn = connect(database, **kwargs)
            conn.set_authorizer(authorize)
            return conn

        with (
            patch("link.sqlite3.connect", side_effect=checked) as opened,
            redirect_stdout(io.StringIO()) as output,
        ):
            link.main(["--db", str(self.db), *self.address, "--before", "4"])
        self.assertEqual(
            json.loads(output.getvalue())["replies"], [receipt(2, 1, "acknowledged")]
        )
        opened.assert_called_once()
        self.assertEqual(transactions.count("BEGIN"), 1)
