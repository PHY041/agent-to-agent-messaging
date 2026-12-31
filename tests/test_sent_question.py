"""Reopen selected originals without returning the surrounding conversation."""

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


class SentQuestionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "demo.db"
        self.local = isolated_mailbox(self.root)
        self.local("create", "demo", "lead", "dev", "docs")
        self.mid = self.local(
            "send",
            "demo",
            "--from",
            "lead",
            "--to",
            "dev",
            "docs",
            "--key",
            "draft",
            body="Private 第一稿？",
        )["id"]
        self.read = ("sent-question", "demo", str(self.mid), "--as", "lead")

    def reject(self, *args):
        result = subprocess.run(
            mailbox_command(self.db, "sent-question", *args),
            cwd=self.root,
            env=isolated_env(self.root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )
        self.assertIn(result.returncode, (1, 2))
        self.assertFalse(result.stdout)
        self.assertNotIn(b"Private", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)

    def test_sent_question_returns_only_id_and_text_even_after_all_answers(self):
        expected = dict(id=self.mid, text="Private 第一稿？")
        before = self.db.read_bytes()
        self.assertEqual(self.local(*self.read), expected)
        self.assertEqual(self.db.read_bytes(), before)
        for role in ("dev", "docs"):
            self.local(
                "reply",
                "demo",
                str(self.mid),
                "--as",
                role,
                "--key",
                "review",
                body="Private answer",
            )
        self.assertEqual(
            self.local("open-questions", "demo", "--as", "lead"), dict(statuses=[])
        )
        self.assertEqual(self.local(*self.read), expected)

    def test_sent_question_rejects_foreign_originals_replies_and_invalid_ids(self):
        self.local("create", "other", "lead", "dev")
        reply = self.local(
            "reply",
            "demo",
            str(self.mid),
            "--as",
            "dev",
            "--key",
            "answer",
            body="Private answer",
        )["id"]
        self.reject("other", str(self.mid), "--as", "lead")
        self.reject("demo", str(self.mid), "--as", "dev")
        self.reject("demo", str(reply), "--as", "dev")
        self.reject("demo", str(self.mid))
        self.reject("demo", str(self.mid), "--as", "dev", "--as", "lead")
        for mid in ("0", "-1", "999", str(2**63), "bad"):
            with self.subTest(mid=mid):
                self.reject("demo", mid, "--as", "lead")

    def test_sent_question_does_not_decode_another_original(self):
        other = self.local(
            "send",
            "demo",
            "--from",
            "lead",
            "--to",
            "dev",
            "--key",
            "next",
            body="Private second draft",
        )["id"]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "UPDATE messages SET body=CAST(x'80' AS TEXT) WHERE id=?", (other,)
            )
        self.assertEqual(
            self.local(*self.read), dict(id=self.mid, text="Private 第一稿？")
        )

    def test_sent_question_rejects_nonprintable_stored_text(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "UPDATE messages SET body=? WHERE id=?", ("Private\nline", self.mid)
            )
        self.reject(*self.read[1:])

    def test_sent_questions_keep_request_order_and_completed_originals(self):
        for role in ("dev", "docs"):
            self.local(
                "reply",
                "demo",
                str(self.mid),
                "--as",
                role,
                "--key",
                "review",
                body="Private answer",
            )
        second = self.local(
            "send",
            "demo",
            "--from",
            "lead",
            "--to",
            "dev",
            "--key",
            "next",
            body="Private second draft",
        )["id"]
        args = ("sent-question", "demo", "--as", "lead", "--ids")
        before = self.db.read_bytes()
        first = dict(id=self.mid, text="Private 第一稿？")
        last = dict(id=second, text="Private second draft")
        self.assertEqual(
            self.local(*args, str(second), str(self.mid)), dict(messages=[last, first])
        )
        self.assertEqual(self.local(*args, str(self.mid)), dict(messages=[first]))
        self.reject(
            "demo", "--ids", str(self.mid), "--ids", str(second), "--as", "lead"
        )
        self.assertEqual(self.db.read_bytes(), before)

    def test_sent_questions_reject_mixed_scope_without_partial_output(self):
        self.local("create", "other", "lead", "dev")
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(
                room="demo", role="dev", key="question", text="Private"
            )
            foreign = post(db, note, ["lead"])["id"]
            note.role = "lead"
            reply = post(db, note, ["dev"], foreign)["id"]
            note.room = "other"
            outside = post(db, note, ["dev"])["id"]
            note.room, note.key = "demo", "damaged"
            damaged = post(db, note, ["dev"])["id"]
            db.execute(
                "UPDATE messages SET body=? WHERE id=?", ("Private\nline", damaged)
            )
        before = self.db.read_bytes()
        for invalid in (foreign, reply, outside, damaged, 999):
            with self.subTest(invalid=invalid):
                self.reject(
                    "demo", "--ids", str(self.mid), str(invalid), "--as", "lead"
                )
        self.assertEqual(self.db.read_bytes(), before)

    def test_sent_questions_require_one_unambiguous_selector(self):
        mid = str(self.mid)
        for selection in (
            (),
            ("--ids",),
            (mid, "--ids", mid),
            ("--ids", mid, mid),
            ("--ids", "0"),
            ("--ids", "-1"),
            ("--ids", str(2**63)),
            ("--ids", "Private"),
        ):
            with self.subTest(selection=selection):
                self.reject("demo", *selection, "--as", "lead")

    def test_sent_questions_read_at_most_twenty_selected_bodies(self):
        ids = []
        with closing(sqlite3.connect(self.db)) as db, db:
            for n in range(21):
                note = SimpleNamespace(
                    room="demo", role="lead", key=f"q{n}", text="x" * 2000
                )
                ids.append(post(db, note, ["dev"])["id"])
            db.execute(
                "UPDATE messages SET body=CAST(x'80' AS TEXT) WHERE id=?", (self.mid,)
            )
        order = list(reversed(ids))
        args = ("demo", "--as", "lead", "--ids")
        self.assertEqual(
            self.local("sent-question", *args, *map(str, order[:20])),
            dict(messages=[dict(id=mid, text="x" * 2000) for mid in order[:20]]),
        )
        self.reject(*args, *map(str, order))
