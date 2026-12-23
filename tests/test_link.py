"""Every call opens a fresh SQLite connection to a temporary mailbox."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import link


class RoomTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "local.db"
        self.call("create work lead docs dev extra")

    def call(self, command, text=""):
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(text)), redirect_stdout(output):
            link.main(["--db", str(self.path), *command.split()])
        return json.loads(output.getvalue())

    def test_reopen_and_reply(self):
        message = self.call(
            "send work --from lead --to docs dev --key question", "进度？🌱\n"
        )
        mid = message["id"]
        self.assertIsInstance(mid, int)
        note = dict(
            id=mid, text="进度？🌱", source="lead", to=["docs", "dev"], reply_to=None
        )
        self.assertEqual(self.call("inbox work --as docs")["messages"], [note])
        self.assertEqual(self.call("inbox work --as extra")["messages"], [])
        self.assertEqual(
            self.call(f"inbox work --as dev --after {mid}")["messages"], []
        )
        status = f"status work {mid}"
        self.assertEqual(
            self.call(status)["recipients"], {"docs": "pending", "dev": "pending"}
        )
        self.call(f"ack work {mid} --as docs")
        reply = f"reply work {mid} --as dev --key answer"
        rid = self.call(reply, "Ready")["id"]
        self.assertEqual(self.call(reply, "Ready"), {"id": rid, "duplicate": True})
        self.assertEqual(self.call(f"ack work {mid} --as dev")["status"], "answered")
        self.assertEqual(
            self.call(status)["recipients"], {"docs": "acknowledged", "dev": "answered"}
        )
        response = dict(id=rid, text="Ready", source="dev", to=["lead"], reply_to=mid)
        self.assertEqual(self.call("inbox work --as lead")["messages"], [response])
        self.assertEqual(self.call("inbox work --as docs")["messages"], [note])
        self.assertEqual(self.call("thread work")["messages"], [note, response])

    def test_key_scope_and_content_conflicts(self):
        send = "send work --from lead --to docs dev --key k"
        mid = self.call(send, "Hello")["id"]
        retry = self.call("send work --from lead --to dev docs --key k", "Hello")
        self.assertEqual(retry, {"id": mid, "duplicate": True})
        with self.assertRaises(ValueError):
            self.call(send, "Changed")
        with self.assertRaises(ValueError):
            self.call("send work --from lead --to docs --key k", "Hello")
        self.call("send work --from docs --to lead --key k", "Hello")
        with self.assertRaises(ValueError):
            self.call(f"reply work {mid} --as docs --key k", "Hello")
        self.call("create other lead docs")
        self.call("send other --from lead --to docs --key k", "Hello")
        self.assertEqual(len(self.call("thread work")["messages"]), 2)
        self.assertEqual(len(self.call("thread other")["messages"]), 1)

    def test_details_correlate_only_direct_replies_per_recipient(self):
        mid = self.call("send work --from lead --to dev docs extra --key a", "Ready?")[
            "id"
        ]
        self.call(f"ack work {mid} --as docs")
        self.call("send work --from dev --to lead --key b", "Unrelated")
        command = f"status work {mid} --details"
        self.assertEqual(
            self.call(command)["reply_ids"], {"docs": [], "dev": [], "extra": []}
        )
        reply = f"reply work {mid} --as dev --key"
        first = self.call(reply + " c", "Partial")["id"]
        self.call(reply + " c", "Partial")
        self.call(f"reply work {first} --as lead --key d", "Follow-up")
        second = self.call(reply + " e", "Done")["id"]
        self.assertEqual(
            self.call(command),
            dict(
                id=mid,
                recipients={
                    "docs": "acknowledged",
                    "dev": "answered",
                    "extra": "pending",
                },
                reply_ids={"docs": [], "dev": [first, second], "extra": []},
            ),
        )

    def test_fixed_membership_and_delivery_scope(self):
        self.call("create other lead docs")
        mid = self.call("send work --from lead --to docs --key x", "Check")["id"]
        for cmd in [
            "create work lead guest",
            "create new lead lead",
            "inbox work --as guest",
            "send work --from lead --to guest --key y",
            "send work --from lead --to lead --key y",
            "send work --from lead --to docs docs --key y",
            f"reply other {mid} --as docs --key z",
            f"reply work {mid} --as dev --key z",
            f"ack work {mid} --as dev",
            f"ack other {mid} --as docs",
            f"status other {mid}",
        ]:
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                self.call(cmd, "Test")
        self.assertEqual(
            self.call(f"status work {mid}")["recipients"], {"docs": "pending"}
        )

    def test_plain_single_line_only(self):
        for text in ("", "   ", "one\ntwo", "\x1b[2J", "x" * 2001):
            with self.assertRaises(ValueError):
                self.call("send work --from lead --to docs --key k", text)
        self.assertEqual(self.call("thread work")["messages"], [])

    def test_unicode_and_numeric_roles(self):
        self.call("create 发布 123 文案 开发-1")
        self.call("send 发布 --from 123 --to 文案 开发-1 --key 试验:1", "上线吗？")
        self.assertEqual(
            self.call("inbox 发布 --as 文案")["messages"][0]["source"], "123"
        )
        for role in ("!", "a/b", "_bad", ".bad", "a" * 65):
            with self.subTest(role=role), self.assertRaises(ValueError):
                self.call("create new lead " + role)


if __name__ == "__main__":
    unittest.main()
