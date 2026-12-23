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
from unittest.mock import patch

if any(
    find_spec(name) is None
    for name in ("cryptography", "httpx", "starlette", "uvicorn", "jwt")
):
    raise unittest.SkipTest("Install the optional Poppy dependencies")

import httpx
from poppy_local import exchange, file_request, reviewed_answer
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
        self.enterContext(patch("poppy_local.loopback", asgi))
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
