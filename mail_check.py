"""Disposable mailbox checks. Only the explicit DSH exchange uses local inference."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from importlib.util import find_spec
import os
from pathlib import Path
import tempfile

from connection import server
from file_drop import mailbox
from link import require


def isolated_env(root: Path) -> dict:
    # Never pass through a real profile, model credentials or a user PATH.
    env = {
        "HOME": str(root),
        "USERPROFILE": str(root),
        "TMPDIR": str(root),
        "TMP": str(root),
        "TEMP": str(root),
        "DSH_HOME": str(root / ".dsh"),
        "DSH_TELEMETRY_MODE": "DISABLED",
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "NO_COLOR": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.name == "nt":
        env.update(
            SystemRoot=os.environ["SystemRoot"],
            PATH=os.environ["SystemRoot"] + r"\System32",
        )
    return env


@asynccontextmanager
async def client(root, config):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import get_default_environment, stdio_client

    # The SDK merges a subset of the caller's environment into server.env.
    env = {key: "" for key in get_default_environment()}
    params = StdioServerParameters(
        **config, env={**env, **isolated_env(root)}, cwd=root
    )
    with open(os.devnull, "w") as log:
        async with (
            stdio_client(params, errlog=log) as (rx, tx),
            ClientSession(rx, tx) as session,
        ):
            await session.initialize()
            yield session


async def call(session, operation, **arguments):
    result = await session.call_tool(operation, arguments)
    require(
        not result.isError and result.structuredContent is not None, "Tool call failed"
    )
    return result.structuredContent


def isolated_mailbox(root):
    return partial(mailbox, root / "demo.db", env=isolated_env(root), cwd=root)


async def round_trip(root, access):
    local = isolated_mailbox(root)
    local("create", "demo", "sender", "reader")
    db = root / "demo.db"
    config = server(db, "demo", "reader", access)
    expected = {"inbox", "resume", "status"}
    if access != "read":
        expected.update(("acknowledge", "reply"))
    if access == "write":
        expected.add("send")
        async with client(root, server(db, "demo", "sender", access)) as sender:
            note = dict(to=["reader"], key="question", text="Test question")
            sent = await call(sender, "send", **note)
            mid = sent["id"]
            retried = await call(sender, "send", **note)
            require(
                not sent["duplicate"] and retried == dict(id=mid, duplicate=True),
                "Send retry mismatch",
            )
    else:
        mid = local(
            "send",
            "demo",
            "--from",
            "sender",
            "--to",
            "reader",
            "--key",
            "question",
            body="Test question",
        )["id"]

    async with client(root, config) as reader:
        names = sorted(tool.name for tool in (await reader.list_tools()).tools)
        require(names == sorted(expected), "Unexpected tool permissions")
        summary = await call(reader, "resume")
        require(
            summary
            == dict(
                room="demo",
                role="reader",
                incoming=[dict(id=mid, source="sender", status="pending")],
                waiting_on=[],
                replies=[],
                totals=dict(incoming=1, waiting_on=0, replies=0),
            ),
            "Unexpected mailbox summary",
        )
        inbox = await call(reader, "inbox", only=mid)
        require(
            inbox["room"] == "demo"
            and inbox["role"] == "reader"
            and inbox["access"] == access
            and inbox.get("peers") == (["sender"] if access == "write" else None),
            "Mailbox identity mismatch",
        )
        notes = inbox["messages"]
        require(
            notes
            == [
                dict(
                    id=mid,
                    source="sender",
                    to=["reader"],
                    text="Test question",
                    reply_to=None,
                )
            ],
            "Inbox mismatch",
        )
        state = await call(reader, "status", message_id=mid)
        require(state["recipients"] == {"reader": "pending"}, "Unexpected receipt")
        report = dict(
            tools=names,
            inbox="verified",
            reply="disabled",
            send="verified" if access == "write" else "disabled",
        )
        if access == "read":
            return report
        ack = await call(reader, "acknowledge", message_id=mid)
        require(ack["status"] == "acknowledged", "Missing acknowledgment")
        response = dict(message_id=mid, text="Test answer", key="answer")
        first = await call(reader, "reply", **response)
        require(first["duplicate"] is False, "Unexpected duplicate")

    async with client(root, config) as reconnected:
        again = await call(reconnected, "reply", **response)
        require(again == {"id": first["id"], "duplicate": True}, "Retry mismatch")
        state = await call(reconnected, "status", message_id=mid)
        require(state["recipients"] == {"reader": "answered"}, "Missing reply state")
    replies = local("inbox", "demo", "--as", "sender", "--after", str(mid))["messages"]
    require(
        replies
        == [
            dict(
                id=first["id"],
                source="reader",
                to=["sender"],
                text=response["text"],
                reply_to=mid,
            )
        ],
        "Reply mismatch",
    )
    report.update(reply="verified", reconnect="verified", retry="deduplicated")
    return report


def run_check(access: str, dsh: str | None) -> dict:
    if find_spec("mcp") is None:
        raise ValueError("Use a Python environment with the optional MCP SDK installed")
    with tempfile.TemporaryDirectory(prefix="mail-check-") as folder:
        root = Path(folder).resolve()
        report = dict(scope="temporary", access=access)
        try:
            check = round_trip(root, access)
            report["independent_mcp"] = asyncio.run(asyncio.wait_for(check, 45))
        except Exception as exc:
            # Never echo child logs, tool data, paths or SDK exception groups.
            raise ValueError(
                "Temporary MCP check failed. Verify the optional SDK and server."
            ) from exc
        if dsh:
            from dsh_probe import probe

            # A separate empty database prevents cross-attribution of test replies.
            blank = root / "dsh"
            blank.mkdir()
            if dsh == "exchange":
                from dsh_exchange import exchange

                require(access == "reply-only", "DSH exchange requires --reply-only")
                report["dsh"] = exchange(blank)
                return report
            empty = blank / "demo.db"
            isolated_mailbox(blank)("create", "demo", "sender", "reader")
            config = server(empty, "demo", "reader", access)
            report["dsh"] = asyncio.run(
                probe(
                    blank,
                    isolated_env(blank),
                    config,
                    dsh,
                    report["independent_mcp"]["tools"],
                )
            )
        return report
