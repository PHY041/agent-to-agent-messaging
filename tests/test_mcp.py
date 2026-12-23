"""Exercise real stdio framing in separate processes. No agents, accounts or sockets."""

from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
import sys
import tempfile
import unittest

if find_spec("mcp") is None:
    raise unittest.SkipTest("Install mcp to run the optional stdio integration")

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from file_drop import mailbox


class StdioTest(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def client(self, role, write):
        server = Path(__file__).resolve().parents[1] / "mailbox_mcp.py"
        args = ["-B", str(server), "--db", str(self.db), "--room", "desk", "--as", role]
        if write:
            args.append("--write")
        params = StdioServerParameters(command=sys.executable, args=args)
        async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as s:
            await s.initialize()
            yield s

    async def test_role_bound_stdio_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            self.db = Path(folder) / "test.db"
            mailbox(self.db, "create", "desk", "editor", "reviewer", "observer")
            async with self.client("editor", True) as first:
                request = dict(to=["reviewer"], text="Is it ready?", key="once")
                data = (await first.call_tool("send", request)).structuredContent
                mid = data["id"]
                self.assertFalse(data["duplicate"])
                again = await first.call_tool("send", request)
                self.assertTrue(again.structuredContent["duplicate"])
                self.assertTrue(
                    (
                        await first.call_tool("send", {**request, "to": ["--from"]})
                    ).isError
                )
            async with self.client("observer", False) as guest:
                self.assertEqual(
                    {t.name for t in (await guest.list_tools()).tools},
                    {"inbox", "status"},
                )
                self.assertEqual(
                    (await guest.call_tool("inbox", {})).structuredContent["messages"],
                    [],
                )
            async with self.client("reviewer", True) as other:
                items = (await other.call_tool("inbox", {})).structuredContent[
                    "messages"
                ]
                self.assertEqual([m["text"] for m in items], [request["text"]])
                ack = await other.call_tool("acknowledge", {"message_id": mid})
                self.assertEqual(ack.structuredContent["status"], "acknowledged")
                answer = dict(message_id=mid, text="Pending one check.", key="response")
                self.assertFalse((await other.call_tool("reply", answer)).isError)
            rows = mailbox(self.db, "inbox", "desk", "--as", "editor")["messages"]
            self.assertEqual(
                [(m["reply_to"], m["text"]) for m in rows], [(mid, answer["text"])]
            )
            self.assertEqual(
                mailbox(self.db, "status", "desk", str(mid))["recipients"],
                {"reviewer": "answered"},
            )
