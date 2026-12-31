"""Disposable mailbox checks. Only the explicit DSH exchange uses local inference."""

import asyncio
import builtins
from contextlib import asynccontextmanager
from functools import partial
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import tempfile
from time import monotonic

from connection import ACCESS_FLAGS, PYTHON_ARGS, server
from file_drop import CollectionError, mailbox
from link import LOOKUP_UNAVAILABLE, MAX_ID, SENT_QUESTION_LIMIT, require


class MissingMcpSdk(ValueError):
    """Suggest a manual, independent check without launching an assistant."""

    def __init__(self, access: str):
        super().__init__("Use a Python environment with the optional MCP SDK installed")
        self.access = access

    def report(self, *, batch=False, file=False, read_sent=False) -> dict:
        windows = os.name == "nt"
        launcher = "py -3.11" if windows else "python3.11"
        python = "./.venv/Scripts/python.exe" if windows else "./.venv/bin/python"
        retry = [python, "link.py", "check", *ACCESS_FLAGS[self.access]]
        if batch:
            retry.append("--batch")
        if file:
            retry.append("--file")
        if read_sent:
            retry.append("--read-sent")
        demo = "py -3 link.py demo" if windows else "python3 link.py demo"
        return {
            "error": str(self),
            "code": "missing_mcp_sdk",
            "check": "not_run",
            "mailbox_demo": demo + (" --file" if file else ""),
            "hint": "From the repository root, use a fresh .venv or switch to an existing MCP environment.",
            "setup": [
                f"{launcher} -m venv .venv",
                f"{python} -m pip install -r requirements-mcp.txt",
            ],
            "mcp_check": " ".join(retry),
        }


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


def _check_child_failure(child, access, *, read_sent=False):
    """Recognize only exact diagnostics this interpreter can generate itself."""
    if (
        child.returncode != 1
        or child.stdout != b""
        or not isinstance(child.stderr, bytes)
    ):
        return
    lines = child.stderr.splitlines()
    missing = MissingMcpSdk(access)
    if lines == [json.dumps(missing.report(read_sent=read_sent)).encode("ascii")]:
        raise missing
    for stage in CheckFailed.stages(access):
        for timed_out in (False, True):
            error = CheckFailed(stage, timed_out=timed_out)
            if lines == [json.dumps(error.report).encode("ascii")]:
                raise error


def verify_runtime(python: str, access: str, *, read_sent=False) -> None:
    """Run the disposable check with the server's Python flags, without a user address."""
    flags = [*ACCESS_FLAGS[access]]
    if read_sent:
        flags.append("--read-sent")
    command = [
        python,
        *PYTHON_ARGS,
        str(Path(__file__).resolve().with_name("link.py")),
        "check",
        *flags,
    ]
    retry = " ".join(["python", "link.py", "check", *flags])
    failure = (
        "MCP verification failed. Verify requirements-mcp.txt in the virtual "
        f"environment and run {retry} before exporting settings."
    )
    try:
        with tempfile.TemporaryDirectory(prefix="mail-verify-") as folder:
            root = Path(folder).resolve()
            child = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=isolated_env(root),
                cwd=root,
                timeout=60,
            )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(failure) from None
    # Never forward child output, tracebacks, paths or settings on failure.
    if child.returncode:
        _check_child_failure(child, access, read_sent=read_sent)
        raise ValueError(failure)
    try:
        report = json.loads(child.stdout)
    except (TypeError, ValueError, RecursionError):
        raise ValueError(failure) from None
    require(isinstance(report, dict), failure)
    result = report.get("independent_mcp")
    expected = dict(
        inbox="verified",
        unanswered="verified",
        pending_replies="verified",
        recipient_wait="verified",
        pending_recipient_wait="verified",
        replies_to="advertised",
        replies_to_key="advertised",
        status_keys="advertised",
        own_replies="advertised",
        reply="disabled",
        send="disabled",
    )
    if read_sent:
        expected.update(sent_question="verified", sent_question_batch="verified")
    if access != "read":
        expected.update(
            reply="verified",
            reconnect="verified",
            retry="deduplicated",
            if_unanswered="verified",
            own_replies="verified",
        )
    if access == "write":
        expected.update(
            send="verified",
            reply_lookup="verified",
            reply_filter="verified",
            reply_key_filter="verified",
            status_keys="verified",
        )
    require(
        report.get("scope") == "temporary"
        and report.get("access") == access
        and isinstance(result, dict)
        and all(result.get(key) == value for key, value in expected.items()),
        failure,
    )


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


def _add_filter_controls(local, original_id):
    """Put a note and another parent's answer in the same sender's inbox."""
    receipt = local("ack", "demo", str(original_id), "--as", "sender")
    require(receipt["status"] == "acknowledged", "Missing sender receipt")
    parent = local(
        "send",
        "demo",
        "--from",
        "sender",
        "--to",
        "reader",
        "--key",
        "other",
        body="Another question",
    )["id"]
    note = local(
        "send",
        "demo",
        "--from",
        "reader",
        "--to",
        "sender",
        "--key",
        "note",
        body="Separate note",
    )["id"]
    text = "Another answer"
    answer = local(
        "reply",
        "demo",
        str(parent),
        "--as",
        "reader",
        "--key",
        "other-answer",
        body=text,
    )["id"]
    require(original_id < parent < note < answer, "Invalid control message order")
    return note, dict(
        id=answer, source="reader", to=["sender"], text=text, reply_to=parent
    )


