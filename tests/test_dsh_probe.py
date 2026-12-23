"""Synthetic ACP frames only. These tests never launch an assistant."""

import asyncio
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import dsh_probe


def process(*responses):
    stdin = io.BytesIO()
    stdin.drain = AsyncMock()
    stdout = asyncio.StreamReader()
    for response in responses:
        line = json.dumps({"jsonrpc": "2.0", **response})
        stdout.feed_data((line + "\n").encode())
    stdout.feed_eof()
    return SimpleNamespace(stdin=stdin, stdout=stdout)


def requests(proc):
    return [json.loads(line) for line in proc.stdin.getvalue().splitlines()]


def handshake_peer(**listing):
    return process(
        {"id": 1, "result": {"protocolVersion": 1}},
        {"id": 2, "result": {"sessions": [], **listing}},
        {"id": 3, "result": {"sessionId": "new"}},
        {"id": 4, "result": {}},
    )


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, HOME=temp.name, USERPROFILE=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.capture = self.root / "tools.json"
        self.expected = ["inbox", "resume", "status"]
        self.servers = [{"name": "mail", "command": "synthetic"}]

    async def handshake(self, proc):
        return await dsh_probe.handshake(
            proc, self.root, self.servers, self.capture, self.expected
        )

    async def test_new_session_only(self):
        proc = handshake_peer()
        self.capture.write_text(json.dumps(self.expected), encoding="utf8")
        self.assertEqual(await self.handshake(proc), self.expected)
        sent = requests(proc)
        self.assertEqual(
            [r["method"] for r in sent],
            ["initialize", "session/list", "session/new", "session/close"],
        )
        self.assertEqual(
            sent[0]["params"], {"protocolVersion": 1, "clientCapabilities": {}}
        )
        self.assertEqual(sent[1]["params"], {})
        self.assertEqual(
            sent[2]["params"], {"cwd": str(self.root), "mcpServers": self.servers}
        )
        self.assertEqual(sent[3]["params"], {"sessionId": "new"})

    async def test_unsupported_version_stops_before_listing_sessions(self):
        proc = process({"id": 1, "result": {"protocolVersion": 2}})
        with self.assertRaisesRegex(ValueError, "Unsupported ACP version"):
            await self.handshake(proc)
        self.assertEqual([r["method"] for r in requests(proc)], ["initialize"])

    async def test_existing_sessions_or_more_pages_abort_before_new(self):
        for listing in ({"sessions": [{"sessionId": "old"}]}, {"nextCursor": "more"}):
            with self.subTest(listing=listing):
                proc = handshake_peer(**listing)
                with self.assertRaisesRegex(ValueError, "empty DSH home"):
                    await self.handshake(proc)
                self.assertEqual(
                    [r["method"] for r in requests(proc)],
                    ["initialize", "session/list"],
                )

    async def test_unexpected_tools_still_close_the_new_session(self):
        proc = handshake_peer()
        self.capture.write_text(
            '["inbox", "resume", "send", "status"]', encoding="utf8"
        )
        with self.assertRaisesRegex(ValueError, "tool permissions"):
            await self.handshake(proc)
        last = requests(proc)[-1]
        self.assertEqual(last["method"], "session/close")
        self.assertEqual(last["params"], {"sessionId": "new"})

    async def test_missing_tools_time_out_and_close(self):
        proc = handshake_peer()
        with (
            patch("dsh_probe.asyncio.sleep", new_callable=AsyncMock),
            self.assertRaisesRegex(ValueError, "did not list"),
        ):
            await self.handshake(proc)
        self.assertEqual(requests(proc)[-1]["method"], "session/close")

    async def test_disallowed_requests_never_reach_stdin(self):
        proc = process()
        for method in ("session/prompt", "session/load", "session/resume", "other"):
            with self.subTest(method=method), self.assertRaises(ValueError):
                await dsh_probe.request(proc, 1, method, {})
        self.assertEqual(proc.stdin.getvalue(), b"")

    async def test_ignore_unrelated_frames_and_reject_errors(self):
        proc = process(
            {"method": "session/update", "params": {}},
            {"id": 2, "method": "session/request_permission", "params": {}},
            {"id": 8, "result": {}},
            {"id": 2, "error": {"code": -1, "message": "private error"}},
        )
        with self.assertRaisesRegex(ValueError, "^DSH rejected session/list$"):
            await dsh_probe.request(proc, 2, "session/list", {})
        self.assertEqual(len(requests(proc)), 1)
        with self.assertRaises(EOFError):
            await dsh_probe.request(process(), 2, "session/list", {})

    def test_path_command_is_never_a_launch_target(self):
        for name in ("dsh", "dsh.exe"):
            (self.root / name).touch(mode=0o700)
        with (
            patch.dict(os.environ, PATH=str(self.root)),
            patch("dsh_probe.sys.platform", "darwin"),
            patch("dsh_probe.SYSTEM_APPLICATIONS", self.root / "Applications"),
            patch("subprocess.Popen", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            dsh_probe.bundle_cli()
