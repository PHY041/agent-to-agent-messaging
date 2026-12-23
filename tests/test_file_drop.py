"""Offline file exchanges using a fresh mailbox and private folder per test."""

import json
from pathlib import Path
import tempfile
import unittest

from file_drop import exchange, mailbox, read_file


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

    def collect(self, role="writer", mid=None):
        return exchange(self.db, "desk", role, mid or self.mid, self.box, "collect")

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
