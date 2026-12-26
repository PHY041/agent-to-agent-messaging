"""Synthetic desktop peer tests. No accounts, models, ports or UI interactions."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from poppy_watch import Watch, publish, wait_file


@unittest.skipUnless(os.name == "posix", "Private POSIX folder")
class WatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.watch = Watch(self.dir)
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)

    async def test_atomic_publish_no_overwrite(self):
        publish(self.dir, "receipt.json", {"a": 1})
        with self.assertRaises(FileExistsError):
            publish(self.dir, "receipt.json", {"a": 2})
        self.assertEqual(json.loads((self.dir / "receipt.json").read_text()), {"a": 1})
        with self.assertRaises(ValueError):
            Watch(self.dir)

    async def test_question_collision_does_not_look_like_a_request_timeout(self):
        publish(self.dir, "question.json", {"existing": True})
        with self.assertRaises(FileExistsError):
            await self.watch.request(0)
        self.assertEqual(self.watch.progress.stage, "watch_question")
        self.assertEqual(self.watch.progress.published_replies, 0)

    async def test_only_successful_event_publications_count(self):
        async def respond(watch):
            watch.answer = "Synthetic reply"
            reply = {"as_of_request": watch.rid, "text": watch.answer}
            await watch.received({"events": [{"message": reply}]})

        for turn in (1, 2):
            folder = self.dir / str(turn)
            folder.mkdir(mode=0o700)
            watch = Watch(folder)
            name = f"events-{turn}.json"
            publish(folder, name, {"existing": True})
            if turn == 2:
                await respond(watch)
            with self.assertRaises(FileExistsError):
                await respond(watch)
            self.assertEqual(watch.progress.stage, f"watch_publish_{turn}")
            self.assertEqual(watch.progress.published_replies, turn - 1)
            self.assertEqual(watch.turn, turn - 1)
            self.assertEqual(
                json.loads((folder / name).read_text()), {"existing": True}
            )

    async def test_reject_stale_proof_command_or_repeated_call(self):
        w = self.watch
        prefix = f"{w.code} | {w.expected} | "
        for text in (
            prefix + "x",
            prefix + "12+20=? and more",
            prefix + "12+34=?\n",
            prefix + "0+99",
        ):
            with self.assertRaises(ValueError):
                w.respond(text)
        reply = w.respond(prefix + "29+30=?")
        self.assertTrue(reply.startswith("59 | "))
        with self.assertRaises(ValueError):
            w.parse(prefix + "29+30=?")
        with self.assertRaises(ValueError):
            w.respond(f"{w.code} | 59 | 29+30=?")

    async def test_wrong_final_receipt_fails(self):
        w = self.watch
        w.turn = 1
        w.answer = "32 | TEST"
        publish(self.dir, "receipt.json", dict(id=w.rid, answer=32, code="wrong"))
        reply = {"as_of_request": w.rid, "text": w.answer}
        with self.assertRaises(ValueError):
            await w.received({"events": [{"message": reply}]})
        self.assertFalse(w.verified)

    async def test_receipt_must_be_stable_before_the_deadline(self):
        w = self.watch
        w.turn = 1
        w.answer = f"{w.expected} | {w.code}"
        publish(
            self.dir, "receipt.json", dict(id=w.rid, code=w.code, answer=w.expected)
        )
        reply = {"as_of_request": w.rid, "text": w.answer}

        async def expire(_):
            clock.return_value = w.deadline

        with (
            patch("poppy_watch.monotonic", return_value=w.deadline - 0.1) as clock,
            patch("poppy_watch.asyncio.sleep", expire),
            self.assertRaises(TimeoutError),
        ):
            await w.received({"events": [{"message": reply}]})
        self.assertFalse(w.verified)
        self.assertEqual(w.progress.stage, "watch_receipt_timeout")

    async def test_timeout_link_and_permissions(self):
        path = self.dir / "reply.json"
        with self.assertRaises(TimeoutError):
            await wait_file(path, monotonic() - 1)
        self.dir.chmod(0o755)
        with self.assertRaises(ValueError):
            self.watch.check()
        self.dir.chmod(0o700)
        path.symlink_to(self.dir / "absent")
        with self.assertRaises(ValueError):
            await wait_file(path, monotonic() + 2)

    async def test_partial_write(self):
        path = self.dir / "request.json"
        path.write_text('{"test":')
        reader = asyncio.create_task(wait_file(path, monotonic() + 3))
        await asyncio.sleep(0.05)
        path.write_text('{"test":1}')
        self.assertEqual(await reader, {"test": 1})

    async def test_bad_request_never_reaches_responder(self):
        publish(
            self.dir,
            "muse-1.json",
            {"id": "bad", "message": {"author": {"type": "agent"}, "text": "bad"}},
        )
        with self.assertRaises(ValueError):
            await self.watch.request(0)
        self.assertIsNone(self.watch.answer)
