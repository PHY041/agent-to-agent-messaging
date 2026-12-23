"""Paired Poppy text conversations over the local pull mailbox.

One adapter per pre-verified owner. Conversation state lasts for the life of
this test process. The CLI owns all mail, including exact reply relationships.
"""

from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import json
import re
from secrets import token_urlsafe
from threading import Lock

from file_drop import mailbox
from link import name, require


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value)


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
    require(
        isinstance(text, str)
        and text.strip()
        and len(text) <= 2000
        and text.isprintable(),
        "Expected a single printable line",
    )
    # Never take addressing, sender identity or local reply IDs from the peer.
    result = dict(id=body["id"], role="user", author={"type": "agent"}, text=text)
    if "as_of_cursor" in msg:
        require(_id(msg["as_of_cursor"]), "Invalid cursor hint")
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


class PoppyMailbox:
    """An in-memory Poppy event log with a fresh two-role room per conversation."""

    def __init__(self, db, personal, company):
        require(name(personal) != name(company), "Use two distinct roles")
        self.local = partial(mailbox, db)
        self.personal, self.company = personal, company
        self.threads = {}
        self.accepted = {}
        self.lock = Lock()

    def dispatch(self, action, cid, body, cursor=None, wait=False):
        with self.lock:
            return self._dispatch(action, cid, body, cursor, wait)

    def address(self, cid, rid):
        """Resolve one accepted Poppy user message to its exact local address."""
        with self.lock:
            thread = self.threads[cid]
            for mid, request_id in thread.parents.items():
                if request_id == rid:
                    return thread.room, mid
            raise ValueError("Unknown request in this conversation")

    def _dispatch(self, action, cid, body, cursor, wait):
        invalid = (400, {"error": "invalid_request"})
        if action not in {"events", "create", "messages", "close"} or (
            action == "create"
        ) != (cid is None):
            return invalid
        thread = self.threads.get(cid)
        retry = False
        if action != "events":
            if not isinstance(body, dict) or not _id(body.get("id")):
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
            if not thread or not _id(cursor):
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
