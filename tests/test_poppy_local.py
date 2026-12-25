"""Signed Poppy file exchange and polling using an in-process transport."""

from contextlib import asynccontextmanager
import asyncio
from importlib.util import find_spec
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

if any(
    find_spec(name) is None
    for name in ("cryptography", "httpx", "starlette", "uvicorn", "jwt")
):
    raise unittest.SkipTest("Install the optional Poppy dependencies")

import httpx
from file_drop import CollectionError
from poppy_local import deliver, exchange, file_request, reviewed_answer
from poppy_mail import PoppyMailbox
from poppy_watch import Watch, publish, wait_file


@asynccontextmanager
async def asgi(build):
    origin = "https://127.0.0.1:54321"
    async with httpx.AsyncClient(
        base_url=origin,
        trust_env=False,
        transport=httpx.ASGITransport(app=build(origin)),
    ) as client:
        yield origin, client


class LocalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.folder = root / "shared"
        self.folder.mkdir(mode=0o700)
        self.enterContext(patch("poppy_https.loopback", asgi))
        self.output = self.enterContext(patch("sys.stdout", new=StringIO()))

    def files(self):
        (self.folder / "question.json").write_text('{"id":"A"}')
        msg = dict(
            id="A", message=dict(author={"type": "agent"}, text="Untrusted test")
        )
        (self.folder / "muse.json").write_text(json.dumps(msg))

    async def test_two_turns(self):
        report = await exchange(self.root)
        self.assertTrue(report["closed"] and report["retry_deduplicated"])
        self.assertEqual([t["reply_to"] for t in report["turns"]], [1, 3])
        self.assertEqual([t["reply_id"] for t in report["turns"]], [2, 4])
        self.assertEqual(list(self.folder.iterdir()), [])

    def question(self):
        db = self.root / "queue.db"
        box = PoppyMailbox(db, "visitor", "desk")
        body = dict(id="one", message=dict(author={"type": "agent"}, text="Ready?"))
        _, created = box.dispatch("create", None, body)
        cid = created["conversation_id"]
        room, mid = box.address(cid, "one")
        return box, db, cid, room, mid

    async def test_other_answer_stops_before_prompt_or_watch(self):
        box, db, cid, room, mid = self.question()
        # The old direct key is available to ordinary MCP writers too.
        saved = box.local(
            "reply",
            room,
            str(mid),
            "--as",
            "desk",
            "--key",
            f"answer:{mid}",
            body="Private local answer",
        )
        watch = Mock()
        watch.respond.return_value = "Late answer"
        before = db.read_bytes()
        with patch("poppy_local.reviewed_answer", return_value="Late answer") as prompt:
            for callback in (None, watch):
                with self.assertRaises(CollectionError) as conflict:
                    await deliver(box, db, cid, "one", "Ready?", True, None, callback)
                self.assertEqual(
                    conflict.exception.report["code"], "reply_already_recorded"
                )
                self.assertNotIn("Private", str(conflict.exception))
            prompt.assert_not_called()
            watch.respond.assert_not_called()
        self.assertEqual(db.read_bytes(), before)
        state = box.local("status", room, str(mid), "--as", "desk", "--own-replies")
        self.assertEqual(state["reply_ids"], {"desk": [saved["id"]]})

    async def test_resume_review_without_prompting_again(self):
        box, db, cid, room, mid = self.question()
        box.local("ack", room, str(mid), "--as", "desk")
        args = (box, db, cid, "one", "Ready?", True, None)
        with patch("poppy_local.reviewed_answer", return_value="Reviewed") as prompt:
            first = await deliver(*args)
            self.assertEqual((first[0]["reply_to"], first[1]), (mid, "Reviewed"))
            before = db.read_bytes()
            self.assertEqual(await deliver(*args), first)
            self.assertEqual(db.read_bytes(), before)
            prompt.assert_called_once_with("one", "Ready?")
            box.local(
                "reply",
                room,
                str(mid),
                "--as",
                "desk",
                "--key",
                "follow-up",
                body="Additional comment",
            )
            with self.assertRaises(CollectionError):
                await deliver(*args)
            prompt.assert_called_once()

    async def test_wrong_database_never_prompts(self):
        box, db, cid, _, _ = self.question()
        with patch("poppy_local.reviewed_answer", return_value="Late answer") as prompt:
            with self.assertRaises(ValueError):
                await deliver(
                    box, db.with_name("other.db"), cid, "one", "Ready?", True, None
                )
            prompt.assert_not_called()

    async def test_delayed_responder_cannot_append_a_second_answer(self):
        box, db, cid, room, mid = self.question()

        def review(rid, text):
            self.assertEqual((rid, text), ("one", "Ready?"))
            box.local(
                "reply",
                room,
                str(mid),
                "--as",
                "desk",
                "--key",
                "elsewhere",
                "--if-unanswered",
                body="First answer",
            )
            return "Late answer"

        with (
            patch("poppy_local.reviewed_answer", review),
            self.assertRaises(CollectionError) as conflict,
        ):
            await deliver(box, db, cid, "one", "Ready?", True, None)
        self.assertEqual(conflict.exception.report["code"], "reply_already_recorded")
        [reply] = box.local("inbox", room, "--as", "visitor")["messages"]
        self.assertEqual((reply["reply_to"], reply["text"]), (mid, "First answer"))
        _, page = box.dispatch("events", cid, None)
        self.assertFalse(page["working"])
        [answer] = [
            event["message"]
            for event in page["events"]
            if event.get("message", {}).get("role") == "company"
        ]
        self.assertEqual(
            (answer["as_of_request"], answer["text"]), ("one", "First answer")
        )

    async def test_deliver_earlier_request_when_a_second_one_is_waiting(self):
        db = self.root / "queue.db"
        box = PoppyMailbox(db, "visitor", "desk")
        first = "How many words in blue moon?"
        later = "How many words in one small planet?"

        def submit(cid, rid, text):
            body = dict(id=rid, message=dict(author={"type": "agent"}, text=text))
            action = "messages" if cid else "create"
            code, result = box.dispatch(action, cid, body)
            self.assertEqual(code, 202 if cid else 201)
            return result["conversation_id"]

        cid = submit(None, "first", first)
        self.assertEqual(submit(cid, "later", later), cid)
        room, mid = box.address(cid, "first")
        _, other = box.address(cid, "later")
        with self.assertRaises(ValueError):
            await deliver(box, db, cid, "first", later, False, None)
        turn, answer = await deliver(box, db, cid, "first", first, False, None)
        self.assertEqual((turn["reply_to"], answer), (mid, "2"))
        self.assertEqual(
            box.local("status", room, str(other))["recipients"], {"desk": "pending"}
        )
        _, result = box.dispatch("events", cid, None)
        self.assertTrue(result["working"])
        self.assertEqual(result["events"][-1]["message"]["as_of_request"], "first")
        turn, answer = await deliver(box, db, cid, "later", later, False, None)
        self.assertEqual((turn["reply_to"], answer), (other, "3"))
        _, tail = box.dispatch("events", cid, None, result["cursor"])
        self.assertFalse(tail["working"])
        self.assertEqual(len(tail["events"]), 1)
        self.assertEqual(tail["events"][0]["message"]["as_of_request"], "later")

    @unittest.skipUnless(os.name == "posix", "Private POSIX exchange folder")
    async def test_watch_without_stdin(self):
        watch = Watch(self.folder, timeout=20)

        async def peer():
            question = await wait_file(self.folder / "question.json", watch.deadline)
            rid, code = question["id"], question["code"]
            answer = sum(map(int, question["question"].removesuffix("=?").split("+")))
            for n in (1, 2):
                if n == 2:
                    rid += "-2"
                body = {
                    "id": rid,
                    "message": {
                        "author": {"type": "agent"},
                        "text": f"{code} | {answer} | 37+{40 + n}=?",
                    },
                }
                publish(self.folder, f"muse-{n}.json", body)
                result = await wait_file(
                    self.folder / f"events-{n}.json", watch.deadline
                )
                [event] = result["events"]
                msg = event["message"]
                self.assertEqual(msg["as_of_request"], rid)
                answer, code = msg["text"].split(" | ")
                self.assertEqual(int(answer), 77 + n)
            publish(
                self.folder, "receipt.json", dict(id=rid, code=code, answer=int(answer))
            )

        with patch("poppy_local.reviewed_answer", side_effect=AssertionError):
            report, _ = await asyncio.gather(exchange(self.root, watch=watch), peer())
        self.assertTrue(report["final_receipt_verified"] and report["closed"])
        self.assertEqual(report["source"], "watched_files")
        self.assertEqual([t["reply_to"] for t in report["turns"]], [1, 3])

    @unittest.skipUnless(os.name == "posix", "Private POSIX exchange folder")
    async def test_export_only_the_reviewed_result_once(self):
        self.files()
        with patch("sys.stdin", StringIO('{"id":"A","text":"Reviewed answer"}\n')):
            report = await exchange(self.root, self.folder)
        self.assertEqual(
            json.loads(self.output.getvalue()),
            {"id": "A", "received": "Untrusted test"},
        )
        self.assertEqual(report["source"], "supervised_file")
        result = (self.folder / "events.json").read_text()
        self.assertNotIn("Untrusted test", result)
        [event] = json.loads(result)["events"]
        self.assertEqual(event["message"]["text"], "Reviewed answer")
        self.assertEqual(event["message"]["as_of_request"], "A")
        self.assertEqual(
            set(f.name for f in self.folder.iterdir()),
            {"question.json", "muse.json", "events.json"},
        )
        with self.assertRaises(ValueError):
            file_request(self.folder)

    @unittest.skipUnless(os.name == "posix", "Private POSIX exchange folder")
    async def test_ticket_duplicate_and_symlink(self):
        self.files()
        path = self.folder / "muse.json"
        original = path.read_text()
        for bad in (
            original.replace('"A"', '"B"'),
            original.replace('"A"', '"A","id":"A"'),
        ):
            path.write_text(bad)
            with self.assertRaises(ValueError):
                file_request(self.folder)
        path.write_text(original)
        (self.folder / "events.json").symlink_to(self.root / "missing")
        with self.assertRaises(ValueError):
            file_request(self.folder)

    def test_reply_validation(self):
        for line in (
            '{"id":"B","text":"No"}',
            '{"id":"A","text":"x","text":"y"}',
            '{"id":"A","text":""}',
        ):
            with patch("sys.stdin", StringIO(line)), self.assertRaises(ValueError):
                reviewed_answer("A", "text")
