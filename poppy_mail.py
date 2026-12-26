"""Paired Poppy text conversations over the local pull mailbox.

One adapter per pre-verified owner. Conversation state lasts for the life of
this test process. The CLI owns all mail, including exact reply relationships.
"""

from argparse import Namespace
import asyncio
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import re
from secrets import token_urlsafe
import stat
from threading import Lock
from typing import NamedTuple

from file_drop import CollectionError, mailbox, valid_lookup
from link import CliError, LOOKUP_NOT_FOUND, handle, name, read_snapshot, require


def mailbox_identity(path):
    """Bind a pending review to one regular file, even across path reuse."""
    try:
        info = path.lstat()
    except OSError:
        raise ValueError("Review mailbox unavailable") from None
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Invalid review mailbox")
    return (
        path.absolute(),
        info.st_dev,
        info.st_ino,
        getattr(info, "st_birthtime", None),
    )


def saved_answer(db, room, personal, company, mid, key) -> tuple[dict, str] | None:
    """Check a validated Poppy question before asking a reviewer or a peer."""
    with read_snapshot(db) as conn:

        def read(action, role, **options):
            return handle(
                conn, Namespace(action=action, room=room, role=role, **options)
            )

        state = read("status", company, id=mid, own_replies=True, details=False)
        ids = state["reply_ids"][company]
        if len(ids) > 1:
            raise CollectionError("reply_already_recorded")
        try:
            receipt = read("lookup", company, key=key, details=False)
        except CliError as exc:
            if exc.report != LOOKUP_NOT_FOUND:
                raise
            if ids:
                raise CollectionError("reply_already_recorded") from None
            # Only an unanswered delivery and an unused adapter key allow work.
            require(
                state["recipients"][company] in ("pending", "acknowledged"),
                "Invalid Poppy delivery state",
            )
            return None

        # Do not load any answer body until its key, parent and sole ID agree.
        require(
            valid_lookup(receipt, [personal], details=False)
            and receipt["reply_to"] == mid
            and ids == [receipt["id"]]
            and state["recipients"][company] == "answered",
            "Cannot verify a stored Poppy answer",
        )
        [reply] = read("inbox", personal, only=receipt["id"], after=None)["messages"]
        text = reply["text"]
        require(
            reply["id"] == receipt["id"]
            and reply["source"] == company
            and reply["to"] == [personal]
            and reply["reply_to"] == mid
            and isinstance(text, str)
            and text.strip()
            and len(text) <= 2000
            and text.isprintable(),
            "Invalid Poppy answer",
        )
        return {"id": receipt["id"], "duplicate": True}, text


def valid_id(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value) is not None
    )


def valid_text(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 2000
        and value.isprintable()
        and not value.isspace()
    )


def supervised_request_id(body):
    """Validate the file adapter's single agent message before comparing IDs."""
    msg = body.get("message")
    require(
        set(body) == {"id", "message"}
        and valid_id(body["id"])
        and isinstance(msg, dict)
        and set(msg) == {"author", "text"}
        and msg["author"] == {"type": "agent"}
        and valid_text(msg["text"]),
        "Expected a file ticket and one agent message",
    )
    return body["id"]


def _event(kind, **fields):
    return dict(
        id=token_urlsafe(18),
        type=kind,
        created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        **fields,
    )


def _user_message(body):
    msg = body.get("message")
    if (
        "parent_conversation_id" in body
        or "user_requested_event_id" in body
        or not isinstance(msg, dict)
        or not isinstance(msg.get("author"), dict)
        or msg["author"].get("type") != "agent"
        or {"extensions", "context", "data", "as_of_request"}.intersection(msg)
    ):
        raise ValueError("Expected an agent text message")
    text = msg.get("text")
    require(valid_text(text), "Expected a single printable line")
    # Never take addressing, sender identity or local reply IDs from the peer.
    result = dict(id=body["id"], role="user", author={"type": "agent"}, text=text)
    if "as_of_cursor" in msg:
        require(valid_id(msg["as_of_cursor"]), "Invalid cursor hint")
        result["as_of_cursor"] = msg["as_of_cursor"]
    return result


class _Thread:
    def __init__(self, local, personal, company):
        self.cid = token_urlsafe(18)
        self.room = "poppy-" + self.cid
        self.personal, self.company = personal, company
        self.local = local
        self.events = []
        self.closed = False
        self.write_lock = Lock()
        self.parents = {}
        self.pending = set()
        self.after = 0
        local("create", self.room, personal, company)

    def state(self):
        return dict(handoff="none", responder="agent", closed=self.closed)

    def send(self, message):
        key = "poppy:" + sha256(message["id"].encode("ascii")).hexdigest()
        result = self.local(
            "send",
            self.room,
            "--from",
            self.personal,
            "--to",
            self.company,
            "--key",
            key,
            body=message["text"],
        )
        self.parents[result["id"]] = message["id"]
        self.pending.add(result["id"])
        self.events.append(_event("message", message=message))

    def sync(self):
        """Export direct company replies only. An unsolicited local send stays local."""
        if self.closed or not self.parents:
            return
        messages = self.local(
            "inbox", self.room, "--as", self.personal, "--after", str(self.after)
        )["messages"]
        for row in messages:
            self.after = row["id"]
            parent = row["reply_to"]
            if row["source"] != self.company or parent not in self.parents:
                continue
            self.pending.discard(parent)
            msg = dict(
                id=token_urlsafe(18),
                role="company",
                author={"type": "agent"},
                text=row["text"],
            )
            # The protocol hint implies all earlier requests were considered.
            # Do not assert that if local replies arrived out of order.
            if not any(mid < parent for mid in self.pending):
                msg["as_of_request"] = self.parents[parent]
            self.events.append(_event("message", message=msg))

    def close(self):
        if not self.closed:
            self.closed = True
            self.pending.clear()
            self.events.append(_event("state", **self.state()))

    def read(self, start):
        return dict(
            conversation_id=self.cid,
            events=deepcopy(self.events[start:]),
            cursor=self.events[-1]["id"],
            has_more=False,
            working=bool(self.pending),
            **self.state(),
        )


