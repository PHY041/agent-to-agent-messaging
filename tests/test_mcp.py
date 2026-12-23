"""Exercise real stdio framing in separate processes. No agents, accounts or sockets."""

from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if find_spec("mcp") is None:
    raise unittest.SkipTest("Install mcp to run the optional stdio integration")

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from file_drop import mailbox
from mailbox_mcp import build


class StdioTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "test.db"
        mailbox(self.db, "create", "desk", "editor", "reviewer", "observer")

    def server_args(self, role, *flags):
        server = Path(__file__).resolve().parents[1] / "mailbox_mcp.py"
        return [
            "-B",
            str(server),
            "--db",
            str(self.db),
            "--room",
            "desk",
            "--as",
            role,
            *flags,
        ]

    def test_flags_fail_closed(self):
        for flags in (("--w",), ("--reply",), ("--write", "--reply-only")):
            with self.subTest(flags=flags):
                result = subprocess.run(
                    [sys.executable, *self.server_args("reviewer", *flags)],
                    input=b"",
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(result.returncode, 2)

    def test_startup_checks_membership_without_fetching_messages(self):
        with patch("mailbox_mcp.mailbox") as command:
            build(self.db, "desk", "reviewer", False)
            with self.assertRaises(ValueError):
                build(self.db, "desk", "outsider", False)
            with self.assertRaises(ValueError):
                build(self.db, "desk", "reviewer", True, reply_only=True)
            command.assert_not_called()

    @asynccontextmanager
    async def client(self, role, *flags):
        params = StdioServerParameters(
            command=sys.executable, args=self.server_args(role, *flags)
        )
        async with stdio_client(params) as (rx, tx), ClientSession(rx, tx) as s:
            await s.initialize()
            yield s

    async def test_resume_then_read_one_addressed_message(self):
        def send(role, label):
            return mailbox(
                self.db,
                "send",
                "desk",
                "--from",
                "editor",
                "--to",
                role,
                "--key",
                label,
                body=label,
            )["id"]

        first = send("reviewer", "First")
        hidden = send("observer", "Other")
        last = send("reviewer", "Last")
        async with self.client("reviewer") as reader:
            tools = {t.name: t.inputSchema for t in (await reader.list_tools()).tools}
            self.assertEqual(tools["resume"]["properties"]["limit"]["default"], 20)
            summary = await reader.call_tool("resume", {"limit": 1})
            self.assertEqual(
                summary.structuredContent,
                dict(
                    room="desk",
                    role="reviewer",
                    incoming=[dict(id=first, source="editor", status="pending")],
                    waiting_on=[],
                    replies=[],
                    totals=dict(incoming=2, waiting_on=0, replies=0),
                ),
            )
            one = await reader.call_tool("inbox", {"after": 0, "only": first})
            self.assertEqual(
                one.structuredContent,
                dict(
                    room="desk",
                    role="reviewer",
                    access="read",
                    messages=[
                        dict(
                            id=first,
                            source="editor",
                            to=["reviewer"],
                            text="First",
                            reply_to=None,
                        )
                    ],
                ),
            )
            tail = await reader.call_tool("inbox", {"after": first, "only": None})
            self.assertEqual(
                [m["id"] for m in tail.structuredContent["messages"]], [last]
            )
            for args in (
                {"only": hidden},
                {"only": last + 1},
                {"after": first, "only": last},
                {"only": True},
                {"only": "1"},
                {"only": 1.0},
                {"only": 0},
                {"only": 2**63},
            ):
                with self.subTest(args=args):
                    self.assertTrue((await reader.call_tool("inbox", args)).isError)
            for limit in (True, 1.0, "1", None, 0, 101):
                with self.subTest(limit=limit):
                    bad = await reader.call_tool("resume", {"limit": limit})
                    self.assertTrue(bad.isError)
            self.assertTrue(
                (await reader.call_tool("resume", {"role": "observer"})).isError
            )
            full = await reader.call_tool("resume", {"limit": 100})
            self.assertEqual(
                full.structuredContent["incoming"],
                [
                    dict(id=mid, source="editor", status="pending")
                    for mid in (first, last)
                ],
            )

    async def test_reply_only_reconnect_and_retry(self):
        mid = mailbox(
            self.db,
            "send",
            "desk",
            "--from",
            "editor",
            "--to",
            "reviewer",
            "--key",
            "question",
            body="Ready?",
        )["id"]
        request = dict(message_id=mid)
        answer = dict(**request, text="收到。", key="答复:1")
        async with self.client("observer", "--reply-only") as guest:
            self.assertTrue((await guest.call_tool("acknowledge", request)).isError)
            self.assertTrue((await guest.call_tool("reply", answer)).isError)
            self.assertTrue(
                (await guest.call_tool("inbox", {"role": "reviewer"})).isError
            )
        async with self.client("reviewer", "--reply-only") as reader:
            tools = (await reader.list_tools()).tools
            self.assertEqual(
                {t.name for t in tools},
                {"inbox", "resume", "status", "acknowledge", "reply"},
            )
            for tool in tools:
                self.assertIs(tool.inputSchema["additionalProperties"], False)
            send = dict(to=["editor"], text="New note", key="start")
            self.assertTrue((await reader.call_tool("send", send)).isError)
            for override in (
                {"role": "observer"},
                {"room": "other"},
                {"to": ["observer"]},
                {"message_id": True},
                {"message_id": str(mid)},
                {"message_id": 0},
                {"message_id": 2**63},
                {"key": "file:1"},
                {"key": "a2a:answer:reserved"},
                {"key": "poppy:reserved"},
                {"key": "a" * 129},
                {"key": "not valid"},
                {"text": " "},
                {"text": "line\n"},
                {"text": "x" * 2001},
            ):
                with self.subTest(override=override):
                    bad = await reader.call_tool("reply", {**answer, **override})
                    self.assertTrue(bad.isError)
            state = (await reader.call_tool("status", request)).structuredContent
            self.assertEqual(state["recipients"], {"reviewer": "pending"})
            ack = await reader.call_tool("acknowledge", request)
            self.assertEqual(ack.structuredContent["status"], "acknowledged")
        async with self.client("reviewer", "--reply-only") as responder:
            summary = (await responder.call_tool("resume", {})).structuredContent
            self.assertEqual(
                summary["incoming"],
                [dict(id=mid, source="editor", status="acknowledged")],
            )
            inbox = (
                await responder.call_tool("inbox", {"only": mid})
            ).structuredContent
            self.assertEqual(inbox["role"], "reviewer")
            self.assertEqual(inbox["access"], "reply-only")
            self.assertNotIn("peers", inbox)
            self.assertEqual([m["id"] for m in inbox["messages"]], [mid])
            sent = (await responder.call_tool("reply", answer)).structuredContent
            self.assertFalse(sent["duplicate"])
        async with self.client("reviewer", "--reply-only") as retry:
            summary = (await retry.call_tool("resume", {})).structuredContent
            self.assertEqual(summary["incoming"], [])
            again = (await retry.call_tool("reply", answer)).structuredContent
            self.assertEqual(again, {"id": sent["id"], "duplicate": True})
            conflict = await retry.call_tool("reply", {**answer, "text": "changed"})
            self.assertTrue(conflict.isError)
            ack = await retry.call_tool("acknowledge", request)
            self.assertEqual(ack.structuredContent["status"], "answered")
        rows = mailbox(self.db, "inbox", "desk", "--as", "editor")["messages"]
        self.assertEqual(
            rows,
            [
                dict(
                    id=sent["id"],
                    source="reviewer",
                    to=["editor"],
                    reply_to=mid,
                    text=answer["text"],
                )
            ],
        )

    async def test_role_bound_stdio_roundtrip(self):
        async with self.client("editor", "--write") as first:
            self.assertEqual(
                (await first.call_tool("inbox", {})).structuredContent,
                dict(
                    room="desk",
                    role="editor",
                    access="write",
                    messages=[],
                    peers=["reviewer", "observer"],
                ),
            )
            self.assertEqual(
                {t.name for t in (await first.list_tools()).tools},
                {"inbox", "resume", "status", "acknowledge", "reply", "send"},
            )
            request = dict(to=["reviewer"], text="Is it ready?", key="once")
            for override in (
                {"role": "observer"},
                {"to": '["reviewer"]'},
                {"key": "file:123"},
                {"key": "a2a:send:reserved"},
                {"key": "poppy:reserved"},
            ):
                bad = await first.call_tool("send", {**request, **override})
                self.assertTrue(bad.isError)
            data = (await first.call_tool("send", request)).structuredContent
            mid = data["id"]
            self.assertFalse(data["duplicate"])
            summary = (await first.call_tool("resume", {})).structuredContent
            self.assertEqual(
                summary["waiting_on"],
                [dict(id=mid, recipient="reviewer", status="pending")],
            )
            again = await first.call_tool("send", request)
            self.assertTrue(again.structuredContent["duplicate"])
            self.assertTrue(
                (await first.call_tool("send", {**request, "to": ["--from"]})).isError
            )
        async with self.client("observer") as guest:
            self.assertEqual(
                {t.name for t in (await guest.list_tools()).tools},
                {"inbox", "resume", "status"},
            )
            self.assertTrue((await guest.call_tool("send", request)).isError)
            self.assertTrue((await guest.call_tool("inbox", {"after": False})).isError)
            self.assertEqual(
                (await guest.call_tool("inbox", {})).structuredContent,
                dict(room="desk", role="observer", access="read", messages=[]),
            )
        async with self.client("reviewer", "--write") as other:
            items = (await other.call_tool("inbox", {})).structuredContent["messages"]
            self.assertEqual([m["text"] for m in items], [request["text"]])
            ack = await other.call_tool("acknowledge", {"message_id": mid})
            self.assertEqual(ack.structuredContent["status"], "acknowledged")
            answer = dict(message_id=mid, text="Pending one check.", key="response")
            sent = (await other.call_tool("reply", answer)).structuredContent
        async with self.client("editor", "--write") as returning:
            summary = (await returning.call_tool("resume", {})).structuredContent
            self.assertEqual(summary["waiting_on"], [])
            self.assertEqual(
                summary["replies"],
                [dict(id=sent["id"], source="reviewer", reply_to=mid)],
            )
            reply = await returning.call_tool("inbox", {"only": sent["id"]})
            self.assertEqual(reply.structuredContent["peers"], ["reviewer", "observer"])
            self.assertEqual(reply.structuredContent["messages"][0]["reply_to"], mid)
        rows = mailbox(self.db, "inbox", "desk", "--as", "editor")["messages"]
        self.assertEqual(
            [(m["reply_to"], m["text"]) for m in rows], [(mid, answer["text"])]
        )
        self.assertEqual(
            mailbox(self.db, "status", "desk", str(mid))["recipients"],
            {"reviewer": "answered"},
        )