def _optional_field(schema, field, kind):
    properties = schema.get("properties")
    required = schema.get("required", [])
    require(
        isinstance(properties, dict)
        and isinstance(required, list)
        and all(isinstance(key, str) for key in required),
        "Invalid tool schema",
    )
    spec = properties.get(field)
    require(
        isinstance(spec, dict) and spec.get("type") == kind and field not in required,
        "Missing optional argument",
    )
    return spec


def _check_key_schema(schema):
    keys = _optional_field(schema, "keys", "array")
    items = keys.get("items")
    require(
        keys.get("uniqueItems") is True
        and type(keys.get("minItems")) is int
        and keys["minItems"] == 1
        and type(keys.get("maxItems")) is int
        and keys["maxItems"] == 100
        and isinstance(items, dict)
        and items.get("type") == "string"
        and type(items.get("minLength")) is int
        and items["minLength"] == 1
        and type(items.get("maxLength")) is int
        and items["maxLength"] == 128,
        "Unexpected status key selection",
    )


async def _check_batch_reader(session, progress):
    previous = progress.stage
    progress.stage = "key_schema"
    tools = (await session.list_tools()).tools
    (status,) = [t for t in tools if t.name == "status"]
    _check_key_schema(status.inputSchema)
    progress.stage = previous


async def _check_reader_tools(session, expected, progress):
    tools = (await session.list_tools()).tools
    names = sorted(tool.name for tool in tools)
    require(names == sorted(expected), "Unexpected tool permissions")

    # An older server may list the right tools but lack optional arguments.
    # Test behavior separately before marking a capability as verified.
    previous = progress.stage
    progress.stage = "reply_schema"
    schemas = {tool.name: tool.inputSchema for tool in tools}
    _optional_field(schemas["inbox"], "replies_to", "integer")
    _optional_field(schemas["inbox"], "replies_to_key", "string")
    if "reply" in expected:
        progress.stage = "if_unanswered"
        guard = _optional_field(schemas["reply"], "if_unanswered", "boolean")
        require(
            guard.get("default") is False,
            "Conditional replies must be opt-in",
        )
    progress.stage = "own_replies"
    own = _optional_field(schemas["status"], "own_replies", "boolean")
    require(own.get("default") is False, "Recipient selection must be opt-in")
    progress.stage = "key_schema"
    _check_key_schema(schemas["status"])
    if "sent_question" in expected:
        progress.stage = "sent_question"
        schema = schemas["sent_question"]
        _optional_field(schema, "message_id", "integer")
        ids = _optional_field(schema, "message_ids", "array")
        require(
            ids.get("uniqueItems") is True
            and _same_json(
                [ids.get("minItems"), ids.get("maxItems")], [1, SENT_QUESTION_LIMIT]
            )
            and isinstance(ids.get("items"), dict)
            and ids["items"].get("type") == "integer",
            "Unexpected sent question selection",
        )
    for field in ("unanswered", "pending_replies"):
        progress.stage = field + "_schema"
        flag = _optional_field(schemas["inbox"], field, "boolean")
        require(flag.get("default") is False, "Inbox filtering must be opt-in")
    progress.stage = "recipient_wait_schema"
    author = _optional_field(schemas["inbox"], "replies_from", "string")
    wait = _optional_field(schemas["inbox"], "wait", "integer")
    require(
        _same_json([author.get("minLength"), author.get("maxLength")], [1, 64])
        and _same_json([wait.get("minimum"), wait.get("maximum")], [1, 240]),
        "Unexpected recipient or wait bounds",
    )
    progress.stage = previous
    return names


def _same_json(actual, expected):
    """Distinguish true from 1 even inside nested lists of receipt IDs."""
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


async def _check_key_recovery(session, access, pairs):
    """Read the later question first. Only the other role sent the note."""
    (later_key, later), (earlier_key, earlier) = pairs

    def receipt(index, answer):
        return dict(
            index=index,
            id=answer["reply_to"],
            reply_to=None,
            recipients={answer["source"]: "answered"},
            reply_ids={answer["source"]: [answer["id"]]},
        )

    expected = dict(
        statuses=[
            receipt(0, later),
            dict(index=1, code="lookup_not_found"),
            receipt(2, earlier),
        ]
    )
    state = await call(
        session, "status", keys=[later_key, "note", earlier_key], details=True
    )
    require(_same_json(state, expected), "Unexpected receipts by key")
    rows = state["statuses"]
    ids = [
        rows[i]["reply_ids"][answer["source"]][0]
        for i, answer in ((0, later), (2, earlier))
    ]
    inbox = await call(session, "inbox", only=ids)
    page = dict(
        room="demo", role=later["to"][0], access=access, messages=[later, earlier]
    )
    require(_same_json(inbox, page), "Unexpected answers by key")


async def _check_reply_filter(session, answer, *, key=None):
    # An ignored filter can still return the correct first row. A second
    # page would also be wrong because this parent has exactly one answer.
    selector = (
        dict(replies_to=answer["reply_to"]) if key is None else dict(replies_to_key=key)
    )
    page = await call(session, "inbox", **selector, limit=1)
    require(
        page == dict(room="demo", role="sender", access="read", messages=[answer])
        and type(page["messages"][0]["id"]) is int
        and type(page["messages"][0]["reply_to"]) is int,
        "Unexpected reply filter result",
    )


