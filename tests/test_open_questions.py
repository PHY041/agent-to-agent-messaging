"""Find outstanding original sends without a saved ID, key or recipient list."""

from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from file_drop import mailbox_command
from link import post
from mail_check import isolated_env, isolated_mailbox


class OpenQuestionsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "demo.db"
        self.local = isolated_mailbox(self.root)
        self.local("create", "demo", "lead", "dev", "docs")
        self.address = ("open-questions", "demo", "--as", "lead")

    def reject(self, *args):
        result = subprocess.run(
            mailbox_command(self.db, *self.address, *args),
            cwd=self.root,
            env=isolated_env(self.root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )
        self.assertIn(result.returncode, (1, 2))
        self.assertFalse(result.stdout)
        self.assertNotIn(b"Traceback", result.stderr)

    def test_open_questions_count_recipients_once_without_listing_them(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(
                room="demo", role="lead", key="draft", text="Private"
            )
            first = post(db, note, ["dev", "docs"])["id"]
            note.key = "done"
            second = post(db, note, ["dev"])["id"]
            note.role = "dev"
            for n, parent in enumerate((first, first, second)):
                note.key = str(n)
                post(db, note, ["lead"], parent)
            note.key = "other"
            incoming = post(db, note, ["lead"])["id"]
            note.role = "lead"
            post(db, note, ["dev"], incoming)
        self.local("ack", "demo", str(first), "--as", "docs")
        before = self.db.read_bytes()
        counts = dict(pending=0, acknowledged=1, answered=1)
        self.assertEqual(
            self.local(*self.address),
            dict(statuses=[dict(id=first, total=2, counts=counts)]),
        )
        self.assertEqual(self.db.read_bytes(), before)

    def test_open_questions_page_survives_answered_anchor_and_newer_send(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="demo", role="lead", text="Review?")
            for n in range(21):
                note.key = str(n)
                post(db, note, ["dev"])
        page = self.local(*self.address)
        self.assertEqual([r["id"] for r in page["statuses"]], list(range(21, 1, -1)))
        self.assertEqual(page["next_before"], 2)
        self.local("reply", "demo", "2", "--as", "dev", "--key", "done", body="OK")
        self.local(
            "send", "demo", "--from", "lead", "--to", "dev", "--key", "new", body="New"
        )
        last = self.local(*self.address, "--before", "2", "--limit", "1")
        counts = dict(pending=1, acknowledged=0, answered=0)
        self.assertEqual(last, dict(statuses=[dict(id=1, total=1, counts=counts)]))
        self.assertEqual(self.local(*self.address, "--before", "1"), dict(statuses=[]))

    def test_open_questions_reject_invalid_limits_and_foreign_cursors(self):
        self.local("create", "other", "lead", "dev")
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="demo", role="dev", key="ask", text="Check")
            incoming = post(db, note, ["lead"])["id"]
            note.role = "lead"
            reply = post(db, note, ["dev"], incoming)["id"]
            note.room = "other"
            outside = post(db, note, ["dev"])["id"]
        for mid in (incoming, reply, outside, 0, 999, 2**63):
            with self.subTest(mid=mid):
                self.reject("--before", str(mid))
        for limit in ("0", "101"):
            self.reject("--limit", limit)

    def test_open_questions_reject_damaged_receipts_without_partial_output(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="demo", role="lead", key="bad", text="Check")
            mid = post(db, note, ["dev", "docs"])["id"]
            note.key = "good"
            post(db, note, ["dev"])
            db.execute(
                "UPDATE deliveries SET status='unknown' WHERE message=? AND role='docs'",
                (mid,),
            )
        self.reject()
