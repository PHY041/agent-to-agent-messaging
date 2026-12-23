"""Synthetic ACP configuration and disposable mailbox data. No DSH process."""

import asyncio
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from dsh_exchange import prompt, selected_local_model, verify_receipt
from mail_check import isolated_mailbox


VALUE = '["local-fixture","mail-test"]'
CHOICE = dict(value=VALUE, name="Test")
GROUP = dict(group="local-fixture", name="Test group", options=[CHOICE])
MODEL = dict(id="model", name="Model", currentValue=VALUE, options=[GROUP])


class ModelSelectionTest(unittest.TestCase):
    def test_sole_fixture_with_unrelated_settings(self):
        session = dict(configOptions=[{"id": "mode"}, MODEL])
        self.assertIs(selected_local_model(session), True)

    def test_missing_or_ambiguous_selection(self):
        for session in (
            {},
            {"configOptions": None},
            {"configOptions": MODEL},
            {"configOptions": []},
            {"configOptions": [None]},
            {"configOptions": [dict(MODEL, id="other")]},
            {"configOptions": [MODEL, MODEL]},
            {"configOptions": [dict(id="model", options=[GROUP])]},
            {"configOptions": [dict(MODEL, currentValue="other")]},
            {
                "configOptions": [
                    dict(MODEL, currentValue=["local-fixture", "mail-test"])
                ]
            },
        ):
            with self.subTest(session=session):
                self.assertIs(selected_local_model(session), False)

    def test_no_alternate_group_or_choice(self):
        for options in (
            None,
            [],
            [None],
            [CHOICE],
            [GROUP, dict(GROUP, group="remote")],
            [dict(GROUP, group="remote")],
            [dict(group="local-fixture")],
            [dict(GROUP, options=[])],
            [dict(GROUP, options=[None])],
            [dict(GROUP, options=[dict(value="other")])],
            [dict(GROUP, options=[CHOICE, dict(value="other")])],
        ):
            with self.subTest(options=options):
                model = dict(MODEL, options=options)
                self.assertIs(selected_local_model({"configOptions": [model]}), False)


class TurnTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = dict(sessionId="test", configOptions=[MODEL])
        self.note = dict(
            id=4,
            source="sender",
            to=["reader"],
            text="Receipt code: ELM731",
            reply_to=None,
        )
        self.inbox = dict(
            room="demo", role="reader", access="reply-only", messages=[self.note]
        )
        self.answer = dict(message_id=4, text="ELM731", key="receipt")
        self.end = dict(id=5, result={"stopReason": "end_turn"})

    def pair(self, name, args, data):
        def update(kind, **fields):
            return dict(
                method="session/update",
                params=dict(
                    sessionId="test",
                    update=dict(sessionUpdate=kind, toolCallId=name, **fields),
                ),
            )

        part = dict(type="content", content=dict(type="text", text=json.dumps(data)))
        return [
            update("tool_call", title="mcp__agent_mail__" + name, rawInput=args),
            update("tool_call_update", status="completed", content=[part]),
        ]

    def proc(self, frames):
        stdin = io.BytesIO()
        stdin.drain = AsyncMock()
        stdout = asyncio.StreamReader()
        for frame in frames:
            stdout.feed_data((json.dumps(frame) + "\n").encode())
        stdout.feed_eof()
        return SimpleNamespace(stdin=stdin, stdout=stdout)

    async def test_task_contains_neither_message_id_nor_receipt_code(self):
        frames = self.pair("inbox", {}, self.inbox)
        frames += self.pair("reply", self.answer, dict(id=5, duplicate=False))
        proc = self.proc([*frames, self.end])
        self.assertEqual(await prompt(proc, self.session, 4, "ELM731"), 5)
        task = json.loads(proc.stdin.getvalue())["params"]["prompt"][0]["text"]
        self.assertNotIn("ELM731", task)
        self.assertNotIn("4", task)

    async def test_no_prompt_until_local_model_verified(self):
        proc = self.proc([])
        with self.assertRaises(ValueError):
            await prompt(proc, dict(self.session, configOptions=[]), 4, "ELM731")
        self.assertEqual(proc.stdin.getvalue(), b"")

    async def test_only_verified_tools_for_one_session(self):
        first = self.pair("inbox", {}, self.inbox)
        second = self.pair("reply", self.answer, dict(id=5, duplicate=False))
        wrong = self.pair("inbox", {}, self.inbox)
        wrong[0]["params"]["sessionId"] = "different"
        for frames in [
            wrong,
            first,
            second,
            first + second + second,
            [dict(method="session/request_permission", id=8)],
            self.pair("send", {}, self.inbox),
            self.pair("resume", {}, {}) + first + second,
            self.pair("inbox", {"only": 4}, self.inbox) + second,
            self.pair("inbox", {}, dict(self.inbox, messages=[self.note, self.note])),
            first + self.pair("reply", dict(self.answer, message_id=1), {}),
            first + self.pair("reply", self.answer, dict(id=5, duplicate=True)),
        ]:
            proc = self.proc([*frames, self.end])
            with self.subTest(frames=frames), self.assertRaises(ValueError):
                await prompt(proc, self.session, 4, "ELM731")
            self.assertEqual(len(proc.stdin.getvalue().splitlines()), 1)


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.local = isolated_mailbox(self.root)
        self.local("create", "demo", "sender", "reader", "other")
        self.answer = "Synthetic answer"

    def question(self, *roles, key="question"):
        return self.local(
            "send",
            "demo",
            "--from",
            "sender",
            "--to",
            *roles,
            "--key",
            key,
            body="Synthetic question",
        )["id"]

    def reply(self, mid, *, role="reader", key="answer"):
        return self.local(
            "reply", "demo", str(mid), "--as", role, "--key", key, body=self.answer
        )["id"]

    def test_exact_receipt_after_retry(self):
        self.question("other", key="unrelated")
        mid = self.question("reader")
        rid = self.reply(mid)
        self.assertEqual(self.reply(mid), rid)
        self.assertEqual(verify_receipt(self.root, mid, self.answer), rid)
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer + "!")

    def test_acknowledgment_or_unthreaded_note_is_insufficient(self):
        mid = self.question("reader")
        self.local("ack", "demo", str(mid), "--as", "reader")
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)
        self.local(
            "send",
            "demo",
            "--from",
            "reader",
            "--to",
            "sender",
            "--key",
            "note",
            body=self.answer,
        )
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)

    def test_wrong_parent_and_multiple_replies(self):
        mid = self.question("reader")
        self.reply(self.question("reader", key="different"))
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)
        self.reply(mid, key="second")
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)

    def test_wrong_author(self):
        mid = self.question("other")
        self.reply(mid, role="other")
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)

    def test_original_addressed_to_multiple_roles(self):
        mid = self.question("reader", "other")
        self.reply(mid)
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)

    def test_reply_addresses_must_match(self):
        mid = self.question("reader")
        rid = self.reply(mid)
        with closing(sqlite3.connect(self.root / "demo.db")) as db, db:
            db.execute(
                "INSERT INTO deliveries(message,role) VALUES (?, 'other')", (rid,)
            )
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)

    def test_status_must_match_even_with_a_valid_inbox(self):
        mid = self.question("reader")
        self.reply(mid)
        with closing(sqlite3.connect(self.root / "demo.db")) as db, db:
            db.execute(
                "UPDATE deliveries SET status='acknowledged' WHERE message=?", (mid,)
            )
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)

    def test_reply_ids_must_match_even_with_a_valid_inbox(self):
        mid = self.question("reader")
        self.reply(mid)
        extra = self.reply(mid, key="extra")
        with closing(sqlite3.connect(self.root / "demo.db")) as db, db:
            db.execute("UPDATE deliveries SET role='other' WHERE message=?", (extra,))
        with self.assertRaises(ValueError):
            verify_receipt(self.root, mid, self.answer)