def _send_question(local, key, text):
    return local(
        "send", "demo", "--from", "sender", "--to", "reader", "--key", key, body=text
    )["id"]


def _answered_question(local):
    # Seed an older exchange before the new question. Its answer stays outside
    # the sender's later --after check, even with a read-only MCP client.
    parent = _send_question(local, "earlier", "Earlier question")
    reply = local(
        "reply",
        "demo",
        str(parent),
        "--as",
        "reader",
        "--key",
        "earlier-answer",
        body="Earlier answer",
    )["id"]
    return parent, reply


def _reader_page(access, message):
    page = dict(room="demo", role="reader", access=access, messages=[message])
    if access == "write":
        page["peers"] = ["sender", "dev", "docs"]
    return page


def _question_page(access, mid):
    question = dict(
        id=mid, source="sender", to=["reader"], text="Test question", reply_to=None
    )
    return _reader_page(access, question)


async def _check_unanswered(session, access, pending, answered):
    page = await call(session, "inbox", only=[pending, answered], unanswered=True)
    expected = dict(_question_page(access, pending), answered_ids=[answered])
    require(_same_json(page, expected), "Unexpected handoff selection")


async def _expect_reply_timeout(session, **selection):
    from link import REPLY_TIMEOUT

    # A one-shot empty read can return the right error before a reply has
    # had a chance to arrive. Measure the full call from the client's side.
    seconds = 1
    deadline = monotonic() + seconds
    missing = await session.call_tool("inbox", dict(selection, wait=seconds))
    require(
        monotonic() >= deadline
        and missing.isError is True
        and _same_json(missing.structuredContent, REPLY_TIMEOUT),
        "Expected a timeout for the outstanding recipient",
    )


async def _check_recipient_wait(session, access, local):
    """Exercise the installed CLI behind the MCP schema without granting write access."""
    question = await asyncio.to_thread(
        local,
        "send",
        "demo",
        "--from",
        "reader",
        "--to",
        "dev",
        "docs",
        "--key",
        "review",
        body="Ready for review?",
    )
    parent = question["id"]

    async def answer(role, text):
        result = await asyncio.to_thread(
            local,
            "reply",
            "demo",
            str(parent),
            "--as",
            role,
            "--key",
            "reviewed",
            body=text,
        )
        return result["id"]

    # A server ignoring the author would return the first answer immediately.
    first = await answer("dev", "Work in progress")
    selection = dict(replies_from="docs", limit=1)
    await _expect_reply_timeout(session, **selection, replies_to=parent)

    text = "Docs ready"
    last = await answer("docs", text)
    pending = dict(id=last, source="docs", to=["reader"], text=text, reply_to=parent)
    expected = _reader_page(access, pending)
    for selector in (dict(replies_to=parent), dict(replies_to_key="review")):
        page = await call(session, "inbox", **selector, **selection, wait=2)
        require(_same_json(page, expected), "Unexpected recipient reply")
    for mid in (first, last):
        stored = await asyncio.to_thread(local, "status", "demo", str(mid))
        receipt = dict(id=mid, recipients={"reader": "pending"})
        require(_same_json(stored, receipt), "Recipient wait changed a receipt")
    return first, pending


async def _check_pending_replies(session, access, local, first, pending):
    """Simulate another session handling two replies from a saved list."""
    # Only the temporary CLI writes, including when the MCP reader is read-only.
    update = await asyncio.to_thread(
        local,
        "reply",
        "demo",
        str(pending["reply_to"]),
        "--as",
        "dev",
        "--key",
        "update",
        body="Tests ready",
    )
    last = update["id"]
    ids = [last, pending["id"], first]
    await asyncio.to_thread(local, "ack", "demo", str(first), "--as", "reader")
    followup = await asyncio.to_thread(
        local,
        "reply",
        "demo",
        str(last),
        "--as",
        "reader",
        "--key",
        "follow-up",
        body="Which tests?",
    )
    page = await call(session, "inbox", only=ids, pending_replies=True)
    expected = _reader_page(access, pending)
    require(
        _same_json(page, dict(expected, handled_ids=[last, first])),
        "Unexpected pending replies",
    )
    # The only pending reply sits between two handled ones. A one-item page
    # must skip the first and have no continuation for the last.
    for selector in (
        dict(replies_to=pending["reply_to"]),
        dict(replies_to_key="review"),
    ):
        page = await call(session, "inbox", **selector, limit=1, pending_replies=True)
        require(_same_json(page, expected), "Unexpected pending reply page")

    def receipt(mid, state, replies):
        return dict(id=mid, recipients={"reader": state}, reply_ids={"reader": replies})

    receipts = [
        receipt(last, "answered", [followup["id"]]),
        receipt(pending["id"], "pending", []),
        receipt(first, "acknowledged", []),
    ]
    await _check_reply_receipts(local, receipts)
    return receipts


async def _check_reply_receipts(local, receipts):
    # A correct-looking page can still hide a write. Check the exact stored
    # statuses and follow-up IDs independently of the MCP server.
    ids = [str(row["id"]) for row in receipts]
    stored = await asyncio.to_thread(
        local, "statuses", "demo", *ids, "--as", "reader", "--own-replies"
    )
    require(_same_json(stored, dict(statuses=receipts)), "Reply receipts changed")


