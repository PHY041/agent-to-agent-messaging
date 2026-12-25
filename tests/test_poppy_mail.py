"""Exercise the adapter through normal CLI processes. No ports or optional SDKs."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from file_drop import CollectionError
from link import CliError, LOOKUP_UNAVAILABLE, handle
from poppy_local import deliver
from poppy_mail import PoppyMailbox, saved_answer
from poppy_watch import Watch


def request(rid, text="A test question", **fields):
    return {"id": rid, "message": dict(author={"type": "agent"}, text=text, **fields)}


class ConcurrentReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "queue.db"
        self.box = PoppyMailbox(self.db, "visitor", "desk")
        _, created = await asyncio.to_thread(
            self.box.dispatch, "create", None, request("one")
        )
        self.cid = created["conversation_id"]
        self.args = self.box, self.db, self.cid, "one", "A test question", True, None
        self.started, self.release = Event(), Event()
        self.tasks = []
        self.review = Mock(return_value="Reviewed")

        def pause(rid, text):
            self.started.set()
            self.assertTrue(self.release.wait(10))
            return self.review(rid, text)

        prompt = patch("poppy_local.reviewed_answer", side_effect=pause)
        self.prompt = prompt.start()
        self.addCleanup(prompt.stop)
        self.first = self.retry()
        self.assertTrue(await asyncio.to_thread(self.started.wait, 5))

    def retry(self):
        task = asyncio.create_task(deliver(*self.args))
        self.tasks.append(task)
        return task

    async def asyncTearDown(self):
        self.release.set()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def test_matching_retries_share_one_review_while_other_mail_progresses(self):
        retries = [self.retry() for _ in range(4)]
        await asyncio.to_thread(
            self.box.dispatch, "messages", self.cid, request("two", "And in blue moon?")
        )
        other = await asyncio.wait_for(
            deliver(
                self.box, self.db, self.cid, "two", "And in blue moon?", False, None
            ),
            timeout=5,
        )
        self.assertEqual(other[1], "2")
        self.assertTrue(all(not task.done() for task in retries))
        self.release.set()
        first, *rest = await asyncio.gather(*self.tasks)
        self.prompt.assert_called_once()
        self.assertEqual(rest, [first] * 4)
        saved_id = first[0]["reply_id"]
        first[0]["reply_id"] = -1
        self.assertTrue(all(item[0]["reply_id"] == saved_id for item in rest))
        _, page = await asyncio.to_thread(self.box.dispatch, "events", self.cid, None)
        answers = [
            event["message"]["text"]
            for event in page["events"]
            if event.get("message", {}).get("role") == "company"
        ]
        self.assertEqual(answers, ["2", "Reviewed"])

    async def test_conflicting_review_cannot_join_or_start_new_work(self):
        watch = Mock()
        watch.respond.return_value = "Other"
        for options in (
            ("Changed", True, None),
            ("A test question", False, None),
            ("A test question", True, None, watch),
            ("A test question", True, uuid4()),
        ):
            with (
                patch("poppy_local._review", side_effect=AssertionError),
                self.assertRaisesRegex(ValueError, "Conflicting Poppy review"),
            ):
                await asyncio.wait_for(deliver(*self.args[:4], *options), 2)
        watch.respond.assert_not_called()
        self.release.set()
        self.assertEqual((await self.first)[1], "Reviewed")
        self.prompt.assert_called_once()

    async def test_another_event_loop_cannot_join_the_review(self):
        def other_loop():
            return asyncio.run(deliver(*self.args))

        with self.assertRaisesRegex(ValueError, "Conflicting Poppy review"):
            await asyncio.wait_for(asyncio.to_thread(other_loop), 3)
        self.release.set()
        self.assertEqual((await self.first)[1], "Reviewed")
        self.prompt.assert_called_once()

    async def test_cancelled_callers_do_not_restart_the_review(self):
        waiter = self.retry()
        await asyncio.sleep(0)
        for caller in (self.first, waiter):
            caller.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await caller
        later = self.retry()
        await asyncio.sleep(0)
        self.release.set()
        result = await asyncio.wait_for(later, 5)
        self.assertEqual(result[1], "Reviewed")
        self.assertEqual(await deliver(*self.args), result)
        self.prompt.assert_called_once()

    async def test_failed_review_redacts_waiters_and_allows_explicit_retry(self):
        self.review.side_effect = ValueError("Private review detail")
        waiter = self.retry()
        await asyncio.sleep(0)
        self.release.set()
        first, retry = await asyncio.gather(self.first, waiter, return_exceptions=True)
        self.assertIn("Private", str(first))
        self.assertIsInstance(retry, ValueError)
        self.assertNotIn("Private", str(retry))
        self.assertIsNone(retry.__context__)
        self.prompt.assert_called_once()
        self.review.side_effect = None
        self.assertEqual((await deliver(*self.args))[1], "Reviewed")
        self.assertEqual(self.prompt.call_count, 2)


class DirectRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "queue.db"
        self.box = PoppyMailbox(self.db, "visitor", "desk")
        _, created = await asyncio.to_thread(
            self.box.dispatch, "create", None, request("one")
        )
        self.cid = created["conversation_id"]
        self.room, self.mid = self.box.address(self.cid, "one")
        self.args = self.box, self.db, self.cid, "one", "A test question", True, None
        prompt = patch("poppy_local.reviewed_answer", return_value="Original review")
        self.prompt = prompt.start()
        self.addCleanup(prompt.stop)

    async def interrupt(self, error, *, committed=False, args=None):
        local = self.box.local

        def send(action, *params, **options):
            if action == "reply":
                if committed:
                    local(action, *params, **options)
                raise error
            return local(action, *params, **options)

        with (
            patch.object(self.box, "local", send),
            self.assertRaises(type(error)) as caught,
        ):
            await deliver(*(args or self.args))
        self.assertEqual(str(caught.exception), str(error))

    async def test_writer_lock_reuses_review_without_a_new_prompt(self):
        locks = []

        def review(rid, text):
            writer = sqlite3.connect(self.db, check_same_thread=False)
            locks.append(writer)
            writer.execute("BEGIN IMMEDIATE")
            return "Original review"

        self.prompt.side_effect = review
        try:
            with self.assertRaises(CollectionError) as failed:
                await deliver(*self.args)
            self.assertEqual(failed.exception.report["code"], "reply_not_started")
        finally:
            for writer in locks:
                writer.close()
        self.prompt.side_effect = AssertionError
        self.box.local("ack", self.room, str(self.mid), "--as", "desk")
        results = await asyncio.gather(*(deliver(*self.args) for _ in range(3)))
        self.assertEqual(results, [results[0]] * 3)
        self.assertEqual(await deliver(*self.args), results[0])
        self.assertEqual(results[0][1], "Original review")
        self.prompt.assert_called_once_with("one", "A test question")
        _, page = await asyncio.to_thread(self.box.dispatch, "events", self.cid, None)
        _, reply = page["events"]
        self.assertEqual(reply["message"]["as_of_request"], "one")
        self.assertFalse(page["working"])
        self.assertFalse(self.box.pending_direct)

    @unittest.skipUnless(os.name == "posix", "Private exchange directory")
    async def test_watch_reuses_the_original_confirmation_code(self):
        folder = self.db.parent / "watch"
        folder.mkdir(mode=0o700)
        watch = Watch(folder, timeout=30)
        text = f"{watch.code} | {watch.expected} | 17+23=?"
        _, created = await asyncio.to_thread(
            self.box.dispatch, "create", None, request(watch.rid, text)
        )
        args = (
            self.box,
            self.db,
            created["conversation_id"],
            watch.rid,
            text,
            False,
            None,
            watch,
        )
        await self.interrupt(CollectionError("reply_not_started"), args=args)
        original = watch.answer
        await self.interrupt(CollectionError("reply_not_started"), args=args)
        with patch.object(watch, "respond", side_effect=AssertionError):
            _, answer = await deliver(*args)
        self.assertEqual(answer, original)
        self.assertEqual(answer, f"40 | {watch.code}")
        self.prompt.assert_not_called()

    async def test_timeout_consumes_previous_refusal_and_blocks_another_write(self):
        await self.interrupt(CollectionError("reply_not_started"))
        await self.interrupt(TimeoutError("Private detail"))
        before = self.db.read_bytes()
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            await deliver(*self.args)
        self.prompt.assert_called_once()
        self.assertEqual(before, self.db.read_bytes())

    async def test_lost_receipt_requires_the_reviewed_text(self):
        await self.interrupt(TimeoutError("Unknown outcome"), committed=True)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "UPDATE messages SET body='Changed' WHERE reply_to=?", (self.mid,)
            )
        with self.assertRaisesRegex(ValueError, "Cannot verify"):
            await deliver(*self.args)
        self.prompt.assert_called_once()

    async def test_lost_receipt_recovers_a_committed_review(self):
        await self.interrupt(TimeoutError("Unknown outcome"), committed=True)
        before = self.db.read_bytes()
        turn, answer = await deliver(*self.args)
        self.assertEqual((turn["reply_to"], answer), (self.mid, "Original review"))
        self.assertEqual(before, self.db.read_bytes())
        self.prompt.assert_called_once()

    async def test_busy_review_cannot_change_route_or_mailbox(self):
        await self.interrupt(CollectionError("reply_not_started"))
        relay = Mock(relay_answer=AsyncMock(side_effect=AssertionError))
        with patch.dict("sys.modules", {"poppy_a2a": relay}):
            for changed in (
                self.args[:-2] + (False, None),
                self.args + (Mock(),),
                self.args[:-1] + (uuid4(),),
            ):
                with self.assertRaises(ValueError):
                    await deliver(*changed)
        relay.relay_answer.assert_not_called()
        original = self.db.read_bytes()
        self.db.rename(self.db.with_suffix(".old"))
        self.db.write_bytes(original)
        with self.assertRaises(ValueError):
            await deliver(*self.args)
        self.assertEqual(original, self.db.read_bytes())
        self.prompt.assert_called_once()

    async def test_other_writer_wins_before_the_direct_retry(self):
        await self.interrupt(CollectionError("reply_not_started"))
        self.box.local(
            "reply",
            self.room,
            str(self.mid),
            "--as",
            "desk",
            "--key",
            "other",
            body="Elsewhere",
        )
        before = self.db.read_bytes()
        with self.assertRaises(CollectionError) as error:
            await deliver(*self.args)
        self.assertEqual(error.exception.report["code"], "reply_already_recorded")
        self.assertEqual(before, self.db.read_bytes())
        self.prompt.assert_called_once()

    async def test_closed_conversation_discards_the_unwritten_review(self):
        await self.interrupt(CollectionError("reply_not_started"))
        await asyncio.to_thread(self.box.dispatch, "close", self.cid, {"id": "done"})
        before = self.db.read_bytes()
        with self.assertRaises(ValueError):
            await deliver(*self.args)
        self.assertEqual(before, self.db.read_bytes())
        self.assertFalse(self.box.pending_direct)
        self.prompt.assert_called_once()


class MailTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "exchange.db"
        self.box = PoppyMailbox(self.db, "visitor", "desk")
        self.dispatch = self.box.dispatch

    def start(self, rid="A"):
        status, response = self.dispatch("create", None, request(rid))
        self.assertEqual(status, 201)
        self.assertEqual(set(response), {"conversation_id"})
        cid = response["conversation_id"]
        return cid, self.box.threads[cid].room

    def inbox(self, room):
        return self.box.local("inbox", room, "--as", "desk")["messages"]

    def reply(self, room, mid, text):
        return self.box.local(
            "reply", room, str(mid), "--as", "desk", "--key", f"reply-{mid}", body=text
        )

    def read(self, cid, cursor=None):
        status, data = self.dispatch("events", cid, None, cursor)
        self.assertEqual(status, 200)
        return data

    def test_retry_and_exact_local_reply(self):
        cid, room = self.start()
        receipt = self.read(cid)
        self.assertTrue(receipt["working"])
        self.assertEqual(
            receipt["events"][0]["message"],
            dict(request("A")["message"], id="A", role="user"),
        )
        self.assertEqual(
            self.dispatch("create", None, request("A"), wait=True), (201, receipt)
        )
        self.assertEqual(
            self.dispatch("create", None, request("A", "Changed")),
            (409, {"error": "request_id_conflict"}),
        )
        self.assertEqual(self.dispatch("messages", cid, request("A"))[0], 409)
        [incoming] = self.inbox(room)
        self.assertEqual(incoming["source"], "visitor")
        self.assertEqual(incoming["to"], ["desk"])
        self.box.local(
            "send",
            room,
            "--from",
            "desk",
            "--to",
            "visitor",
            "--key",
            "extra",
            body="Local only",
        )
        self.assertEqual(self.read(cid), receipt)
        self.reply(room, incoming["id"], "A reply")
        self.assertTrue(self.reply(room, incoming["id"], "A reply")["duplicate"])
        answer = self.read(cid, receipt["cursor"])
        self.assertFalse(answer["working"])
        [event] = answer["events"]
        self.assertEqual(event["message"]["as_of_request"], "A")
        self.assertEqual(event["message"]["text"], "A reply")
        self.assertEqual(self.read(cid, receipt["cursor"]), answer)
        self.assertEqual(self.read(cid, answer["cursor"])["events"], [])
        answer["events"].clear()
        self.assertEqual(len(self.read(cid)["events"]), 2)

    def test_foreign_key_and_wrong_parent_never_read_an_answer_body(self):
        cid, room = self.start()
        self.dispatch("messages", cid, request("B"))
        first, second = self.inbox(room)
        self.reply(room, second["id"], "Private")
        args = (self.db, room, "visitor", "desk")
        with patch("poppy_mail.handle", wraps=handle) as read:
            with self.assertRaises(CollectionError):
                saved_answer(*args, second["id"], "poppy:other")
            with self.assertRaisesRegex(ValueError, "Cannot verify"):
                saved_answer(*args, first["id"], f"reply-{second['id']}")
        self.assertNotIn("inbox", [call.args[1].action for call in read.call_args_list])

    def test_failed_lookup_is_not_permission_to_ask_again(self):
        _, room = self.start()
        [question] = self.inbox(room)

        def unavailable(db, args):
            if args.action == "lookup":
                raise CliError(LOOKUP_UNAVAILABLE)
            return handle(db, args)

        with (
            patch("poppy_mail.handle", unavailable),
            self.assertRaises(CliError) as error,
        ):
            saved_answer(self.db, room, "visitor", "desk", question["id"], "poppy:test")
        self.assertEqual(error.exception.report, LOOKUP_UNAVAILABLE)

    def test_multiple_conversations_and_untrusted_cursor(self):
        first, one = self.start()
        second, two = self.start("B")
        self.assertNotEqual(one, two)
        cursor = self.read(first)["cursor"]
        self.assertEqual(
            self.dispatch("messages", second, request("C"), cursor),
            (400, {"error": "invalid_cursor"}),
        )
        self.assertEqual(self.dispatch("events", "missing", None)[0], 404)
        self.assertEqual(len(self.inbox(two)), 1)
        body = request(
            "C", as_of_cursor=cursor, id="wrong", role="company", to="someone"
        )
        status, result = self.dispatch("messages", first, body, cursor, True)
        self.assertEqual(status, 202)
        self.assertEqual(
            result["events"][0]["message"],
            dict(request("C", as_of_cursor=cursor)["message"], id="C", role="user"),
        )
        a, c = self.inbox(one)
        self.assertIsNone(c["reply_to"])
        self.reply(one, c["id"], "second first")
        state = self.read(first)
        self.assertTrue(state["working"])
        self.assertNotIn("as_of_request", state["events"][-1]["message"])
        self.reply(one, a["id"], "done")
        self.assertFalse(self.read(first)["working"])
        self.assertTrue(self.read(second)["working"])

    def test_close_includes_direct_write_already_in_progress(self):
        cid, room = self.start()
        other, _ = self.start("B")
        thread = self.box.threads[cid]
        local, lock = self.box.local, thread.write_lock
        writing, closing_now, finish = Event(), Event(), Event()

        def pause(action, *args, **kwargs):
            if action == "reply":
                writing.set()
                self.assertTrue(finish.wait(8))
            return local(action, *args, **kwargs)

        @contextmanager
        def mark_close():
            closing_now.set()
            with lock:
                yield

        with (
            patch.object(self.box, "local", pause),
            ThreadPoolExecutor(max_workers=3) as pool,
        ):
            task = pool.submit(
                asyncio.run,
                deliver(self.box, self.db, cid, "A", "A test question", False, None),
            )
            self.assertTrue(writing.wait(5))
            with patch.object(thread, "write_lock", mark_close()):
                close = pool.submit(
                    self.dispatch, "close", cid, {"id": "done"}, wait=True
                )
                try:
                    self.assertTrue(closing_now.wait(5))
                    unrelated = pool.submit(self.read, other)
                    self.assertTrue(unrelated.result(timeout=3)["working"])
                    self.assertFalse(close.done())
                finally:
                    finish.set()
                code, page = close.result(timeout=5)
            receipt, answer = task.result(timeout=5)
        self.assertEqual(code, 202)
        self.assertEqual(receipt["reply_to"], self.inbox(room)[0]["id"])
        _, message, state = page["events"]
        self.assertEqual(message["message"]["text"], answer)
        self.assertEqual(state["type"], "state")
        self.assertEqual(self.read(cid), page)

    def test_close_and_late_reply(self):
        cid, room = self.start()
        receipt = self.read(cid)
        for rid in ("done", "done", "again"):
            self.assertEqual(
                self.dispatch("close", cid, {"id": rid}),
                (202, {"conversation_id": cid}),
            )
        self.assertEqual(
            self.dispatch("messages", cid, request("new")),
            (409, {"error": "conversation_closed"}),
        )
        self.assertEqual(
            self.dispatch("create", None, request("A")), (201, {"conversation_id": cid})
        )
        self.reply(room, self.inbox(room)[0]["id"], "late")
        final = self.read(cid, receipt["cursor"])
        self.assertTrue(final["closed"])
        self.assertFalse(final["working"])
        self.assertEqual([e["type"] for e in final["events"]], ["state"])

    def test_rejected_messages_have_no_side_effect(self):
        for body in (
            None,
            {},
            request(""),
            request("a/b"),
            request("a" * 257),
            request("ok", "x\ny"),
            request("ok", " "),
            request("ok", "x" * 2001),
            request("ok", data={}),
            {"id": "a", "message": {"text": "x", "author": {"type": "human"}}},
            dict(request("ok"), parent_conversation_id="x"),
        ):
            self.assertEqual(
                self.dispatch("create", None, body), (400, {"error": "invalid_request"})
            )
        self.assertFalse(self.db.exists())

    def test_simultaneous_retry(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(
                pool.map(
                    lambda _: self.dispatch("create", None, request("x" * 256)),
                    range(3),
                )
            )
        self.assertEqual(results, [results[0]] * 3)
        [thread] = self.box.threads.values()
        self.assertEqual(len(self.inbox(thread.room)), 1)
