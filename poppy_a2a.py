"""Relay one existing Poppy mailbox question to a paired local A2A agent."""

import asyncio
import os
from secrets import token_urlsafe
from threading import Lock
from uuid import uuid4

from a2a.types import Role

from a2a_local import listening
from a2a_mail import MailPair
from a2a_peer import peer_client, send
from a2a_wire import direct_text, peer_context
from file_drop import mailbox
from link import require


_SKILL = "reviewed-reply"


async def relay(db, room, personal, company, mid, answer, *, scope, remote_db) -> dict:
    """Return the local receipt for a reviewed answer, with a fresh peer store."""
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
    remote_scope = uuid4()
    local = MailPair(
        db,
        room,
        personal,
        company,
        scope,
        incoming_context=peer_context(remote_scope, personal),
    )
    request = await asyncio.to_thread(local.request, mid)
    message_id = request.message.message_id
    question = direct_text(request.message, Role.ROLE_USER)
    supplied = []
    receiving = Lock()

    def respond(text):
        require(text == question and not supplied, "Unexpected repeated invocation")
        supplied.append(answer(text) if callable(answer) else answer)
        return supplied[0]

    def receive(pair, message):
        # Check before persisting anything, including when replaying a saved reply.
        require(
            message.message_id == message_id
            and direct_text(message, Role.ROLE_USER) == question,
            "Unexpected A2A question",
        )
        # Serialize simultaneous retries for this one reviewed question.
        with receiving:
            return pair.receive(message, respond)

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
    )
    skill = (_SKILL, "Return a reviewed answer to one paired question.", receive)
    token = token_urlsafe(32)
    async with listening(company, remote, token, skill=skill) as port:
        options = {"read_timeout": 150} if callable(answer) else {}
        async with peer_client(port, token, **options) as (card, client):
            require(
                card.name == company and card.skills[0].id == _SKILL,
                "Unexpected A2A agent or skill",
            )
            first = await send(client, request)
            retry = await asyncio.to_thread(local.request, mid)
            require(retry == request, "Local question changed")
            reply = await send(client, retry)
            require(
                first == reply and [direct_text(reply, Role.ROLE_AGENT)] == supplied,
                "Unexpected A2A reply",
            )
    return await asyncio.to_thread(local.accept, mid, reply)