async def _check_pending_recipient_wait(session, access, local, parent, receipts):
    """A saved wait must skip handled replies even when another role has pending mail."""
    selection = dict(replies_from="dev", pending_replies=True, limit=1)
    # Both dev replies were handled. Only docs has a pending reply.
    await _expect_reply_timeout(session, **selection, replies_to_key="review")

    text = "Final review ready"
    new = await asyncio.to_thread(
        local, "reply", "demo", str(parent), "--as", "dev", "--key", "final", body=text
    )
    mid = new["id"]
    expected = _reader_page(
        access, dict(id=mid, source="dev", to=["reader"], text=text, reply_to=parent)
    )
    for selector in (dict(replies_to=parent), dict(replies_to_key="review")):
        page = await call(session, "inbox", **selector, **selection, wait=2)
        require(_same_json(page, expected), "Unexpected pending recipient reply")

    latest = dict(id=mid, recipients={"reader": "pending"}, reply_ids={"reader": []})
    snapshot = [*receipts, latest]
    await _check_reply_receipts(local, snapshot)
    return snapshot


async def _check_acknowledgment(reader, local, question, controls):
    """Check the write before a reply can change the same state to answered."""
    mid = question["id"]
    ack = await call(reader, "acknowledge", message_id=mid)
    expected = dict(id=mid, role="reader", status="acknowledged")
    require(_same_json(ack, expected), "Unexpected acknowledgment")
    acknowledged = dict(question, recipients={"reader": "acknowledged"})
    await _check_reply_receipts(local, [acknowledged, *controls])


async def _check_sent_questions(reader, local, original, foreign):
    saved = await call(reader, "sent_question", message_id=original)
    first = dict(id=original, text="Ready for review?")
    require(_same_json(saved, first), "Unexpected sent question")
    # Seed a second original through the disposable CLI even for a read-only client.
    new = await asyncio.to_thread(
        local,
        "send",
        "demo",
        "--from",
        "reader",
        "--to",
        "dev",
        "--key",
        "review-next",
        body="Next review?",
    )
    latest = dict(id=new["id"], text="Next review?")
    batch = await call(reader, "sent_question", message_ids=[new["id"], original])
    require(
        _same_json(batch, dict(messages=[latest, first])),
        "Unexpected sent question order",
    )
    for selector in (dict(message_id=foreign), dict(message_ids=[original, foreign])):
        denied = await reader.call_tool("sent_question", selector)
        require(
            denied.isError and denied.structuredContent == LOOKUP_UNAVAILABLE,
            "Unexpected sender scope",
        )


