"""Exercise real stdio framing in separate processes. No agents, accounts or sockets."""

import asyncio
from contextlib import asynccontextmanager, closing
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

if find_spec("mcp") is None:
    raise unittest.SkipTest("Install mcp to run the optional stdio integration")

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from file_drop import CollectionError, exchange, mailbox
from link import (
    CliError,
    LOOKUP_NOT_FOUND,
    MESSAGE_CHANGED,
    check_address,
    handle,
    mailbox_file_id,
    post,
    read_snapshot,
)
from mail_check import isolated_env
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

    def test_startup_rejects_repeated_address_options(self):
        before = self.db.read_bytes()
        other = self.db.with_name("second.db")
        other.write_bytes(before)
        for flag, value in (
            ("--db", str(other)),
            ("--room", "desk"),
            ("--as", "observer"),
        ):
            with self.subTest(flag=flag):
                args = self.server_args("reviewer", "--write", f"{flag}={value}")
                result = subprocess.run(
                    [sys.executable, *args],
                    env=isolated_env(self.db.parent.resolve()),
                    cwd=self.db.parent,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=20,
                )
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)
                self.assertIn(flag.encode(), result.stderr.splitlines()[-1])
                for marker in (
                    b"test.db",
                    b"second.db",
                    b"desk",
                    b"reviewer",
                    b"observer",
                    b"Traceback",
                ):
                    self.assertNotIn(marker, result.stderr)
                self.assertEqual(self.db.read_bytes(), before)
                self.assertEqual(other.read_bytes(), before)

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

    def replace_mailbox(self):
        parked = self.db.rename(self.db.with_suffix(".parked"))
        self.db.write_bytes(parked.read_bytes())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE messages SET body='Different review'")
        return parked

    async def test_pin_file_reopens_original_after_normal_writes(self):
        original = mailbox_file_id(self.db)
        mailbox(
            self.db,
            "send",
            "desk",
            "--from",
            "editor",
            "--to",
            "reviewer",
            "--key=q",
            body="Review?",
        )
        flags = (f"--expect-file={original}", "--reply-only")
        args = dict(message_id=1, key="a", text="Ready", if_unanswered=True)
        async with self.client("reviewer", *flags) as first:
            answer = await first.call_tool("reply", args)
            self.assertEqual(answer.structuredContent, dict(id=2, duplicate=False))

        parked = self.replace_mailbox()
        with patch("mailbox_mcp.check_address", side_effect=AssertionError):
            for expected in (original, "", "bad"):
                with self.assertRaises(CliError) as caught:
                    build(self.db, "desk", "reviewer", True, expected_file=expected)
                self.assertEqual(caught.exception.report["code"], "mailbox_changed")
            self.db.unlink()
            with self.assertRaises(CliError):
                build(self.db, "desk", "reviewer", True, expected_file=original)
            self.assertFalse(self.db.exists())
        parked.rename(self.db)
        async with self.client("reviewer", *flags) as restarted:
            status = await restarted.call_tool("status", dict(key="a"))
            self.assertEqual(status.structuredContent["reply_to"], 1)
            retry = await restarted.call_tool("reply", args)
            self.assertEqual(retry.structuredContent, dict(id=2, duplicate=True))

    async def test_fingerprint_rechecks_the_answer_after_a_pinned_restart(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            question = SimpleNamespace(
                room="desk", role="editor", key="q", text="Ready?"
            )
            answer = SimpleNamespace(room="desk", role="reviewer", key="a", text="OK")
            post(db, question, ["reviewer"])
            post(db, answer, ["editor"], 1)
        flags = (f"--expect-file={mailbox_file_id(self.db)}", "--reply-only")
        async with self.client("editor", *flags) as client:
            saved = await client.call_tool("inbox", dict(only=2, fingerprint=True))
            self.assertFalse(saved.isError)
            token = saved.structuredContent["fingerprint"]
        cli = mailbox(
            self.db, "inbox", "desk", "--as", "editor", "--only", "2", "--fingerprint"
        )
        self.assertEqual(token, cli["fingerprint"])
        guard = dict(expected_fingerprint=token)
        ack = dict(message_id=2, replies_to=1, replies_from="reviewer", **guard)
        reply = dict(message_id=2, key="thanks", text="Thanks", **guard)
        original = self.db.read_bytes()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE messages SET body='Different answer' WHERE id=2")
        changed = self.db.read_bytes()
        async with self.client("editor", *flags) as client:
            for name, args in (
                ("inbox", dict(only=2, **guard)),
                ("acknowledge", ack),
                ("reply", reply),
            ):
                result = await client.call_tool(name, args)
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["code"], "message_changed")
                for marker in (token, "Different answer", "Thanks", str(self.db)):
                    self.assertNotIn(marker, str(result))
                self.assertEqual(self.db.read_bytes(), changed)
        self.db.write_bytes(original)
        async with self.client("editor", *flags) as client:
            restored = await client.call_tool("inbox", dict(only=2, **guard))
            self.assertEqual(restored.structuredContent, saved.structuredContent)
            self.assertFalse((await client.call_tool("acknowledge", ack)).isError)
            first = await client.call_tool("reply", reply)
            self.assertEqual(first.structuredContent, dict(id=3, duplicate=False))
            retry = await client.call_tool("reply", reply)
            self.assertEqual(retry.structuredContent, dict(id=3, duplicate=True))

    async def test_fingerprint_error_after_partial_output_is_unconfirmed(self):
        app = build(self.db, "desk", "editor", True)
        guard = dict(message_id=1, expected_fingerprint="a" * 64)
        error = json.dumps(MESSAGE_CHANGED) + "\n"
        for stdout, stderr in (("partial", error), ("", error + "untrusted")):
            response = subprocess.CompletedProcess([], 1, stdout, stderr)
            with patch("file_drop.subprocess.run", return_value=response):
                for tool, args, code in (
                    ("reply", dict(guard, key="k", text="OK"), "reply_unconfirmed"),
                    ("acknowledge", guard, "ack_unconfirmed"),
                ):
                    result = await app.call_tool(tool, args)
                    self.assertTrue(result.isError)
                    self.assertEqual(result.structuredContent["code"], code)
                    self.assertNotIn("untrusted", str(result))

    async def test_fingerprint_rejects_ambiguous_or_invalid_requests(self):
        app = build(self.db, "desk", "editor", True)
        guard = dict(expected_fingerprint="a" * 64)
        with (
            patch("mailbox_mcp.mailbox") as command,
            patch("mailbox_mcp.read_snapshot") as snapshot,
        ):
            for args in (
                dict(fingerprint=True),
                dict(only=[1], **guard),
                dict(only=1, pending_replies=True, **guard),
                dict(only=1, unanswered=True, **guard),
                dict(only=1, fingerprint="true"),
                *(
                    dict(only=1, expected_fingerprint=value)
                    for value in ("", None, False, "A" * 64, "a" * 63)
                ),
            ):
                with (
                    self.subTest(args=args),
                    self.assertRaises((ValueError, ToolError)),
                ):
                    await app.call_tool("inbox", args)
            with self.assertRaises(ToolError):
                await app.call_tool("acknowledge", dict(message_ids=[1], **guard))
            command.assert_not_called()
            snapshot.assert_not_called()

    def test_mailbox_file_changed_during_startup(self):
        def switch(*args):
            members = check_address(*args)
            self.replace_mailbox()
            return members

        with patch("mailbox_mcp.check_address", side_effect=switch):
            with self.assertRaisesRegex(ValueError, "Mailbox changed"):
                build(self.db, "desk", "reviewer", True)

    async def test_mailbox_file_replaced_between_calls(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="desk", role="editor", key="q", text="Review?")
            post(db, note, ["reviewer"])
            answer = SimpleNamespace(room="desk", role="reviewer", key="a", text="OK")
            post(db, answer, ["editor"], 1)
        query = dict(only=[2], pending_replies=True)
        async with self.client("editor", "--write") as session:
            first = await session.call_tool("inbox", query)
            self.assertEqual(first.structuredContent["messages"][0]["text"], "OK")
            original = self.db.read_bytes()
            parked = self.replace_mailbox()
            replacement = self.db.read_bytes()
            for tool, args in (
                ("resume", {}),
                ("status", dict(keys=["q"], details=True)),
                ("inbox", query),
                ("acknowledge", dict(message_id=2, replies_to=1)),
                ("reply", dict(message_id=2, text="Thanks", key="thanks")),
                ("send", dict(to=["reviewer"], text="New review", key="new")),
            ):
                with self.subTest(tool=tool):
                    failure = await session.call_tool(tool, args)
                    self.assertTrue(failure.isError)
                    self.assertEqual(
                        failure.structuredContent["code"], "mailbox_changed"
                    )
                    for marker in ("Different review", "reviewer", str(self.db)):
                        self.assertNotIn(marker, str(failure))
                    self.assertEqual(self.db.read_bytes(), replacement)
                    self.assertEqual(parked.read_bytes(), original)
            parked.replace(self.db)
            restored = await session.call_tool("inbox", query)
            self.assertEqual(restored.structuredContent, first.structuredContent)

    async def test_mailbox_file_changed_before_child_opens(self):
        app = build(self.db, "desk", "editor", True)
        run = subprocess.run
        before = None

        def switch(*args, **kwargs):
            nonlocal before
            self.replace_mailbox()
            before = self.db.read_bytes()
            return run(*args, **kwargs)

        with patch("file_drop.subprocess.run", side_effect=switch) as child:
            result = await app.call_tool(
                "send", dict(to=["reviewer"], text="Question", key="new")
            )
            child.assert_called_once()
            self.assertEqual(self.db.read_bytes(), before)
            self.assertTrue(result.isError)
            self.assertEqual(result.structuredContent["code"], "mailbox_changed")

    async def test_mailbox_file_changed_after_send_commit(self):
        app = build(self.db, "desk", "editor", True)
        run = subprocess.run
        args = dict(to=["reviewer"], text="Question", key="new")

        def switch(*command, **kwargs):
            child = run(*command, **kwargs)
            self.assertEqual(child.returncode, 0)
            self.replace_mailbox()
            return child

        with patch("file_drop.subprocess.run", side_effect=switch):
            result = await app.call_tool("send", args)
        self.assertTrue(result.isError)
        self.assertEqual(result.structuredContent["code"], "mailbox_changed")
        self.db.with_suffix(".parked").replace(self.db)
        receipt = await app.call_tool("status", dict(key="new"))
        self.assertEqual(receipt.structuredContent["id"], 1)
        retry = mailbox(
            self.db,
            "send",
            "desk",
            "--from",
            "editor",
            "--to",
            "reviewer",
            "--key",
            "new",
            body="Question",
        )
        self.assertEqual(retry, dict(id=1, duplicate=True))

    async def test_mailbox_file_changed_during_read(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="desk", role="reviewer", key="q", text="First")
            post(db, note, ["editor"])
        app = build(self.db, "desk", "editor", False)

        def switch(path):
            self.replace_mailbox()
            return read_snapshot(path)

        with patch("mailbox_mcp.read_snapshot", side_effect=switch) as snapshot:
            result = await app.call_tool("inbox", dict(limit=1))
            snapshot.assert_called_once_with(self.db)
        self.assertTrue(result.isError)
        self.assertEqual(result.structuredContent["code"], "mailbox_changed")
        self.assertNotIn("Different review", str(result))

    async def test_resume_detects_mailbox_file_changed_during_read(self):
        app = build(self.db, "desk", "editor", False)

        def switch(path):
            self.replace_mailbox()
            return read_snapshot(path)

        with patch("mailbox_mcp.read_snapshot", side_effect=switch) as snapshot:
            result = await app.call_tool("resume", {})
            snapshot.assert_called_once_with(self.db)
        self.assertTrue(result.isError)
        self.assertEqual(result.structuredContent["code"], "mailbox_changed")

    def metadata_only(self, conn, args):
        def authorize(action, table, column, *rest):
            if (
                action == sqlite3.SQLITE_READ
                and table == "messages"
                and column in ("body", "token")
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.assertTrue(conn.in_transaction)
        conn.set_authorizer(authorize)
        return handle(conn, args)

    async def read_metadata(self, app, tool, **options):
        before = self.db.read_bytes()
        with (
            patch("mailbox_mcp.read_snapshot", wraps=read_snapshot) as snapshot,
            patch("mailbox_mcp.handle", side_effect=self.metadata_only) as read,
        ):
            result = await app.call_tool(tool, options)
            snapshot.assert_called_once_with(self.db)
            read.assert_called_once()
        self.assertEqual(self.db.read_bytes(), before)
        if tool == "resume":
            content, data = result
        else:
            self.assertFalse(result.isError)
            content, data = result.content, result.structuredContent
        self.assertEqual(json.loads(content[0].text), data)
        return data

    async def test_resume_reads_metadata_in_one_fresh_snapshot_per_page(self):
        def send(role, targets, key, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text="Private")
            return post(db, note, targets, parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            first = send("editor", ["reviewer"], "q1")
            second = send("editor", ["reviewer"], "q2")
            outgoing = send("reviewer", ["editor", "observer"], "review")
        app = build(self.db, "desk", "reviewer", False)

        async def page(**options):
            return await self.read_metadata(app, "resume", **options)

        with patch("file_drop.subprocess.run", side_effect=AssertionError) as child:
            start = await page(limit=1)
            self.assertEqual(start["incoming"][0]["id"], first)
            self.assertEqual(start["waiting_on"][0]["recipient"], "editor")
            with closing(sqlite3.connect(self.db)) as db, db:
                reply = send("editor", ["reviewer"], "answer", outgoing)
                newest = send("observer", ["reviewer"], "q3")
            tail = await page(limit=1, cursor=start["next_cursor"])
            self.assertEqual(tail["incoming"][0]["id"], second)
            self.assertEqual(tail["waiting_on"][0]["recipient"], "observer")
            self.assertEqual(tail["totals"], dict(incoming=2, waiting_on=1, replies=0))
            self.assertNotIn("next_cursor", tail)
            fresh = await page()
            self.assertEqual(fresh["incoming"][-1]["id"], newest)
            self.assertEqual(
                fresh["replies"], [dict(id=reply, source="editor", reply_to=outgoing)]
            )
            child.assert_not_called()

    async def test_resume_cancels_an_inflight_read(self):
        app = build(self.db, "desk", "reviewer", False)
        await self.assert_read_interrupted(app, "resume", {})
        _, data = await app.call_tool("resume", {})
        self.assertEqual(data["totals"], dict(incoming=0, waiting_on=0, replies=0))

    async def test_resume_rejects_failed_reads_without_leaking_details(self):
        app = build(self.db, "desk", "reviewer", False)
        rejection = (
            "Error executing tool resume: Mailbox rejected request. "
            "Check role, address, message and key."
        )
        for failure in (sqlite3.OperationalError, OSError, TimeoutError, ValueError):
            with self.subTest(failure=failure):
                with (
                    patch("mailbox_mcp.handle", side_effect=failure("Private")),
                    self.assertRaises(ToolError) as caught,
                ):
                    await app.call_tool("resume", {})
                self.assertEqual(str(caught.exception), rejection)
        for cursor in ("--help", "private\x00cursor"):
            with self.assertRaises(ToolError) as caught:
                await app.call_tool("resume", dict(cursor=cursor))
            self.assertEqual(str(caught.exception), rejection)
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="desk", role="editor", key="q", text="Ready?")
            post(db, note, ["reviewer"])
            db.execute("UPDATE messages SET source=?", (b"Private",))
        with self.assertRaises(ToolError) as caught:
            await app.call_tool("resume", {})
        self.assertEqual(str(caught.exception), rejection)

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
            self.assertFalse(summary.isError)
            cursor = summary.structuredContent["next_cursor"]
            self.assertIsInstance(cursor, str)
            self.assertTrue(cursor)
            self.assertEqual(
                summary.structuredContent,
                dict(
                    room="desk",
                    role="reviewer",
                    incoming=[dict(id=first, source="editor", status="pending")],
                    waiting_on=[],
                    replies=[],
                    totals=dict(incoming=2, waiting_on=0, replies=0),
                    next_cursor=cursor,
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
            batch = await reader.call_tool("inbox", {"limit": 1})
            self.assertEqual(
                batch.structuredContent, dict(one.structuredContent, next_after=first)
            )
            next_after = batch.structuredContent["next_after"]
            self.assertIs(type(next_after), int)
            tail = await reader.call_tool("inbox", {"after": first, "only": None})
            self.assertEqual(
                [m["id"] for m in tail.structuredContent["messages"]], [last]
            )
            self.assertNotIn("next_after", tail.structuredContent)
            for args in (
                {"only": first, "limit": 1},
                {"limit": 0},
                {"limit": 101},
                {"limit": True},
                {"limit": 1.0},
                {"limit": "1"},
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
            for invalid in ("", 1, True, "not a cursor!", "--help", cursor + "!"):
                with self.subTest(cursor=invalid):
                    bad = await reader.call_tool("resume", {"cursor": invalid})
                    self.assertTrue(bad.isError)
            self.assertTrue(
                (await reader.call_tool("resume", {"role": "observer"})).isError
            )
            full = await reader.call_tool("resume", {"limit": 100})
            self.assertNotIn("next_cursor", full.structuredContent)
            self.assertEqual(
                full.structuredContent["incoming"],
                [
                    dict(id=mid, source="editor", status="pending")
                    for mid in (first, last)
                ],
            )

        # Both transports must be able to continue after the first server exits.
        cmd = ("resume", "desk", "--as", "reviewer", "--limit", "1")
        cli_cursor = mailbox(self.db, *cmd)["next_cursor"]
        newest = send("reviewer", "AfterDisconnect")
        send("observer", "OtherLater")
        before = self.db.read_bytes()
        expected = dict(
            room="desk",
            role="reviewer",
            incoming=[dict(id=last, source="editor", status="pending")],
            waiting_on=[],
            replies=[],
            totals=dict(incoming=2, waiting_on=0, replies=0),
        )
        self.assertEqual(mailbox(self.db, *cmd, "--cursor", cursor), expected)
        async with self.client("observer") as guest:
            bad = await guest.call_tool("resume", {"cursor": cursor})
            self.assertTrue(bad.isError)
        async with self.client("reviewer") as returning:
            # Inbox pages follow live arrivals. Other roles cannot fill a page
            # or cause a continuation when this role has no more messages.
            final = await returning.call_tool(
                "inbox", {"after": next_after, "limit": 2}
            )
            self.assertEqual(
                [m["id"] for m in final.structuredContent["messages"]], [last, newest]
            )
            self.assertNotIn("next_after", final.structuredContent)
            for token in (cursor, cli_cursor):
                page = await returning.call_tool(
                    "resume", {"cursor": token, "limit": 2}
                )
                self.assertFalse(page.isError)
                self.assertEqual(page.structuredContent, expected)
            fresh = await returning.call_tool("resume", {})
            self.assertEqual(fresh.structuredContent["totals"]["incoming"], 3)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_status_details_find_direct_replies_for_read_only_sender(self):
        mid = mailbox(
            self.db,
            "send",
            "desk",
            "--from",
            "editor",
            "--to",
            "reviewer",
            "observer",
            "--key",
            "question",
            body="Ready?",
        )["id"]
        request = dict(message_id=mid)
        details = dict(request, details=True)
        legacy = dict(id=mid, recipients=dict(reviewer="answered", observer="pending"))
        async with self.client("reviewer", "--reply-only") as recipient:
            answer = dict(request, text="Checking.", key="first")
            first = (await recipient.call_tool("reply", answer)).structuredContent["id"]
            retry = await recipient.call_tool("reply", answer)
            self.assertEqual(retry.structuredContent, dict(id=first, duplicate=True))
            final = dict(request, text="Ready.", key="final")
            last = (await recipient.call_tool("reply", final)).structuredContent["id"]
            self.assertNotEqual(first, last)
            basic = await recipient.call_tool("status", request)
            self.assertEqual(basic.structuredContent, legacy)
            for args in (details, dict(details, role="editor")):
                self.assertTrue((await recipient.call_tool("status", args)).isError)

        nested = ("reply", "desk", str(first), "--as", "editor", "--key", "nested")
        mailbox(self.db, *nested, body="Thanks.")
        mailbox(self.db, "ack", "desk", str(last), "--as", "editor")
        async with self.client("editor") as sender:
            summary = (await sender.call_tool("resume", {})).structuredContent
            self.assertEqual(summary["replies"], [])
            for args in (request, dict(request, details=False)):
                result = await sender.call_tool("status", args)
                self.assertEqual(result.structuredContent, legacy)
            for extra in ({"details": 1}, {"details": "true"}, {"role": "reviewer"}):
                bad = await sender.call_tool("status", {**details, **extra})
                self.assertTrue(bad.isError)
            result = (await sender.call_tool("status", details)).structuredContent
            replies = dict(reviewer=[first, last], observer=[])
            self.assertEqual(result, dict(legacy, reply_ids=replies))
            chosen = result["reply_ids"]["reviewer"][-1]
            one = await sender.call_tool("inbox", {"only": chosen})
            messages = one.structuredContent["messages"]
            self.assertEqual(
                [(m["id"], m["reply_to"], m["text"]) for m in messages],
                [(last, mid, "Ready.")],
            )

    async def test_sent_replies_reads_fresh_metadata_on_each_page(self):
        def send(source, target, key, parent=None):
            note = SimpleNamespace(room="desk", role=source, key=key, text="Private")
            return post(db, note, [target], parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            question = send("editor", "reviewer", "q")
            first = send("reviewer", "editor", "first", question)
            second = send("reviewer", "editor", "second", question)
        app = build(self.db, "desk", "reviewer", False)

        async def page(**options):
            return await self.read_metadata(app, "status", sent_replies=True, **options)

        with patch("file_drop.subprocess.run", side_effect=AssertionError) as child:
            start = await page(limit=1)
            self.assertEqual(start["next_before"], second)
            with closing(sqlite3.connect(self.db)) as db, db:
                send("editor", "reviewer", "follow", first)
                newest = send("reviewer", "editor", "update", question)
            tail = await page(before=start["next_before"])
            answered = dict(
                id=first, reply_to=question, recipient="editor", status="answered"
            )
            self.assertEqual(
                tail, dict(room="desk", role="reviewer", replies=[answered])
            )
            fresh = await page()
            self.assertEqual(
                fresh["replies"],
                [dict(answered, id=i, status="pending") for i in (newest, second)]
                + [answered],
            )
            child.assert_not_called()

    async def test_sent_replies_cancels_an_inflight_read_and_handles_failures(self):
        app = build(self.db, "desk", "reviewer", False)
        request = dict(sent_replies=True)
        await self.assert_read_interrupted(app, "status", request)
        for failure in (OSError, TimeoutError, sqlite3.OperationalError, ValueError):
            with (
                self.subTest(failure=failure),
                patch("mailbox_mcp.handle", side_effect=failure("Private")),
            ):
                result = await app.call_tool("status", request)
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("Private", str(result))
                self.assertNotIn("replies", result.structuredContent)
        self.assertEqual(
            (await self.read_metadata(app, "status", **request))["replies"], []
        )

    async def test_sent_replies_match_cli_pages_after_read_only_reconnect(self):
        send = ("send", "desk", "--from", "editor", "--to", "reviewer", "observer")
        mid = mailbox(self.db, *send, "--key", "draft", body="Review?")["id"]
        async with self.client("reviewer", "--reply-only") as responder:
            ids = []
            for key in ("draft-review", "final-review"):
                args = dict(message_id=mid, key=key, text="Private answer")
                saved = await responder.call_tool("reply", args)
                self.assertFalse(saved.isError)
                ids.append(saved.structuredContent["id"])
        first, last = ids
        other = ("reply", "desk", str(mid), "--as", "observer", "--key", "other")
        foreign = mailbox(self.db, *other, body="Unrelated")["id"]
        mailbox(self.db, "ack", "desk", str(first), "--as", "editor")
        before = self.db.read_bytes()
        cli = ("sent-replies", "desk", "--as", "reviewer")
        async with self.client("reviewer") as reader:

            async def page(*options, **fields):
                request = dict(sent_replies=True, **fields)
                result = await reader.call_tool("status", request)
                self.assertFalse(result.isError)
                expected = mailbox(self.db, *cli, *options)
                self.assertEqual(result.structuredContent, expected)
                self.assertEqual(json.loads(result.content[0].text), expected)
                return result.structuredContent

            newest = await page("--limit", "1", limit=1)
            cursor = newest["next_before"]
            self.assertEqual(cursor, last)
            older = await page("--before", str(cursor), before=cursor)
            self.assertNotIn("next_before", older)
            rows = newest["replies"] + older["replies"]
            self.assertEqual((await page())["replies"], rows)
            self.assertEqual(
                rows,
                [
                    dict(id=last, reply_to=mid, recipient="editor", status="pending"),
                    dict(
                        id=first,
                        reply_to=mid,
                        recipient="editor",
                        status="acknowledged",
                    ),
                ],
            )
            for invalid in (mid, foreign):
                bad = await reader.call_tool(
                    "status", dict(sent_replies=True, before=invalid)
                )
                self.assertTrue(bad.isError)
                self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("replies", bad.structuredContent)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_sent_replies_requires_explicit_unmixed_bounded_selection(self):
        async with self.client("editor", "--write") as writer:
            sent = await writer.call_tool(
                "send", dict(to=["reviewer"], text="Question", key="q")
            )
            mid = sent.structuredContent["id"]
            request = dict(sent_replies=True)
            empty = await writer.call_tool("status", request)
            self.assertFalse(empty.isError)
            self.assertEqual(
                empty.structuredContent, dict(room="desk", role="editor", replies=[])
            )
            for args in (
                dict(request, role="observer"),
                dict(request, room="other"),
                dict(request, message_id=mid),
                dict(request, message_ids=[mid]),
                dict(request, key="q"),
                dict(request, keys=["q"]),
                dict(request, own_replies=True),
                dict(request, details=True),
                dict(message_id=mid, limit=1),
                dict(key="q", before=mid),
                *(dict(sent_replies=x) for x in (1, "true", None)),
                *(dict(request, limit=x) for x in (None, True, "1", 1.0, 0, 101)),
                *(dict(request, before=x) for x in (None, True, "1", 1.0, 0, 2**63)),
            ):
                with self.subTest(args=args):
                    bad = await writer.call_tool("status", args)
                    self.assertTrue(bad.isError)
                    self.assertIsNone(bad.structuredContent)

    async def test_sent_replies_rejects_unverified_pages_without_partial_results(self):
        app = build(self.db, "desk", "reviewer", False)
        args = dict(sent_replies=True, limit=2, before=9)
        first = dict(id=8, reply_to=2, recipient="editor", status="answered")
        last = dict(id=5, reply_to=1, recipient="observer", status="pending")
        page = dict(room="desk", role="reviewer", replies=[first, last], next_before=5)
        with patch("mailbox_mcp._read_mailbox", return_value=page) as read:
            result = await app.call_tool("status", args)
            read.assert_awaited_once_with(
                self.db,
                "desk",
                "reviewer",
                "sent-replies",
                limit=2,
                before=9,
            )
            self.assertFalse(result.isError)
            self.assertEqual(result.structuredContent, page)
        for invalid in (
            None,
            dict(page, role="observer"),
            dict(page, room="outside"),
            dict(page, ticket="private"),
            dict(page, next_before=True),
            dict(page, next_before=8),
            dict(page, replies=[first]),
            dict(page, replies=[first, first, last]),
            dict(page, replies=[dict(first, id=9), last]),
            dict(page, replies=[dict(first, reply_to=5), last]),
            dict(page, replies=[last, first], next_before=8),
            dict(page, replies=[first, first], next_before=8),
            *(
                dict(page, replies=[first, dict(last, **change)])
                for change in (
                    dict(body="private"),
                    dict(key="private"),
                    dict(id=5.0),
                    dict(reply_to=True),
                    dict(reply_to=5),
                    dict(reply_to=2),
                    dict(recipient="reviewer"),
                    dict(recipient="outside"),
                    dict(status="unknown"),
                )
            ),
        ):
            with (
                self.subTest(invalid=invalid),
                patch("mailbox_mcp._read_mailbox", return_value=invalid),
            ):
                failure = await app.call_tool("status", args)
                self.assertTrue(failure.isError)
                self.assertEqual(
                    failure.structuredContent["code"], "lookup_unavailable"
                )
                self.assertNotIn("replies", failure.structuredContent)
                self.assertNotIn("private", str(failure))

    async def test_status_own_replies_after_a_file_answer_and_reconnect(self):
        mid = mailbox(
            self.db,
            "send",
            "desk",
            "--from",
            "editor",
            "--to",
            "reviewer",
            "observer",
            "--key",
            "ask",
            body="Review?",
        )["id"]
        mailbox(
            self.db,
            "reply",
            "desk",
            str(mid),
            "--as",
            "observer",
            "--key",
            "separate",
            body="Other answer",
        )
        folder = Path(
            exchange(self.db, "desk", "reviewer", mid, self.db.parent, "export")[
                "folder"
            ]
        )
        ticket = json.loads((folder / "question.json").read_text(encoding="utf8"))[
            "ticket"
        ]
        (folder / "reply.json").write_text(
            json.dumps(dict(ticket=ticket, reply="Private answer")), encoding="utf8"
        )
        rid = exchange(self.db, "desk", "reviewer", mid, folder, "collect", wait=1)[
            "id"
        ]
        mailbox(self.db, "ack", "desk", str(rid), "--as", "editor")
        before = self.db.read_bytes()
        request = dict(message_id=mid, own_replies=True)
        async with self.client("reviewer", "--reply-only") as responder:
            blocked = await responder.call_tool(
                "reply",
                dict(
                    message_id=mid, key="new", text="Private answer", if_unanswered=True
                ),
            )
            self.assertEqual(
                blocked.structuredContent["code"], "reply_already_recorded"
            )
            self.assertIn("own_replies=true", blocked.structuredContent["hint"])
            result = await responder.call_tool("status", request)
            self.assertFalse(result.isError)
        async with self.client("reviewer") as restored:
            answer = await restored.call_tool("status", request)
            expected = dict(
                id=mid,
                recipients=dict(reviewer="answered"),
                reply_ids=dict(reviewer=[rid]),
            )
            self.assertEqual(answer.structuredContent, expected)
            self.assertEqual(result.structuredContent, expected)
            self.assertEqual(json.loads(answer.content[0].text), expected)
            for secret in (
                "observer",
                "Private answer",
                "file:",
                "Other answer",
                ticket,
            ):
                self.assertNotIn(secret, str(answer.model_dump()))
            for invalid in (
                dict(request, details=True),
                dict(request, role="observer"),
                dict(own_replies=True, key="ask"),
                dict(own_replies=True, message_ids=[mid], details=True),
                dict(own_replies=True),
                *(dict(request, own_replies=x) for x in (1, None, "true", "false")),
            ):
                with self.subTest(invalid=invalid):
                    self.assertTrue(
                        (await restored.call_tool("status", invalid)).isError
                    )
            self.assertTrue((await restored.call_tool("inbox", dict(only=rid))).isError)
        async with self.client("editor", "--write") as sender:
            self.assertTrue((await sender.call_tool("status", request)).isError)
        self.assertEqual(before, self.db.read_bytes())

    async def test_status_recovery_uses_fresh_read_only_snapshots_without_children(
        self,
    ):
        app = build(self.db, "desk", "reviewer", False)
        question = SimpleNamespace(room="desk", role="editor", key="q", text="Ready?")
        answer = SimpleNamespace(room="desk", role="reviewer", key="a", text="Yes")
        with closing(sqlite3.connect(self.db)) as db, db:
            mid = post(db, question, ["reviewer"])["id"]
        by_id = dict(message_id=mid, own_replies=True)
        with patch("file_drop.subprocess.run", side_effect=AssertionError) as child:
            pending = await app.call_tool("status", by_id)
            self.assertEqual(pending.structuredContent["reply_ids"], {"reviewer": []})
            with closing(sqlite3.connect(self.db)) as db, db:
                rid = post(db, answer, ["editor"], mid)["id"]
            before = self.db.read_bytes()
            found = await app.call_tool("status", dict(key="a"))
            self.assertEqual(
                found.structuredContent,
                dict(id=rid, reply_to=mid, recipients={"editor": "pending"}),
            )
            single = await app.call_tool("status", by_id)
            self.assertEqual(single.structuredContent["reply_ids"], {"reviewer": [rid]})
            batch = await app.call_tool(
                "status", dict(message_ids=[mid], own_replies=True)
            )
            self.assertEqual(
                batch.structuredContent, dict(statuses=[single.structuredContent])
            )
            child.assert_not_called()
            self.assertEqual(self.db.read_bytes(), before)

    async def test_status_own_replies_rejects_broader_or_inconsistent_results(self):
        app = build(self.db, "desk", "reviewer", False)
        data = dict(
            id=1, recipients=dict(reviewer="answered"), reply_ids=dict(reviewer=[3, 5])
        )
        for invalid in (
            {},
            dict(data, id=True),
            dict(data, id=2),
            dict(data, body="private"),
            dict(data, recipients=dict(reviewer="answered", observer="pending")),
            dict(data, reply_ids=dict(reviewer=[3, 5], observer=[])),
            dict(data, recipients=dict(reviewer="acknowledged")),
            *(
                dict(data, reply_ids=dict(reviewer=value))
                for value in (None, [], [1], [3, 3], [4, 3], [True], [3.5], [2**63])
            ),
        ):
            with (
                self.subTest(invalid=invalid),
                patch("mailbox_mcp._read_mailbox", return_value=invalid) as command,
            ):
                result = await app.call_tool(
                    "status", dict(message_id=1, own_replies=True)
                )
                command.assert_awaited_once_with(
                    self.db,
                    "desk",
                    "reviewer",
                    "status",
                    id=1,
                    ids=None,
                    own_replies=True,
                    details=False,
                )
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("private", str(result))

    async def test_status_by_key_recovers_own_reply_after_read_only_reconnect(self):
        lookup = dict(key="-答复:1")
        reserved = ("file:1", "a2a:send:1", "poppy:1")
        with closing(sqlite3.connect(self.db)) as db, db:
            question = SimpleNamespace(
                room="desk", role="editor", text="Ready?", **lookup
            )
            mid = post(db, question, ["reviewer"])["id"]
            # Existing adapter records must still be inaccessible by reserved key.
            for key in reserved:
                note = SimpleNamespace(
                    room="desk", role="reviewer", key=key, text="Test"
                )
                post(db, note, ["editor"])

        async with self.client("reviewer", "--reply-only") as writer:
            answer = dict(message_id=mid, text="Draft ready.", **lookup)
            rid = (await writer.call_tool("reply", answer)).structuredContent["id"]
            result = await writer.call_tool("status", lookup)
            expected = dict(id=rid, reply_to=mid, recipients={"editor": "pending"})
            self.assertEqual(result.structuredContent, expected)

        followup = ("reply", "desk", str(rid), "--as", "editor", "--key", "thanks")
        child = mailbox(self.db, *followup, body="Thanks.")["id"]
        before = self.db.read_bytes()
        async with self.client("reviewer") as reader:
            expected["recipients"]["editor"] = "answered"
            result = await reader.call_tool("status", lookup)
            self.assertEqual(result.structuredContent, expected)
            details = await reader.call_tool("status", dict(lookup, details=True))
            self.assertEqual(
                details.structuredContent, dict(expected, reply_ids={"editor": [child]})
            )
            for value in (answer["text"], answer["key"], "Thanks."):
                self.assertNotIn(value, str(details.content))
            for invalid in (
                dict(lookup, message_id=rid),
                dict(lookup, message_ids=[rid]),
                dict(lookup, role="editor"),
                *(dict(key=k) for k in (*reserved, "", "bad key", 1, True, [rid])),
            ):
                with self.subTest(args=invalid):
                    bad = await reader.call_tool("status", invalid)
                    self.assertTrue(bad.isError)
                    self.assertIsNone(bad.structuredContent)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_status_key_distinguishes_missing_from_unavailable(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            for role, key in (("editor", "thanks"), ("reviewer", "own-tag")):
                note = SimpleNamespace(
                    room="desk", role=role, key=key, text="Private note"
                )
                post(db, note, ["observer"])

        async def failure(key, code, **options):
            result = await reader.call_tool("status", dict(key=key, **options))
            self.assertTrue(result.isError)
            data = result.structuredContent
            self.assertIsInstance(data, dict)
            self.assertEqual(set(data), {"code", "error", "hint"})
            self.assertEqual(data["code"], code)
            for field in ("error", "hint"):
                self.assertIsInstance(data[field], str)
                self.assertTrue(data[field].strip())
            output = str(result.model_dump())
            private = ("desk", "editor", "reviewer", "observer", "Private note")
            for value in (*private, key, self.db.name, self.db.parent.name):
                self.assertNotIn(value, output)
            return data, result.content

        before = self.db.read_bytes()
        async with self.client("reviewer") as reader:
            missing = await failure("no-such-tag", "lookup_not_found")
            foreign = await failure("thanks", "lookup_not_found", details=True)
            self.assertEqual(foreign, missing)
            parked = self.db.rename(self.db.with_suffix(".parked"))
            try:
                unavailable = await failure("own-tag", "lookup_unavailable")
                other = await failure("no-such-tag", "lookup_unavailable")
                self.assertEqual(other, unavailable)
                self.assertFalse(self.db.exists())
            finally:
                parked.replace(self.db)
            found = await reader.call_tool("status", dict(key="own-tag"))
            self.assertFalse(found.isError)
            self.assertEqual(
                found.structuredContent["recipients"], {"observer": "pending"}
            )
        self.assertEqual(self.db.read_bytes(), before)

    async def test_status_recovery_cancels_an_inflight_read(self):
        app = build(self.db, "desk", "reviewer", False)
        await self.assert_read_interrupted(app, "status", dict(key="missing"))
        result = await app.call_tool("status", dict(key="missing"))
        self.assertEqual(result.structuredContent["code"], "lookup_not_found")

    async def test_exact_inbox_cancels_an_inflight_read(self):
        note = SimpleNamespace(room="desk", role="editor", key="q", text="Ready?")
        with closing(sqlite3.connect(self.db)) as db, db:
            mid = post(db, note, ["reviewer"])["id"]
        app = build(self.db, "desk", "reviewer", False)
        await self.assert_read_interrupted(app, "inbox", dict(only=mid))
        result = await app.call_tool("inbox", dict(only=mid))
        self.assertEqual(result.structuredContent["messages"][0]["id"], mid)

    async def assert_read_interrupted(self, app, tool, args):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        finished = loop.create_future()

        def slow_read(conn, args):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError
            # Enough SQLite steps to trigger the query progress callback.
            try:
                conn.execute(
                    """WITH RECURSIVE seq(n) AS (
                        VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<1000
                    ) SELECT sum(n) FROM seq"""
                ).fetchone()
            except sqlite3.OperationalError as exc:
                loop.call_soon_threadsafe(finished.set_result, str(exc))
            else:
                loop.call_soon_threadsafe(finished.set_result, "completed")

        with patch("mailbox_mcp.handle", side_effect=slow_read):
            task = asyncio.create_task(app.call_tool(tool, args))
            try:
                await asyncio.wait_for(started.wait(), 5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
            self.assertEqual(await asyncio.wait_for(finished, 5), "interrupted")

    async def test_status_recovery_rejects_failed_reads_and_invalid_key_results(self):
        app = build(self.db, "desk", "reviewer", False)
        private = "private-error"
        for failure in (
            OSError(private),
            sqlite3.OperationalError(private),
            TimeoutError(private),
            ValueError(private),
            TypeError(private),
            RecursionError(private),
            dict(LOOKUP_NOT_FOUND),
            dict(id=2, reply_to=1, recipients={"editor": private}),
            dict(id=2, reply_to=1, recipients={"editor": "pending"}, text=private),
        ):
            for request in (
                dict(key="test-key"),
                dict(keys=["test-key", "other"]),
                dict(message_id=1, own_replies=True),
            ):
                with (
                    self.subTest(request=request, failure=failure),
                    patch("mailbox_mcp.handle", side_effect=[failure]),
                ):
                    result = await app.call_tool("status", request)
                    self.assertTrue(result.isError)
                    self.assertEqual(
                        result.structuredContent["code"], "lookup_unavailable"
                    )
                    self.assertNotIn(private, str(result))

    async def test_parent_inbox_never_infers_a_miss_from_failed_reads(self):
        app = build(self.db, "desk", "reviewer", False)
        await self.assert_read_interrupted(app, "inbox", dict(replies_to=1))
        private = "private-error"
        for failure in (
            OSError(private),
            sqlite3.OperationalError(private),
            TimeoutError(private),
            ValueError(private),
            TypeError(private),
            RecursionError(private),
            dict(LOOKUP_NOT_FOUND),
            dict(room="desk", messages=[], error=private),
        ):
            for query in (
                dict(replies_to_key="test-key"),
                dict(replies_to=1, replies_from="editor"),
                dict(replies_to=1, pending_replies=True),
            ):
                with (
                    self.subTest(query=query, failure=failure),
                    patch("mailbox_mcp.handle", side_effect=[failure]),
                ):
                    result = await app.call_tool("inbox", query)
                    self.assertTrue(result.isError)
                    self.assertEqual(
                        result.structuredContent["code"], "lookup_unavailable"
                    )
                    self.assertNotIn(private, str(result))
        result = await app.call_tool("inbox", dict(replies_to_key="test-key"))
        self.assertEqual(result.structuredContent, LOOKUP_NOT_FOUND)

    async def test_recover_out_of_order_replies_by_keys_after_restart(self):
        async with self.client("editor", "--write") as writer:
            for key in ("-问题", "null", "still-open"):
                sent = await writer.call_tool(
                    "send", dict(to=["reviewer"], text="Private question", key=key)
                )
                self.assertFalse(sent.isError)
        for parent in (2, 1):
            reply = (
                "reply",
                "desk",
                str(parent),
                "--as",
                "reviewer",
                "--key",
                f"a{parent}",
            )
            mailbox(self.db, *reply, body=f"Answer {parent}")
            if parent == 2:
                mailbox(
                    self.db,
                    "send",
                    "desk",
                    "--from",
                    "observer",
                    "--to",
                    "editor",
                    "--key",
                    "foreign",
                    body="Unrelated",
                )
        mailbox(self.db, "ack-many", "desk", "4", "6", "--as", "editor")
        before = self.db.read_bytes()
        keys = ["-问题", "foreign", "null", "still-open", "missing"]
        async with self.client("editor") as reader:
            result = await reader.call_tool("status", dict(keys=keys, details=True))
            self.assertFalse(result.isError)
            rows = result.structuredContent["statuses"]
            self.assertEqual([r["index"] for r in rows], list(range(5)))
            self.assertEqual(rows[1], dict(index=1, code="lookup_not_found"))
            self.assertEqual(rows[4], dict(index=4, code="lookup_not_found"))
            self.assertEqual(rows[3]["recipients"], {"reviewer": "pending"})
            self.assertEqual(rows[3]["reply_ids"], {"reviewer": []})
            for marker in (
                "-问题",
                "still-open",
                "foreign",
                "Private question",
                "Answer",
            ):
                self.assertNotIn(marker, str(result.model_dump()))
            ids = [rid for r in rows if "id" in r for rid in r["reply_ids"]["reviewer"]]
            self.assertEqual(ids, [6, 4])
            answers = await reader.call_tool("inbox", {"only": ids})
            self.assertEqual(
                [
                    (m["reply_to"], m["text"])
                    for m in answers.structuredContent["messages"]
                ],
                [(1, "Answer 1"), (2, "Answer 2")],
            )
            self.assertNotIn("Unrelated", str(answers))
            parked = self.db.rename(self.db.with_suffix(".parked"))
            try:
                failure = await reader.call_tool("status", {"keys": keys})
                self.assertTrue(failure.isError)
                self.assertEqual(
                    failure.structuredContent["code"], "lookup_unavailable"
                )
                self.assertNotIn("statuses", failure.structuredContent)
                self.assertFalse(self.db.exists())
            finally:
                parked.replace(self.db)
        self.assertEqual(before, self.db.read_bytes())

    async def test_status_keys_validate_the_whole_selection(self):
        keys = [f"key-{i}" for i in range(100)]
        async with self.client("editor", "--reply-only") as reader:
            for invalid in (
                None,
                [],
                "key",
                ["key", "key"],
                [None],
                [1],
                [True],
                [""],
                ["ok", "bad!"],
                ["x" * 129],
                ["a2a:x"],
                ["poppy:x"],
                ["file:2"],
                keys + ["extra"],
            ):
                with self.subTest(keys=invalid):
                    bad = await reader.call_tool("status", {"keys": invalid})
                    self.assertTrue(bad.isError)
                    self.assertNotIn("statuses", bad.structuredContent or {})
            for other in (
                dict(message_id=1),
                dict(message_ids=[1]),
                dict(key="x"),
                dict(own_replies=True),
                dict(role="observer"),
            ):
                result = await reader.call_tool("status", dict(keys=["ok"], **other))
                self.assertTrue(result.isError)
            good = await reader.call_tool("status", {"keys": keys})
            self.assertFalse(good.isError)
            self.assertEqual(
                good.structuredContent["statuses"],
                [dict(index=i, code="lookup_not_found") for i in range(100)],
            )

    async def test_status_recovery_reads_all_keys_in_one_fresh_snapshot(self):
        app = build(self.db, "desk", "editor", False)
        question = SimpleNamespace(room="desk", role="editor", key="-问题", text="OK?")
        answer = SimpleNamespace(room="desk", role="reviewer", key="null", text="Yes")
        with closing(sqlite3.connect(self.db)) as db, db:
            mid = post(db, question, ["reviewer"])["id"]
        query = dict(keys=["null", "-问题"], details=True)
        with (
            patch("file_drop.subprocess.run", side_effect=AssertionError) as child,
            patch("mailbox_mcp.read_snapshot", wraps=read_snapshot) as snapshot,
        ):
            pending = await app.call_tool("status", query)
            snapshot.assert_called_once_with(self.db)
            self.assertEqual(
                pending.structuredContent["statuses"][1]["reply_ids"], {"reviewer": []}
            )
            with closing(sqlite3.connect(self.db)) as db, db:
                rid = post(db, answer, ["editor"], mid)["id"]
            before = self.db.read_bytes()
            snapshot.reset_mock()
            found = await app.call_tool("status", query)
            snapshot.assert_called_once_with(self.db)
            child.assert_not_called()
        rows = found.structuredContent["statuses"]
        self.assertEqual(rows[0], dict(index=0, code="lookup_not_found"))
        self.assertEqual(rows[1]["reply_ids"], {"reviewer": [rid]})
        expected = mailbox(
            self.db,
            "lookup-many",
            "desk",
            "--as",
            "editor",
            "--key=null",
            "--key=-问题",
            "--details",
        )
        self.assertEqual(found.structuredContent, expected)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_status_keys_reject_unverified_rows(self):
        app = build(self.db, "desk", "editor", False)
        first = dict(
            index=0,
            id=1,
            reply_to=None,
            recipients={"reviewer": "answered"},
            reply_ids={"reviewer": [2, 4]},
        )
        second = dict(index=1, code="lookup_not_found")
        args = dict(keys=["-first", "other"], details=True)
        # Only an indexed row can establish a miss in a completed batch.
        with patch("mailbox_mcp.handle", side_effect=CliError(LOOKUP_NOT_FOUND)):
            result = await app.call_tool("status", args)
            self.assertTrue(result.isError)
            self.assertEqual(result.structuredContent["code"], "lookup_unavailable")
        for rows in (
            [first],
            [second, first],
            [dict(first, index=False), second],
            [first, dict(second, key="private-detail")],
            [first, dict(first, index=1)],
            [first, dict(first, index=1, id=3, reply_ids={"reviewer": [4]})],
            [dict(first, reply_ids={"reviewer": [4, 2]}), second],
            [dict(first, reply_ids={"reviewer": []}), second],
            [
                dict(
                    first, recipients={"editor": "answered"}, reply_ids={"editor": [2]}
                ),
                second,
            ],
            [first, dict(index=1, code="lookup_unavailable")],
        ):
            with (
                self.subTest(rows=rows),
                patch("mailbox_mcp.handle", return_value=dict(statuses=rows)),
            ):
                failure = await app.call_tool("status", args)
                self.assertTrue(failure.isError)
                self.assertEqual(
                    failure.structuredContent["code"], "lookup_unavailable"
                )
                self.assertNotIn("statuses", failure.structuredContent)
                self.assertNotIn("private-detail", str(failure))

    async def test_sent_question_requires_explicit_access_in_every_mode(self):
        for write, reply in ((False, False), (False, True), (True, False)):
            default = build(self.db, "desk", "editor", write, reply_only=reply)
            enabled = build(
                self.db, "desk", "editor", write, reply_only=reply, read_sent=True
            )
            names = {tool.name for tool in await default.list_tools()}
            self.assertNotIn("sent_question", names)
            self.assertEqual(
                {tool.name for tool in await enabled.list_tools()},
                names | {"sent_question"},
            )
            with self.assertRaises(ValueError):
                await default.call_tool("sent_question", dict(message_id=1))

    async def test_sent_question_reads_only_the_bound_senders_original_over_stdio(self):
        mailbox(self.db, "create", "other", "editor", "reviewer")
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(
                room="desk", role="editor", key="first", text="初稿？"
            )
            mid = post(db, note, ["reviewer"])["id"]
            note.role, note.text = "reviewer", "Unrelated"
            post(db, note, ["editor"], mid)
            note.key = "second"
            foreign = post(db, note, ["editor"])["id"]
            note.role = "editor"
            reply = post(db, note, ["reviewer"], foreign)["id"]
            note.room = "other"
            outside = post(db, note, ["reviewer"])["id"]
        before = self.db.read_bytes()
        async with self.client("editor", "--read-sent") as reader:
            result = await reader.call_tool("sent_question", dict(message_id=mid))
            self.assertFalse(result.isError)
            self.assertEqual(result.structuredContent, dict(id=mid, text="初稿？"))
            self.assertEqual(
                json.loads(result.content[0].text), result.structuredContent
            )
            for invalid in (foreign, reply, outside, 999):
                bad = await reader.call_tool("sent_question", dict(message_id=invalid))
                self.assertTrue(bad.isError)
                self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("Unrelated", str(bad))
            for args in (
                {},
                dict(message_id=True),
                dict(message_id=str(mid)),
                dict(message_id=0),
                dict(message_id=2**63),
                dict(message_id=foreign, role="reviewer"),
            ):
                bad = await reader.call_tool("sent_question", args)
                self.assertTrue(bad.isError)
                self.assertNotIn("text", bad.structuredContent or {})
        self.assertEqual(self.db.read_bytes(), before)

    async def test_sent_question_rejects_unverified_results_and_replaced_files(self):
        app = build(self.db, "desk", "editor", False, read_sent=True)
        query = dict(message_id=1)
        for row in (
            dict(id=True, text="Private"),
            dict(id=2, text="Private"),
            dict(id=1, text="Private", key="retry"),
            dict(id=1, text=b"Private"),
            dict(id=1, text=" "),
        ):
            with patch("mailbox_mcp._read_mailbox", return_value=row):
                bad = await app.call_tool("sent_question", query)
                self.assertTrue(bad.isError)
                self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("Private", str(bad))
        self.replace_mailbox()
        with patch("mailbox_mcp._read_mailbox") as read:
            bad = await app.call_tool("sent_question", query)
            read.assert_not_called()
        self.assertTrue(bad.isError)
        self.assertEqual(bad.structuredContent["code"], "mailbox_changed")

    def seed_sent_questions(self):
        # One more than the limit so even the oversized request has valid IDs.
        originals = []
        with closing(sqlite3.connect(self.db)) as db, db:
            for i in range(21):
                note = SimpleNamespace(
                    room="desk", role="editor", key=str(i), text=f"Private 第{i}稿"
                )
                mid = post(db, note, ["reviewer"])["id"]
                originals.append(dict(id=mid, text=note.text))
        return originals

    async def test_sent_questions_preserve_selection_and_fail_together_over_stdio(self):
        originals = self.seed_sent_questions()
        mailbox(self.db, "create", "other", "editor", "reviewer")
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(
                room="other", role="editor", key="other", text="Private"
            )
            outside = post(db, note, ["reviewer"])["id"]
            note.room, note.role = "desk", "reviewer"
            foreign = post(db, note, ["editor"])["id"]
            note.role, note.key = "editor", "reply"
            reply = post(db, note, ["reviewer"], foreign)["id"]
        before = self.db.read_bytes()
        async with self.client("editor", "--read-sent") as reader:
            for rows in (originals[5:6], originals[:20][::-1]):
                ids = [row["id"] for row in rows]
                result = await reader.call_tool("sent_question", dict(message_ids=ids))
                self.assertFalse(result.isError)
                self.assertEqual(result.structuredContent, dict(messages=rows))
                self.assertEqual(
                    json.loads(result.content[0].text), dict(messages=rows)
                )
            for invalid in (foreign, reply, outside, 999):
                query = dict(
                    message_ids=[originals[0]["id"], invalid, originals[-1]["id"]]
                )
                bad = await reader.call_tool("sent_question", query)
                self.assertTrue(bad.isError)
                self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("messages", bad.structuredContent)
                self.assertNotIn("Private", str(bad))
        self.assertEqual(before, self.db.read_bytes())

    async def test_sent_questions_require_one_strict_bounded_selector(self):
        ids = [row["id"] for row in self.seed_sent_questions()]
        first = ids[0]
        async with self.client("editor", "--read-sent") as reader:
            for args in (
                {},
                dict(message_id=first, message_ids=ids[1:]),
                dict(message_id=None, message_ids=[first]),
                dict(message_id=first, message_ids=None),
                dict(message_ids=[first], role="reviewer"),
                *(dict(message_ids=v) for v in (None, [], ids, [first, first], "[1]")),
                *(dict(message_ids=[v]) for v in (None, 0, 2**63, True, 1.0, "1")),
            ):
                with self.subTest(args=args):
                    bad = await reader.call_tool("sent_question", args)
                    self.assertTrue(bad.isError)
                    self.assertNotIn("messages", bad.structuredContent or {})
                    self.assertNotIn("Private", str(bad))

    async def test_sent_questions_reject_unverified_envelopes_without_text(self):
        app = build(self.db, "desk", "editor", False, read_sent=True)
        query = dict(message_ids=[2, 1])
        a, b = dict(id=2, text="Private A"), dict(id=1, text="Private B")
        for data in (
            None,
            a,
            dict(messages=None),
            dict(messages=[a, b], key="Private"),
            dict(messages=[a]),
            dict(messages=[b, a]),
            dict(messages=[a, a]),
            dict(messages=[a, b, b]),
            dict(messages=[a, dict(b, id=True)]),
            dict(messages=[a, dict(b, token="Private")]),
            dict(messages=[a, dict(b, text="Private\nline")]),
        ):
            with (
                self.subTest(data=data),
                patch("mailbox_mcp._read_mailbox", return_value=data) as read,
            ):
                bad = await app.call_tool("sent_question", query)
                read.assert_awaited_once()
                self.assertTrue(bad.isError)
                self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("messages", bad.structuredContent)
                self.assertNotIn("Private", str(bad))

    async def test_status_open_questions_page_by_original_after_it_closes(self):
        def send(role, key, recipients, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text="Private")
            return post(db, note, recipients, parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            first = send("editor", "first", ["reviewer"])
            second = send("editor", "second", ["reviewer", "observer"])
            for key in ("answer", "followup"):
                send("reviewer", key, ["editor"], second)
        mailbox(self.db, "ack", "desk", str(second), "--as", "observer")
        app = build(self.db, "desk", "editor", False)

        async def page(**options):
            return await self.read_metadata(
                app, "status", open_questions=True, **options
            )

        mixed = dict(
            id=second, total=2, counts=dict(pending=0, acknowledged=1, answered=1)
        )
        head = await page(limit=1)
        self.assertEqual(head, dict(statuses=[mixed], next_before=second))
        with closing(sqlite3.connect(self.db)) as db, db:
            send("observer", "done", ["editor"], second)
            latest = send("editor", "latest", ["observer"])
        pending = dict(
            id=first, total=1, counts=dict(pending=1, acknowledged=0, answered=0)
        )
        tail = await page(limit=1, before=head["next_before"])
        self.assertEqual(tail, dict(statuses=[pending]))
        self.assertEqual(
            await page(counts=True), dict(statuses=[dict(pending, id=latest), pending])
        )

    async def test_status_open_questions_check_sender_and_selector_over_stdio(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(
                room="desk", role="reviewer", key="ask", text="Draft"
            )
            other = post(db, note, ["editor"])["id"]
            note.role = "editor"
            reply = post(db, note, ["reviewer"], other)["id"]
        async with self.client("editor") as reader:
            request = dict(open_questions=True)
            empty = await reader.call_tool("status", request)
            self.assertEqual(empty.structuredContent, dict(statuses=[]))
            self.assertEqual(json.loads(empty.content[0].text), empty.structuredContent)
            for mid in (other, reply, 999):
                bad = await reader.call_tool("status", dict(request, before=mid))
                self.assertTrue(bad.isError)
                self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
            for conflict in (
                dict(message_id=reply),
                dict(message_ids=[reply]),
                dict(key="ask"),
                dict(keys=["ask"]),
                dict(sent_replies=True),
                dict(own_replies=True),
                dict(details=True),
                dict(limit=0),
                dict(limit=101),
                dict(before=True),
                dict(open_questions="true"),
            ):
                bad = await reader.call_tool("status", dict(request, **conflict))
                self.assertTrue(bad.isError)
                self.assertNotIn("statuses", bad.structuredContent or {})

    async def test_status_open_questions_reject_unverified_pages(self):
        app = build(self.db, "desk", "editor", False)
        args = dict(open_questions=True, limit=2, before=10)
        counts = dict(pending=1, acknowledged=0, answered=0)
        first = dict(id=9, total=1, counts=counts)
        last = dict(first, id=4)
        page = dict(statuses=[first, last], next_before=4)
        for invalid in (
            dict(page, role="private-detail"),
            dict(page, next_before=9),
            dict(page, statuses=[last]),
            dict(statuses=[last, first]),
            dict(statuses=[first, dict(last, total=2)]),
            dict(
                statuses=[first, dict(last, counts=dict(counts, pending=0, answered=1))]
            ),
            dict(statuses=[first, dict(last, recipient="private-detail")]),
        ):
            with patch("mailbox_mcp._read_mailbox", return_value=invalid):
                bad = await app.call_tool("status", args)
                self.assertTrue(bad.isError)
                self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("statuses", bad.structuredContent)
                self.assertNotIn("private-detail", str(bad))

    async def test_status_counts_each_recipient_once_in_one_snapshot(self):
        app = build(self.db, "desk", "editor", False)
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="desk", role="editor", key="q", text="Private")
            first = post(db, note, ["reviewer", "observer"])["id"]
            note.key = "next"
            second = post(db, note, ["reviewer"])["id"]
        pending = dict(pending=1, acknowledged=0, answered=0)
        single = await self.read_metadata(app, "status", message_id=first, counts=True)
        self.assertEqual(
            single, dict(id=first, total=2, counts=dict(pending, pending=2))
        )
        mailbox(self.db, "ack", "desk", str(first), "--as", "observer")
        with closing(sqlite3.connect(self.db)) as db, db:
            note.role = "reviewer"
            for key in ("answer", "followup"):
                note.key = key
                post(db, note, ["editor"], first)
        batch = await self.read_metadata(
            app, "status", message_ids=[second, first], counts=True
        )
        mixed = dict(pending=0, acknowledged=1, answered=1)
        self.assertEqual(
            batch,
            {
                "statuses": [
                    dict(id=second, total=1, counts=pending),
                    dict(id=first, total=2, counts=mixed),
                ]
            },
        )

    async def test_status_counts_batch_limits_and_order_over_stdio(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            ids = []
            for n in range(101):
                note = SimpleNamespace(
                    room="desk", role="editor", key=str(n), text="Private"
                )
                ids.append(post(db, note, ["reviewer"])["id"])
        async with self.client("editor") as reader:
            order = ids[:100][::-1]
            result = await reader.call_tool(
                "status", dict(message_ids=order, counts=True)
            )
            self.assertFalse(result.isError)
            rows = result.structuredContent["statuses"]
            self.assertEqual([row["id"] for row in rows], order)
            self.assertNotIn("reviewer", str(result.model_dump()))
            for invalid in ([], ids, [ids[0], ids[0]], [True], ["1"]):
                bad = await reader.call_tool(
                    "status", dict(message_ids=invalid, counts=True)
                )
                self.assertTrue(bad.isError)
                self.assertNotIn("statuses", bad.structuredContent or {})

    async def test_status_counts_require_sender_for_the_entire_selection(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="desk", role="editor", key="q", text="Private")
            own = post(db, note, ["reviewer"])["id"]
            note.role = "reviewer"
            other = post(db, note, ["observer"])["id"]
        app = build(self.db, "desk", "editor", False)
        basic = await self.read_metadata(app, "status", message_id=other, counts=False)
        self.assertEqual(basic, dict(id=other, recipients={"observer": "pending"}))
        for request in (
            dict(message_id=other),
            dict(message_ids=[own, other]),
            dict(message_ids=[own, 999]),
        ):
            bad = await app.call_tool("status", dict(request, counts=True))
            self.assertTrue(bad.isError)
            self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
            self.assertNotIn("statuses", bad.structuredContent)
        for request in (
            dict(message_id=own, details=True),
            dict(message_ids=[own], own_replies=True),
            dict(sent_replies=True),
        ):
            with self.assertRaises(ToolError):
                await app.call_tool("status", dict(request, counts=True))

    async def test_status_counts_keep_key_misses_and_omit_reply_metadata(self):
        question = SimpleNamespace(room="desk", role="editor", key="ask", text="Review")
        answer = SimpleNamespace(room="desk", role="reviewer", key="secret", text="Yes")
        with closing(sqlite3.connect(self.db)) as db, db:
            mid = post(db, question, ["reviewer"])["id"]
            rid = post(db, answer, ["editor"], mid)["id"]
        before = self.db.read_bytes()
        expected = dict(
            id=rid, total=1, counts=dict(pending=1, acknowledged=0, answered=0)
        )
        async with self.client("reviewer") as reader:
            single = await reader.call_tool("status", dict(key="secret", counts=True))
            self.assertEqual(single.structuredContent, expected)
            self.assertEqual(json.loads(single.content[0].text), expected)
            missing = await reader.call_tool("status", dict(key="ask", counts=True))
            self.assertTrue(missing.isError)
            self.assertEqual(missing.structuredContent, LOOKUP_NOT_FOUND)
            query = dict(keys=["ask", "secret"], counts=True)
            batch = await reader.call_tool("status", query)
            rows = [dict(index=0, code="lookup_not_found"), dict(index=1, **expected)]
            self.assertEqual(batch.structuredContent, dict(statuses=rows))
            self.assertEqual(json.loads(batch.content[0].text), batch.structuredContent)
            for invalid in ("true", 1, None):
                bad = await reader.call_tool("status", dict(query, counts=invalid))
                self.assertTrue(bad.isError)
                self.assertNotIn("statuses", bad.structuredContent or {})
        self.assertEqual(self.db.read_bytes(), before)

    async def test_status_counts_reject_unverified_rows_without_partial_results(self):
        app = build(self.db, "desk", "editor", False)
        first = dict(id=1, recipients={"reviewer": "answered"})
        second = dict(id=2, recipients={"observer": "pending"})
        query = dict(message_ids=[1, 2], counts=True)
        for rows in (
            [second, first],
            [first],
            [first, dict(second, recipients={})],
            [first, dict(second, recipients={"editor": "pending"})],
            [first, dict(second, recipients={"observer": "other"})],
            [first, dict(second, text="private-detail")],
        ):
            with patch("mailbox_mcp._read_mailbox", return_value=dict(statuses=rows)):
                bad = await app.call_tool("status", query)
                self.assertTrue(bad.isError)
                self.assertEqual(bad.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("statuses", bad.structuredContent)
                self.assertNotIn("private-detail", str(bad))

    async def test_status_by_id_reads_one_fresh_snapshot_without_text_or_keys(self):
        def send(key, parent=None):
            role, peer = ("reviewer", "editor") if parent else ("editor", "reviewer")
            note = SimpleNamespace(room="desk", role=role, key=key, text="Private")
            return post(db, note, [peer], parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            first, second = send("q1"), send("q2")
        sender = build(self.db, "desk", "editor", False)
        observer = build(self.db, "desk", "observer", False)
        pending = dict(id=first, recipients={"reviewer": "pending"})
        answered = dict(id=first, recipients={"reviewer": "answered"})
        ids = [second, first]
        with patch("file_drop.subprocess.run", side_effect=AssertionError) as child:
            basic = await self.read_metadata(observer, "status", message_id=first)
            self.assertEqual(basic, pending)
            batch = await self.read_metadata(sender, "status", message_ids=ids)
            self.assertEqual(batch["statuses"], [dict(pending, id=second), pending])
            with closing(sqlite3.connect(self.db)) as db, db:
                answer = send("a1", first)
            basic = await self.read_metadata(observer, "status", message_id=first)
            self.assertEqual(basic, answered)
            detail = await self.read_metadata(
                sender, "status", message_id=first, details=True
            )
            self.assertEqual(detail, dict(answered, reply_ids={"reviewer": [answer]}))
            batch = await self.read_metadata(
                sender, "status", message_ids=ids, details=True
            )
            other = dict(pending, id=second, reply_ids={"reviewer": []})
            self.assertEqual(batch["statuses"], [other, detail])
            child.assert_not_called()

    async def test_status_by_id_rechecks_membership_and_sender_scope(self):
        note = SimpleNamespace(room="desk", role="editor", key="q", text="Private")
        with closing(sqlite3.connect(self.db)) as db, db:
            mid = post(db, note, ["reviewer"])["id"]
        app = build(self.db, "desk", "observer", False)
        request = dict(message_id=mid)
        first = await app.call_tool("status", request)
        self.assertEqual(
            first.structuredContent, dict(id=mid, recipients={"reviewer": "pending"})
        )
        for selection in (dict(request, details=True), dict(message_ids=[mid])):
            with self.assertRaises(ToolError):
                await app.call_tool("status", selection)
        with self.assertRaises(ValueError):
            await app.call_tool(
                "status", dict(request, details=True, room_receipt=True)
            )

        def roster(*roles):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE rooms SET roles=?", (json.dumps(roles),))

        roster("editor", "reviewer")
        with self.assertRaises(ToolError):
            await app.call_tool("status", request)
        roster("editor", "reviewer", "observer")
        self.assertEqual(await app.call_tool("status", request), first)

    async def test_status_by_id_interrupts_work_and_redacts_failed_reads(self):
        app = build(self.db, "desk", "editor", False)
        await self.assert_read_interrupted(app, "status", dict(message_ids=[2, 1]))
        for request in (dict(message_id=1), dict(message_ids=[2, 1], details=True)):
            with (
                patch(
                    "mailbox_mcp.handle",
                    side_effect=sqlite3.OperationalError("Private"),
                ) as read,
                self.assertRaises(ToolError) as caught,
            ):
                await app.call_tool("status", request)
            read.assert_called_once()
            self.assertEqual(
                str(caught.exception),
                "Error executing tool status: Mailbox rejected request. "
                "Check role, address, message and key.",
            )

    async def test_batch_status_is_ordered_and_sender_bound(self):
        # Seed both sides of the 100-ID limit without launching 101 CLI processes.
        def send(key, role="editor", target="reviewer"):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, [target])["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            ids = [send(f"question-{i}") for i in range(101)]
            foreign = send("other", "observer", "editor")
        first, last = ids[0], ids[-1]
        reply = ("reply", "desk", str(first), "--as", "reviewer", "--key", "answer")
        rid = mailbox(self.db, *reply, body="Ready.")["id"]
        retry = mailbox(self.db, *reply, body="Ready.")
        self.assertEqual(retry, dict(id=rid, duplicate=True))

        async def status(**args):
            result = await sender.call_tool("status", args)
            self.assertFalse(result.isError)
            return result.structuredContent

        async with self.client("editor") as sender:
            ordered = [last, first]
            for options in ({}, {"details": True}):
                expected = [await status(message_id=i, **options) for i in ordered]
                batch = await status(message_ids=ordered, **options)
                self.assertEqual(batch, dict(statuses=expected))
                one = await status(message_ids=[first], **options)
                self.assertEqual(one, dict(statuses=expected[1:]))
                if options:
                    self.assertEqual(expected[1]["reply_ids"], {"reviewer": [rid]})
            full = await status(message_ids=ids[:100])
            self.assertEqual([row["id"] for row in full["statuses"]], ids[:100])
            invalid_ids = ([], [first, first], ids, first, f"[{first}]")
            invalid_elements = (0, 2**63, True, float(first), str(first))
            for invalid in (
                {},
                dict(message_id=first, message_ids=[last]),
                dict(message_ids=[foreign]),
                dict(message_ids=[first, foreign, last]),
                dict(message_ids=[first, foreign, last], details=True),
                dict(message_ids=[foreign], role="observer"),
                *(dict(message_ids=value) for value in invalid_ids),
                *(dict(message_ids=[value]) for value in invalid_elements),
            ):
                with self.subTest(args=invalid):
                    bad = await sender.call_tool("status", invalid)
                    self.assertTrue(bad.isError)
                    self.assertIsNone(bad.structuredContent)

    async def test_own_reply_batch_is_read_only_ordered_and_all_or_nothing(self):
        with closing(sqlite3.connect(self.db)) as db, db:

            def send(n, targets):
                note = SimpleNamespace(
                    room="desk", role="editor", key=str(n), text="Private"
                )
                return post(db, note, targets)["id"]

            ids = [send(n, ["reviewer", "observer"]) for n in range(101)]
            foreign = send("other", ["observer"])
        mailbox(
            self.db,
            "reply",
            "desk",
            str(ids[0]),
            "--as",
            "observer",
            "--key",
            "unrelated",
            body="Other answer",
        )
        rid = mailbox(
            self.db,
            "reply",
            "desk",
            str(ids[0]),
            "--as",
            "reviewer",
            "--key",
            "my-answer",
            body="My answer",
        )["id"]
        mailbox(self.db, "ack", "desk", str(rid), "--as", "editor")
        before = self.db.read_bytes()
        async with self.client("reviewer") as reader:

            async def status(selection):
                return await reader.call_tool(
                    "status", dict(message_ids=selection, own_replies=True)
                )

            order = ids[:100][::-1]
            result = await status(order)
            self.assertFalse(result.isError)
            rows = result.structuredContent["statuses"]
            self.assertEqual([row["id"] for row in rows], order)
            self.assertEqual(
                rows[-1],
                dict(
                    id=ids[0],
                    recipients=dict(reviewer="answered"),
                    reply_ids=dict(reviewer=[rid]),
                ),
            )
            self.assertTrue(
                all(row["reply_ids"] == {"reviewer": []} for row in rows[:-1])
            )
            self.assertNotIn("observer", str(result.model_dump()))
            single = await status([ids[0]])
            self.assertEqual(single.structuredContent, dict(statuses=[rows[-1]]))
            for invalid in (
                [],
                ids,
                [ids[0], ids[0]],
                [ids[0], foreign],
                [ids[0], 9999],
                [0],
                [True],
                ["1"],
            ):
                with self.subTest(ids=invalid):
                    bad = await status(invalid)
                    self.assertTrue(bad.isError)
                    self.assertNotIn("statuses", bad.structuredContent or {})
                    self.assertNotIn("my-answer", str(bad))
        self.assertEqual(before, self.db.read_bytes())

    async def test_own_reply_batch_rejects_partial_or_misattributed_rows(self):
        app = build(self.db, "desk", "reviewer", False)
        first = dict(
            id=2, recipients=dict(reviewer="answered"), reply_ids=dict(reviewer=[5])
        )
        second = dict(first, id=1, reply_ids=dict(reviewer=[4]))
        args = dict(message_ids=[2, 1], own_replies=True)
        for data in (
            first,
            dict(statuses=None),
            dict(statuses=[first]),
            dict(statuses=[second, first]),
            dict(statuses=[first, second], private="unrelated"),
            dict(statuses=[first, dict(second, reply_ids={"reviewer": [5]})]),
            dict(statuses=[first, dict(second, recipients={"observer": "answered"})]),
            dict(statuses=[first, dict(second, reply_ids={"reviewer": [2]})]),
        ):
            with (
                self.subTest(data=data),
                patch("mailbox_mcp._read_mailbox", return_value=data) as command,
            ):
                result = await app.call_tool("status", args)
                command.assert_awaited_once_with(
                    self.db,
                    "desk",
                    "reviewer",
                    "statuses",
                    id=None,
                    ids=[2, 1],
                    own_replies=True,
                    details=False,
                )
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("statuses", result.structuredContent)
                self.assertNotIn("unrelated", str(result))

    async def test_inbox_pages_follow_new_mail_in_fresh_snapshots(self):
        def send(role, key, targets, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, targets, parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            first = send("editor", "First", ["observer", "reviewer"])
            reply = send("reviewer", "Done", ["editor"], first)
            send("editor", "Hidden", ["observer"])
            follow = send("editor", "Follow", ["reviewer"], reply)
        app = build(self.db, "desk", "reviewer", False)

        async def page(**query):
            before = self.db.read_bytes()
            with patch("mailbox_mcp.read_snapshot", wraps=read_snapshot) as snapshot:
                result = await app.call_tool("inbox", query)
                snapshot.assert_called_once_with(self.db)
            self.assertEqual(before, self.db.read_bytes())
            self.assertFalse(result.isError)
            self.assertNotIn("Hidden", str(result))
            return result.structuredContent

        with patch("file_drop.subprocess.run", side_effect=AssertionError) as child:
            start = await page(limit=1)
            self.assertEqual(start["next_after"], first)
            self.assertEqual(start["messages"][0]["to"], ["observer", "reviewer"])
            with closing(sqlite3.connect(self.db)) as db, db:
                last = send("observer", "New", ["reviewer"])
                send("observer", "HiddenTail", ["editor"])
            tail = await page(after=start["next_after"], limit=2)
            self.assertEqual([r["id"] for r in tail["messages"]], [follow, last])
            self.assertEqual(tail["messages"][0]["reply_to"], reply)
            self.assertNotIn("next_after", tail)
            self.assertEqual((await page(after=last))["messages"], [])
            self.assertEqual(
                (await page())["messages"], start["messages"] + tail["messages"]
            )
            child.assert_not_called()

    async def test_inbox_pages_preserve_unbounded_reads_and_cancel_inflight_queries(
        self,
    ):
        with closing(sqlite3.connect(self.db)) as db, db:
            for mid in range(1, 102):
                note = SimpleNamespace(
                    room="desk", role="editor", key=str(mid), text="Ready?"
                )
                post(db, note, ["reviewer"])
        app = build(self.db, "desk", "reviewer", False)
        await self.assert_read_interrupted(app, "inbox", {})
        result = await app.call_tool("inbox", {})
        self.assertEqual(
            [r["id"] for r in result.structuredContent["messages"]], list(range(1, 102))
        )
        self.assertNotIn("next_after", result.structuredContent)

    async def test_inbox_pages_reject_invalid_rows_and_cursors_before_returning_text(
        self,
    ):
        app = build(self.db, "desk", "reviewer", False)
        row = dict(
            id=2, source="editor", to=["reviewer"], text="Private", reply_to=None
        )
        last = dict(row, id=4, reply_to=3)
        page = dict(room="desk", messages=[row, last])
        for bad in (
            dict(page, room="other"),
            dict(page, token="secret"),
            dict(page, next_after=True),
            dict(page, next_after=3),
            dict(page, messages=[row], next_after=2),
            dict(page, messages=[last, row]),
            dict(page, messages=[row, last, last]),
            *(
                dict(page, messages=[row, dict(last, **change)])
                for change in (
                    dict(id=2),
                    dict(reply_to=True),
                    dict(reply_to=4),
                    dict(source="outsider"),
                    dict(to=["observer"]),
                    dict(to=["reviewer", "observer"]),
                    dict(text=b"Private"),
                    dict(text=" "),
                    dict(token="secret"),
                )
            ),
        ):
            with self.subTest(page=bad), patch("mailbox_mcp.handle", return_value=bad):
                failure = await app.call_tool("inbox", dict(after=1, limit=2))
                self.assertTrue(failure.isError)
                self.assertEqual(
                    failure.structuredContent["code"], "lookup_unavailable"
                )
                self.assertNotIn("Private", str(failure))
        with patch("mailbox_mcp.handle", return_value=dict(page, next_after=4)):
            self.assertTrue((await app.call_tool("inbox", {})).isError)

    async def test_exact_inbox_uses_one_fresh_snapshot_per_call(self):
        def send(role, target, key, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, [target], parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            first = send("editor", "reviewer", "First")
            second = send("editor", "reviewer", "Second")
        app = build(self.db, "desk", "reviewer", False)

        async def read(client, only, expected, **filters):
            before = self.db.read_bytes()
            with patch("mailbox_mcp.read_snapshot", wraps=read_snapshot) as snapshot:
                result = await client.call_tool("inbox", dict(only=only, **filters))
                snapshot.assert_called_once_with(self.db)
            self.assertEqual(self.db.read_bytes(), before)
            self.assertFalse(result.isError)
            page = result.structuredContent
            self.assertEqual([row["id"] for row in page["messages"]], expected)
            return page

        with patch("file_drop.subprocess.run", side_effect=AssertionError) as child:
            await read(app, first, [first])
            await read(app, [second, first], [second, first])
            page = await read(app, first, [first], unanswered=True)
            self.assertEqual(page["answered_ids"], [])
            with closing(sqlite3.connect(self.db)) as db, db:
                reply = send("reviewer", "editor", "Done", first)
            page = await read(app, [second, first], [second], unanswered=True)
            self.assertEqual(page["answered_ids"], [first])
            await read(app, first, [first])
            editor = build(self.db, "desk", "editor", False)
            page = await read(editor, [reply], [reply], pending_replies=True)
            self.assertEqual(page["handled_ids"], [])
            child.assert_not_called()

    async def test_exact_inbox_preserves_rejection_without_leaking_read_errors(self):
        app = build(self.db, "desk", "reviewer", False)
        for failure in (OSError, sqlite3.OperationalError, TimeoutError, ValueError):
            for query in ({}, dict(limit=3), dict(only=[2, 1]), dict(replies_to=1)):
                with (
                    self.subTest(query=query, failure=failure),
                    patch("mailbox_mcp.handle", side_effect=failure("Private")) as read,
                    self.assertRaises(ToolError) as caught,
                ):
                    await app.call_tool("inbox", query)
                read.assert_called_once()
                self.assertEqual(
                    str(caught.exception),
                    "Error executing tool inbox: Mailbox rejected request. "
                    "Check role, address, message and key.",
                )

    async def test_parent_inbox_reads_one_fresh_snapshot_per_page(self):
        def send(source, target, key, parent=None):
            note = SimpleNamespace(room="desk", role=source, key=key, text=key)
            return post(db, note, [target], parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            question = send("editor", "reviewer", "-重试")
            first = send("reviewer", "editor", "first", question)
            send("reviewer", "editor", "unrelated")
            second = send("reviewer", "editor", "second", question)
        app = build(self.db, "desk", "editor", False)

        async def read(expected, **options):
            with patch("mailbox_mcp.read_snapshot", wraps=read_snapshot) as snapshot:
                result = await app.call_tool("inbox", options)
                snapshot.assert_called_once_with(self.db)
            self.assertFalse(result.isError)
            page = result.structuredContent
            self.assertEqual([row["id"] for row in page["messages"]], expected)
            return page

        with patch("file_drop.subprocess.run", side_effect=AssertionError) as child:
            filters = dict(replies_from="reviewer", pending_replies=True, limit=1)
            start = await read([first], replies_to=question, **filters)
            self.assertEqual(start["next_after"], first)
            with closing(sqlite3.connect(self.db)) as db, db:
                send("editor", "reviewer", "follow", second)
                newest = send("reviewer", "editor", "updated", question)
            before = self.db.read_bytes()
            tail = await read(
                [newest],
                replies_to_key="-重试",
                after=start["next_after"],
                **filters,
            )
            self.assertNotIn("next_after", tail)
            await read([first, second, newest], replies_to=question)
            self.assertEqual(before, self.db.read_bytes())
            child.assert_not_called()

    async def test_parent_inbox_withholds_valid_prefix_on_corrupt_reply(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            note = SimpleNamespace(room="desk", role="editor", key="q", text="Ready?")
            parent = post(db, note, ["reviewer"])["id"]
            for key in ("first", "last"):
                answer = SimpleNamespace(
                    room="desk", role="reviewer", key=key, text="Private"
                )
                last = post(db, answer, ["editor"], parent)["id"]
            # A direct reply must address only the sender of the original.
            db.execute(
                "INSERT INTO deliveries(message,role) VALUES (?, 'observer')", (last,)
            )
        app = build(self.db, "desk", "editor", False)
        for query in (dict(replies_to=parent), dict(replies_to_key="q")):
            with self.subTest(query=query):
                result = await app.call_tool("inbox", query)
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("Private", str(result))

    async def test_unanswered_rechecks_selected_questions_after_reconnect(self):
        def send(author, text, targets, parent=None):
            note = SimpleNamespace(
                room="desk", role=author, key=text.replace(" ", "-"), text=text
            )
            return post(db, note, targets, parent)["id"]

        peers = ["reviewer", "observer"]
        with closing(sqlite3.connect(self.db)) as db, db:
            first = send("editor", "First", peers)
            second = send("editor", "Already handled", peers)
            last = send("editor", "Last", peers)
        async with self.client("reviewer") as reader:
            snapshot = await reader.call_tool("resume", {})
            ids = [r["id"] for r in snapshot.structuredContent["incoming"]]
            self.assertEqual(ids, [first, second, last])

        with closing(sqlite3.connect(self.db)) as db, db:
            send("observer", "Other role", ["editor"], first)
            send("reviewer", "Done", ["editor"], second)
            send("editor", "Later", peers)
            foreign = send("editor", "Private", ["observer"])
            question = send("reviewer", "Mine", ["editor"])
            reply = send("editor", "Reply", ["reviewer"], question)
        mailbox(self.db, "ack", "desk", str(last), "--as", "reviewer")
        before = self.db.read_bytes()
        async with self.client("reviewer") as returning:
            tools = {
                t.name: t.inputSchema for t in (await returning.list_tools()).tools
            }
            self.assertIs(tools["inbox"]["properties"]["unanswered"]["default"], False)
            read = returning.call_tool
            args = dict(only=ids[::-1], unanswered=True)
            selected = await read("inbox", args)
            self.assertFalse(selected.isError)
            page = selected.structuredContent
            self.assertEqual(page["answered_ids"], [second])
            self.assertEqual([m["id"] for m in page["messages"]], [last, first])
            self.assertNotIn("Already handled", str(selected))
            single = await read("inbox", dict(only=last, unanswered=True))
            self.assertEqual(
                single.structuredContent,
                dict(page, messages=page["messages"][:1], answered_ids=[]),
            )
            skipped = await read("inbox", dict(only=second, unanswered=True))
            self.assertEqual(skipped.structuredContent, dict(page, messages=[]))
            exact = await read("inbox", dict(only=second))
            self.assertNotIn("answered_ids", exact.structuredContent)
            self.assertEqual(exact.structuredContent["messages"][0]["id"], second)
            for invalid in (
                {},
                dict(only=None),
                dict(only=[first, first]),
                dict(only=[last, foreign]),
                dict(only=[first, reply]),
                dict(only=ids, after=1),
                dict(only=ids, limit=2),
                dict(only=ids, replies_to=question),
                dict(only=ids, replies_to_key="Mine"),
                dict(only=ids, unanswered="true"),
                dict(only=ids, unanswered=1),
                dict(only=ids, unanswered=None),
            ):
                with self.subTest(args=invalid):
                    bad = await read("inbox", {"unanswered": True, **invalid})
                    self.assertTrue(bad.isError)
                    self.assertNotIn("messages", bad.structuredContent or {})
                    self.assertNotIn("Already handled", str(bad))
        self.assertEqual(self.db.read_bytes(), before)

    async def test_unanswered_requires_a_complete_ordered_split_from_one_read(self):
        app = build(self.db, "desk", "editor", False)
        args = dict(only=[4, 2, 3, 1], unanswered=True)
        note = dict(
            id=4, source="reviewer", to=["editor"], text="Private", reply_to=None
        )
        other = dict(note, id=3)
        page = dict(room="desk", messages=[note, other], answered_ids=[2, 1])
        with patch("mailbox_mcp.handle", return_value=page.copy()) as command:
            result = await app.call_tool("inbox", args)
            command.assert_called_once()
            query = command.call_args.args[1]
            self.assertEqual(
                (query.action, query.room, query.role, query.ids),
                ("inbox", "desk", "editor", args["only"]),
            )
            self.assertTrue(query.unanswered)
            self.assertFalse(query.pending_replies)
            self.assertEqual(
                result.structuredContent, dict(page, role="editor", access="read")
            )
        for bad in (
            dict(room="desk", messages=[note, other]),
            dict(page, room="another"),
            dict(page, next_after=3),
            dict(page, role="observer"),
            dict(page, messages=[other, note]),
            dict(page, messages=[note, note]),
            *(
                dict(page, answered_ids=ids)
                for ids in ([2], [2, 4], [1, 2], [2, 2], [2, True], [2, 9])
            ),
            *(
                dict(page, messages=[dict(note, **fields), other])
                for fields in (
                    dict(id=4.0),
                    dict(reply_to=1),
                    dict(key="Private"),
                    dict(text=3),
                    dict(to=["observer"]),
                    dict(to=["editor", "editor"]),
                    dict(to=["editor", "guest"]),
                    dict(source="editor"),
                    dict(source="guest"),
                )
            ),
        ):
            with self.subTest(data=bad), patch("mailbox_mcp.handle", return_value=bad):
                failure = await app.call_tool("inbox", args)
                self.assertTrue(failure.isError)
                self.assertEqual(
                    failure.structuredContent["code"], "lookup_unavailable"
                )
                self.assertNotIn("Private", str(failure))

    async def test_pending_replies_rechecks_saved_reply_ids_after_reconnect(self):
        def send(role, target, key, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, [target], parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            question = send("editor", "reviewer", "review")
            first = send("reviewer", "editor", "first", question)
            seen = send("reviewer", "editor", "private-seen", question)
            done = send("reviewer", "editor", "private-done", question)
            earlier = send("reviewer", "editor", "another", question)
            followup = send("editor", "reviewer", "followup", earlier)
            nested = send("reviewer", "editor", "nested", followup)
        async with self.client("editor") as reader:
            snapshot = await reader.call_tool("resume", {})
            ids = [r["id"] for r in snapshot.structuredContent["replies"]]
            self.assertEqual(ids, [nested, done, seen, first])

        mailbox(self.db, "ack", "desk", str(seen), "--as", "editor")
        with closing(sqlite3.connect(self.db)) as db, db:
            send("editor", "reviewer", "answer", done)
            send("reviewer", "editor", "later", question)
            original = send("observer", "editor", "original")
        before = self.db.read_bytes()
        async with self.client("editor") as returning:
            tools = {
                t.name: t.inputSchema for t in (await returning.list_tools()).tools
            }
            flag = tools["inbox"]["properties"]["pending_replies"]
            self.assertEqual(flag["type"], "boolean")
            self.assertIs(flag["default"], False)
            read = returning.call_tool
            args = dict(only=ids, pending_replies=True)
            selected = await read("inbox", args)
            self.assertFalse(selected.isError)
            history = (await read("inbox", dict(only=ids))).structuredContent
            one, _, _, last = history["messages"]
            self.assertNotIn("handled_ids", history)
            self.assertEqual(
                selected.structuredContent,
                dict(history, messages=[one, last], handled_ids=[done, seen]),
            )
            self.assertNotIn("private-", str(selected))
            single = await read("inbox", dict(args, only=seen))
            self.assertEqual(
                single.structuredContent, dict(history, messages=[], handled_ids=[seen])
            )
            for invalid in (
                dict(only=None),
                dict(only=[first, first]),
                dict(only=[first, original]),
                dict(only=[first, followup]),
                dict(unanswered=True),
                dict(after=1),
                dict(limit=1),
                dict(replies_to=question),
                dict(replies_to_key="review"),
                dict(replies_from="reviewer"),
                dict(wait=1),
                *(dict(pending_replies=v) for v in ("true", 1, None)),
            ):
                with self.subTest(invalid=invalid):
                    bad = await read("inbox", dict(args, **invalid))
                    self.assertTrue(bad.isError)
                    self.assertNotIn("messages", bad.structuredContent or {})
                    self.assertNotIn("private-", str(bad))
        self.assertEqual(self.db.read_bytes(), before)

    async def test_pending_replies_page_by_parent_id_or_key(self):
        from link import LOOKUP_UNAVAILABLE, REPLY_TIMEOUT

        def send(role, key, targets, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, targets, parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            question = send("editor", "-review", ["reviewer", "observer"])
            seen = send("reviewer", "private-seen", ["editor"], question)
            first = send("observer", "first", ["editor"], question)
            done = send("reviewer", "private-done", ["editor"], question)
            send("editor", "followup", ["reviewer"], done)
            last = send("observer", "last", ["editor"], question)
            send("reviewer", "private-other", ["editor"])
        mailbox(self.db, "ack", "desk", str(seen), "--as", "editor")
        before = self.db.read_bytes()
        async with self.client("editor") as reader:
            by_id = dict(replies_to=question, pending_replies=True, limit=1)
            by_key = dict(replies_to_key="-review", pending_replies=True, limit=1)
            page = await reader.call_tool("inbox", by_id)
            self.assertFalse(page.isError)
            self.assertEqual(page.structuredContent["next_after"], first)
            tail = await reader.call_tool("inbox", dict(by_key, after=first, wait=5))
            self.assertFalse(tail.isError)
            self.assertNotIn("next_after", tail.structuredContent)
            for result, mid in ((page, first), (tail, last)):
                self.assertNotIn("handled_ids", result.structuredContent)
                self.assertNotIn("private-", str(result))
                self.assertEqual(
                    [row["id"] for row in result.structuredContent["messages"]], [mid]
                )
            handled = dict(by_key, replies_from="reviewer")
            empty = await reader.call_tool("inbox", handled)
            self.assertEqual(empty.structuredContent["messages"], [])
            for args, expected in (
                (dict(handled, wait=1), REPLY_TIMEOUT),
                (dict(by_id, replies_to=first), LOOKUP_UNAVAILABLE),
                (dict(by_key, replies_to_key="private-seen"), LOOKUP_NOT_FOUND),
            ):
                with self.subTest(args=args):
                    result = await reader.call_tool("inbox", args)
                    self.assertTrue(result.isError)
                    self.assertEqual(result.structuredContent, expected)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_parent_inbox_rejects_a_different_parent_and_saved_id_results(self):
        app = build(self.db, "desk", "editor", False)
        row = dict(id=3, source="reviewer", to=["editor"], text="Private", reply_to=1)
        page = dict(room="desk", messages=[row])
        for bad in (
            dict(page, handled_ids=[]),
            dict(page, messages=[dict(row, reply_to=2)]),
        ):
            for pending in (False, True):
                with (
                    self.subTest(page=bad, pending=pending),
                    patch("mailbox_mcp.handle", return_value=bad.copy()),
                ):
                    result = await app.call_tool(
                        "inbox", dict(replies_to=1, pending_replies=pending)
                    )
                    self.assertTrue(result.isError)
                    self.assertEqual(
                        result.structuredContent["code"], "lookup_unavailable"
                    )
                    self.assertNotIn("Private", str(result))

    async def test_pending_replies_rejects_stale_or_wider_results(self):
        app = build(self.db, "desk", "editor", False)
        args = dict(only=[7, 4, 3, 2], pending_replies=True)
        row = dict(id=7, source="reviewer", to=["editor"], text="Private", reply_to=5)
        other = dict(row, id=3, reply_to=1)
        page = dict(room="desk", messages=[row, other], handled_ids=[4, 2])
        with patch("mailbox_mcp.handle", return_value=page.copy()) as command:
            result = await app.call_tool("inbox", args)
            command.assert_called_once()
            query = command.call_args.args[1]
            self.assertEqual(
                (query.action, query.room, query.role, query.ids),
                ("inbox", "desk", "editor", args["only"]),
            )
            self.assertTrue(query.pending_replies)
            self.assertFalse(query.unanswered)
            self.assertFalse(result.isError)
        for bad in (
            ValueError("Private"),
            dict(room="desk", messages=[row, other]),
            dict(page, answered_ids=[]),
            dict(page, messages=[other, row]),
            *(
                dict(page, handled_ids=v)
                for v in ([4], [2, 4], [4, 4], [4, 3], [4, 2.0])
            ),
            *(
                dict(page, messages=[dict(row, reply_to=v), other])
                for v in (None, True, 0, 2, 7)
            ),
            dict(page, messages=[dict(row, to=["editor", "observer"]), other]),
        ):
            with self.subTest(data=bad), patch("mailbox_mcp.handle") as command:
                command.side_effect = [bad]
                failure = await app.call_tool("inbox", args)
                self.assertTrue(failure.isError)
                self.assertEqual(
                    failure.structuredContent["code"], "lookup_unavailable"
                )
                self.assertNotIn("Private", str(failure))

    async def test_replies_by_key_reject_invalid_pages_without_echoing_content(self):
        app = build(self.db, "desk", "editor", False)
        note = dict(id=3, source="reviewer", to=["editor"], text="Private", reply_to=1)
        page = dict(room="desk", messages=[note])
        for invalid in (
            dict(page, room="another"),
            dict(page, next_after=3),
            dict(page, messages=[note, note]),
            dict(page, messages=[note, dict(note, id=4, reply_to=2)]),
            dict(page, messages=[dict(note, reply_to=None)]),
            dict(page, messages=[dict(note, to=["observer"])]),
            dict(page, messages=[dict(note, source="outsider")]),
            dict(page, messages=[dict(note, reply_to=True)]),
            dict(page, messages=[dict(note, token="Private")]),
        ):
            with (
                self.subTest(page=invalid),
                patch("mailbox_mcp.handle", return_value=invalid),
            ):
                result = await app.call_tool("inbox", {"replies_to_key": "saved"})
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("Private", str(result))

    async def test_inbox_by_key_distinguishes_no_answers_missing_and_unavailable(self):
        for role, key in (("editor", "null"), ("reviewer", "foreign")):
            mailbox(
                self.db,
                "send",
                "desk",
                "--from",
                role,
                "--to",
                "observer",
                "--key",
                key,
                body="Private question",
            )
        before = self.db.read_bytes()
        async with self.client("editor") as reader:
            args = dict(replies_to_key="null")
            empty = await reader.call_tool("inbox", args)
            self.assertFalse(empty.isError)
            self.assertEqual(empty.structuredContent["messages"], [])
            miss = await reader.call_tool("inbox", dict(replies_to_key="foreign"))
            self.assertTrue(miss.isError)
            self.assertEqual(miss.structuredContent, LOOKUP_NOT_FOUND)
            for invalid in (None, True, 1, "", "bad key", "file:1", "a2a:1", "poppy:1"):
                bad = await reader.call_tool("inbox", dict(replies_to_key=invalid))
                self.assertTrue(bad.isError)
                self.assertIsNone(bad.structuredContent)
            parked = self.db.rename(self.db.with_suffix(".offline"))
            try:
                failed = await reader.call_tool("inbox", args)
                self.assertTrue(failed.isError)
                self.assertEqual(failed.structuredContent["code"], "lookup_unavailable")
                self.assertFalse(self.db.exists())
            finally:
                parked.replace(self.db)
            for result in (empty, miss, failed):
                for value in ("Private question", "foreign", self.db.name):
                    self.assertNotIn(value, str(result.content))
        self.assertEqual(self.db.read_bytes(), before)

    async def test_replies_from_scopes_the_page_cursor_and_wait(self):
        from link import LOOKUP_UNAVAILABLE, REPLY_TIMEOUT

        def send(role, key, targets, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, targets, parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            question = send("editor", "-review", ["reviewer", "observer"])
            send("reviewer", "Started", ["editor"], question)
            first = send("observer", "Checking", ["editor"], question)
            send("reviewer", "Progress", ["editor"], question)
            last = send("observer", "Ready", ["editor"], question)
            send("reviewer", "Update", ["editor"], question)
            single = send("editor", "single", ["reviewer"])
            foreign = send("reviewer", "other", ["observer"])
        mailbox(self.db, "ack", "desk", str(first), "--as", "editor")
        before = self.db.read_bytes()
        async with self.client("editor") as sender:
            by_id = dict(replies_to=question, replies_from="observer", limit=1)
            by_key = dict(replies_to_key="-review", replies_from="observer", limit=1)
            page = await sender.call_tool("inbox", by_id)
            self.assertFalse(page.isError)
            self.assertEqual(page.structuredContent["next_after"], first)
            self.assertEqual(
                [r["id"] for r in page.structuredContent["messages"]], [first]
            )
            tail = await sender.call_tool("inbox", dict(by_key, after=first, wait=10))
            self.assertFalse(tail.isError)
            self.assertNotIn("next_after", tail.structuredContent)
            self.assertEqual(
                [r["id"] for r in tail.structuredContent["messages"]], [last]
            )
            empty = await sender.call_tool("inbox", dict(by_id, after=last))
            self.assertEqual(empty.structuredContent["messages"], [])
            for args, expected in (
                (dict(by_id, after=last, wait=1), REPLY_TIMEOUT),
                (dict(by_id, replies_to=single), LOOKUP_UNAVAILABLE),
                (dict(by_key, replies_to_key="single", wait=1), LOOKUP_UNAVAILABLE),
                (dict(by_id, replies_to=foreign), LOOKUP_UNAVAILABLE),
                (dict(by_key, replies_to_key="missing"), LOOKUP_NOT_FOUND),
            ):
                with self.subTest(args=args):
                    result = await sender.call_tool("inbox", args)
                    self.assertTrue(result.isError)
                    self.assertEqual(result.structuredContent, expected)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_replies_from_requires_one_role_and_one_parent(self):
        async with self.client("editor") as reader:
            schema = next(
                t.inputSchema
                for t in (await reader.list_tools()).tools
                if t.name == "inbox"
            )
            self.assertNotIn("replies_from", schema.get("required", []))
            spec = schema["properties"]["replies_from"]
            self.assertEqual(spec["type"], "string")
            self.assertEqual((spec["minLength"], spec["maxLength"]), (1, 64))
            for args in (
                *(
                    dict(replies_to=1, replies_from=v)
                    for v in (None, False, 1, [], "", " ", "x" * 65)
                ),
                dict(replies_from="reviewer"),
                dict(replies_from="reviewer", only=1),
                dict(replies_from="reviewer", replies_to=1, replies_to_key="saved"),
            ):
                with self.subTest(args=args):
                    result = await reader.call_tool("inbox", args)
                    self.assertTrue(result.isError)
                    self.assertIsNone(result.structuredContent)

    async def test_replies_from_rejects_another_members_body(self):
        app = build(self.db, "desk", "editor", False)
        note = dict(id=3, source="reviewer", to=["editor"], text="Private", reply_to=1)
        args = dict(replies_to=1, replies_from="observer")
        for child, options in (
            ("mailbox_mcp.handle", args),
            ("mailbox_mcp._wait_for_page", dict(args, wait=1)),
        ):
            page = dict(room="desk", messages=[note])
            with self.subTest(child=child), patch(child, return_value=page) as command:
                result = await app.call_tool("inbox", options)
                command.assert_called_once()
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["code"], "lookup_unavailable")
                self.assertNotIn("Private", str(result))

    async def test_wait_allows_status_before_a_follow_up_on_the_same_session(self):
        def send(db, role, target, key, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, [target], parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            question = send(db, "editor", "reviewer", "-review")
            prior = send(db, "reviewer", "editor", "Started", question)
            note = send(db, "observer", "editor", "Unrelated")

        async with self.client("editor") as sender:
            query = dict(replies_to_key="-review", after=prior, limit=1)
            empty = await sender.call_tool("inbox", query)
            self.assertEqual(empty.structuredContent["messages"], [])

            # Only publish after the server answers a second request. A blocking
            # inbox would have to time out before the writer could proceed.
            async def finish_review():
                state = await sender.call_tool(
                    "status", dict(message_id=question, details=True)
                )
                self.assertEqual(
                    state.structuredContent["reply_ids"], {"reviewer": [prior]}
                )
                with closing(sqlite3.connect(self.db)) as db, db:
                    done = send(db, "reviewer", "editor", "Done", question)
                    detail = send(db, "reviewer", "editor", "Detail", question)
                return done, detail

            first, (done, detail) = await asyncio.gather(
                sender.call_tool("inbox", dict(query, wait=10)), finish_review()
            )
            self.assertFalse(first.isError)
            page = first.structuredContent
            self.assertEqual(page["next_after"], done)
            self.assertEqual([r["id"] for r in page["messages"]], [done])
            self.assertNotIn("Unrelated", str(first))
            tail = await sender.call_tool(
                "inbox", dict(replies_to=question, after=done, limit=1, wait=240)
            )
            self.assertFalse(tail.isError)
            self.assertNotIn("next_after", tail.structuredContent)
            [answer] = tail.structuredContent["messages"]
            self.assertEqual((answer["id"], answer["reply_to"]), (detail, question))
        for mid in (note, done, detail):
            receipt = mailbox(self.db, "status", "desk", str(mid))
            self.assertEqual(receipt["recipients"], {"editor": "pending"})

    async def test_wait_distinguishes_timeout_missing_key_and_unavailable_mailbox(self):
        from link import LOOKUP_UNAVAILABLE, REPLY_TIMEOUT

        for author, key in (("editor", "review"), ("observer", "foreign")):
            mailbox(
                self.db,
                "send",
                "desk",
                "--from",
                author,
                "--to",
                "reviewer",
                "--key",
                key,
                body="Private question",
            )
        before = self.db.read_bytes()
        async with self.client("editor", "--reply-only") as reader:

            async def check(expected, **args):
                result = await reader.call_tool("inbox", dict(wait=1, **args))
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent, expected)
                for private in ("Private question", "foreign", str(self.db)):
                    self.assertNotIn(private, str(result.content))

            await check(REPLY_TIMEOUT, replies_to_key="review")
            await check(LOOKUP_NOT_FOUND, replies_to_key="foreign")
            await check(LOOKUP_UNAVAILABLE, replies_to=2)
            parked = self.db.rename(self.db.with_suffix(".offline"))
            try:
                await check(LOOKUP_UNAVAILABLE, replies_to_key="review")
                self.assertFalse(self.db.exists())
            finally:
                parked.replace(self.db)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_wait_requires_one_parent_and_strict_bounded_seconds(self):
        async with self.client("editor", "--write") as reader:
            schema = next(
                t.inputSchema
                for t in (await reader.list_tools()).tools
                if t.name == "inbox"
            )
            self.assertNotIn("wait", schema.get("required", []))
            spec = schema["properties"]["wait"]
            self.assertEqual(spec["type"], "integer")
            self.assertEqual((spec["minimum"], spec["maximum"]), (1, 240))
            for args in (
                *(
                    dict(replies_to=1, wait=v)
                    for v in (None, True, 1.0, "1", 0, -1, 241)
                ),
                dict(wait=1),
                dict(wait=1, only=1),
                dict(wait=1, only=[1], unanswered=True),
                dict(wait=1, replies_to=1, unanswered=True),
                dict(wait=1, replies_to=1, replies_to_key="review"),
                dict(wait=1, replies_to_key="review", only=1),
            ):
                with self.subTest(args=args):
                    result = await reader.call_tool("inbox", args)
                    self.assertTrue(result.isError)
                    self.assertIsNone(result.structuredContent)

    async def test_wait_rejects_partial_diagnostics_and_unrelated_pages(self):
        from link import LOOKUP_UNAVAILABLE, REPLY_TIMEOUT

        app = build(self.db, "desk", "editor", False)
        args = dict(replies_to=1, wait=30)
        timeout = json.dumps(REPLY_TIMEOUT).encode()
        missing = json.dumps(LOOKUP_NOT_FOUND).encode()
        other = dict(id=3, reply_to=2, source="reviewer", to=["editor"], text="Private")
        for code, out, err, expected in (
            (1, b"", timeout + b"\r\n", REPLY_TIMEOUT),
            (1, b"Private", timeout + b"\n", LOOKUP_UNAVAILABLE),
            (1, b"", timeout + b"\nPrivate", LOOKUP_UNAVAILABLE),
            (2, b"", timeout + b"\n", LOOKUP_UNAVAILABLE),
            (1, b"", missing + b"\n", LOOKUP_UNAVAILABLE),
            (0, b"Private", b"", LOOKUP_UNAVAILABLE),
            (0, b'{"room":"desk","messages":[]}', b"", LOOKUP_UNAVAILABLE),
            (
                0,
                json.dumps(dict(room="desk", messages=[other])).encode(),
                b"",
                LOOKUP_UNAVAILABLE,
            ),
        ):
            child = SimpleNamespace(
                returncode=code, communicate=AsyncMock(return_value=(out, err))
            )
            with (
                self.subTest(code=code, stdout=out, stderr=err),
                patch("asyncio.create_subprocess_exec", return_value=child),
            ):
                result = await app.call_tool("inbox", args)
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent, expected)
                self.assertNotIn("Private", str(result.content))

    async def test_cancelling_a_wait_reaps_its_reader(self):
        mailbox(
            self.db,
            "send",
            "desk",
            "--from",
            "editor",
            "--to",
            "reviewer",
            "--key",
            "review",
            body="Ready?",
        )
        app = build(self.db, "desk", "editor", False)
        launch = asyncio.create_subprocess_exec
        started = asyncio.get_running_loop().create_future()

        async def capture(*args, **kwargs):
            process = await launch(*args, **kwargs)
            started.set_result(process)
            return process

        before = self.db.read_bytes()
        with patch("asyncio.create_subprocess_exec", new=capture):
            task = asyncio.create_task(
                app.call_tool("inbox", dict(replies_to=1, wait=30))
            )
            try:
                child = await asyncio.wait_for(started, timeout=5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
                self.assertIsNotNone(child.returncode)
            finally:
                if not task.done():
                    task.cancel()
                if (
                    started.done()
                    and not started.cancelled()
                    and started.result().returncode is None
                ):
                    started.result().kill()
                    await started.result().wait()
        self.assertEqual(self.db.read_bytes(), before)

    async def test_inbox_direct_replies_survive_ack_and_reconnect(self):
        def send(role, key, targets, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, targets, parent)["id"]

        peers = ["reviewer", "observer"]
        with closing(sqlite3.connect(self.db)) as db, db:
            question = send("editor", "review", peers)
            replies = []
            for i in range(21):
                replies.append(send(peers[i % 2], f"answer-{i}", ["editor"], question))
                if i == 0:
                    send("observer", "side-note", ["editor"])
            followup = send("editor", "follow-up", ["reviewer"], replies[0])
            send("reviewer", "nested", ["editor"], followup)
            send("reviewer", "later-note", ["editor"])
        mailbox(self.db, "ack", "desk", str(replies[1]), "--as", "editor")
        before = self.db.read_bytes()
        async with self.client("editor") as reader:
            first = await reader.call_tool("inbox", dict(replies_to=question))
            self.assertFalse(first.isError)
            data = first.structuredContent
            self.assertEqual(data["access"], "read")
            self.assertEqual([m["id"] for m in data["messages"]], replies[:20])
            self.assertTrue(all(m["reply_to"] == question for m in data["messages"]))
            self.assertEqual(data["next_after"], replies[19])
            by_key = await reader.call_tool("inbox", dict(replies_to_key="review"))
            self.assertEqual(by_key.structuredContent, data)
            invalid = (
                None,
                True,
                float(question),
                str(question),
                [question],
                0,
                -1,
                2**63,
                replies[0],
            )
            for args in (
                *(dict(replies_to=value) for value in invalid),
                dict(replies_to=question, only=replies[1]),
                dict(replies_to=question, only=replies[:2]),
                dict(replies_to=question, limit=101),
                dict(replies_to=question, role="observer"),
                dict(replies_to_key="review", replies_to=question),
                dict(replies_to_key="review", only=replies[0]),
                dict(replies_to_key="review", only=replies[:2]),
                dict(replies_to_key="review", role="observer"),
            ):
                with self.subTest(args=args):
                    bad = await reader.call_tool("inbox", args)
                    self.assertTrue(bad.isError)
                    self.assertIsNone(bad.structuredContent)
                    self.assertNotIn("answer-", str(bad.content))
        async with self.client("editor") as returning:
            args = dict(replies_to=question, after=data["next_after"], limit=1)
            tail = await returning.call_tool("inbox", args)
            self.assertFalse(tail.isError)
            by_key = await returning.call_tool(
                "inbox",
                dict(replies_to_key="review", after=data["next_after"], limit=1),
            )
            self.assertEqual(by_key.structuredContent, tail.structuredContent)
            self.assertNotIn("next_after", tail.structuredContent)
            [answer] = tail.structuredContent["messages"]
            self.assertEqual(
                (answer["id"], answer["reply_to"]), (replies[-1], question)
            )
        self.assertEqual(self.db.read_bytes(), before)

    async def test_batch_inbox_reads_only_selected_replies_in_order(self):
        def send(key, role="reviewer", target="editor", parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text=key)
            return post(db, note, [target], parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            other = [send(f"unrelated-{i}") for i in range(101)]
            first = send("question-1", "editor", "reviewer")
            last = send("question-2", "editor", "reviewer")
            early = send("answer-1", parent=first)
            send("unrelated-between", "observer")
            hidden = send("private-answer", "reviewer", "observer")
            late = send("answer-2", parent=last)

        async def inbox(only):
            result = await sender.call_tool("inbox", {"only": only})
            self.assertFalse(result.isError)
            return result.structuredContent

        async with self.client("editor") as sender:
            status = await sender.call_tool(
                "status", dict(message_ids=[last, first], details=True)
            )
            self.assertFalse(status.isError)
            rows = status.structuredContent["statuses"]
            ids = [row["reply_ids"]["reviewer"][0] for row in rows]
            self.assertEqual(ids, [late, early])
            singles = [await inbox(mid) for mid in ids]
            self.assertEqual(await inbox([late]), singles[0])
            messages = [item["messages"][0] for item in singles]
            self.assertEqual([m["text"] for m in messages], ["answer-2", "answer-1"])
            self.assertEqual(await inbox(ids), dict(singles[0], messages=messages))
            full = await inbox(other[:100])
            self.assertEqual([m["id"] for m in full["messages"]], other[:100])

            invalid = ([], [late, late], other, [late, hidden, early], str(ids))
            elements = (0, 2**63, True, float(late), str(late), None)
            for args in (
                dict(only=ids, after=1),
                dict(only=ids, limit=2),
                *(dict(only=value) for value in invalid),
                *(dict(only=[value]) for value in elements),
            ):
                with self.subTest(args=args):
                    bad = await sender.call_tool("inbox", args)
                    self.assertTrue(bad.isError)
                    self.assertIsNone(bad.structuredContent)
                    for text in ("answer-1", "answer-2", "private-answer"):
                        self.assertNotIn(text, str(bad.content))

    async def test_acknowledge_batch_uses_one_role_bound_mailbox_call(self):
        app = build(self.db, "desk", "reviewer", True)
        data = dict(
            receipts=[
                dict(id=5, role="reviewer", status="answered"),
                dict(id=3, role="reviewer", status="acknowledged"),
            ]
        )
        for options, extra in (({}, ()), (dict(replies_to=1), ("--replies-to", "1"))):
            with (
                self.subTest(options=options),
                patch("mailbox_mcp.mailbox", return_value=data) as command,
            ):
                result = await app.call_tool(
                    "acknowledge", dict(message_ids=[5, 3], **options)
                )
                self.assertFalse(result.isError)
                self.assertEqual(result.structuredContent, data)
                command.assert_called_once_with(
                    self.db,
                    "ack-many",
                    "desk",
                    "5",
                    "3",
                    "--as",
                    "reviewer",
                    *extra,
                    f"--expect-file={mailbox_file_id(self.db)}",
                )

    async def test_ack_checks_status_after_losing_the_commit_result(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            question = SimpleNamespace(
                room="desk", role="editor", key="q", text="Ready?"
            )
            answer = SimpleNamespace(room="desk", role="reviewer", key="a", text="Yes")
            parent = post(db, question, ["reviewer"])["id"]
            mid = post(db, answer, ["editor"], parent)["id"]
            note = SimpleNamespace(room="desk", role="reviewer", key="n", text="Note")
            original = post(db, note, ["editor"])["id"]

        app = build(self.db, "desk", "editor", True)
        run = subprocess.run

        def discard_output(*args, **kwargs):
            child = run(*args, **kwargs)
            self.assertEqual(child.returncode, 0)
            child.stdout = ""
            return child

        reader = build(self.db, "desk", "editor", False)
        for args in (
            dict(message_id=original),
            dict(message_id=mid, replies_to=parent),
        ):
            with patch("file_drop.subprocess.run", side_effect=discard_output) as child:
                await self.assert_ack_error(app, args, "ack_unconfirmed")
                child.assert_called_once()
            before = self.db.read_bytes()
            receipt = await reader.call_tool(
                "status", dict(message_id=args["message_id"], own_replies=True)
            )
            self.assertEqual(
                receipt.structuredContent["recipients"], {"editor": "acknowledged"}
            )
            self.assertEqual(self.db.read_bytes(), before)

    async def test_ack_does_not_guess_the_outcome_from_partial_output(self):
        app = build(self.db, "desk", "editor", True)
        args = dict(message_id=2, replies_to=1)
        private = "private-child-output"

        def child(code, out, err=""):
            return subprocess.CompletedProcess([], code, out, err)

        async def unconfirmed(request, response):
            with (
                self.subTest(request=request, response=response),
                patch("file_drop.subprocess.run", side_effect=[response]) as command,
            ):
                data = await self.assert_ack_error(app, request, "ack_unconfirmed")
                command.assert_called_once()
                self.assertNotIn(private, str(data))

        # Obtain the exact diagnostic from an actual rejected selection.
        failure = await app.call_tool("acknowledge", args)
        self.assertTrue(failure.isError)
        self.assertEqual(failure.structuredContent["code"], "ack_selection_mismatch")
        mismatch = json.dumps(failure.structuredContent) + "\n"
        receipt = dict(id=2, role="editor", status="acknowledged")
        unknown = json.dumps({"error": "Unknown message in room"}) + "\n"
        await unconfirmed(args, child(1, "", unknown))
        # The guarded diagnostic cannot confirm an unguarded rejection.
        await unconfirmed(dict(message_id=2), child(1, "", mismatch))
        await unconfirmed(
            dict(message_id=1), child(0, json.dumps(dict(receipt, id=True)))
        )
        for response in (
            child(1, private, unknown),
            child(1, "", unknown + private),
            child(2, "", unknown),
            child(1, "", private + mismatch),
            child(1, private, mismatch),
            child(2, "", mismatch),
            child(0, ""),
            child(0, mismatch),
            child(0, private),
            child(0, json.dumps(receipt), private),
            child(0, json.dumps(dict(receipt, id=3))),
            child(0, json.dumps(dict(receipt, id=2.0))),
            child(0, json.dumps(dict(receipt, role=private))),
            child(0, json.dumps(dict(receipt, status="pending"))),
            child(0, json.dumps(dict(receipt, text=private))),
            OSError(private),
            subprocess.TimeoutExpired([private], 20),
        ):
            await unconfirmed(args, response)
            await unconfirmed(dict(message_id=2), response)

        second = dict(receipt, id=3, status="answered")
        batch = dict(message_ids=[2, 3])
        result = dict(receipts=[receipt, second])
        await unconfirmed(batch, child(0, ""))
        await unconfirmed(batch, child(0, json.dumps(result), private))
        await unconfirmed(batch, child(0, json.dumps(dict(result, text=private))))
        for parent in (2, 3):
            with (
                self.subTest(parent=parent),
                patch("mailbox_mcp.mailbox", return_value=receipt),
            ):
                result = await app.call_tool(
                    "acknowledge", dict(message_id=2, replies_to=parent)
                )
                self.assertTrue(result.isError)
                self.assertEqual(result.structuredContent["code"], "ack_unconfirmed")
        for rows in (
            [receipt],
            [second, receipt],
            [receipt, receipt],
            [receipt, second, second],
        ):
            response = child(0, json.dumps(dict(receipts=rows)))
            await unconfirmed(dict(message_ids=[2, 3], replies_to=1), response)
            await unconfirmed(batch, response)

    async def assert_ack_error(self, client, args, code="ack_selection_mismatch"):
        result = await client.call_tool("acknowledge", args)
        self.assertTrue(result.isError)
        data = result.structuredContent
        self.assertIsInstance(data, dict)
        self.assertEqual(set(data), {"code", "error", "hint"})
        self.assertEqual(data["code"], code)
        for field in ("error", "hint"):
            self.assertIsInstance(data[field], str)
            self.assertTrue(data[field].strip())
        self.assertEqual(len(result.content), 1)
        self.assertEqual(json.loads(result.content[0].text), data)
        private = ("desk", "editor", "observer", "Review?", "Ready", "Traceback")
        for value in (*private, self.db.name, self.db.parent.name):
            self.assertNotIn(value, str(result.model_dump()))
        return data

    async def test_ack_by_parent_checks_all_ids_in_the_bound_room(self):
        for key in ("a", "b"):
            mailbox(
                self.db,
                "send",
                "desk",
                "--from",
                "editor",
                "--to",
                "reviewer",
                "--key",
                key,
                body="Review?",
            )
        for parent, key in ((1, "a"), (2, "b"), (1, "c")):
            mailbox(
                self.db,
                "reply",
                "desk",
                str(parent),
                "--as",
                "reviewer",
                "--key",
                key,
                body="Ready",
            )
        before = self.db.read_bytes()
        async with self.client("editor", "--reply-only") as editor:
            tools = (await editor.list_tools()).tools
            ack = next(t for t in tools if t.name == "acknowledge")
            self.assertEqual(
                ack.inputSchema["properties"]["replies_to"]["type"], "integer"
            )
            mixed = dict(message_ids=[3, 4], replies_to=1)
            mismatch = await self.assert_ack_error(editor, mixed)
            for mid in (3, 99):
                args = dict(message_id=mid, replies_to=2)
                failed = await self.assert_ack_error(editor, args)
                self.assertEqual(failed, mismatch)
            for bad in (None, True, 1.0, "1", 0, 2**63):
                with self.subTest(bad=bad):
                    args = dict(message_id=3, replies_to=bad)
                    error = await editor.call_tool("acknowledge", args)
                    self.assertTrue(error.isError)
                    self.assertIsNone(error.structuredContent)
            self.assertEqual(self.db.read_bytes(), before)
            selection = dict(message_ids=[5, 3], replies_to=1)
            parked = self.db.rename(self.db.with_suffix(".offline"))
            try:
                await self.assert_ack_error(editor, selection, "ack_unconfirmed")
                self.assertFalse(self.db.exists())
            finally:
                parked.replace(self.db)
            self.assertEqual(self.db.read_bytes(), before)
            result = await editor.call_tool("acknowledge", selection)
            self.assertFalse(result.isError)
            self.assertEqual(
                [row["id"] for row in result.structuredContent["receipts"]], [5, 3]
            )
        async with self.client("editor", "--write") as restarted:
            again = await restarted.call_tool("acknowledge", selection)
            self.assertEqual(again.structuredContent, result.structuredContent)
            single = await restarted.call_tool(
                "acknowledge", dict(message_id=3, replies_to=1)
            )
            self.assertEqual(
                single.structuredContent, result.structuredContent["receipts"][1]
            )
        state = mailbox(self.db, "status", "desk", "4")
        self.assertEqual(state["recipients"], {"editor": "pending"})

    async def test_ack_by_responder_checks_even_handled_replies(self):
        def send(role, key, targets, parent=None):
            note = SimpleNamespace(room="desk", role=role, key=key, text="Ready")
            return post(db, note, targets, parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            question = send("editor", "q", ["reviewer", "observer"])
            first = send("reviewer", "a", ["editor"], question)
            other = send("observer", "b", ["editor"], question)
            last = send("reviewer", "c", ["editor"], question)

        scope = dict(replies_to=question, replies_from="reviewer")
        before = self.db.read_bytes()
        async with self.client("editor", "--reply-only") as editor:
            tools = (await editor.list_tools()).tools
            ack = next(t for t in tools if t.name == "acknowledge")
            spec = ack.inputSchema["properties"]["replies_from"]
            self.assertEqual(spec["type"], "string")
            wrong = dict(scope, message_id=other)
            mismatch = await self.assert_ack_error(editor, wrong)
            mixed = dict(scope, message_ids=[first, other])
            self.assertEqual(await self.assert_ack_error(editor, mixed), mismatch)
            for args in (
                dict(message_id=first, replies_from="reviewer"),
                *(
                    dict(scope, message_id=first, replies_from=bad)
                    for bad in (None, False, 1, "", " ", "bad/role", "x" * 65)
                ),
            ):
                with self.subTest(args=args):
                    error = await editor.call_tool("acknowledge", args)
                    self.assertTrue(error.isError)
                    self.assertIsNone(error.structuredContent)
            self.assertEqual(self.db.read_bytes(), before)
            batch = dict(scope, message_ids=[last, first])
            result = await editor.call_tool("acknowledge", batch)
            receipts = [
                dict(id=mid, role="editor", status="acknowledged")
                for mid in (last, first)
            ]
            self.assertEqual(result.structuredContent, dict(receipts=receipts))
        async with self.client("editor", "--write") as restarted:
            retry = await restarted.call_tool("acknowledge", batch)
            self.assertEqual(retry.structuredContent, result.structuredContent)
            single = await restarted.call_tool(
                "acknowledge", dict(scope, message_id=first)
            )
            self.assertEqual(single.structuredContent, receipts[1])
            mixed = dict(scope, replies_from="observer", message_ids=[other, first])
            self.assertEqual(await self.assert_ack_error(restarted, mixed), mismatch)
        state = mailbox(self.db, "status", "desk", str(other))
        self.assertEqual(state["recipients"], {"editor": "pending"})

    async def test_batch_acknowledge_is_atomic_and_preserves_answers_on_retry(self):
        def send(key, target="reviewer"):
            note = SimpleNamespace(room="desk", role="editor", key=key, text=key)
            return post(db, note, [target])["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            ids = [send(f"note-{i}") for i in range(101)]
            foreign = send("private", "observer")
        first, last = ids[0], ids[-1]
        batch = dict(message_ids=[last, first])

        def receipt(mid, status="acknowledged"):
            return dict(id=mid, role="reviewer", status=status)

        before = self.db.read_bytes()
        async with self.client("reviewer") as reader:
            self.assertTrue((await reader.call_tool("acknowledge", batch)).isError)
        async with self.client("reviewer", "--reply-only") as reviewer:
            invalid = (foreign, foreign + 1, 0, 2**63, True, float(first), str(first))
            for args in (
                {},
                dict(message_id=first, message_ids=[last]),
                dict(message_ids=[foreign], role="observer"),
                dict(message_ids=[]),
                dict(message_ids=ids),
                dict(message_ids=[first, first]),
                *(dict(message_ids=[last, mid]) for mid in invalid),
            ):
                with self.subTest(args=args):
                    bad = await reviewer.call_tool("acknowledge", args)
                    self.assertTrue(bad.isError)
                    self.assertIsNone(bad.structuredContent)
            self.assertEqual(self.db.read_bytes(), before)

            result = await reviewer.call_tool("acknowledge", batch)
            self.assertEqual(
                result.structuredContent, dict(receipts=[receipt(last), receipt(first)])
            )
            for mid, status in ((first, "acknowledged"), (ids[1], "pending")):
                state = await reviewer.call_tool("status", dict(message_id=mid))
                self.assertEqual(
                    state.structuredContent["recipients"]["reviewer"], status
                )
            single = await reviewer.call_tool("acknowledge", dict(message_id=first))
            self.assertEqual(single.structuredContent, receipt(first))
            answer = dict(message_id=last, key="answer", text="Ready.")
            self.assertFalse((await reviewer.call_tool("reply", answer)).isError)

        async with self.client("reviewer", "--reply-only") as returning:
            retry = await returning.call_tool("acknowledge", batch)
            expected = [receipt(last, "answered"), receipt(first)]
            self.assertEqual(retry.structuredContent, dict(receipts=expected))
            for selection in ([first], ids[:100]):
                result = await returning.call_tool(
                    "acknowledge", dict(message_ids=selection)
                )
                receipts = [receipt(i) for i in selection]
                self.assertEqual(result.structuredContent, dict(receipts=receipts))
        state = mailbox(self.db, "status", "desk", str(last))
        self.assertEqual(state["recipients"], {"reviewer": "answered"})

    async def assert_reply_unconfirmed(self, app, args):
        result = await app.call_tool("reply", args)
        self.assertTrue(result.isError)
        data = result.structuredContent
        self.assertIsInstance(data, dict)
        self.assertEqual(set(data), {"code", "error", "hint"})
        self.assertEqual(data["code"], "reply_unconfirmed")
        for field in ("error", "hint"):
            self.assertIsInstance(data[field], str)
            self.assertTrue(data[field].strip())
        self.assertEqual(json.loads(result.content[0].text), data)
        for marker in (args["text"], args["key"], "private-child", self.db.name):
            self.assertNotIn(marker, str(result))

    async def test_reply_rejects_malformed_and_misattributed_receipts(self):
        def send(key):
            note = SimpleNamespace(room="desk", role="editor", key=key, text="Ready?")
            return post(db, note, ["reviewer"])["id"]

        def reply(key, parent):
            note = SimpleNamespace(
                room="desk", role="reviewer", key=key, text="Private answer"
            )
            return post(db, note, ["editor"], parent)["id"]

        with closing(sqlite3.connect(self.db)) as db, db:
            first, second = send("one"), send("two")
            other = reply("previous", first)
            rid = reply("saved-key", second)
            followup = reply("followup", second)

        app = build(self.db, "desk", "reviewer", False, reply_only=True)
        args = dict(message_id=second, text="Private answer", key="saved-key")
        retry = await app.call_tool("reply", dict(args, if_unanswered=True))
        self.assertEqual(retry.structuredContent, dict(id=rid, duplicate=True))

        def child(stderr="", **fields):
            data = {"id": rid, "duplicate": True, **fields}
            return subprocess.CompletedProcess([], 0, json.dumps(data), stderr)

        before = self.db.read_bytes()
        for response in (
            child(id=other),  # A later ID, but for a different question.
            child(id=followup),  # Same question and text, different key.
            child(id=second),
            child(id=float(rid)),
            child(duplicate=1),
            child(duplicate="false"),
            child(text="private-child"),
            child(stderr="private-child"),
            subprocess.CompletedProcess(
                [], 1, "private-child", '{"error": "Unknown message in room"}\n'
            ),
            subprocess.CompletedProcess([], 0, "private-child", ""),
            OSError("private-child"),
            subprocess.TimeoutExpired(["private-child"], 20),
        ):
            for guarded in (False, True):
                with (
                    self.subTest(response=response, guarded=guarded),
                    patch("file_drop.subprocess.run", side_effect=[response]),
                ):
                    await self.assert_reply_unconfirmed(
                        app, dict(args, if_unanswered=guarded)
                    )
        self.assertEqual(self.db.read_bytes(), before)

    async def test_reply_recovers_a_lost_commit_result_before_retry(self):
        app = build(self.db, "desk", "reviewer", False, reply_only=True)
        run = subprocess.run

        def discard_output(*args, **kwargs):
            child = run(*args, **kwargs)
            self.assertEqual(child.returncode, 0)
            child.stdout = ""
            return child

        for guarded, fail_read in ((False, False), (True, False), (True, True)):
            key = f"lost-{guarded}-{fail_read}"
            with closing(sqlite3.connect(self.db)) as db, db:
                question = SimpleNamespace(
                    room="desk", role="editor", key=key, text="Ready?"
                )
                mid = post(db, question, ["reviewer"])["id"]
            args = dict(
                message_id=mid, key=key, text="Private answer", if_unanswered=guarded
            )
            fault = (
                patch(
                    "link.read_snapshot",
                    side_effect=sqlite3.OperationalError("private-child"),
                )
                if fail_read
                else patch("file_drop.subprocess.run", side_effect=discard_output)
            )
            with fault:
                await self.assert_reply_unconfirmed(app, args)

            reader = build(self.db, "desk", "reviewer", False)
            saved = (await reader.call_tool("status", dict(key=key))).structuredContent
            self.assertEqual(saved["reply_to"], mid)
            query = dict(message_id=mid, own_replies=True)
            own = await reader.call_tool("status", query)
            self.assertEqual(
                own.structuredContent["reply_ids"], {"reviewer": [saved["id"]]}
            )
            retry = await app.call_tool("reply", args)
            self.assertEqual(
                retry.structuredContent, dict(id=saved["id"], duplicate=True)
            )
            after = await reader.call_tool("status", query)
            self.assertEqual(after.structuredContent, own.structuredContent)

    async def test_busy_guarded_reply_returns_a_distinct_receipt(self):
        mid = mailbox(
            self.db,
            "send",
            "desk",
            "--from",
            "editor",
            "--to",
            "reviewer",
            "--key",
            "busy",
            body="Ready?",
        )["id"]
        args = dict(message_id=mid, key="review", text="Reviewed", if_unanswered=True)
        async with self.client("reviewer", "--reply-only") as reviewer:
            with closing(sqlite3.connect(self.db)) as writer, writer:
                writer.execute("BEGIN IMMEDIATE")
                failed = await reviewer.call_tool("reply", args)
            self.assertTrue(failed.isError)
            self.assertEqual(
                failed.structuredContent, CollectionError("reply_not_started").report
            )
            self.assertEqual(
                json.loads(failed.content[0].text), failed.structuredContent
            )
            check = await reviewer.call_tool(
                "status", dict(message_id=mid, own_replies=True)
            )
            self.assertEqual(check.structuredContent["reply_ids"], {"reviewer": []})
            saved = await reviewer.call_tool("reply", args)
            retry = await reviewer.call_tool("reply", args)
            self.assertFalse(saved.structuredContent["duplicate"])
            self.assertEqual(
                retry.structuredContent, dict(saved.structuredContent, duplicate=True)
            )

    async def test_file_and_mcp_guard_the_same_original_in_both_orders(self):
        def prepare(key):
            mid = mailbox(
                self.db,
                "send",
                "desk",
                "--from",
                "editor",
                "--to",
                "reviewer",
                "observer",
                "--key",
                key,
                body="Ready?",
            )["id"]
            folder = Path(
                exchange(self.db, "desk", "reviewer", mid, self.db.parent, "export")[
                    "folder"
                ]
            )
            question = json.loads((folder / "question.json").read_text(encoding="utf8"))
            (folder / "reply.json").write_text(
                json.dumps(dict(ticket=question["ticket"], reply="Ready.")),
                encoding="utf8",
            )
            return mid, folder

        one, first_box = prepare("one")
        two, second_box = prepare("two")
        collect_first = (self.db, "desk", "reviewer", one, first_box, "collect")
        saved = exchange(*collect_first, if_unanswered=True)
        self.assertFalse(saved["duplicate"])
        self.assertEqual(exchange(*collect_first, wait=1), dict(saved, duplicate=True))
        answer = dict(message_id=one, text="Ready.", key="-guard", if_unanswered=True)
        before = self.db.read_bytes()
        async with self.client("reviewer", "--reply-only") as reader:
            blocked = await reader.call_tool("reply", answer)
            self.assertTrue(blocked.isError)
            self.assertEqual(
                blocked.structuredContent,
                CollectionError("reply_already_recorded").report,
            )
            self.assertEqual(
                json.loads(blocked.content[0].text), blocked.structuredContent
            )
            self.assertEqual(self.db.read_bytes(), before)
            # A blocked key has not been consumed by the first question.
            response = dict(answer, message_id=two)
            first = await reader.call_tool("reply", response)
            self.assertFalse(first.isError)
            self.assertFalse(first.structuredContent["duplicate"])
        before = self.db.read_bytes()
        for options in (dict(if_unanswered=True), dict(wait=1)):
            with (
                self.subTest(options=options),
                self.assertRaises(CollectionError) as caught,
            ):
                exchange(
                    self.db, "desk", "reviewer", two, second_box, "collect", **options
                )
            self.assertEqual(caught.exception.report, blocked.structuredContent)
        async with self.client("reviewer", "--write") as writer:
            replay = await writer.call_tool("reply", response)
            self.assertEqual(
                replay.structuredContent, dict(first.structuredContent, duplicate=True)
            )
            conflict = await writer.call_tool("reply", dict(response, text="Changed"))
            self.assertTrue(conflict.isError)
            self.assertIsNone(conflict.structuredContent)
            again = await writer.call_tool("reply", dict(response, key="new"))
            self.assertTrue(again.isError)
            self.assertEqual(again.structuredContent, blocked.structuredContent)
            self.assertEqual(self.db.read_bytes(), before)
            followup = await writer.call_tool(
                "reply", dict(response, key="new", text="Update", if_unanswered=False)
            )
            self.assertFalse(followup.isError)
        async with self.client("observer", "--reply-only") as other:
            separate = await other.call_tool("reply", response)
            self.assertFalse(separate.isError)
        rows = mailbox(self.db, "inbox", "desk", "--as", "editor")["messages"]
        self.assertEqual(
            [(m["id"], m["source"], m["reply_to"]) for m in rows],
            [
                (saved["id"], "reviewer", one),
                (first.structuredContent["id"], "reviewer", two),
                (followup.structuredContent["id"], "reviewer", two),
                (separate.structuredContent["id"], "observer", two),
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
            denied = await guest.call_tool("reply", dict(answer, if_unanswered=True))
            self.assertTrue(denied.isError)
            self.assertIsNone(denied.structuredContent)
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
            schema = next(t.inputSchema for t in tools if t.name == "reply")
            self.assertNotIn("if_unanswered", schema["required"])
            flag = schema["properties"]["if_unanswered"]
            self.assertEqual(flag["type"], "boolean")
            self.assertIs(flag["default"], False)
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
                *(
                    {"if_unanswered": invalid}
                    for invalid in ("false", "true", 0, 1, None, [], {})
                ),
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
            # A valid literal key even when the SDK pre-parses JSON strings.
            request = dict(to=["reviewer"], text="Is it ready?", key="null")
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
            state = await returning.call_tool("status", dict(key=request["key"]))
            self.assertEqual(
                state.structuredContent,
                dict(id=mid, reply_to=None, recipients={"reviewer": "answered"}),
            )
            mixed = dict(message_id=mid, key=request["key"])
            self.assertTrue((await returning.call_tool("status", mixed)).isError)
            summary = (await returning.call_tool("resume", {})).structuredContent
            self.assertEqual(summary["waiting_on"], [])
            self.assertEqual(
                summary["replies"],
                [dict(id=sent["id"], source="reviewer", reply_to=mid)],
            )
            [item] = summary["replies"]
            wrong = await returning.call_tool("inbox", {"only": item["reply_to"]})
            self.assertTrue(wrong.isError)
            reply = await returning.call_tool("inbox", {"only": item["id"]})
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
