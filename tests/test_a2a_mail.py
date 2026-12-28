"""Two disposable mailboxes exchanging SDK messages without any transport."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from functools import partial
from importlib.util import find_spec
import multiprocessing
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

if find_spec("a2a") is None:
    raise unittest.SkipTest("Install the optional A2A SDK to check paired mailboxes")

from a2a.types import Message, Part, Role

import a2a_mail
from a2a_mail import MailPair
from a2a_wire import peer_context
from file_drop import CollectionError, mailbox
from link import CliError, LOOKUP_UNAVAILABLE, handle
from mail_check import isolated_env


def _paused_receiver(open_pair, request, pipe):
    """Run in a fresh interpreter with the disposable HOME from setUp."""

    def skill(text):
        pipe.send(text)
        if not pipe.poll(15):
            raise TimeoutError("Test worker was not released")
        if pipe.recv() == "exit":
            os._exit(17)  # No Python cleanup and no saved answer.
        return text.upper()

    with pipe:
        answer = open_pair().receive(Message.FromString(request), skill)
        pipe.send(answer.SerializeToString())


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

    @contextmanager
    def overlapping_retry(self, message, skill):
        """Pause one skill until a second worker is waiting for its result."""
        started, joined, release = Event(), Event(), Event()

        def paused(text):
            started.set()
            self.assertTrue(release.wait(15))
            return skill(text)

        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(self.b.receive, message, paused)
            try:
                self.assertTrue(started.wait(5))
                done = self.b._inflight[message.message_id].done
                wait = done.wait

                def observe():
                    joined.set()
                    return wait(15)

                with patch.object(done, "wait", observe):
                    retry = pool.submit(self.b.receive, deepcopy(message), self.fail)
                    self.assertTrue(joined.wait(5))
                    self.assertFalse(retry.done())
                    yield pool, first, retry
            finally:
                release.set()
        self.assertFalse(self.b._inflight)

    def test_overlapping_retry_shares_only_the_matching_request(self):
        _, original = self.a.prepare("one", "First?")
        _, second = self.a.prepare("two", "Second?")
        skill = Mock(return_value="First answer")
        with self.overlapping_retry(original.message, skill) as (pool, first, retry):
            for field in ("text", "context_id"):
                bad = deepcopy(original.message)
                if field == "text":
                    bad.parts[0].text = "Changed"
                else:
                    bad.context_id = str(UUID(int=999))
                with self.subTest(field=field), self.assertRaises(ValueError):
                    pool.submit(self.b.receive, bad, self.fail).result(5)
            other = pool.submit(self.b.receive, second.message, str.upper).result(5)
            self.assertEqual(other.parts[0].text, "SECOND?")
            self.assertFalse(retry.done())
        original_answer = first.result()
        self.assertEqual(original_answer, retry.result())
        original_answer.parts[0].text = "Modified by client"
        self.assertEqual(retry.result().parts[0].text, "First answer")
        self.assertEqual(self.b.receive(original.message, self.fail), retry.result())
        skill.assert_called_once_with("First?")
        self.assertEqual(len(self.b.local("thread", "room")["messages"]), 4)

    def test_overlapping_failure_wakes_waiters_and_allows_a_new_attempt(self):
        _, request = self.a.prepare("one", "Question")
        skill = Mock(side_effect=ValueError("Private skill error"))
        with self.overlapping_retry(request.message, skill) as (_, first, retry):
            self.assertFalse(first.done())
        with self.assertRaisesRegex(ValueError, "Private skill error"):
            first.result()
        with self.assertRaises(ValueError) as caught:
            retry.result()
        self.assertNotIn("Private", str(caught.exception))
        skill.assert_called_once()
        result = self.b.receive(request.message, str.upper)
        self.assertEqual(result.parts[0].text, "QUESTION")

    def test_local_reply_during_skill_stops_both_a2a_callers(self):
        _, request = self.a.prepare("one", "First?")
        _, later = self.a.prepare("two", "Second?")
        skill = Mock(return_value="Late skill result")
        with self.overlapping_retry(request.message, skill) as (pool, first, retry):
            [original] = self.b.local("resume", "room", "--as", "b")["incoming"]
            mid = str(original["id"])
            local = self.b.local(
                "reply",
                "room",
                mid,
                "--as",
                "b",
                "--key",
                "elsewhere",
                "--if-unanswered",
                body="Private local answer",
            )
            other = pool.submit(self.b.receive, later.message, str.upper).result(5)
            self.assertEqual(other.parts[0].text, "SECOND?")
        with self.assertRaises(CollectionError) as conflict:
            first.result()
        self.assertEqual(conflict.exception.report["code"], "reply_already_recorded")
        with self.assertRaisesRegex(
            ValueError, "concurrent A2A request failed"
        ) as waiting:
            retry.result()
        for error in (conflict.exception, waiting.exception):
            self.assertNotIn("Private local answer", str(error))
            self.assertNotIn("Late skill result", str(error))
        with self.assertRaisesRegex(ValueError, "Cannot verify a stored A2A answer"):
            self.open_b().receive(request.message, skill)
        skill.assert_called_once_with("First?")
        receipt = self.b.local("status", "room", mid, "--as", "b", "--own-replies")
        self.assertEqual(receipt["reply_ids"], {"b": [local["id"]]})
        self.assertEqual(self.a.local("inbox", "room", "--as", "a")["messages"], [])

    def test_fresh_question_answered_before_the_snapshot_skips_the_skill(self):
        _, request = self.a.prepare("one", "Question")
        post = self.b._post

        def interleave(*args):
            result = post(*args)
            self.assertFalse(result["duplicate"])
            self.b.local(
                "reply",
                "room",
                str(result["id"]),
                "--as",
                "b",
                "--key",
                "local",
                body="Private",
            )
            return result

        skill = Mock(return_value="Should never run")
        with patch.object(self.b, "_post", interleave), self.assertRaises(ValueError):
            self.b.receive(request.message, skill)
        skill.assert_not_called()
        self.assertEqual(len(self.b.local("thread", "room")["messages"]), 2)

    def test_accept_rejects_same_text_already_saved_by_another_route(self):
        mid, request = self.a.prepare("one", "Question")
        answer = self.b.receive(request.message, str.upper)
        self.a.local(
            "reply",
            "room",
            str(mid),
            "--as",
            "b",
            "--key",
            "other",
            "--if-unanswered",
            body=answer.parts[0].text,
        )
        before = self.a._db.read_bytes()
        for sender in (self.a, self.open_a()):
            with self.assertRaises(CollectionError) as conflict:
                sender.accept(mid, answer)
            self.assertEqual(
                conflict.exception.report["code"], "reply_already_recorded"
            )
        self.assertEqual(self.a._db.read_bytes(), before)

    def test_overlapping_retry_waits_for_storage_and_recovers_a_lost_result(self):
        _, request = self.a.prepare("one", "Question")
        write = self.b._reply

        def lose_result(*args):
            write(*args)
            raise OSError("Private write error")

        with (
            patch.object(self.b, "_reply", lose_result),
            self.overlapping_retry(request.message, str.upper) as (_, first, retry),
        ):
            self.assertFalse(first.done())
        with self.assertRaises(OSError):
            first.result()
        with self.assertRaises(RuntimeError):
            retry.result()
        result = self.b.receive(request.message, self.fail)
        self.assertEqual(result.parts[0].text, "QUESTION")
        guarded = self.open_b(retry_unanswered=False)
        self.assertEqual(guarded.receive(request.message, self.fail), result)
        self.assertEqual(len(self.b.local("thread", "room")["messages"]), 2)

    def test_retry_unanswered_requires_a_boolean(self):
        for value in (0, 1, None, "false"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.open_b(retry_unanswered=value)

    def test_guarded_retry_stops_after_skill_runs_without_a_saved_answer(self):
        _, request = self.a.prepare("one", "Private question")
        receiver = self.open_b(retry_unanswered=False)
        skill = Mock(return_value="Private answer")
        with (
            patch.object(receiver, "_reply", side_effect=OSError("Private failure")),
            self.assertRaises(OSError),
        ):
            receiver.receive(request.message, skill)

        [original] = receiver.local("thread", "room")["messages"]
        for status in ("pending", "acknowledged"):
            if status == "acknowledged":
                receiver.local("ack", "room", str(original["id"]), "--as", "b")
            reopened = self.open_b(retry_unanswered=False)
            before = reopened._db.read_bytes()
            with self.subTest(status=status):
                with self.assertRaises(a2a_mail.SkillOutcomeUnknown) as caught:
                    reopened.receive(request.message, skill)
                self.assertIsInstance(caught.exception, RuntimeError)
                self.assertNotIn("Private", str(caught.exception))
                self.assertNotIn(request.message.message_id, str(caught.exception))
                self.assertEqual(reopened._db.read_bytes(), before)
        skill.assert_called_once_with("Private question")

    @staticmethod
    def verified_answer(message, text="Checked"):
        return Message(
            role=Role.ROLE_AGENT,
            message_id=a2a_mail.reply_id(message.message_id),
            context_id=message.context_id,
            parts=[Part(text=text)],
        )

    def test_request_by_key_recovers_the_original_request_and_answer(self):
        key = "review-" + "x" * 112
        mid, original = self.a.prepare(key, "Same question")
        self.a.prepare("twin", "Same question")
        answer = self.b.receive(original.message, str.upper)
        reopened = self.open_a()
        found, request = reopened.request_by_key(key)
        self.assertEqual((found, request), (mid, original))
        replay = self.open_b().receive(request.message, self.fail)
        self.assertEqual(replay, answer)
        receipt = reopened.accept(found, replay)
        self.assertFalse(receipt["duplicate"])
        request.message.parts[0].text = "Local edit"
        again = self.open_a()
        self.assertEqual(again.request_by_key(key), (mid, original))
        self.assertEqual(again.accept(mid, answer), dict(receipt, duplicate=True))

    def test_request_by_key_reads_one_addressed_question_in_one_snapshot(self):
        self.a.prepare("earlier", "Earlier")
        mid, request = self.a.prepare("review", "Selected")
        self.a.prepare("later", "Later")
        reads = []

        def observe(db, args):
            self.assertTrue(db.in_transaction)
            self.assertEqual(args.room, "room")
            reads.append((db, args.action))
            if args.action == "lookup":
                self.assertEqual((args.role, args.key), ("a", "a2a:send:review"))
            else:
                self.assertEqual(
                    (args.action, args.role, args.only), ("inbox", "b", mid)
                )
            return handle(db, args)

        before = self.a._db.read_bytes()
        with (
            patch.object(a2a_mail, "handle", observe),
            patch.object(self.a, "local", side_effect=AssertionError),
        ):
            self.assertEqual(self.a.request_by_key("review"), (mid, request))
        self.assertEqual([action for _, action in reads], ["lookup", "inbox"])
        self.assertIs(reads[0][0], reads[1][0])
        self.assertEqual(self.a._db.read_bytes(), before)

    def test_request_by_key_rejects_invalid_or_unrelated_keys_before_body_read(self):
        self.a.prepare("review", "Selected")
        other = self.a._post("b", "a", "a2a:send:other", "Reverse question")
        self.a._reply(other["id"], "a", "a2a:send:reply", "Unrelated answer")

        def lookup_only(db, args):
            self.assertEqual(args.action, "lookup")
            return handle(db, args)

        before = self.a._db.read_bytes()
        with (
            patch.object(a2a_mail, "handle", lookup_only),
            patch.object(self.a, "local", side_effect=AssertionError),
        ):
            for key in (None, 1, "", " ", "x" * 120, "reveiw", "other", "reply"):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    self.a.request_by_key(key)
        self.assertEqual(self.a._db.read_bytes(), before)

    def test_incoming_message_reopens_only_the_requested_question(self):
        self.b.prepare("other", "Unrelated note")
        message, mid = self.pending_request()
        _, twin = self.a.prepare("twin", message.parts[0].text)
        self.b.receive(twin.message, lambda _: "Other answer")
        wire_id, context = message.message_id, message.context_id
        receiver = self.open_b(retry_unanswered=False)
        pending = receiver.incoming_message(wire_id, context_id=context)
        self.assertEqual(pending, message)
        self.assertIsNone(receiver.stored_answer(pending))
        receiver.record_verified_answer(pending, self.verified_answer(message))
        pending.parts[0].text = "Local edit"

        reads = []

        def observe(db, args):
            self.assertTrue(db.in_transaction)
            reads.append((db, args.action))
            if args.action == "lookup":
                self.assertEqual((args.role, args.key), ("a", "a2a:in:" + wire_id))
            else:
                self.assertEqual(
                    (args.action, args.role, args.only), ("inbox", "b", mid)
                )
            return handle(db, args)

        reopened = self.open_b()
        before = reopened._db.read_bytes()
        with (
            patch.object(a2a_mail, "handle", observe),
            patch.object(reopened, "local", side_effect=AssertionError),
        ):
            found = reopened.incoming_message(wire_id, context_id=context)
        self.assertEqual(reads, [(reads[0][0], "lookup"), (reads[0][0], "inbox")])
        self.assertEqual(reopened._db.read_bytes(), before)
        self.assertEqual(found, message)
        self.assertEqual(reopened.stored_answer(found), "Checked")

    def test_incoming_message_rejects_unknown_or_unpaired_ids_before_reading_text(self):
        message, _ = self.pending_request()
        wire_id, context = message.message_id, message.context_id
        before = self.b._db.read_bytes()
        with patch.object(self.b, "_inbox_text", side_effect=AssertionError):
            for invalid in (None, 1, "", "bad", str(UUID(int=99))):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(ValueError):
                        self.b.incoming_message(invalid, context_id=context)
                    with self.assertRaises(ValueError):
                        self.b.incoming_message(wire_id, context_id=invalid)
            with self.assertRaises(ValueError):
                self.b.incoming_message(wire_id.replace("-", ""), context_id=context)
        self.assertEqual(self.b._db.read_bytes(), before)

    def test_incoming_message_rejects_a_reply_or_invalid_stored_question(self):
        message, mid = self.pending_request()
        outbound, _ = self.b.prepare("out", "Separate question")
        foreign_id = str(UUID(int=99))
        self.b._reply(outbound, "a", "a2a:in:" + foreign_id, "Unrelated reply")
        with (
            patch.object(self.b, "_inbox_text", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            self.b.incoming_message(foreign_id, context_id=message.context_id)
        with closing(sqlite3.connect(self.b._db)) as db, db:
            db.execute("UPDATE messages SET body=? WHERE id=?", ("bad\nquestion", mid))
        with self.assertRaises(ValueError):
            self.b.incoming_message(message.message_id, context_id=message.context_id)

    def test_record_verified_answer_recovers_after_restart_without_repeating_work(self):
        self.b.prepare("other", "Unrelated question")
        mid, request = self.a.prepare("one", "First?")
        message = request.message
        receiver = self.open_b(retry_unanswered=False)
        with (
            patch.object(receiver, "_reply", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            receiver.receive(message, lambda _: "Checked")
        with self.assertRaises(a2a_mail.SkillOutcomeUnknown):
            receiver.receive(message, self.fail)
        answer = self.verified_answer(message)
        receipt = receiver.record_verified_answer(message, answer)
        _, question, reply = receiver.local("thread", "room")["messages"]
        self.assertNotEqual(question["id"], mid)
        self.assertEqual(reply["reply_to"], question["id"])
        self.assertEqual(receipt, dict(id=reply["id"], duplicate=False))

        reopened = self.open_b(retry_unanswered=False)
        self.assertEqual(
            reopened.record_verified_answer(message, answer),
            dict(receipt, duplicate=True),
        )
        self.assertEqual(reopened.stored_answer(message), "Checked")
        replay = reopened.receive(message, self.fail)
        self.assertEqual(replay, answer)
        self.assertFalse(self.a.accept(mid, replay)["duplicate"])
        self.assertTrue(self.a.accept(mid, replay)["duplicate"])
        before = reopened._db.read_bytes()
        with self.assertRaises(ValueError):
            reopened.record_verified_answer(
                message, self.verified_answer(message, "New")
            )
        self.assertEqual(reopened._db.read_bytes(), before)

    def test_record_verified_answer_requires_the_exact_request_and_reply(self):
        message, _ = self.pending_request()
        receiver = self.open_b(retry_unanswered=False)
        _, other = self.a.prepare("other", message.parts[0].text)
        answer = self.verified_answer(message)
        before = receiver._db.read_bytes()
        with self.assertRaises(ValueError):
            self.b.record_verified_answer(message, answer)
        with self.assertRaises(ValueError):
            receiver.record_verified_answer(
                other.message, self.verified_answer(other.message)
            )
        self.assertEqual(receiver._db.read_bytes(), before)

        with self.assertRaises(ValueError):
            receiver.receive(other.message, lambda _: "")
        changed = deepcopy(message)
        changed.parts[0].text = "Altered"
        foreign = deepcopy(message)
        foreign.context_id = str(UUID(int=99))
        wrong_role = deepcopy(answer)
        wrong_role.role = Role.ROLE_USER
        before = receiver._db.read_bytes()
        for question, result in (
            (other.message, answer),
            (changed, answer),
            (foreign, self.verified_answer(foreign)),
            (message, self.verified_answer(foreign)),
            (message, wrong_role),
            (message, self.verified_answer(message, "bad\nanswer")),
        ):
            with (
                self.subTest(question=question, result=result),
                self.assertRaises(ValueError),
            ):
                receiver.record_verified_answer(question, result)
        self.assertEqual(receiver._db.read_bytes(), before)

    def test_record_verified_answer_never_adopts_a_manual_reply(self):
        message, mid = self.pending_request()
        self.b._reply(mid, "b", "manual", "Checked")
        receiver = self.open_b(retry_unanswered=False)
        before = receiver._db.read_bytes()
        with self.assertRaises(ValueError):
            receiver.record_verified_answer(message, self.verified_answer(message))
        self.assertEqual(receiver._db.read_bytes(), before)

    def test_record_verified_answer_respects_active_work_and_write_guard(self):
        _, request = self.a.prepare("one", "First?")
        message = request.message
        receiver = self.open_b(retry_unanswered=False)
        answer = self.verified_answer(message)

        def interrupted(_):
            with self.assertRaises(TimeoutError):
                receiver.record_verified_answer(message, answer)
            raise RuntimeError("Interrupted")

        with self.assertRaisesRegex(RuntimeError, "Interrupted"):
            receiver.receive(message, interrupted)
        closed = Mock(side_effect=PermissionError)
        reopened = self.open_b(retry_unanswered=False, write_guard=closed)
        with self.assertRaises(PermissionError):
            reopened.record_verified_answer(message, answer)
        self.assertIsNone(receiver.stored_answer(message))
        self.assertFalse(receiver.record_verified_answer(message, answer)["duplicate"])

    def test_skill_cannot_wait_for_its_own_request(self):
        _, request = self.a.prepare("one", "Question")

        def recursive(text):
            flight = self.b._inflight[request.message.message_id]
            with patch.object(flight.done, "wait", side_effect=AssertionError):
                return self.b.receive(request.message, self.fail)

        with self.assertRaisesRegex(ValueError, "Recursive"):
            self.b.receive(request.message, recursive)
        self.assertFalse(self.b._inflight)

    @contextmanager
    def paused_process(self, message):
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        worker = ctx.Process(
            target=_paused_receiver,
            args=(self.open_b, message.SerializeToString(), child),
        )
        with parent, child:
            worker.start()
            child.close()
            try:
                self.assertTrue(parent.poll(10))
                self.assertEqual(parent.recv(), message.parts[0].text)
                yield parent, worker
            finally:
                parent.close()
                worker.join(10)
                self.assertFalse(worker.is_alive())
                worker.close()

    @unittest.skipUnless(a2a_mail._WORKER_LOCKS, "Requires local directory locks")
    def test_second_process_rechecks_storage_without_blocking_other_questions(self):
        _, first = self.a.prepare("one", "First?")
        _, second = self.a.prepare("two", "Second?")
        waiting = Event()
        original = a2a_mail._claim

        def observe(folder, fd):
            claimed = original(folder, fd)
            if not claimed:
                waiting.set()
            return claimed

        with (
            self.paused_process(first.message) as (pipe, worker),
            patch.object(a2a_mail, "_claim", observe),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            retry = pool.submit(self.b.receive, first.message, self.fail)
            self.assertTrue(waiting.wait(3))
            self.assertEqual(
                self.b.receive(second.message, str.lower).parts[0].text, "second?"
            )
            self.assertFalse(retry.done())
            pipe.send("reply")
            self.assertTrue(pipe.poll(5))
            answer = Message.FromString(pipe.recv())
            self.assertEqual(answer.parts[0].text, "FIRST?")
            self.assertEqual(retry.result(5), answer)
            worker.join(5)
            self.assertEqual(worker.exitcode, 0)
        notes = self.b.local("thread", "room")["messages"]
        self.assertEqual(len(notes), 4)
        self.assertEqual(notes[-1]["reply_to"], notes[0]["id"])
        self.assertFalse(list(self.b._db.parent.glob(".a2a-*.lock")))

    @unittest.skipUnless(a2a_mail._WORKER_LOCKS, "Requires local directory locks")
    def test_busy_worker_times_out_and_recovers_after_abrupt_exit(self):
        _, request = self.a.prepare("one", "First?")
        with self.paused_process(request.message) as (pipe, worker):
            with (
                patch.object(a2a_mail, "monotonic", side_effect=[0, 5]),
                patch.object(self.b, "_post", side_effect=AssertionError),
                self.assertRaises(TimeoutError),
            ):
                self.b.receive(request.message, self.fail)
            self.assertFalse(self.b._inflight)
            pipe.send("exit")
            worker.join(5)
            self.assertEqual(worker.exitcode, 17)
        [pending] = self.b.local("resume", "room", "--as", "b")["incoming"]
        guarded = self.open_b(retry_unanswered=False)
        with self.assertRaises(a2a_mail.SkillOutcomeUnknown):
            guarded.receive(request.message, self.fail)
        self.assertIsNone(guarded.stored_answer(request.message))
        # A pure skill can still recover under the default policy.
        answer = self.b.receive(request.message, str.upper)
        self.assertEqual(answer.parts[0].text, "FIRST?")
        self.assertEqual(self.open_b().receive(request.message, self.fail), answer)
        question, reply = self.b.local("thread", "room")["messages"]
        self.assertEqual(question["id"], pending["id"])
        self.assertEqual(reply["reply_to"], pending["id"])
        self.assertFalse(list(self.b._db.parent.glob(".a2a-*.lock")))

    @unittest.skipUnless(a2a_mail._WORKER_LOCKS, "Requires local directory locks")
    def test_stale_descriptor_cannot_claim_a_recreated_lock(self):
        folder = self.b._db.parent / ".a2a-test.lock"
        folder.mkdir(mode=0o700)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            folder.rmdir()
            self.assertFalse(a2a_mail._claim(folder, fd))
            folder.mkdir(mode=0o700)
            self.assertFalse(a2a_mail._claim(folder, fd))
        finally:
            os.close(fd)

    @unittest.skipUnless(a2a_mail._WORKER_LOCKS, "Requires local directory locks")
    def test_worker_rejects_an_occupied_directory_before_calling_mailbox(self):
        _, request = self.a.prepare("one", "First?")
        with a2a_mail._worker_turn(self.b._db, "room", "a", request.message.message_id):
            [folder] = self.b._db.parent.glob(".a2a-*.lock")
        folder.mkdir(mode=0o700)
        marker = folder / "unrelated"
        marker.touch()
        with (
            patch.object(self.b, "_post", side_effect=AssertionError),
            self.assertRaisesRegex(RuntimeError, "private"),
        ):
            self.b.receive(request.message, self.fail)
        self.assertTrue(marker.is_file())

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

    def test_reconnect_reads_only_the_selected_question_and_its_reply(self):
        mid, first = self.a.prepare("first", "First?")
        _, later = self.a.prepare("later", "Unrelated?")
        self.b.prepare("reverse", "Offset the local IDs")
        skill = Mock(return_value="First answer")
        answer = self.b.receive(first.message, skill)
        self.b.receive(later.message, str.upper)

        # Inspect sender CLI and receiver snapshot results before any filtering.
        reads = []
        queries = []

        def observe_sender(local, *args):
            result = local(*args)
            self.assertEqual(args[0], "inbox")
            self.assertIn("--only", args)
            [row] = result["messages"]
            reads.append(row)
            return result

        def observe_receiver(db, args):
            self.assertTrue(db.in_transaction)
            queries.append((db, args.action))
            result = handle(db, args)
            if "messages" in result:
                self.assertEqual(args.action, "inbox")
                [row] = result["messages"]
                self.assertEqual(args.only, row["id"])
                reads.append(row)
            return result

        a, b = self.open_a(), self.open_b()
        a.local = partial(observe_sender, a.local)
        self.assertEqual(a.request(mid), first)
        with (
            patch.object(a2a_mail, "handle", observe_receiver),
            patch.object(b, "local", wraps=b.local) as cli,
        ):
            self.assertEqual(b.receive(first.message, skill), answer)
        cli.assert_called_once()
        self.assertEqual(cli.call_args.args[0], "send")
        db = queries[0][0]
        self.assertEqual(
            queries, [(db, op) for op in ("inbox", "lookup", "lookup", "inbox")]
        )
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")
        skill.assert_called_once_with("First?")
        self.assertEqual(
            [row["text"] for row in reads], ["First?", "First?", "First answer"]
        )
        self.assertEqual(reads[2]["reply_to"], reads[1]["id"])

    def test_replay_uses_one_snapshot_and_refreshes_it_on_the_next_attempt(self):
        _, request = self.a.prepare("one", "First?")
        answer = self.b.receive(request.message, str.upper)
        with closing(sqlite3.connect(self.b._db)) as db:
            # A second writer can commit between the two lookups in this fixture.
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        committed = []

        def interleave(db, args):
            result = handle(db, args)
            if args.action == "lookup" and args.role == "b":
                # Simulate a deliberate local follow-up, outside the A2A adapter.
                committed.append(
                    self.b.local(
                        "reply",
                        "room",
                        str(result["reply_to"]),
                        "--as",
                        "b",
                        "--key",
                        "extra",
                        body="Local reply",
                    )
                )
            return result

        with patch.object(a2a_mail, "handle", interleave):
            self.assertEqual(self.b.receive(request.message, self.fail), answer)
        self.assertEqual(len(committed), 1)
        with self.assertRaisesRegex(ValueError, "one matching A2A answer"):
            self.b.receive(request.message, self.fail)

    def test_snapshot_is_read_only_and_closed_before_the_skill(self):
        _, request = self.a.prepare("one", "First?")
        opened = []
        connect = sqlite3.connect

        def reader(path, **kwargs):
            self.assertEqual(path, self.b._db.as_uri() + "?mode=ro")
            self.assertTrue(kwargs["uri"])
            opened.append(connect(path, **kwargs))
            return opened[-1]

        def skill(text):
            [db] = opened
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")
            return text.upper()

        with patch("sqlite3.connect", reader):
            answer = self.b.receive(request.message, skill)
        self.assertEqual(answer.parts[0].text, "FIRST?")

    def test_missing_exact_id_never_turns_into_an_inbox_scan(self):
        _, request = self.a.prepare("one", "First?")
        for mid in (None, True, 0, 2**63):
            with (
                self.subTest(mid=mid),
                patch.object(
                    self.b, "_post", return_value=dict(id=mid, duplicate=True)
                ),
                patch.object(a2a_mail, "handle", side_effect=AssertionError),
                self.assertRaisesRegex(ValueError, "Invalid message ID"),
            ):
                self.b.receive(request.message, self.fail)

    def test_snapshot_must_match_the_received_question_before_any_replay(self):
        _, request = self.a.prepare("one", "First?")
        self.b.receive(request.message, str.upper)

        def changed(db, args):
            self.assertEqual((args.action, args.role), ("inbox", "b"))
            result = handle(db, args)
            result["messages"][0]["text"] = "Changed"
            return result

        with (
            patch.object(a2a_mail, "handle", changed),
            self.assertRaisesRegex(ValueError, "Stored question"),
        ):
            self.b.receive(request.message, self.fail)

    def test_snapshot_failure_does_not_run_skill_or_disclose_storage_errors(self):
        message, _ = self.pending_request()
        failure = sqlite3.OperationalError("private detail")
        with (
            patch("sqlite3.connect", side_effect=failure),
            self.assertRaises(RuntimeError) as caught,
        ):
            self.b.receive(message, self.fail)
        self.assertNotIn("private", str(caught.exception))
        self.assertEqual(self.b.receive(message, str.lower).parts[0].text, "first?")

    def pending_request(self):
        _, request = self.a.prepare("question", "First?")
        with self.assertRaises(ValueError):
            self.b.receive(request.message, lambda _: "bad\nanswer")
        [pending] = self.b.local("resume", "room", "--as", "b")["incoming"]
        return request.message, pending["id"]

    def test_replay_rejects_a_local_reply_before_reading_its_body(self):
        message, mid = self.pending_request()
        reply = self.b._reply(mid, "b", "local", "Local reply")
        receiver = self.open_b()
        read_ids = []

        def observe(db, args):
            result = handle(db, args)
            for row in result.get("messages", []):
                self.assertNotEqual(row["id"], reply["id"])
                read_ids.append(row["id"])
            return result

        skill = Mock(return_value="New answer")
        with patch.object(a2a_mail, "handle", observe), self.assertRaises(ValueError):
            receiver.receive(message, skill)
        self.assertEqual(read_ids, [mid])
        skill.assert_not_called()
        state = receiver.local("status", "room", str(mid), "--details")
        self.assertEqual(state["reply_ids"], {"b": [reply["id"]]})

    def test_replay_rejects_an_answer_key_bound_to_another_parent(self):
        message, mid = self.pending_request()
        other = self.b._post("a", "b", "other", "Another question")
        key = "a2a:answer:" + message.message_id
        self.b._reply(other["id"], "b", key, "Other answer")
        skill = Mock(return_value="New answer")
        for receiver in (self.open_b(), self.open_b(retry_unanswered=False)):
            with self.assertRaises(ValueError):
                receiver.receive(message, skill)
        skill.assert_not_called()
        state = self.b.local("status", "room", str(mid), "--details")
        self.assertEqual(state["reply_ids"], {"b": []})
        self.assertEqual(state["recipients"], {"b": "pending"})

    def test_replay_rejects_two_direct_answers_to_the_same_question(self):
        _, request = self.a.prepare("question", "First?")
        self.b.receive(request.message, str.upper)
        original, _ = self.b.local("thread", "room")["messages"]
        self.b.local(
            "reply",
            "room",
            str(original["id"]),
            "--as",
            "b",
            "--key",
            "extra",
            body="Another answer",
        )
        with self.assertRaises(ValueError):
            self.open_b().receive(request.message, self.fail)

    def test_retry_stops_when_receipts_cannot_be_verified(self):
        message, mid = self.pending_request()
        receiver = self.open_b()
        skill = Mock(return_value="Recovered")

        def unavailable(db, args):
            if args.action == "lookup" and args.role == sender:
                raise CliError(LOOKUP_UNAVAILABLE)
            return handle(db, args)

        for sender in ("a", "b"):
            with (
                self.subTest(sender=sender),
                patch.object(a2a_mail, "handle", unavailable),
                self.assertRaises(CliError) as error,
            ):
                receiver.receive(message, skill)
            self.assertEqual(error.exception.report, LOOKUP_UNAVAILABLE)
        skill.assert_not_called()
        receiver.local("ack", "room", str(mid), "--as", "b")
        answer = receiver.receive(message, skill)
        self.assertEqual(self.open_b().receive(message, skill), answer)
        skill.assert_called_once_with("First?")

    def test_replay_rejects_inconsistent_answer_receipts_before_reading_text(self):
        _, request = self.a.prepare("question", "First?")
        self.b.receive(request.message, str.upper)
        receiver = self.open_b()

        def inconsistent(db, args):
            if args.action == "inbox" and args.role == "a":
                self.fail("Read answer text before verifying the receipt")
            result = handle(db, args)
            if args.action == "lookup" and not args.details:
                return corrupted(result)
            return result

        for corrupted in (
            lambda row: None,
            lambda row: dict(row, id=row["id"] + 1),
            lambda row: dict(row, recipients={"b": "pending"}),
        ):
            with (
                self.subTest(corrupted=corrupted),
                patch.object(a2a_mail, "handle", inconsistent),
                self.assertRaises(ValueError),
            ):
                receiver.receive(request.message, self.fail)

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