async def round_trip(root, access, progress=None, *, read_sent=False):
    if progress is None:
        progress = _CheckProgress()
    local = isolated_mailbox(root)
    local("create", "demo", "sender", "reader", "dev", "docs")
    progress.stage = "send_question"
    earlier, answer_id = await asyncio.to_thread(_answered_question, local)
    db = root / "demo.db"
    config = server(db, "demo", "reader", access, read_sent=read_sent)
    read_tools = {"inbox", "resume", "status"}
    expected = read_tools.copy()
    if read_sent:
        expected.add("sent_question")
    if access != "read":
        expected.update(("acknowledge", "reply"))
    if access == "write":
        expected.add("send")
        async with progress.session(
            root, server(db, "demo", "sender", access), "send_question"
        ) as sender:
            note = dict(to=["reader"], key="question", text="Test question")
            sent = await call(sender, "send", **note)
            mid = sent["id"]
            require(not sent["duplicate"], "Unexpected duplicate question")
            progress.stage = "retry_send"
            retried = await call(sender, "send", **note)
            require(retried == dict(id=mid, duplicate=True), "Send retry mismatch")
    else:
        mid = _send_question(local, "question", "Test question")

    async with progress.session(root, config, "receive") as reader:
        names = await _check_reader_tools(reader, expected, progress)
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
        require(_same_json(inbox, _question_page(access, mid)), "Inbox mismatch")
        state = await call(reader, "status", message_id=mid)
        require(state["recipients"] == {"reader": "pending"}, "Unexpected receipt")
        # A new server can advertise keys while invoking an older CLI. Both
        # another role's key and an unused key must be misses for this reader.
        progress.stage = "key_scope"
        result = await call(reader, "status", keys=["question", "unused"], details=True)
        misses = [dict(index=i, code="lookup_not_found") for i in range(2)]
        require(
            _same_json(result, dict(statuses=misses)), "Unexpected reader key scope"
        )
        progress.stage = "unanswered"
        await _check_unanswered(reader, access, mid, earlier)
        # Check storage independently. A plausible page could hide a changed
        # receipt or a second reply to an already answered question.
        stored = await asyncio.to_thread(
            local,
            "statuses",
            "demo",
            str(mid),
            str(earlier),
            "--as",
            "sender",
            "--details",
        )
        expected_receipts = [
            dict(id=mid, recipients={"reader": "pending"}, reply_ids={"reader": []}),
            dict(
                id=earlier,
                recipients={"reader": "answered"},
                reply_ids={"reader": [answer_id]},
            ),
        ]
        require(
            _same_json(stored, dict(statuses=expected_receipts)),
            "Handoff receipts changed",
        )
        progress.stage = "recipient_wait"
        first_id, pending = await _check_recipient_wait(reader, access, local)
        progress.stage = "pending_replies"
        receipts = await _check_pending_replies(
            reader, access, local, first_id, pending
        )
        progress.stage = "pending_recipient_wait"
        # Include the original question first in the last read before the write.
        question, *controls = await _check_pending_recipient_wait(
            reader, access, local, pending["reply_to"], [*expected_receipts, *receipts]
        )
        report = dict(
            tools=names,
            inbox="verified",
            unanswered="verified",
            pending_replies="verified",
            recipient_wait="verified",
            pending_recipient_wait="verified",
            replies_to="advertised",
            replies_to_key="advertised",
            status_keys="advertised",
            own_replies="advertised",
            reply="disabled",
            send="verified" if access == "write" else "disabled",
        )
        if read_sent:
            progress.stage = "sent_question"
            await _check_sent_questions(reader, local, pending["reply_to"], mid)
            report.update(sent_question="verified", sent_question_batch="verified")
        if access == "read":
            return report
        progress.stage = "acknowledge"
        await _check_acknowledgment(reader, local, question, controls)
        progress.stage = "reply"
        response = dict(
            message_id=mid, text="Test answer", key="answer", if_unanswered=True
        )
        first = await call(reader, "reply", **response)
        require(first["duplicate"] is False, "Unexpected duplicate")

    async with progress.session(root, config, "retry_reply") as reconnected:
        again = await call(reconnected, "reply", **response)
        require(again == {"id": first["id"], "duplicate": True}, "Retry mismatch")
        progress.stage = "if_unanswered"
        # A second key would create a follow-up if the flag were ignored.
        blocked = await reconnected.call_tool(
            "reply", dict(response, key="other-answer")
        )
        require(
            blocked.isError is True
            and blocked.structuredContent
            == CollectionError("reply_already_recorded").report,
            "Expected an explicit refusal for a second key",
        )
        progress.stage = "verify_reply"
        state = await call(reconnected, "status", message_id=mid)
        require(state["recipients"] == {"reader": "answered"}, "Missing reply state")
        progress.stage = "own_replies"
        own = await call(reconnected, "status", message_id=mid, own_replies=True)
        require(
            own
            == dict(
                id=mid,
                recipients={"reader": "answered"},
                reply_ids={"reader": [first["id"]]},
            )
            and type(own["id"]) is int
            and type(own["reply_ids"]["reader"][0]) is int,
            "Could not recover the recipient's own reply ID",
        )
        progress.stage = "verify_reply"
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
    report.update(
        reply="verified",
        reconnect="verified",
        retry="deduplicated",
        if_unanswered="verified",
        own_replies="verified",
    )
    if access == "write":
        progress.stage = "prepare_filter"
        note_id, other = await asyncio.to_thread(
            _add_filter_controls, local, first["id"]
        )
        # The original sender process is gone. Recover from the question ID alone.
        async with progress.session(
            root, server(db, "demo", "sender", "read"), "reply_lookup"
        ) as restored:
            await _check_reader_tools(restored, read_tools, progress)
            state = await call(restored, "status", message_id=mid, details=True)
            require(
                state
                == dict(
                    id=mid,
                    recipients={"reader": "answered"},
                    reply_ids={"reader": [first["id"]]},
                ),
                "Direct reply IDs mismatch",
            )
            only = state["reply_ids"]["reader"][0]
            selected = await call(restored, "inbox", only=only)
            require(selected["messages"] == replies, "Recovered reply mismatch")
            progress.stage = "reply_filter"
            await _check_reply_filter(restored, replies[0])
            await _check_reply_filter(restored, other)
            progress.stage = "reply_key_filter"
            await _check_reply_filter(restored, replies[0], key=note["key"])
            await _check_reply_filter(restored, other, key="other")
            progress.stage = "recover_by_keys"
            await _check_key_recovery(
                restored, "read", [("other", other), (note["key"], replies[0])]
            )
        # Check stored receipts independently of the server under test.
        progress.stage = "verify_receipts"
        ids = (first["id"], note_id, other["id"])
        stored = await asyncio.to_thread(
            local, "statuses", "demo", *map(str, ids), "--as", "reader"
        )
        require(
            stored["statuses"]
            == [
                dict(id=rid, recipients={"sender": status})
                for rid, status in zip(ids, ("acknowledged", "pending", "pending"))
            ],
            "Reading changed a delivery",
        )
        report.update(
            reply_lookup="verified",
            reply_filter="verified",
            reply_key_filter="verified",
            status_keys="verified",
        )
    return report


def _new_review_id(result):
    mid = result["id"]
    require(
        type(mid) is int and 0 < mid <= MAX_ID and result["duplicate"] is False,
        "Expected a new message",
    )
    return mid


def _review_reply_ids(rows, ids):
    require(_same_json([r["id"] for r in rows], ids), "Unexpected status order")
    require(
        all(r["recipients"] == {"reviewer": "answered"} for r in rows),
        "Unanswered review",
    )
    groups = [r["reply_ids"]["reviewer"] for r in rows]
    require(all(len(group) == 1 for group in groups), "Missing or duplicate reply")
    selected = [group[0] for group in groups]
    require(
        all(
            type(rid) is int and mid < rid <= MAX_ID for mid, rid in zip(ids, selected)
        ),
        "Invalid reply ID",
    )
    require(len(set(selected)) == len(ids), "One answer matched multiple questions")
    return selected


def _review_answer(reviews, mid, rid):
    return dict(
        id=rid, source="reviewer", to=["lead"], text=reviews[mid][1], reply_to=mid
    )


