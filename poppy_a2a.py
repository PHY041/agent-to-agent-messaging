"""Relay one existing Poppy mailbox question to a paired local A2A agent."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
import json
import os
from secrets import token_urlsafe
import sqlite3
from uuid import uuid4

from a2a.types import Role

from a2a_local import listening
from a2a_mail import AnswerWriteNotStarted, MailPair, received_key, reply_id
from a2a_peer import peer_client, send
from a2a_wire import direct_text, peer_context
from adapter_check import PoppyProgress
from file_drop import mailbox
from link import read_snapshot, require
from poppy_mail import mailbox_identity, saved_answer


_SKILL = "reviewed-reply"


@dataclass(repr=False)
class _PendingRelay:
    peer: MailPair
    peer_file: tuple
    binding: tuple
    watch: object
    send_started: bool = False
    reviewed: str | None = None
    write_not_started: bool = False

    def check_unsent(self, path):
        """Only our own fresh, unused peer can start without a stored question."""
        require(
            not self.send_started
            and self.reviewed is None
            and not self.write_not_started
            and mailbox_identity(path) == self.peer_file,
            "Changed relay before first send",
        )
        expected = (self.peer.room, json.dumps([self.peer.role, self.peer.peer]))
        try:
            with read_snapshot(path) as db:
                rooms = db.execute("SELECT name, roles FROM rooms LIMIT 2").fetchall()
                used = db.execute(
                    """SELECT EXISTS(SELECT 1 FROM messages)
                           OR EXISTS(SELECT 1 FROM deliveries)
                           OR EXISTS(SELECT 1 FROM exports)"""
                ).fetchone()[0]
                require(
                    rooms == [expected] and not used, "Changed unused relay mailbox"
                )
        except (OSError, sqlite3.Error):
            raise ValueError("Cannot verify unused relay mailbox") from None


@asynccontextmanager
async def _endpoint(company, remote, token, skill, in_memory):
    """Keep discovery and JSON-RPC on the selected transport for the whole turn."""
    if not in_memory:
        async with listening(company, remote, token, skill=skill) as port:
            yield port, {}
        return

    import httpx
    from a2a_service import service

    skill_id, description, receive = skill

    async def respond(message):
        return await asyncio.to_thread(receive, remote, message)

    port = 50123  # Part of the Agent Card URL only. No socket is bound.
    async with service(port, token, company, skill_id, description, respond) as app:
        yield port, {"transport": httpx.ASGITransport(app=app)}


async def relay(db, room, personal, company, mid, answer, *, scope, remote_db) -> dict:
    """Return just the local receipt, including on a verified local retry."""
    posted, _ = await relay_answer(
        db, room, personal, company, mid, answer, scope=scope, remote_db=remote_db
    )
    return posted


async def relay_answer(
    db,
    room,
    personal,
    company,
    mid,
    answer,
    *,
    scope,
    remote_db,
    pending=None,
    write_guard=nullcontext,
    interactive=False,
    watch=None,
    in_memory=False,
    progress=None,
) -> tuple[dict, str]:
    """Return the receipt and text without asking twice for a saved review."""
    require(type(mid) is int and mid > 0, "Expected a local question ID")
    require(
        callable(answer)
        or (
            isinstance(answer, str)
            and answer.strip()
            and answer.isprintable()
            and len(answer) <= 2000
        ),
        "Expected one printable answer",
    )
    address = (room, mid)
    attempt = pending.get(address) if pending is not None else None
    remote_scope = attempt.peer.scope if attempt else uuid4()
    local = MailPair(
        db,
        room,
        personal,
        company,
        scope,
        incoming_context=peer_context(remote_scope, personal),
        write_guard=write_guard,
    )
    request = await asyncio.to_thread(local.request, mid)
    message_id = request.message.message_id
    question = direct_text(request.message, Role.ROLE_USER)
    binding = (
        mailbox_identity(db),
        room,
        personal,
        company,
        mid,
        scope,
        message_id,
        question,
        interactive,
        in_memory,
    )
    if attempt:
        require(
            attempt.watch is watch and attempt.binding == binding,
            "Changed relay pairing",
        )
    saved = await asyncio.to_thread(
        saved_answer,
        db,
        room,
        personal,
        company,
        mid,
        received_key(reply_id(message_id)),
    )
    if saved is not None:
        require(callable(answer) or answer == saved[1], "Changed answer on retry")
        require(not attempt or saved[1] == attempt.reviewed, "Changed local answer")
        return saved

    retry_text = None
    if attempt and not attempt.send_started:
        await asyncio.to_thread(attempt.check_unsent, remote_db)
        remote = attempt.peer
    elif attempt:
        # The normal receiver can create an inbound message on a miss. First
        # prove this is still the exact request and review from our own run.
        require(
            mailbox_identity(remote_db) == attempt.peer_file, "Changed relay mailbox"
        )
        remote = attempt.peer
        # One refusal covers only one attempt. A later timeout or uncertain
        # lookup cannot inherit permission to repeat a previously blocked write.
        refused = attempt.write_not_started
        attempt.write_not_started = False
        stored = await asyncio.to_thread(remote.stored_answer, request.message)
        if refused and stored is None:
            retry_text = attempt.reviewed
        require(
            (stored == attempt.reviewed or retry_text is not None)
            and (
                attempt.reviewed is None
                or callable(answer)
                or answer == attempt.reviewed
            ),
            "Cannot verify the previous review",
        )
    else:
        try:
            os.close(os.open(remote_db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            raise ValueError("Use a fresh peer database") from None
        await asyncio.to_thread(mailbox, remote_db, "create", room, company, personal)
        remote = MailPair(
            remote_db,
            room,
            company,
            personal,
            remote_scope,
            incoming_context=peer_context(scope, company),
            write_guard=write_guard,
        )
        attempt = _PendingRelay(remote, mailbox_identity(remote_db), binding, watch)
        if pending is not None:

            def register():
                with write_guard():
                    pending[address] = attempt

            await asyncio.to_thread(register)

    def prepare_send(outbound):
        # Discovery can suspend. Recheck the file before the first send and
        # check for close before each attempt, including the replay.
        if not attempt.send_started:
            attempt.check_unsent(remote_db)
        with write_guard():
            require(outbound == request, "Local question changed")
            attempt.send_started = True

    def respond(text):
        nonlocal retry_text
        require(text == question, "Unexpected review question")
        if retry_text is not None:
            result, retry_text = retry_text, None
            return result
        require(attempt.reviewed is None, "Unexpected repeated invocation")
        result = answer(text) if callable(answer) else answer
        require(
            isinstance(result, str)
            and result.strip()
            and result.isprintable()
            and len(result) <= 2000,
            "Invalid reviewed answer",
        )
        attempt.reviewed = result
        return result

    def receive(pair, message):
        # Check before persisting anything, including when replaying a saved reply.
        require(
            attempt.send_started
            and pair is remote
            and message.message_id == message_id
            and direct_text(message, Role.ROLE_USER) == question,
            "Unexpected A2A question",
        )
        require(
            mailbox_identity(remote_db) == attempt.peer_file, "Changed relay mailbox"
        )
        # MailPair coordinates simultaneous retries of this request ID.
        try:
            return pair.receive(message, respond)
        except AnswerWriteNotStarted:
            if attempt.reviewed is not None:
                attempt.write_not_started = True
            raise

    skill = (_SKILL, "Return a reviewed answer to one paired question.", receive)
    token = token_urlsafe(32)
    if progress is None:
        progress = PoppyProgress()
    progress.stage = "a2a_start"
    async with _endpoint(company, remote, token, skill, in_memory) as (port, options):
        if callable(answer):
            options["read_timeout"] = 150
        progress.stage = "a2a_card"
        async with peer_client(port, token, **options) as (card, client):
            require(
                card.name == company and card.skills[0].id == _SKILL,
                "Unexpected A2A agent or skill",
            )
            progress.stage = "mailbox_reply"
            await asyncio.to_thread(prepare_send, request)
            progress.stage = "a2a_rpc"
            first = await send(client, request)
            progress.stage = "mailbox_reply"
            retry = await asyncio.to_thread(local.request, mid)
            await asyncio.to_thread(prepare_send, retry)
            progress.stage = "a2a_retry"
            reply = await send(client, retry)
            require(
                first == reply
                and direct_text(reply, Role.ROLE_AGENT) == attempt.reviewed,
                "Unexpected A2A reply",
            )
            progress.stage = "cleanup"
    progress.stage = "a2a_accept"
    posted = await asyncio.to_thread(local.accept, mid, reply)
    progress.stage = "mailbox_reply"
    return posted, attempt.reviewed
