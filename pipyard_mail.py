"""Copy one completed Pipyard exchange from a trusted local host. No discovery or sends."""

from argparse import Namespace
from hashlib import sha256
import json
from pathlib import Path
import re

from link import handle, mailbox_transaction, name, require

_RECEIPTS = {
    "worker": r"[a-f0-9]{32}",
    "codex": r"[a-f0-9]{16}",
    "claude": r"[a-f0-9]{12}:[0-9]{1,15}",
}
_FIELDS = {"id", "provider", "receipt", "key", "text"}


def _line(text, limit):
    return 0 < len(text) <= limit and text.strip() and text.isprintable()


def _check(ticket, saved):
    require(
        ticket.keys() == _FIELDS
        and saved.keys() == _FIELDS | {"status", "reply"}
        and all(type(v) is str for v in ticket.values())
        and all(type(v) is str for v in saved.values()),
        "Supply a pinned ticket and one complete saved exchange",
    )
    require(
        all(ticket[k] == saved[k] for k in _FIELDS)
        and saved["status"] == "answered"
        and ticket["provider"] in _RECEIPTS
        and re.fullmatch(_RECEIPTS[ticket["provider"]], ticket["receipt"])
        and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", ticket["id"])
        and re.fullmatch(r"[a-f0-9]{32}", ticket["key"]),
        "Cannot match a completed exchange to the original ticket",
    )
    require(
        _line(saved["text"], 500)
        and saved["text"].lstrip()[0] not in "/!"
        and _line(saved["reply"], 2000),
        "Use a one-line question and answer within the mailbox limits",
    )


def _key(kind, *values):
    # Do not persist raw dashboard identifiers as mailbox retry keys.
    encoded = json.dumps(values, separators=(",", ":")).encode("ascii")
    return f"pipyard:{kind}:" + sha256(encoded).hexdigest()


def save_exchange(
    db: Path, room: str, sender: str, reviewer: str, ticket: dict, saved: dict
) -> dict:
    """Import one answered review, or return the same IDs after a lost result.

    The host pins the original route and ticket independently of the saved reply.
    Both roles belong to one trusted local user. These checks do not authenticate
    the participants. Never use a peer message to select the destination.
    """
    # Snapshot mutable host records before validating the fields used below.
    require(type(ticket) is dict and type(saved) is dict, "Expected two records")
    ticket, saved = ticket.copy(), saved.copy()
    _check(ticket, saved)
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
        text=saved["reply"],
        key=_key("answer", ticket["key"]),
        if_unanswered=True,
    )
    # No reader can see a pending question during import. A conflicting or
    # partial replay rolls back both writes, including the delivery transition.
    with mailbox_transaction(question) as conn:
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
        saved = dict(ticket, status="answered", reply="45 is valid. Use >=.")
        address = (root / "demo.db", "review", "lead", "reviewer")
        first = save_exchange(*address, ticket, saved)
        other = dict(ticket, receipt="c" * 32, key="d" * 32)
        second = save_exchange(*address, other, dict(saved, **other))
        recovered = save_exchange(*address, ticket, saved)
        require(
            recovered == dict(first, duplicate=True), "Could not recover first review"
        )
        require(second["question_id"] != first["question_id"], "Reviews merged")
        return dict(first=first, second=second, recovered=recovered)


if __name__ == "__main__":
    print(json.dumps(demo()))