async def _recover_replies(lead, reviews):
    """Use the original questions, with no reply IDs from the reviewer."""
    ids = sorted(reviews)
    state = await call(lead, "status", message_ids=ids, details=True)
    selected = _review_reply_ids(state["statuses"], ids)
    inbox = await call(lead, "inbox", only=selected)
    expected = [_review_answer(reviews, mid, rid) for rid, mid in zip(selected, ids)]
    require(_same_json(inbox["messages"], expected), "Recovered the wrong answers")
    return selected


class CheckFailed(ValueError):
    """Only report known check stages, never SDK exceptions or tool results."""

    label = "Temporary MCP check"
    prefix = "mcp_check"
    read = {
        "sent_question": "Use matching CLI and MCP versions. Run python link.py check --read-sent to verify single, ordered batch and denied reads.",
        "create_mailbox": "Check temporary directory access and run python link.py demo.",
        "open_session": "Check requirements-mcp.txt in the same Python environment and retry python link.py check.",
        "send_question": "Run python link.py demo to check local delivery, then retry the MCP check.",
        "receive": "Check the reader's tools, role and inbox with python link.py check.",
        "reply_schema": "Use matching mailbox_mcp.py and link.py files. Check that inbox lists optional replies_to (integer) and replies_to_key (string).",
        "unanswered_schema": "Use matching mailbox_mcp.py, mail_check.py and link.py files. Check that inbox lists unanswered as an optional boolean with default false.",
        "unanswered": "Use matching mailbox_mcp.py, mail_check.py and link.py files. Check that inbox(only=..., unanswered=true) skips answered questions, returns their IDs in answered_ids and leaves receipts unchanged.",
        "pending_replies_schema": "Use matching mailbox_mcp.py, mail_check.py and link.py files. Check that inbox lists pending_replies as an optional boolean with default false.",
        "pending_replies": "Use matching mailbox_mcp.py, mail_check.py and link.py files. Check inbox --pending-replies by parent ID and key before paging. Only exact reply lists include handled_ids. All reads must leave receipts unchanged.",
        "recipient_wait_schema": "Use matching mailbox_mcp.py, mail_check.py and link.py files. Check that inbox lists optional replies_from (1-64 characters) and wait (1-240 whole seconds).",
        "recipient_wait": "Use matching mailbox_mcp.py, mail_check.py and link.py files. With replies_from and wait, expect reply_timeout only after the full wait. Check both question ID and retry key and leave receipts unchanged.",
        "pending_recipient_wait": "Check pending_replies with replies_from and wait. Expect reply_timeout only after the full wait for handled replies, then only the new reply by question ID and retry key. Leave receipts unchanged.",
        "key_schema": "Use matching mailbox_mcp.py and link.py files. Check that status lists optional keys for 1-100 distinct strings of 1-128 characters.",
        "key_scope": "Check that link.py supports lookup-many. Another sender's key and an unused key must each return lookup_not_found for the reader.",
        "own_replies": "Use matching mailbox_mcp.py and link.py files. Check that status accepts own_replies=true for one addressed message and returns only this role's reply IDs.",
        "cleanup": "Check temporary directory permissions and whether a child still holds the database.",
    }
    reply = {
        "acknowledge": "Check the question ID and reader role. Only that question should change from pending to acknowledged. No reply was requested.",
        "reply": "Run python link.py check --reply-only and check the reply references the original question.",
        "retry_reply": "Check that retrying the same reply key and text returns the original reply ID.",
        "if_unanswered": "Use matching mailbox_mcp.py, file_drop.py and link.py files. With if_unanswered=true a second key must return reply_already_recorded.",
        "verify_reply": "Check for one stored reply and an answered receipt on the original question.",
    }
    write = {
        "retry_send": "Check that retrying the same question and key returns the original message ID.",
        "prepare_filter": "Run python link.py demo and check that the temporary mailbox accepts new messages.",
        "reply_lookup": "Compare status reply_ids with inbox(only=id) after reconnecting as the sender.",
        "reply_filter": "Check that inbox(replies_to=parent) returns only that parent's answer, including after acknowledgment.",
        "reply_key_filter": "Compare inbox(replies_to_key=key) with the direct replies for the same sender and question ID.",
        "recover_by_keys": "Check status(keys=..., details=true) for ordered receipts, a missing key from another sender and matching replies via inbox(only=...).",
        "verify_receipts": "Check that reading leaves the first answer acknowledged and the note and second answer pending.",
    }
    hints = {**read, **reply, **write}

    @classmethod
    def stages(cls, access):
        yield from cls.read
        if access in ("reply-only", "write"):
            yield from cls.reply
        if access == "write":
            yield from cls.write

    def __init__(self, stage, *, timed_out):
        reason = "timed out" if timed_out else "failed"
        super().__init__(f"{self.label} {reason} at {stage}.")
        self.report = {
            "error": str(self),
            "code": self.prefix + ("_timeout" if timed_out else "_failed"),
            "check": "failed",
            "stage": stage,
            "hint": self.hints[stage],
        }


