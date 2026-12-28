"""Copy one completed Pipyard exchange from a trusted local host. No discovery or sends."""

from argparse import ArgumentParser, Namespace
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from file_drop import valid_lookup
from link import (
    LOOKUP_NOT_FOUND,
    CliError,
    check_address,
    handle,
    mailbox_transaction,
    name,
    read_snapshot,
    require,
)
from poppy_files import check_directory, private_directory, publish_at, read_at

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


def _pin_file(operation):
    require(
        type(operation) is str
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}", operation),
        "Use a stable local operation ID",
    )
    digest = sha256(operation.encode("ascii")).hexdigest()
    return f"pipyard-pin-{digest}.json"


def _checkpoint(operation, pin):
    pin = _record(pin, {"key", "binding"})
    require(
        re.fullmatch(r"[a-f0-9]{32}", pin["key"])
        and re.fullmatch(r"pipyard:pin:v1:[a-f0-9]{64}", pin["binding"]),
        "Invalid Pipyard pin",
    )
    # Catch a complete record accidentally copied under another operation.
    check = _key("checkpoint:v1", operation, pin["key"], pin["binding"])
    return dict(pin, check=check)


def _read_pin(directory, filename, operation):
    info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077,
        "Expected a private pin file",
    )
    data = _record(read_at(directory, filename), {"key", "binding", "check"})
    pin = dict(key=data["key"], binding=data["binding"])
    require(data == _checkpoint(operation, pin), "Pin does not match this operation")
    return pin


def save_pin(folder: Path, operation: str, pin: dict) -> str:
    """Publish one private POSIX checkpoint. Never replace a previous delivery."""
    filename = _pin_file(operation)
    data = _checkpoint(operation, pin)
    with private_directory(folder) as directory:
        try:
            publish_at(
                directory,
                filename,
                data,
                before_link=lambda: check_directory(folder, directory),
            )
        except FileExistsError:
            existing = _read_pin(directory, filename, operation)
            require(
                data == _checkpoint(operation, existing),
                "Operation already belongs to another delivery",
            )
            check_directory(folder, directory)
            return "already_saved"
        check_directory(folder, directory)
        return "saved"


def load_pin(folder: Path, operation: str) -> dict:
    """Read the selected checkpoint only. Never choose a newer delivery."""
    filename = _pin_file(operation)
    with private_directory(folder) as directory:
        pin = _read_pin(directory, filename, operation)
        check_directory(folder, directory)
        return pin


class PipyardImportBusy(sqlite3.OperationalError):
    """Only the local import needs another attempt. No delivery status is implied."""

    def __init__(self):
        super().__init__()
        self.report = {
            "code": "pipyard_import_busy",
            "error": "The local mailbox is busy. The import result is unconfirmed.",
            "hint": (
                "Do not resend the question. Retry only the local import with the "
                "original records and route. For resume_exchange, recheck the "
                "saved entry in active history first."
            ),
        }

    def __str__(self):
        return self.report["error"] + " " + self.report["hint"]


@contextmanager
def _local_import():
    # Include snapshot reads and COMMIT. A busy result cannot tell the host
    # whether a previous attempt already committed this pair.
    try:
        yield
    except sqlite3.OperationalError as exc:
        code = getattr(exc, "sqlite_errorcode", None)
        if code is None:
            # Python 3.10 lacks numeric codes. Match SQLite's exact diagnostic.
            if exc.args != ("database is locked",):
                raise
        elif code & 0xFF != getattr(sqlite3, "SQLITE_BUSY", 5):
            raise
        busy = PipyardImportBusy()
        if code is not None:
            busy.sqlite_errorcode = code
            if hasattr(exc, "sqlite_errorname"):
                busy.sqlite_errorname = exc.sqlite_errorname
        raise busy from None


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
    with _local_import():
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
    with _local_import():
        return _import_pair(db, room, sender, reviewer, ticket, saved["reply"])


