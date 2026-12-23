"""Run the Poppy mailbox and A2A SDK together without opening a socket."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from functools import partial
from importlib.util import find_spec
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

if any(
    find_spec(name) is None for name in ("a2a", "httpx", "starlette", "sse_starlette")
):
    raise unittest.SkipTest("Install the optional A2A server dependencies")

import httpx

from a2a_local import SKILLS
from a2a_peer import peer_client, send
from a2a_service import service
from file_drop import mailbox
from mail_check import isolated_env
from poppy_a2a import relay
from poppy_mail import PoppyMailbox


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(tmp).resolve()
        self.enterContext(patch.dict(os.environ, isolated_env(root), clear=True))
        self.enterContext(patch("poppy_a2a.listening", self.listening))
        self.db, self.remote = root / "local.db", root / "peer.db"
        self.poppy = PoppyMailbox(self.db, "Personal", "Company")
        self.question, self.answer = "请确认。", "收到，已确认。"
        self.message = dict(author={"type": "agent"}, text=self.question)
        code, response = self.poppy.dispatch(
            "create", None, dict(id="one", message=self.message)
        )
        self.assertEqual(code, 201)
        self.cid = response["conversation_id"]
        self.room = self.poppy.threads[self.cid].room
        self.mid = self.rows(self.db)[0]["id"]
        self.call = partial(
            relay, self.db, self.room, "Personal", "Company", scope=uuid4()
        )
        self.card_name = self.card_skill = None

    def rows(self, db):
        return mailbox(db, "thread", self.room)["messages"]

    @asynccontextmanager
    async def listening(self, agent, pair, token, *, skill):
        skill_id, description, receive = skill
        self.receive = partial(receive, pair)

        async def respond(message):
            self.request = deepcopy(message)
            return await asyncio.to_thread(self.receive, message)

        async with service(
            12345,
            token,
            self.card_name or agent,
            self.card_skill or skill_id,
            description,
            respond,
        ) as app:
            client = partial(peer_client, transport=httpx.ASGITransport(app=app))
            with patch("poppy_a2a.peer_client", client):
                yield 12345

    async def test_poppy_reply_replay_and_only_the_selected_question(self):
        skills = SKILLS.copy()
        self.poppy.dispatch("messages", self.cid, dict(id="two", message=self.message))
        receipt = await self.call(self.mid, self.answer, remote_db=self.remote)
        self.assertFalse(receipt["duplicate"])
        repeated = await self.call(
            self.mid, self.answer, remote_db=self.remote.with_name("retry.db")
        )
        self.assertEqual(repeated, dict(id=receipt["id"], duplicate=True))
        self.assertEqual(SKILLS, skills)
        original, other, reply = await asyncio.to_thread(self.rows, self.db)
        self.assertEqual(
            reply,
            dict(
                id=receipt["id"],
                source="Company",
                to=["Personal"],
                text=self.answer,
                reply_to=original["id"],
            ),
        )
        self.assertNotEqual(reply["reply_to"], other["id"])
        question, answer = await asyncio.to_thread(self.rows, self.remote)
        self.assertEqual(
            (question["text"], answer["text"]), (self.question, self.answer)
        )
        self.assertEqual(answer["reply_to"], question["id"])
        code, events = await asyncio.to_thread(
            self.poppy.dispatch, "events", self.cid, None
        )
        self.assertEqual(code, 200)
        self.assertTrue(events["working"])
        response = events["events"][-1]["message"]
        self.assertEqual(response["as_of_request"], "one")
        self.assertEqual(response["text"], self.answer)

    async def test_ask_once_after_the_question_reaches_the_peer(self):
        seen = []

        def respond(text):
            seen.append((text, self.rows(self.remote), self.rows(self.db)))
            return self.answer

        receipt = await self.call(self.mid, respond, remote_db=self.remote)
        self.assertFalse(receipt["duplicate"])
        self.assertEqual(len(seen), 1)
        text, peer, local = seen[0]
        self.assertEqual(text, self.question)
        self.assertEqual([row["text"] for row in peer], [self.question])
        self.assertEqual([row["id"] for row in local], [self.mid])
        self.assertEqual(self.rows(self.db)[-1]["text"], self.answer)

    async def test_reject_different_message_before_writing_to_peer(self):
        await self.call(self.mid, self.answer, remote_db=self.remote)
        for field in ("message_id", "context_id", "text"):
            other = deepcopy(self.request)
            if field == "text":
                other.parts[0].text += "!"
            else:
                setattr(other, field, str(uuid4()))
            with self.subTest(field=field), self.assertRaises(ValueError):
                await asyncio.to_thread(self.receive, other)
        self.assertEqual(len(self.rows(self.remote)), 2)

    async def test_simultaneous_resends_request_one_answer(self):
        calls = []

        def answer(text):
            calls.append(text)
            return self.answer

        async def concurrent(client, request):
            first, second = await asyncio.gather(
                send(client, deepcopy(request)), send(client, deepcopy(request))
            )
            self.assertEqual(first, second)
            return first

        with patch("poppy_a2a.send", concurrent):
            await self.call(self.mid, answer, remote_db=self.remote)
        self.assertEqual(calls, [self.question])
        self.assertEqual(len(self.rows(self.remote)), 2)
        self.assertEqual(len(self.rows(self.db)), 2)

    async def test_reject_unexpected_card_before_sending(self):
        for field in ("card_name", "card_skill"):
            setattr(self, field, "other")
            target = self.remote.with_name(field + ".db")
            with self.subTest(field=field), self.assertRaises(ValueError):
                await self.call(self.mid, self.answer, remote_db=target)
            self.assertEqual(self.rows(target), [])
            setattr(self, field, None)
        self.assertEqual(len(self.rows(self.db)), 1)

    async def test_reject_changed_reply_and_unreviewed_reply(self):
        for change_first in (True, False):
            attempts = []

            async def alter(client, request):
                result = await send(client, request)
                if attempts or change_first:
                    result.parts[0].text = "a different answer"
                attempts.append(request.message.message_id)
                return result

            with patch("poppy_a2a.send", alter), self.assertRaises(ValueError):
                await self.call(
                    self.mid,
                    self.answer,
                    remote_db=self.remote.with_name(str(change_first) + ".db"),
                )
            self.assertEqual(attempts, [attempts[0]] * 2)
            self.assertEqual(len(self.rows(self.db)), 1)

    async def test_bad_input_and_existing_peer_database(self):
        for mid, answer, db in (
            (self.mid, self.answer, self.db),
            (self.mid + 1, self.answer, self.remote),
            (self.mid, "bad\nanswer", self.remote),
        ):
            with self.assertRaises(ValueError):
                await self.call(mid, answer, remote_db=db)
        self.assertFalse(self.remote.exists())
        self.assertEqual(len(self.rows(self.db)), 1)