class BatchCheckFailed(CheckFailed):
    label = "Temporary MCP batch check"
    prefix = "batch_check"
    hints = {
        "key_schema": CheckFailed.read["key_schema"],
        "recover_by_keys": CheckFailed.write["recover_by_keys"],
        "create_mailbox": "Check temporary directory access and run python link.py demo.",
        "open_session": "Check requirements-mcp.txt in this virtual environment and run python link.py check.",
        "send_questions": "Run python link.py check --write to test sending one question first.",
        "reply": "Check that both questions have one stored answer before retrying.",
        "own_replies": "Check that status supports message_ids with own_replies=true and returns this role's reply IDs in the requested question order.",
        "retry_reply": "Check for the original integer reply ID and the JSON boolean true in duplicate.",
        "recover_replies": "Compare status reply_ids with each reply_to. No acknowledgment was requested.",
        "acknowledge": "Check both stored receipts before retrying and verify the unrelated note stays pending.",
        "recover_after_ack": "Receipts were stored. Look up the replies by question ID again before repeating the acknowledgment.",
        "retry_ack": "Check the integer receipt IDs in request order and verify that outstanding work stayed the same.",
        "verify_storage": "Compare CLI reply IDs and delivery states before and after the retries.",
        "cleanup": "Check temporary directory permissions and whether a child still holds the database.",
    }


class FileCheckFailed(CheckFailed):
    label = "Temporary file and MCP check"
    prefix = "file_check"
    hints = {
        "create_mailbox": CheckFailed.read["create_mailbox"],
        "open_session": CheckFailed.read["open_session"],
        "prepare_file": "Run python link.py demo --file to check the temporary file handoff.",
        "file_first": "Check the first guarded file collection with python link.py demo --file.",
        "mcp_guard": "After file collection, MCP reply with if_unanswered must return reply_already_recorded.",
        "mcp_first": "Check the first MCP reply with python link.py check --reply-only.",
        "file_guard": "After an MCP answer, collect --if-unanswered must return reply_already_recorded.",
        "retry_reply": "Check that both winning routes return the original reply ID on retry.",
        "verify_storage": "Compare the sender's direct replies and the file receipts for both questions.",
        "cleanup": CheckFailed.read["cleanup"],
    }


class _CheckProgress:
    # Keep the stage outside the SDK's task groups. They can wrap failures,
    # and the outer timeout can cancel the check before it returns.
    stage = "create_mailbox"

    @asynccontextmanager
    async def session(self, root, config, stage):
        self.stage = "open_session"
        async with client(root, config) as session:
            self.stage = stage
            yield session
            # Keep the active stage on failure or cancellation. Only a clean
            # return from the body starts closing the session.
            stage, self.stage = self.stage, "cleanup"
        self.stage = stage


async def batch_round_trip(root, progress):
    """Discard two completed tool results and verify both writes across restarts."""
    local = isolated_mailbox(root)
    await asyncio.to_thread(local, "create", "demo", "lead", "reviewer")
    room = partial(server, root / "demo.db", "demo")
    cases = [("Tests passing?", "Tests passed."), ("Guide ready?", "Guide ready.")]
    tokens = [f"review-{n}" for n in range(len(cases))]
    async with progress.session(root, room("lead", "write"), "send_questions") as lead:
        sent = await asyncio.gather(
            *(
                call(lead, "send", to=["reviewer"], key=key, text=question)
                for key, (question, _) in zip(tokens, cases)
            )
        )
    ids = [_new_review_id(item) for item in sent]
    reviews = dict(zip(ids, cases))
    require(len(reviews) == len(cases), "Expected distinct review questions")
    earlier, later = sorted(reviews)
    # gather returns results in submission order, which can differ from ID order.
    keys = dict(zip(ids, tokens))

    async with progress.session(root, room("reviewer", "write"), "reply") as reviewer:
        requests = await call(reviewer, "inbox", only=[later, earlier])
        expected = [
            dict(
                id=mid,
                source="lead",
                to=["reviewer"],
                text=reviews[mid][0],
                reply_to=None,
            )
            for mid in (later, earlier)
        ]
        require(
            _same_json(requests["messages"], expected),
            "Selected the wrong review questions",
        )
        answer = dict(message_id=later, key="first-answer", text=reviews[later][1])
        # Simulate losing the result after the tool has completed. The next
        # reviewer session can replay the request without knowing its reply ID.
        await call(reviewer, "reply", **answer)
        note = await call(
            reviewer, "send", to=["lead"], key="note", text="Meeting moved."
        )
        last = await call(
            reviewer,
            "reply",
            message_id=earlier,
            key="last-answer",
            text=reviews[earlier][1],
        )
        note_id, last_id = _new_review_id(note), _new_review_id(last)

    # Observe the database from independent CLI processes before each retry.
    # A retry that performed the first successful write must not pass this test.
    read_answers = partial(
        local, "statuses", "demo", str(earlier), str(later), "--as", "lead", "--details"
    )
    saved = await asyncio.to_thread(read_answers)
    stored = _review_reply_ids(saved["statuses"], [earlier, later])
    require(
        stored[1] < note_id < stored[0] == last_id,
        "Expected two replies and an intervening note",
    )

    async with progress.session(
        root, room("reviewer", "reply-only"), "own_replies"
    ) as restarted:
        # Both questions in this fixture went only to the reviewer. Compare
        # against the sender's receipts in reverse order before retrying.
        own = await call(
            restarted, "status", message_ids=[later, earlier], own_replies=True
        )
        require(
            _same_json(own, {"statuses": saved["statuses"][::-1]}),
            "Recipient batch did not match the sender's records",
        )
        progress.stage = "retry_reply"
        retry = await call(restarted, "reply", **answer)
        require(
            _same_json(retry, dict(id=stored[1], duplicate=True)),
            "Reply retry mismatch",
        )

    lead_config = room("lead", "reply-only")
    async with progress.session(root, lead_config, "recover_replies") as restored:
        await _check_batch_reader(restored, progress)
        selected = await _recover_replies(restored, reviews)
        require(selected == stored, "Wrong direct replies")
        before = await call(restored, "resume")
        pending = [dict(id=note_id, source="reviewer", status="pending")]
        require(
            _same_json([r["id"] for r in before["replies"]], selected)
            and _same_json(before["incoming"], pending),
            "Unexpected pending replies",
        )
        progress.stage = "acknowledge"
        await call(restored, "acknowledge", message_ids=selected)

    # The reviewer sent the replies and note. The lead's resume alone cannot
    # distinguish an acknowledged reply from an answered one.
    deliveries = [*selected, note_id]
    read_receipts = partial(
        local, "statuses", "demo", *map(str, deliveries), "--as", "reviewer"
    )
    receipts = await asyncio.to_thread(read_receipts)
    expected = [dict(id=rid, recipients={"lead": "acknowledged"}) for rid in stored]
    expected.append(dict(id=note_id, recipients={"lead": "pending"}))
    require(_same_json(receipts["statuses"], expected), "Unexpected stored receipts")

    async with progress.session(root, lead_config, "recover_after_ack") as returning:
        await _check_batch_reader(returning, progress)
        after = await call(returning, "resume")
        require(
            _same_json(after["incoming"], pending)
            and after["replies"] == []
            and after["waiting_on"] == [],
            "Unexpected work after acknowledgment",
        )

        recovered = await _recover_replies(returning, reviews)
        require(recovered == selected, "Reply selection changed after reconnect")
        progress.stage = "recover_by_keys"
        pairs = [
            (keys[mid], _review_answer(reviews, mid, rid))
            for mid, rid in ((later, stored[1]), (earlier, stored[0]))
        ]
        await _check_key_recovery(returning, "reply-only", pairs)
        progress.stage = "retry_ack"
        replay = await call(returning, "acknowledge", message_ids=recovered)
        expected = [dict(id=rid, role="lead", status="acknowledged") for rid in stored]
        require(
            _same_json(replay, dict(receipts=expected))
            and _same_json(await call(returning, "resume"), after),
            "Receipt retry changed the mailbox",
        )

    progress.stage = "verify_storage"
    final = await asyncio.to_thread(read_answers)
    require(_same_json(final, saved), "Stored answers changed on retry")
    final_receipts = await asyncio.to_thread(read_receipts)
    require(_same_json(final_receipts, receipts), "Stored receipts changed on retry")
    count = sum(len(row["reply_ids"]["reviewer"]) for row in final["statuses"])
    return dict(
        questions=len(reviews),
        recovered=len(recovered),
        duplicate_replies=count - len(reviews),
        own_replies="verified",
        status_keys="verified",
        acknowledged=len(replay["receipts"]),
        unselected=after["incoming"][0]["status"],
        reply_retry="deduplicated",
        ack_retry="verified",
        discarded_results=["reply", "acknowledge"],
    )