def _receipt(conn, message, recipient):
    lookup = Namespace(
        action="lookup",
        room=message.room,
        role=message.role,
        key=message.key,
        details=False,
    )
    try:
        row = handle(conn, lookup)
    except CliError as exc:
        if exc.report != LOOKUP_NOT_FOUND:
            raise
        return None
    require(valid_lookup(row, [recipient], details=False), "Invalid saved receipt")
    return row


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

    def apply_pair(conn):
        # Check the binding inside the transaction used for the result.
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

    # A lost result shouldn't queue behind an unrelated writer. Only replay
    # two committed keys. The normal handlers still verify both bodies and routes.
    require(db.is_file(), "Create the room database first")
    original = db.lstat()
    with read_snapshot(db) as conn:
        sent = _receipt(conn, question, reviewer)
        reply = _receipt(conn, answer, sender)
        if sent is not None or reply is not None:
            require(
                sent is not None
                and reply is not None
                and sent["reply_to"] is None
                and sent["recipients"][reviewer] == "answered"
                and reply["reply_to"] == sent["id"],
                "Incomplete or inconsistent saved exchange",
            )
            result = apply_pair(conn)
            require(
                result
                == dict(question_id=sent["id"], reply_id=reply["id"], duplicate=True),
                "Expected the recorded exchange",
            )
            require(os.path.samestat(original, db.lstat()), "Mailbox changed")
            return result

    # Close the snapshot before taking the write lock. Another host may
    # have imported this pair in the meantime. Check the pin and keys again.
    with mailbox_transaction(question) as conn:
        require(os.path.samestat(original, db.lstat()), "Mailbox changed")
        return apply_pair(conn)


def demo(*, checkpoints=False):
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
        other = dict(ticket, receipt="c" * 32, key="d" * 32)
        pin = pin_exchange(*address, ticket, generation=generation)
        next_pin = pin_exchange(*address, other, generation=generation)
        if checkpoints:
            save_pin(root, "review-1", pin)
            save_pin(root, "review-2", next_pin)
            # A new host can select either operation even when both texts match.
            next_pin = load_pin(root, "review-2")
            pin = load_pin(root, "review-1")
        else:
            # Simulate storage by a host without requiring hard links.
            pin, next_pin = json.loads(json.dumps([pin, next_pin]))
        saved = dict(ticket, status="answered", reply="45 is valid. Use >=.")
        first = resume_exchange(*address, pin, saved, generation=generation)
        second = resume_exchange(
            *address, next_pin, dict(saved, **other), generation=generation
        )
        recovered = resume_exchange(*address, pin, saved, generation=generation)
        require(
            recovered == dict(first, duplicate=True), "Could not recover first review"
        )
        require(second["question_id"] != first["question_id"], "Reviews merged")
        return dict(first=first, second=second, recovered=recovered)


if __name__ == "__main__":
    parser = ArgumentParser(
        description="Recover two synthetic Pipyard reviews.", allow_abbrev=False
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--checkpoints",
        action="store_true",
        help="Use private, separate operation files in a temporary POSIX folder.",
    )
    mode.add_argument(
        "--handoff",
        action="store_true",
        help="Restart before import, acknowledge one reply and retry in a fresh process.",
    )
    args = parser.parse_args()
    if args.handoff:
        import subprocess

        try:
            from pipyard_handoff import run_handoff

            print(json.dumps(run_handoff()))
        except (
            ImportError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.SubprocessError,
        ):
            parser.exit(
                1,
                "Could not verify the handoff. Check temporary storage and use a complete checkout.\n",
            )
        parser.exit()
    try:
        print(json.dumps(demo(checkpoints=args.checkpoints)))
    except (OSError, ValueError):
        if not args.checkpoints:
            raise
        parser.exit(
            1,
            "Could not verify checkpoints. Check private POSIX storage and hard links.\n",
        )
