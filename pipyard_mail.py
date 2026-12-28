"""Copy one completed Pipyard exchange from a trusted local host. No discovery or sends."""

from argparse import Namespace
from hashlib import sha256
import json
from pathlib import Path
import re

from link import check_address, handle, mailbox_transaction, name, require

_RECEIPTS = {
    "worker": r"[a-f0-9]{32}",
    "codex": r"[a-f0-9]{16}",
    "claude": r"[a-f0-9]{12}:[0-9]{1,15}",
}
_FIELDS = {"id", "provider", "receipt", "key", "text"}


def _line(text, limit):
    return 0 < len(text) <= limit and text.strip() and text.isprintable()


def _record(value, fields):
    require(type(value) is dict, "Expected a private host record")
    row = value.copy()
    require(
        row.keys() == fields and all(type(v) is str for v in row.values()),
        "Incomplete host record",
    )
    return row


def _ticket(value):
    ticket = _record(value, _FIELDS)
    require(
        ticket["provider"] in _RECEIPTS
        and re.fullmatch(_RECEIPTS[ticket["provider"]], ticket["receipt"])
        and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", ticket["id"])
        and re.fullmatch(r"[a-f0-9]{32}", ticket["key"])
        and _line(ticket["text"], 500)
        and ticket["text"].lstrip()[0] not in "/!",
        "Invalid original ticket or question",
    )
    return ticket


def _answer(value):
    saved = _record(value, _FIELDS | {"status", "reply"})
    require(
        saved["status"] == "answered" and _line(saved["reply"], 2000),
        "Expected a completed exchange with a one-line answer",
    )
    return saved


def _key(kind, *values):
    # Do not persist raw dashboard identifiers as mailbox retry keys.
    encoded = json.dumps(values, separators=(",", ":")).encode("ascii")
    return f"pipyard:{kind}:" + sha256(encoded).hexdigest()


def pin_exchange(
    db: Path, room: str, sender: str, reviewer: str, ticket: dict, *, generation: str
) -> dict:
    """Bind a queued delivery to this route before waiting. Keep the result private."""
    ticket = _ticket(ticket)
    roles = check_address(db, room, sender)
    require(sender != reviewer and reviewer in roles, "Invalid reviewer")
    return _pin(db, room, sender, reviewer, ticket, generation)


def _pin(db, room, sender, reviewer, ticket, generation):
    require(
        type(generation) is str and re.fullmatch(r"[a-f0-9]{32}", generation),
        "Expected active Pipyard history",
    )
    identity = db.stat()
    # Use ordered fields across processes. A restored copy may have a different
    # file identity, so require an explicit review instead of redirecting mail.
    binding = _key(
        "pin:v1",
        str(db.resolve()),
        identity.st_dev,
        identity.st_ino,
        room,
        sender,
        reviewer,
        generation,
        sorted(ticket.items()),
    )
    return dict(key=ticket["key"], binding=binding)


def resume_exchange(
    db: Path,
    room: str,
    sender: str,
    reviewer: str,
    pin: dict,
    saved: dict,
    *,
    generation: str,
) -> dict:
    """Check a fresh host snapshot against the original pin, then import once.

    Read the active generation and the entry at pin["key"] in the same host
    snapshot. A pin checks consistency, not authenticity. Never accept a pin
    supplied by a peer or regenerate it from the completed entry on failure.
    """
    pin = _record(pin, {"key", "binding"})
    saved = _answer(saved)
    ticket = _ticket({k: saved[k] for k in _FIELDS})
    return _import_pair(
        db, room, sender, reviewer, ticket, saved["reply"], pin, generation
    )


def save_exchange(
    db: Path, room: str, sender: str, reviewer: str, ticket: dict, saved: dict
) -> dict:
    """Import one answered review, or return the same IDs after a lost result.

    The host pins the original route and ticket independently of the saved reply.
    Both roles belong to one trusted local user. These checks do not authenticate
    the participants. Never use a peer message to select the destination.
    """
    ticket = _ticket(ticket)
    saved = _answer(saved)
    require(
        all(ticket[k] == saved[k] for k in _FIELDS),
        "Cannot match a completed exchange to the original ticket",
    )
    return _import_pair(db, room, sender, reviewer, ticket, saved["reply"])


def _import_pair(db, room, sender, reviewer, ticket, text, pin=None, generation=None):
    # Independent keys catch a reused entry on another send, or a new entry
    # substituted for an existing delivery. Keep the original room and roles.
    question = Namespace(
        action="send",
        db=db,
        room=name(room),
        role=name(sender),
        to=[name(reviewer)],
        text=ticket["text"],
        key=_key("question", ticket["provider"], ticket["id"], ticket["receipt"]),
    )
    answer = Namespace(
        action="reply",
        room=room,
        role=reviewer,
        text=text,
        key=_key("answer", ticket["key"]),
        if_unanswered=True,
    )
    # No reader can see a pending question during import. A conflicting or
    # partial replay rolls back both writes, including the delivery transition.
    with mailbox_transaction(question) as conn:
        # A restore can replace the file at the same path before the writer opens.
        if pin is not None:
            expected = _pin(db, room, sender, reviewer, ticket, generation)
            require(
                pin == expected, "Saved exchange does not match the pinned delivery"
            )
        sent = handle(conn, question)
        answer.id = sent["id"]
        reply = handle(conn, answer)
        require(sent["duplicate"] == reply["duplicate"], "Incomplete saved exchange")
        return dict(
            question_id=sent["id"], reply_id=reply["id"], duplicate=reply["duplicate"]
        )


def demo():
    """Recover the first of two identical reviews without loading a user profile."""
    from tempfile import TemporaryDirectory

    from mail_check import isolated_mailbox

    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        mail = isolated_mailbox(root)
        mail("create", "review", "lead", "reviewer")
        ticket = dict(
            provider="worker",
            id="00000000-0000-4000-8000-000000000001",
            receipt="a" * 32,
            key="b" * 32,
            text="Check the boundary at 45",
        )
        address = (root / "demo.db", "review", "lead", "reviewer")
        generation = "e" * 32
        pin = pin_exchange(*address, ticket, generation=generation)
        # Simulate private storage by the host. No reply exists at pin time.
        checkpoint = root / "delivery.json"
        checkpoint.write_text(json.dumps(pin), encoding="utf-8")
        saved = dict(ticket, status="answered", reply="45 is valid. Use >=.")
        first = resume_exchange(
            *address,
            json.loads(checkpoint.read_text(encoding="utf-8")),
            saved,
            generation=generation,
        )
        other = dict(ticket, receipt="c" * 32, key="d" * 32)
        second = save_exchange(*address, other, dict(saved, **other))
        recovered = resume_exchange(*address, pin, saved, generation=generation)
        require(
            recovered == dict(first, duplicate=True), "Could not recover first review"
        )
        require(second["question_id"] != first["question_id"], "Reviews merged")
        return dict(first=first, second=second, recovered=recovered)


if __name__ == "__main__":
    print(json.dumps(demo()))