def _check_timed_out(exc):
    # Python 3.11+ SDK task groups may wrap a child process timeout more
    # than once. Do not hide any non-timeout failure in a mixed group.
    if isinstance(exc, getattr(builtins, "BaseExceptionGroup", ())):
        return all(_check_timed_out(child) for child in exc.exceptions)
    return isinstance(exc, (asyncio.TimeoutError, subprocess.TimeoutExpired))


def _run_mcp_check(access, batch, file=False, *, read_sent=False):
    progress = _CheckProgress()
    failure = CheckFailed
    try:
        with tempfile.TemporaryDirectory(prefix="mail-check-") as folder:
            root = Path(folder).resolve()
            if file:
                from file_demo import file_round_trip

                check = file_round_trip(root, progress)
            elif batch:
                check = batch_round_trip(root, progress)
            else:
                check = round_trip(root, access, progress, read_sent=read_sent)
            result = asyncio.run(asyncio.wait_for(check, 45))
            progress.stage = "cleanup"
    except Exception as exc:
        timed_out = _check_timed_out(exc)
        if file:
            failure = FileCheckFailed
        elif batch:
            failure = BatchCheckFailed
        raise failure(progress.stage, timed_out=timed_out) from None
    return result


def run_check(
    access: str, dsh: str | None, *, batch=False, file=False, read_sent=False
) -> dict:
    require(
        not read_sent or (not file and not batch and dsh is None),
        "Use --read-sent without --batch, --file or --dsh",
    )
    require(
        not file or (access == "reply-only" and not batch and dsh is None),
        "The file check requires --reply-only without --batch or --dsh",
    )
    require(
        not batch or (access == "write" and dsh is None),
        "The batch check requires --write without --dsh",
    )
    if find_spec("mcp") is None:
        raise MissingMcpSdk(access)
    result = _run_mcp_check(access, batch, file, read_sent=read_sent)
    if file:
        return dict(scope="temporary", access=access, file_mcp=result)
    if batch:
        return dict(scope="temporary", access=access, batch_mcp=result)
    report = dict(scope="temporary", access=access, independent_mcp=result)
    if dsh:
        with tempfile.TemporaryDirectory(prefix="mail-check-") as folder:
            from dsh_probe import probe

            # A separate empty database prevents cross-attribution of test replies.
            blank = Path(folder).resolve() / "dsh"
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
