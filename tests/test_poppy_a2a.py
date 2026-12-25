"""Run the Poppy mailbox and A2A SDK together without opening a socket."""

import asyncio
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from functools import partial
from importlib.util import find_spec
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

if any(
    find_spec(name) is None for name in ("a2a", "httpx", "starlette", "sse_starlette")
):
    raise unittest.SkipTest("Install the optional A2A server dependencies")

import httpx

from a2a_local import SKILLS
from a2a_mail import MailPair
from a2a_peer import peer_client, send
from a2a_service import service
from a2a_wire import to_request
from file_drop import CollectionError, mailbox
from mail_check import isolated_env
from poppy_a2a import relay, relay_answer
from poppy_local import deliver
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

    async def test_other_answer_stops_before_creating_peer(self):
        mailbox(
            self.db,
            "reply",
            self.room,
            str(self.mid),
            "--as",
            "Company",
            "--key",
            "local",
            body=self.answer,
        )
        respond = Mock(return_value=self.answer)
        with self.assertRaises(CollectionError) as conflict:
            await self.call(self.mid, respond, remote_db=self.remote)
        self.assertEqual(conflict.exception.report["code"], "reply_already_recorded")
        respond.assert_not_called()
        self.assertFalse(self.remote.exists())

    async def test_retry_uses_bound_answer_without_a_second_peer(self):
        receipt = await self.call(self.mid, self.answer, remote_db=self.remote)
        retry = self.remote.with_name("retry.db")
        respond = Mock(return_value=self.answer)
        result = await self.call(self.mid, respond, remote_db=retry)
        self.assertEqual(result, dict(receipt, duplicate=True))
        with self.assertRaises(ValueError):
            await self.call(self.mid, "Changed", remote_db=retry)
        with self.assertRaises(CollectionError):
            await self.call(self.mid, respond, scope=uuid4(), remote_db=retry)
        respond.assert_not_called()
        self.assertFalse(retry.exists())

    def delivery(self):
        return self.poppy, self.db, self.cid, "one", self.question, True, uuid4()

    def close_conversation(self):
        code, page = self.poppy.dispatch("close", self.cid, {"id": "done"}, wait=True)
        self.assertEqual(code, 202)
        self.assertTrue(page["closed"])
        self.assertFalse(page["working"])
        return page

    async def test_close_while_reviewer_waits_blocks_both_replies(self):
        args = self.delivery()
        started, finish = Event(), Event()

        def review(rid, question):
            started.set()
            self.assertTrue(finish.wait(10))
            return self.answer

        with (
            patch("poppy_local.reviewed_answer", side_effect=review) as prompt,
            self.assertLogs("a2a", level="WARNING"),
        ):
            calls = [asyncio.create_task(deliver(*args)) for _ in range(3)]
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                page = await asyncio.wait_for(
                    asyncio.to_thread(self.close_conversation), 5
                )
            finally:
                finish.set()
            results = await asyncio.gather(*calls, return_exceptions=True)
            self.assertTrue(all(isinstance(r, ValueError) for r in results))
            prompt.assert_called_once()
        self.assertFalse(self.poppy.pending_relays)
        self.assertEqual([e["type"] for e in page["events"]], ["message", "state"])
        for db in (self.db, self.db.with_name(f"peer-{self.mid}.db")):
            self.assertEqual(len(self.rows(db)), 1)
        with self.assertRaises(ValueError):
            await deliver(*args)
        self.assertEqual(self.close_conversation(), page)

    async def test_close_after_peer_commit_blocks_local_copy(self):
        def close_first(pair, mid, answer):
            self.close_conversation()
            return accept(pair, mid, answer)

        accept = MailPair.accept
        with (
            patch("poppy_local.reviewed_answer", return_value=self.answer),
            patch.object(MailPair, "accept", close_first),
            self.assertRaises(ValueError),
        ):
            await deliver(*self.delivery())
        question, reply = self.rows(self.db.with_name(f"peer-{self.mid}.db"))
        self.assertEqual(
            (reply["reply_to"], reply["text"]), (question["id"], self.answer)
        )
        self.assertEqual(len(self.rows(self.db)), 1)
        self.assertFalse(self.poppy.pending_relays)
        self.assertEqual(len(self.close_conversation()["events"]), 2)

    async def test_close_after_local_commit_keeps_reply_before_state(self):
        def close_last(pair, mid, answer):
            result = accept(pair, mid, answer)
            self.close_conversation()
            return result

        accept = MailPair.accept
        with (
            patch("poppy_local.reviewed_answer", return_value=self.answer),
            patch.object(MailPair, "accept", close_last),
        ):
            receipt, answer = await deliver(*self.delivery())
        self.assertEqual((receipt["reply_to"], answer), (self.mid, self.answer))
        _, reply, state = self.close_conversation()["events"]
        self.assertEqual(reply["message"]["as_of_request"], "one")
        self.assertEqual(reply["message"]["text"], answer)
        self.assertEqual(state["type"], "state")
        self.assertFalse(self.poppy.pending_relays)

    async def test_close_during_peer_setup_cannot_restore_pending_relay(self):
        def create(*args):
            result = mailbox(*args)
            self.close_conversation()
            return result

        with (
            patch("poppy_a2a.mailbox", create),
            patch("poppy_a2a.listening", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            await deliver(*self.delivery())
        self.assertFalse(self.poppy.pending_relays)
        self.assertEqual(self.rows(self.db.with_name(f"peer-{self.mid}.db")), [])

    async def test_close_during_discovery_stops_before_send(self):
        @asynccontextmanager
        async def close_on_entry(*args, **options):
            async with self.listening(*args, **options) as port:
                await asyncio.to_thread(self.close_conversation)
                yield port

        with (
            patch("poppy_a2a.listening", close_on_entry),
            patch("poppy_a2a.send", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            await deliver(*self.delivery())
        self.assertFalse(self.poppy.pending_relays)
        self.assertEqual(self.rows(self.db.with_name(f"peer-{self.mid}.db")), [])

    async def test_close_drops_only_its_own_interrupted_review(self):
        args = self.delivery()
        peer = await self.interrupt_delivery(args, reviewed=True)
        saved = peer.read_bytes()
        _, other = self.poppy.dispatch(
            "create", None, dict(id="other", message=self.message)
        )
        other_args = (
            self.poppy,
            self.db,
            other["conversation_id"],
            "other",
            self.question,
            True,
            uuid4(),
        )
        with (
            patch("poppy_a2a.listening", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            await deliver(*other_args)
        self.assertEqual(len(self.poppy.pending_relays), 2)
        self.close_conversation()
        self.assertEqual(peer.read_bytes(), saved)
        self.assertEqual(
            list(self.poppy.pending_relays),
            [self.poppy.address(other["conversation_id"], "other")],
        )
        with patch("poppy_local.reviewed_answer", return_value=self.answer):
            self.assertEqual((await deliver(*other_args))[1], self.answer)
        self.assertFalse(self.poppy.pending_relays)

    async def fail_startup(self, args):
        with (
            patch("poppy_a2a.listening", side_effect=OSError("No listener")),
            patch("poppy_a2a.send", side_effect=AssertionError),
            patch("poppy_local.reviewed_answer", side_effect=AssertionError),
            self.assertRaisesRegex(OSError, "No listener"),
        ):
            await deliver(*args)
        peer = self.db.with_name(f"peer-{self.mid}.db")
        self.assertEqual(self.rows(peer), [])
        return peer

    async def test_retry_cannot_switch_transport(self):
        args = self.delivery()
        args = args[:-2] + (False, args[-1])
        peer = await self.fail_startup(args)
        with (
            patch("poppy_a2a.send", side_effect=AssertionError),
            self.assertRaisesRegex(ValueError, "Changed relay pairing"),
        ):
            await deliver(*args, in_memory=True)
        self.assertEqual(self.rows(peer), [])

    async def test_resume_after_listener_startup_failure(self):
        args = self.delivery()
        peer = await self.fail_startup(args)
        original = peer.stat()
        await self.fail_startup(args)
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            results = await asyncio.gather(*(deliver(*args) for _ in range(3)))
            self.assertEqual(results, [results[0]] * 3)
            self.assertEqual(await deliver(*args), results[0])
            prompt.assert_called_once_with("one", self.question)
        self.assertEqual(results[0][0]["reply_to"], self.mid)
        self.assertTrue(os.path.samestat(original, peer.stat()))
        self.assertFalse(self.poppy.pending_relays)
        for db in (self.db, peer):
            question, answer = self.rows(db)
            self.assertEqual(answer["reply_to"], question["id"])
            self.assertEqual(answer["text"], self.answer)

    async def test_discovery_retry_checks_card_before_sending(self):
        args = self.delivery()
        with (
            patch("poppy_a2a.send", side_effect=AssertionError),
            patch("poppy_local.reviewed_answer", side_effect=AssertionError),
        ):
            for field in ("card_name", "card_skill"):
                setattr(self, field, "other")
                with self.assertRaisesRegex(ValueError, "Unexpected A2A agent"):
                    await deliver(*args)
                setattr(self, field, None)
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            self.assertEqual((await deliver(*args))[1], self.answer)
            prompt.assert_called_once()

    async def assert_blocked_before_startup(self, args, peer):
        before = self.db.read_bytes(), peer.read_bytes()
        with (
            patch("poppy_a2a.listening", side_effect=AssertionError),
            patch("poppy_local.reviewed_answer", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            await deliver(*args)
        self.assertEqual((self.db.read_bytes(), peer.read_bytes()), before)

    async def test_empty_peer_after_send_timeout_must_not_restart(self):
        args = self.delivery()
        peer = await self.fail_startup(args)
        with (
            patch(
                "poppy_a2a.send", side_effect=TimeoutError("No receipt")
            ) as send_once,
            self.assertRaises(TimeoutError),
        ):
            await deliver(*args)
        send_once.assert_awaited_once()
        self.assertEqual(self.rows(peer), [])
        await self.assert_blocked_before_startup(args, peer)

    async def test_unsent_peer_rejects_even_a_matching_inbound_message(self):
        args = self.delivery()
        peer = await self.fail_startup(args)
        [original] = self.rows(self.db)
        message = to_request(original, peer="Company", scope=args[-1]).message
        mailbox(
            peer,
            "send",
            self.room,
            "--from",
            "Personal",
            "--to",
            "Company",
            "--key",
            "a2a:in:" + message.message_id,
            body=self.question,
        )
        await self.assert_blocked_before_startup(args, peer)

    async def test_unsent_peer_requires_original_file_and_pairing(self):
        args = self.delivery()
        peer = await self.fail_startup(args)
        await self.assert_blocked_before_startup(args[:-1] + (uuid4(),), peer)
        await self.assert_blocked_before_startup(args[:-1] + (None,), peer)
        old = peer.rename(peer.with_suffix(".old"))
        peer.write_bytes(old.read_bytes())
        await self.assert_blocked_before_startup(args, peer)

    async def test_unsent_peer_rejects_changed_room_and_orphaned_rows(self):
        args = self.delivery()
        peer = await self.fail_startup(args)
        original = peer.read_bytes()
        for change in (
            """UPDATE rooms SET roles='["Company","Personal","Extra"]'""",
            """INSERT INTO rooms VALUES ('other','["Company","Personal"]')""",
            "INSERT INTO deliveries VALUES (1,'Company','pending')",
            "INSERT INTO exports VALUES (1,'Company','unused','dir')",
        ):
            with self.subTest(change=change):
                with closing(sqlite3.connect(peer)) as conn, conn:
                    conn.execute("PRAGMA foreign_keys=OFF")
                    conn.execute(change)
                await self.assert_blocked_before_startup(args, peer)
                peer.write_bytes(original)

    async def test_unsent_peer_rechecked_after_discovery(self):
        args = self.delivery()
        peer = await self.fail_startup(args)

        @asynccontextmanager
        async def changed(*params, **options):
            async with self.listening(*params, **options) as port:
                mailbox(peer, "create", "other", "Personal", "Company")
                yield port

        with (
            patch("poppy_a2a.listening", changed),
            patch("poppy_a2a.send", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            await deliver(*args)
        self.assertEqual(self.rows(peer), [])
        self.assertEqual(len(self.rows(self.db)), 1)
        with closing(sqlite3.connect(peer)) as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM rooms").fetchone(), (2,)
            )

    async def test_unsent_peer_callback_cannot_start_a_review(self):
        args = self.delivery()
        self.card_name = "other"
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            with self.assertRaisesRegex(ValueError, "Unexpected A2A agent"):
                await deliver(*args)
            [original] = self.rows(self.db)
            request = to_request(original, peer="Company", scope=args[-1])
            with self.assertRaises(ValueError):
                await asyncio.to_thread(self.receive, request.message)
            prompt.assert_not_called()
        self.assertEqual(self.rows(self.db.with_name(f"peer-{self.mid}.db")), [])

    async def interrupt_delivery(self, args, *, reviewed=False):
        async def lose_response(client, request):
            await send(client, request)
            raise TimeoutError("Lost response")

        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            if reviewed:
                with (
                    patch("poppy_a2a.send", lose_response),
                    self.assertRaises(TimeoutError),
                ):
                    await deliver(*args)
            else:
                prompt.side_effect = ValueError("Interrupted review")
                with (
                    self.assertLogs("a2a", level="WARNING"),
                    self.assertRaises(ValueError),
                ):
                    await deliver(*args)
            prompt.assert_called_once_with("one", self.question)
        peer = self.db.with_name(f"peer-{self.mid}.db")
        self.assertEqual(len(self.rows(peer)), 2 if reviewed else 1)
        self.assertEqual(len(self.rows(self.db)), 1)
        return peer

    async def test_resume_unanswered_peer_after_interrupted_review(self):
        args = self.delivery()
        peer = await self.interrupt_delivery(args)
        original = self.request.message_id
        identity = peer.stat()
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            first, retry = await asyncio.gather(deliver(*args), deliver(*args))
            self.assertEqual(first, retry)
            self.assertEqual(await deliver(*args), first)
            prompt.assert_called_once_with("one", self.question)
        self.assertEqual((first[0]["reply_to"], first[1]), (self.mid, self.answer))
        self.assertEqual(self.request.message_id, original)
        self.assertFalse(self.poppy.pending_relays)
        self.assertTrue(os.path.samestat(identity, peer.stat()))
        for db in (self.db, peer):
            question, answer = self.rows(db)
            self.assertEqual(answer["reply_to"], question["id"])
            self.assertEqual(answer["text"], self.answer)

    async def test_peer_busy_before_write_recovers_without_reprompting(self):
        args = self.delivery()
        peer = self.db.with_name(f"peer-{self.mid}.db")
        locks = []

        def review(rid, text):
            # The worker holds the write lock through the real CLI's BEGIN.
            writer = sqlite3.connect(peer, check_same_thread=False)
            locks.append(writer)
            writer.execute("BEGIN IMMEDIATE")
            return self.answer

        try:
            with (
                patch("poppy_local.reviewed_answer", side_effect=review) as first,
                self.assertLogs("a2a", level="WARNING"),
                self.assertRaises(ValueError),
            ):
                await deliver(*args)
            first.assert_called_once_with("one", self.question)
        finally:
            for writer in locks:
                writer.close()
        self.assertEqual(len(self.rows(peer)), 1)
        self.assertEqual(len(self.rows(self.db)), 1)
        with patch("poppy_local.reviewed_answer", side_effect=AssertionError) as prompt:
            first, retry = await asyncio.gather(deliver(*args), deliver(*args))
            self.assertEqual(first, retry)
            self.assertEqual(await deliver(*args), first)
            prompt.assert_not_called()
        self.assertEqual(first[1], self.answer)
        self.assertFalse(self.poppy.pending_relays)
        for db in (self.db, peer):
            question, reply = self.rows(db)
            self.assertEqual(
                (reply["reply_to"], reply["text"]), (question["id"], self.answer)
            )

    async def fail_review_write(self, args, error):
        with (
            patch.object(MailPair, "_reply", side_effect=error),
            self.assertLogs("a2a", level="WARNING"),
            self.assertRaises(ValueError),
        ):
            await deliver(*args)

    async def test_second_busy_attempt_keeps_only_the_original_review(self):
        args = self.delivery()
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            for _ in range(2):
                await self.fail_review_write(args, CollectionError("reply_not_started"))
            result = await deliver(*args)
            self.assertEqual(result[1], self.answer)
            prompt.assert_called_once_with("one", self.question)
        self.assertEqual(len(self.rows(self.db)), 2)

    async def test_busy_retry_stops_if_another_writer_replied_at_the_peer(self):
        args = self.delivery()
        peer = self.db.with_name(f"peer-{self.mid}.db")
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            await self.fail_review_write(args, CollectionError("reply_not_started"))
            [question] = self.rows(peer)
            mailbox(
                peer,
                "reply",
                self.room,
                str(question["id"]),
                "--as",
                "Company",
                "--key",
                "other",
                body=self.answer,
            )
            before = peer.read_bytes()
            with (
                patch("poppy_a2a.listening", side_effect=AssertionError),
                self.assertRaises(ValueError),
            ):
                await deliver(*args)
            prompt.assert_called_once()
        self.assertEqual(peer.read_bytes(), before)
        self.assertEqual(len(self.rows(self.db)), 1)

    async def test_unknown_write_outcome_cannot_reuse_an_earlier_refusal(self):
        args = self.delivery()
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            await self.fail_review_write(args, CollectionError("reply_not_started"))
            await self.fail_review_write(args, TimeoutError("Private failure"))
            with (
                patch("poppy_a2a.listening", side_effect=AssertionError),
                self.assertRaisesRegex(ValueError, "Cannot verify the previous review"),
            ):
                await deliver(*args)
            prompt.assert_called_once()
        self.assertEqual(len(self.rows(self.db)), 1)

    async def test_unknown_peer_failure_keeps_the_review_pending(self):
        args = self.delivery()
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            await self.fail_review_write(args, ValueError("reply_not_started"))
            with (
                patch("poppy_a2a.listening", side_effect=AssertionError),
                self.assertRaisesRegex(ValueError, "Cannot verify the previous review"),
            ):
                await deliver(*args)
            prompt.assert_called_once()
        self.assertEqual(len(self.rows(self.db)), 1)

    async def test_lost_peer_response_resumes_without_a_second_review(self):
        args = self.delivery()
        peer = await self.interrupt_delivery(args, reviewed=True)
        before = peer.read_bytes()
        with patch("poppy_local.reviewed_answer", side_effect=AssertionError) as prompt:
            recovered = await deliver(*args)
            self.assertEqual(await deliver(*args), recovered)
            prompt.assert_not_called()
        self.assertEqual(peer.read_bytes(), before)
        self.assertEqual(recovered[1], self.answer)
        self.assertFalse(self.poppy.pending_relays)
        self.assertEqual(len(self.rows(self.db)), 2)
        _, page = self.poppy.dispatch("events", self.cid, None)
        self.assertFalse(page["working"])
        self.assertEqual(len(page["events"]), 2)
        self.assertEqual(page["events"][-1]["message"]["as_of_request"], "one")

    async def test_standalone_relay_never_adopts_an_interrupted_peer(self):
        args = self.delivery()
        peer = await self.interrupt_delivery(args, reviewed=True)
        before = peer.read_bytes()
        with (
            patch("poppy_a2a.listening", side_effect=AssertionError),
            self.assertRaisesRegex(ValueError, "Use a fresh peer database"),
        ):
            await self.call(self.mid, self.answer, scope=args[-1], remote_db=peer)
        self.assertEqual(peer.read_bytes(), before)
        self.assertEqual(len(self.rows(self.db)), 1)

    async def test_extra_peer_answer_blocks_recovery_before_dispatch(self):
        args = self.delivery()
        peer = await self.interrupt_delivery(args, reviewed=True)
        [question, _] = self.rows(peer)
        mailbox(
            peer,
            "reply",
            self.room,
            str(question["id"]),
            "--as",
            "Company",
            "--key",
            "another",
            body="Other answer",
        )
        before = peer.read_bytes()
        with (
            patch("poppy_a2a.listening", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            await deliver(*args)
        self.assertEqual(peer.read_bytes(), before)
        self.assertEqual(len(self.rows(self.db)), 1)

    async def test_pending_relay_is_bound_to_the_original_review_and_file(self):
        args = self.delivery()
        peer = await self.interrupt_delivery(args)
        original = peer.read_bytes()
        with (
            patch("poppy_a2a.listening", side_effect=AssertionError),
            patch("poppy_local.reviewed_answer", side_effect=AssertionError),
        ):
            for changed in (
                args[:-1] + (uuid4(),),
                args[:-1] + (None,),
                args[:-2] + (False, args[-1]),
                args + (Mock(),),
            ):
                with self.assertRaises(ValueError):
                    await deliver(*changed)
            self.assertEqual(peer.read_bytes(), original)
            backup = peer.with_suffix(".original")
            peer.rename(backup)
            with self.assertRaises(ValueError):
                await deliver(*args)
            self.assertFalse(peer.exists())
            peer.write_bytes(original)
            with self.assertRaises(ValueError):
                await deliver(*args)
            self.assertEqual(peer.read_bytes(), original)
        self.assertEqual(len(self.rows(self.db)), 1)

    async def test_modified_peer_receipts_never_restart_or_supply_an_answer(self):
        args = self.delivery()
        peer = await self.interrupt_delivery(args, reviewed=True)
        for column, mid in (("body", 2), ("body", 1), ("token", 1)):
            with self.subTest(column=column, mid=mid):
                db = sqlite3.connect(peer)
                try:
                    prior = db.execute(
                        f"SELECT {column} FROM messages WHERE id=?", (mid,)
                    ).fetchone()[0]
                    db.execute(
                        f"UPDATE messages SET {column}='Changed' WHERE id=?", (mid,)
                    )
                    db.commit()
                    before = peer.read_bytes()
                    with (
                        patch("poppy_a2a.listening", side_effect=AssertionError),
                        self.assertRaises(ValueError),
                    ):
                        await deliver(*args)
                    self.assertEqual(peer.read_bytes(), before)
                    db.execute(
                        f"UPDATE messages SET {column}=? WHERE id=?", (prior, mid)
                    )
                    db.commit()
                finally:
                    db.close()
        self.assertEqual(len(self.rows(self.db)), 1)

    async def test_local_answer_wins_while_peer_response_is_lost(self):
        args = self.delivery()
        peer = await self.interrupt_delivery(args, reviewed=True)
        before = peer.read_bytes()
        mailbox(
            self.db,
            "reply",
            self.room,
            str(self.mid),
            "--as",
            "Company",
            "--key",
            "local",
            body="Other answer",
        )
        with (
            patch("poppy_a2a.listening", side_effect=AssertionError),
            self.assertRaises(CollectionError),
        ):
            await deliver(*args)
        self.assertEqual(
            [m["text"] for m in self.rows(self.db)], [self.question, "Other answer"]
        )
        self.assertEqual(peer.read_bytes(), before)

    async def test_simultaneous_deliveries_start_one_relay(self):
        args = (self.poppy, self.db, self.cid, "one", self.question, True, uuid4())
        with (
            patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt,
            patch("poppy_a2a.relay_answer", wraps=relay_answer) as submit,
        ):
            results = await asyncio.gather(
                *(deliver(*args) for _ in range(4)), return_exceptions=True
            )
        submit.assert_awaited_once()
        prompt.assert_called_once_with("one", self.question)
        self.assertEqual(results, [results[0]] * 4)
        self.assertEqual(results[0][1], self.answer)
        self.assertEqual(len(self.rows(self.db)), 2)

    async def test_reopening_delivery_recovers_the_reviewed_text(self):
        args = (self.poppy, self.db, self.cid, "one", self.question, True, uuid4())
        with patch("poppy_local.reviewed_answer", return_value=self.answer) as prompt:
            first = await deliver(*args)
            self.assertEqual(first[1], self.answer)
            self.assertEqual(await deliver(*args), first)
            prompt.assert_called_once_with("one", self.question)
        self.assertEqual(len(self.rows(self.db)), 2)

    async def test_relay_preserves_a_local_reply_while_the_peer_works(self):
        def respond(text):
            self.assertEqual(text, self.question)
            mailbox(
                self.db,
                "reply",
                self.room,
                str(self.mid),
                "--as",
                "Company",
                "--key",
                "local",
                "--if-unanswered",
                body="Local answer",
            )
            return self.answer

        with self.assertRaises(CollectionError) as conflict:
            await self.call(self.mid, respond, remote_db=self.remote)
        self.assertEqual(conflict.exception.report["code"], "reply_already_recorded")
        self.assertEqual(
            [m["text"] for m in self.rows(self.db)], [self.question, "Local answer"]
        )
        self.assertEqual(
            [m["text"] for m in self.rows(self.remote)], [self.question, self.answer]
        )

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