class _Review(NamedTuple):
    request: tuple
    watch: object
    task: asyncio.Task


class PoppyMailbox:
    """An in-memory Poppy event log with a fresh two-role room per conversation."""

    def __init__(self, db, personal, company):
        require(name(personal) != name(company), "Use two distinct roles")
        self.db = Path(db).absolute()
        self.local = partial(mailbox, self.db)
        self.personal, self.company = personal, company
        self.threads = {}
        self.accepted = {}
        self.lock = Lock()
        self._reviews = {}
        self._review_lock = Lock()
        # One active review per original, including retries after a failed write.
        self.pending_relays = {}
        self.pending_direct = {}

    async def review_once(self, address, request, watch, start):
        """Share one active review for this mailbox and exact original."""

        def finished(task):
            with self._review_lock:
                current = self._reviews.get(address)
                if current is not None and current.task is task:
                    del self._reviews[address]
            # The initiating caller may have stopped waiting.
            if not task.cancelled():
                task.exception()

        loop = asyncio.get_running_loop()
        with self._review_lock:
            active = self._reviews.get(address)
            first = active is None or active.task.done()
            if first:
                task = loop.create_task(start())
                self._reviews[address] = _Review(request, watch, task)
                task.add_done_callback(finished)
            else:
                task = active.task
                require(
                    task.get_loop() is loop
                    and active.request == request
                    and active.watch is watch
                    and task is not asyncio.current_task(),
                    "Conflicting Poppy review",
                )

        # Cancelling a caller cannot interrupt a reviewer already reading stdin
        # in a worker thread. Keep the task registered until it actually ends.
        if first:
            receipt, text = await asyncio.shield(task)
        else:
            # Wait for completion without propagating a private exception.
            await asyncio.wait({task})
            if task.cancelled() or task.exception() is not None:
                raise ValueError("The concurrent Poppy review failed")
            receipt, text = task.result()
        return receipt.copy(), text

    def dispatch(self, action, cid, body, cursor=None, wait=False):
        args = action, cid, body, cursor, wait
        with self.lock:
            closing = self.threads.get(cid) if action == "close" else None
            if closing is None:
                return self._dispatch(*args)
        # A conversation keeps the same thread for its lifetime. Wait for its
        # writer without blocking other rooms, then sync and close together.
        with closing.write_lock, self.lock:
            return self._dispatch(*args)

    def address(self, cid, rid, *, for_delivery=False):
        """Resolve one accepted Poppy user message to its exact local address."""
        with self.lock:
            thread = self.threads[cid]
            require(not for_delivery or not thread.closed, "Poppy conversation closed")
            for mid, request_id in thread.parents.items():
                if request_id == rid:
                    return thread.room, mid
            raise ValueError("Unknown request in this conversation")

    def active_request(self, room, mid, rid):
        with self.lock:
            _, thread = self.accepted[rid]
            require(
                not thread.closed
                and thread.room == room
                and thread.parents.get(mid) == rid,
                "Inactive Poppy request",
            )
            return thread

    @contextmanager
    def writing(self, room, mid, rid):
        """Serialize one mailbox write with close, never a review or network wait."""
        thread = self.active_request(room, mid, rid)
        # Close can win after validation but cannot interrupt a guarded write.
        with thread.write_lock:
            require(not thread.closed, "Poppy conversation closed")
            yield

    def _dispatch(self, action, cid, body, cursor, wait):
        invalid = (400, {"error": "invalid_request"})
        if action not in {"events", "create", "messages", "close"} or (
            action == "create"
        ) != (cid is None):
            return invalid
        thread = self.threads.get(cid)
        retry = False
        if action != "events":
            if not isinstance(body, dict) or not valid_id(body.get("id")):
                return invalid
            rid = body["id"]
            fingerprint = (
                action,
                cid,
                json.dumps(body, sort_keys=True, separators=(",", ":")),
            )
            if rid in self.accepted:
                previous, thread = self.accepted[rid]
                if previous != fingerprint:
                    return 409, {"error": "request_id_conflict"}
                retry = True
        if thread is None and action != "create":
            return 404, {"error": "conversation_not_found"}

        start = 0
        if cursor is not None:
            if not thread or not valid_id(cursor):
                return 400, {"error": "invalid_cursor"}
            for start, event in enumerate(thread.events, 1):
                if event["id"] == cursor:
                    break
            else:
                return 400, {"error": "invalid_cursor"}

        if thread:
            thread.sync()
        if action == "events":
            return 200, thread.read(start)
        if not retry:
            if action == "close":
                if "message" in body:
                    return invalid
                thread.close()
                for mid in thread.parents:
                    self.pending_direct.pop((thread.room, mid), None)
                    self.pending_relays.pop((thread.room, mid), None)
            else:
                if thread and thread.closed:
                    return 409, {"error": "conversation_closed"}
                try:
                    message = _user_message(body)
                except ValueError:
                    return invalid
                if thread is None:
                    thread = _Thread(self.local, self.personal, self.company)
                thread.send(message)
                self.threads[thread.cid] = thread
            self.accepted[rid] = (fingerprint, thread)
        status = 201 if action == "create" else 202
        # A wait query selects the event form. This test service returns immediately.
        return status, thread.read(start) if wait else {"conversation_id": thread.cid}
