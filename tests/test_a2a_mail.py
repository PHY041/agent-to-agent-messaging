"""Two disposable mailboxes exchanging SDK messages without any transport."""

from copy import deepcopy
from functools import partial
from importlib.util import find_spec
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

if find_spec("a2a") is None:
    raise unittest.SkipTest("Install the optional A2A SDK to check paired mailboxes")

from a2a.types import Part

from a2a_mail import MailPair
from a2a_wire import peer_context
from file_drop import mailbox
from mail_check import isolated_env


class MailPairTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, isolated_env(root), clear=True)
        env.start()
        self.addCleanup(env.stop)
        for db in ("a.db", "b.db"):
            mailbox(root / db, "create", "room", "a", "b")
        self.open_a = partial(
            MailPair,
            root / "a.db",
            "room",
            "a",
            "b",
            UUID(int=1),
            incoming_context=peer_context(UUID(int=2), "a"),
        )
        self.open_b = partial(
            MailPair,
            root / "b.db",
            "room",
            "b",
            "a",
            UUID(int=2),
            incoming_context=peer_context(UUID(int=1), "b"),
        )
        self.a, self.b = self.open_a(), self.open_b()

    def test_bidirectional_recovery_and_replay(self):
        # Both sides have an outbound question before either one receives.
        aid, qa = self.a.prepare("first", "Ping?")
        bid, qb = self.b.prepare("first", "收到吗？")
        skill = Mock(return_value="Pong")
        answer = self.b.receive(qa.message, skill)
        reverse = self.a.receive(qb.message, lambda text: "收到")
        self.a, self.b = self.open_a(), self.open_b()
        self.assertEqual(self.a.request(aid), qa)
        self.assertEqual(self.a.prepare("first", "Ping?"), (aid, qa))
        self.assertEqual(self.b.receive(qa.message, skill), answer)
        skill.assert_called_once_with("Ping?")
        rid = self.a.accept(aid, answer)["id"]
        self.assertEqual(
            self.open_a().accept(aid, answer), dict(id=rid, duplicate=True)
        )
        reverse_id = self.b.accept(bid, reverse)["id"]
        for pair, mid, reply, text in (
            (self.a, aid, rid, "Pong"),
            (self.b, bid, reverse_id, "收到"),
        ):
            notes = pair.local("thread", "room")["messages"]
            self.assertEqual(len(notes), 4)
            self.assertEqual(
                notes[-1],
                dict(
                    id=reply,
                    source=pair.peer,
                    to=[pair.role],
                    reply_to=mid,
                    text=text,
                ),
            )
            status = pair.local("status", "room", str(mid))
            self.assertEqual(status["recipients"], {pair.peer: "answered"})

    def test_conflicting_retries_are_rejected(self):
        mid, request = self.a.prepare("key", "Question")
        answer = self.b.receive(request.message, str.upper)
        self.a.accept(mid, answer)
        with self.assertRaises(ValueError):
            self.a.prepare("key", "Question\n")
        mismatched = deepcopy(request.message)
        mismatched.context_id = str(UUID(int=999))
        with self.assertRaises(ValueError):
            self.open_b().receive(mismatched, self.fail)
        with self.assertRaises(ValueError):
            self.a.prepare("key", "Changed")
        request.message.parts[0].text = "Changed"
        with self.assertRaises(ValueError):
            self.b.receive(request.message, self.fail)
        answer.parts[0].text = "Changed"
        with self.assertRaises(ValueError):
            self.a.accept(mid, answer)

    def test_context_and_parent_are_required_independently(self):
        mid, first = self.a.prepare("one", "Question")
        other, second = self.a.prepare("two", "Question")
        self.assertEqual(first.message.context_id, second.message.context_id)
        answer = self.b.receive(first.message, str.upper)
        with self.assertRaises(ValueError):
            self.a.accept(other, answer)
        second.message.context_id = answer.context_id = str(UUID(int=3))
        with self.assertRaises(ValueError):
            self.b.receive(second.message, self.fail)
        with self.assertRaises(ValueError):
            self.a.accept(mid, answer)
        self.assertEqual(self.a.local("inbox", "room", "--as", "a")["messages"], [])

    def test_only_one_printable_plain_text_part(self):
        mid, request = self.a.prepare("key", "Question")
        answer = self.b.receive(request.message, str.upper)
        # Check fresh messages so a key conflict cannot mask invalid content.
        request.message.message_id = str(UUID(int=4))
        for parts in (
            [],
            [Part(raw=b"x")],
            [Part(text="x", media_type="text/html")],
            [Part(text="one"), Part(text="two")],
            [Part(text="one\ntwo")],
            [Part(text=" ")],
            [Part(text="x" * 2001)],
        ):
            for message in (request.message, answer):
                bad = deepcopy(message)
                bad.ClearField("parts")
                bad.parts.extend(parts)
                with (
                    self.subTest(parts=parts, role=bad.role),
                    self.assertRaises(ValueError),
                ):
                    if message is answer:
                        self.a.accept(mid, bad)
                    else:
                        self.b.receive(bad, self.fail)

    def test_failed_skill_does_not_create_an_answer(self):
        _, request = self.a.prepare("key", "Question")
        with self.assertRaises(ValueError):
            self.b.receive(request.message, lambda text: "bad\nanswer")
        self.assertEqual(len(self.b.local("thread", "room")["messages"]), 1)
        answer = self.open_b().receive(request.message, str.upper)
        self.assertEqual(answer.parts[0].text, "QUESTION")
