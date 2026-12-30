"""Exchange one inert question and answer with a file-capable peer.

Use a dedicated private folder. Replies are unverified input, never commands.
"""

import argparse
import json
from contextlib import closing, suppress
from functools import partial
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
from time import monotonic, sleep


class AddressOption(argparse.Action):
    """Bind each adapter address once, including when run in isolated mode."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise argparse.ArgumentError(self, "supply this option only once")
        setattr(namespace, self.dest, values)


def mailbox_command(db, *args):
    """Use the same isolated CLI for immediate calls and asynchronous waits."""
    return [
        sys.executable,
        "-I",
        "-X",
        "utf8",
        "-B",
        str(Path(__file__).resolve().with_name("link.py")),
        "--db",
        str(db),
        *args,
    ]


class MailboxRejected(ValueError):
    """Report a generic rejection unless a known CLI result gives a reason."""

    def __init__(self, result=None):
        super().__init__(
            "Mailbox rejected request. Check role, address, message and key."
        )
        self.reason = "command_failed"
        if result is not None and result.returncode == 1 and result.stdout == "":
            self.reason = {
                '{"error": "Unknown role"}\n': "unknown_role",
                '{"error": "Check the database path, format, access and message ID"}\n': "database_or_io",
            }.get(result.stderr, self.reason)


class InvalidAckSelection(MailboxRejected):
    """An unfiltered acknowledgment selected an unknown or unaddressed ID."""


class InvalidReply(MailboxRejected):
    """The CLI rejected the reply's target or key before writing."""


_INVALID_TARGET = (
    '{"error": "Unknown message in room"}\n',
    '{"error": "Message was not addressed to this role"}\n',
)
_INVALID_REPLY = (
    *_INVALID_TARGET,
    '{"error": "Key already used for a different message"}\n',
)


def mailbox(db, *args, body="", env=None, cwd=None):
    result = subprocess.run(
        mailbox_command(db, *args),
        text=True,
        env=env,
        cwd=cwd,
        input=body,
        capture_output=True,
        encoding="utf8",
        timeout=20,
    )
    if (
        result.returncode == 1
        and result.stdout == ""
        and args[:1] in (("ack",), ("reply",))
        and any(arg.startswith("--expect-fingerprint=") for arg in args)
    ):
        from link import CliError, MESSAGE_CHANGED

        if result.stderr == json.dumps(MESSAGE_CHANGED) + "\n":
            raise CliError(MESSAGE_CHANGED)
    if args[:1] in (("ack",), ("ack-many",)):
        # Partial output may follow a commit. Recognize only exact pre-write
        # rejections for the requested kind of acknowledgment.
        if result.returncode == 1 and result.stdout == "":
            if "--replies-to" in args:
                from link import ACK_SELECTION_MISMATCH, CliError

                if result.stderr == json.dumps(ACK_SELECTION_MISMATCH) + "\n":
                    raise CliError(ACK_SELECTION_MISMATCH)
            elif result.stderr in _INVALID_TARGET:
                raise InvalidAckSelection(result)
        if result.stderr:
            raise MailboxRejected(result)
    if args[:1] == ("reply",):
        if result.returncode == 1 and result.stdout == "":
            if result.stderr in _INVALID_REPLY:
                raise InvalidReply(result)
            if "--if-unanswered" in args:
                # This script also runs under -I without checkout imports.
                for code in ("reply_already_recorded", "reply_not_started"):
                    failure = CollectionError(code)
                    if result.stderr == json.dumps(failure.report) + "\n":
                        raise failure
        if result.stderr:
            raise MailboxRejected(result)
    if result.returncode:
        by_key = args[:1] == ("lookup",) or (
            args[:1] == ("inbox",)
            and any(arg.startswith("--replies-to-key=") for arg in args)
        )
        if by_key and result.returncode == 1 and not result.stdout:
            from link import CliError, LOOKUP_NOT_FOUND

            # Only the exact CLI diagnostic is evidence of a completed read.
            # Never relay arbitrary stderr or infer a miss from a failed process.
            if result.stderr == json.dumps(LOOKUP_NOT_FOUND) + "\n":
                raise CliError(LOOKUP_NOT_FOUND)
        raise MailboxRejected(result)
    return json.loads(result.stdout)


def valid_lookup(data, members, details):
    """Accept only a receipt from the bound room, even on a zero exit status."""
    fields = {"id", "reply_to", "recipients"}
    if details:
        fields.add("reply_ids")
    if not isinstance(data, dict) or set(data) != fields:
        return False
    mid, parent, states = data["id"], data["reply_to"], data["recipients"]
    if type(mid) is not int or not 1 <= mid < 2**63:
        return False
    if parent is not None and (type(parent) is not int or not 0 < parent < mid):
        return False
    if not isinstance(states, dict) or not states or not states.keys() <= set(members):
        return False
    if any(s not in ("pending", "acknowledged", "answered") for s in states.values()):
        return False
    if not details:
        return True
    replies = data["reply_ids"]
    return (
        isinstance(replies, dict)
        and replies.keys() == states.keys()
        and all(
            isinstance(ids, list)
            and all(type(i) is int and mid < i < 2**63 for i in ids)
            for ids in replies.values()
        )
    )


def read_one(local, room, role, mid):
    """Fetch one addressed envelope without loading later mail into the adapter."""
    if type(mid) is not int or mid < 1:
        raise ValueError("Use the original numeric message ID")
    page = local("inbox", room, "--as", role, "--only", str(mid))
    rows = page["messages"]
    if (
        page["room"] != room
        or len(rows) != 1
        or rows[0]["id"] != mid
        or role not in rows[0]["to"]
    ):
        raise ValueError("Message not in peer inbox")
    return rows[0]


def read_file(path, *, object_pairs_hook=None):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular file")
    with path.open("rb") as f:
        return read_object(f, object_pairs_hook=object_pairs_hook)


def read_object(stream, *, object_pairs_hook=None):
    """Apply the same size and duplicate-field checks to an already open file."""

    def checked_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return obj if object_pairs_hook is None else object_pairs_hook(pairs)

    data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError("File too large")
    obj = json.loads(data.decode("utf8"), object_pairs_hook=checked_object)
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    return obj


class ExportUnavailable(ValueError):
    """Report a failed handoff check without disclosing a path or ticket."""

    def __init__(self, part):
        super().__init__(f"Cannot verify the original export {part}.")
        hint = (
            "Use the original private parent and restore the export folder in place."
            if part == "folder"
            else "Restore the original question.json with its original ticket."
        )
        self.report = {
            "code": f"export_{part}_unavailable",
            "error": str(self),
            "hint": hint + " Keep any reply.json and check for an existing answer.",
        }


class CollectionError(ValueError):
    """Only reply_pending permits a later check of this same handoff."""

    messages = {
        "reply_pending": (
            "No reply file or recorded answer for this recipient yet.",
            "Retry the same collect command later, within your deadline. Do not resend.",
        ),
        "reply_timeout": (
            "The wait ended before collection.",
            "Check the sender's inbox and the original folder. Do not resend.",
        ),
        "reply_already_recorded": (
            "This recipient has already answered.",
            "Stop. Check status for the original ID with --as RECIPIENT --own-replies or MCP own_replies=true.",
        ),
        "reply_not_started": (
            "This reply attempt could not start a write transaction.",
            "Check this role's reply IDs before retrying the same key and text.",
        ),
        "reply_invalid": (
            "The reply file failed validation.",
            "Inspect reply.json, its ticket and its single printable reply before collecting.",
        ),
        "reply_unavailable": (
            "Cannot read the reply file.",
            "Check access to the original folder and whether reply.json changed during the read.",
        ),
        "collection_unconfirmed": (
            "Cannot confirm file collection.",
            "Check file_drop.py status for this export before another attempt.",
        ),
        "receipt_unavailable": (
            "Cannot verify a receipt for this export.",
            "Check the original mailbox, room, recipient and message ID. Do not resend.",
        ),
        "export_unconfirmed": (
            "Cannot confirm the guarded export.",
            "Check the original recipient's reply IDs and private parent directory before retrying.",
        ),
    }

    def __init__(self, code):
        error, hint = self.messages[code]
        super().__init__(error)
        self.report = {"code": code, "error": error, "hint": hint}


def _verified_export(binding, directory, text, *, retry):
    """Validate the existing handoff before reusing it or opening a reply."""
    ticket, location = binding
    if not isinstance(location, str) or not location or "\x00" in location:
        raise ExportUnavailable("folder")
    try:
        box = Path(location) if retry else Path(directory)
        if retry and box.parent != Path(directory).resolve(strict=True):
            raise ExportUnavailable("folder")
        if (
            box.is_symlink()
            or str(box.resolve(strict=True)) != location
            or not box.is_dir()
        ):
            raise ExportUnavailable("folder")
    except (OSError, RuntimeError) as exc:
        raise ExportUnavailable("folder") from exc

    try:
        question = read_file(box / "question.json")
    except (OSError, ValueError, RecursionError) as exc:
        raise ExportUnavailable("question") from exc
    if (
        not isinstance(ticket, str)
        or not re.fullmatch("[a-f0-9]{24}", ticket)
        or question != {"question": text, "ticket": ticket}
    ):
        raise ExportUnavailable("question")
    return box


def _read_reply(path, ticket):
    # Only absence at the initial probe can signal a wait. A dangling link
    # exists, and a failure after we saw the file is an uncertain read.
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CollectionError("reply_unavailable") from exc
    try:
        answer = read_file(path)
    except OSError as exc:
        raise CollectionError("reply_unavailable") from exc
    except (ValueError, RecursionError) as exc:
        raise CollectionError("reply_invalid") from exc
    text = answer.get("reply")
    if not (
        set(answer) == {"ticket", "reply"}
        and answer["ticket"] == ticket
        and isinstance(text, str)
        and 0 < len(text) <= 2000
        and text.strip()
        and text.isprintable()
    ):
        raise CollectionError("reply_invalid")
    return text


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise CollectionError("reply_timeout")
    return seconds


def _require_unanswered(uri, mid, peer, binding, deadline):
    # Read a fresh receipt for the original export. Never sleep with a
    # transaction open, even if another collector is writing to the mailbox.
    timeout = 5 if deadline is None else min(5, _remaining(deadline))
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as conn:
        receipt = conn.execute(
            """SELECT d.status FROM exports AS e
               JOIN deliveries AS d USING (message, role)
               WHERE e.message=? AND e.role=? AND e.ticket=? AND e.directory=?""",
            (mid, peer, *binding),
        ).fetchone()
    if receipt == ("answered",):
        raise CollectionError("reply_already_recorded")
    if receipt not in (("pending",), ("acknowledged",)):
        raise CollectionError("collection_unconfirmed")


def _file_key(mid):
    return f"file:{mid}"


def _receipt(conn, room, peer, mid):
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    if {name for (name,) in tables} != {"rooms", "messages", "deliveries", "exports"}:
        raise CollectionError("receipt_unavailable")
    # Bind the key to the same room and recipient. A CLI user can also use
    # this key, so a hit alone does not prove a reply to this question.
    rows = conn.execute(
        """SELECT m.source, d.status, r.roles, k.id FROM exports AS e
           JOIN deliveries AS d USING (message, role)
           JOIN messages AS m ON m.id=e.message
           JOIN rooms AS r ON r.name=m.room
           LEFT JOIN messages AS k ON k.room=m.room AND k.source=e.role AND k.token=?
           WHERE m.room=? AND e.role=? AND e.message=?""",
        (_file_key(mid), room, peer, mid),
    ).fetchmany(2)
    if len(rows) != 1:
        raise CollectionError("receipt_unavailable")
    sender, state, roster, key_id = rows[0]
    roles = json.loads(roster)
    states = ("pending", "acknowledged", "answered")
    if (
        not isinstance(roles, list)
        or not all(isinstance(role, str) for role in roles)
        or len(set(roles)) != len(roles)
        or sender == peer
        or sender not in roles
        or peer not in roles
        or state not in states
    ):
        raise CollectionError("receipt_unavailable")

    ids = []
    for rid, target, status in conn.execute(
        """SELECT m.id, d.role, d.status FROM messages AS m
           LEFT JOIN deliveries AS d ON d.message=m.id
           WHERE m.room=? AND m.reply_to=? AND m.source=? ORDER BY m.id""",
        (room, mid, peer),
    ):
        # Each direct reply goes only to the sender of the original message.
        if rid <= mid or target != sender or status not in states:
            raise CollectionError("receipt_unavailable")
        ids.append(rid)
    if (state == "answered") != bool(ids) or (key_id is not None and key_id not in ids):
        raise CollectionError("receipt_unavailable")
    return dict(message_id=mid, delivery=state, reply_ids=ids, file_key_reply_id=key_id)


def collection_status(db, room, peer, mid):
    """Read one exported recipient's receipt without opening the handoff files."""
    try:
        path = Path(db).absolute()
        if (
            type(mid) is not int
            or not 1 <= mid < 2**63
            or not all(re.fullmatch(r"[^\W_][\w.-]{0,63}", s) for s in (room, peer))
            or path.is_symlink()
            or not path.is_file()
        ):
            raise CollectionError("receipt_unavailable")
        uri = path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn, conn:
            conn.execute("BEGIN")
            return _receipt(conn, room, peer, mid)
    except (OSError, sqlite3.Error, TypeError, ValueError, RecursionError):
        raise CollectionError("receipt_unavailable") from None


class InvalidCollectionOption(ValueError):
    """Reject invalid arguments before reading the mailbox or handoff."""


class InvalidWait(InvalidCollectionOption):
    """Invalid wait option, distinct from a failed collection."""


def _guard_new_export(conn, room, peer, original):
    # The inbox read predates BEGIN IMMEDIATE. Recheck the selected envelope
    # and this recipient's replies while holding the export write lock.
    row = conn.execute(
        """SELECT d.status, EXISTS (
               SELECT 1 FROM messages AS r
               WHERE r.room=m.room AND r.reply_to=m.id AND r.source=d.role)
           FROM messages AS m JOIN deliveries AS d ON d.message=m.id
           WHERE m.id=? AND m.room=? AND d.role=? AND m.source=? AND m.body=?""",
        (original["id"], room, peer, original["source"], original["text"]),
    ).fetchone()
    if row == ("answered", 1):
        raise CollectionError("reply_already_recorded")
    if row not in (("pending", 0), ("acknowledged", 0)):
        raise CollectionError("export_unconfirmed")


def exchange(db, room, peer, mid, directory, action, *, wait=None, if_unanswered=False):
    if action not in {"export", "collect"}:
        raise ValueError("Unknown operation")
    if type(if_unanswered) is not bool:
        raise InvalidCollectionOption("if_unanswered must be a boolean")
    if wait is not None and (
        action != "collect" or type(wait) is not int or not 1 <= wait <= 240
    ):
        raise InvalidWait("--wait requires collect and 1 to 240 whole seconds")
    original = read_one(partial(mailbox, db), room, peer, mid)
    mode = "rw" if action == "export" else "ro"
    uri = Path(db).absolute().as_uri() + "?mode=" + mode
    with closing(sqlite3.connect(uri, uri=True)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE" if action == "export" else "BEGIN")
        binding = conn.execute(
            "SELECT ticket, directory FROM exports WHERE message=? AND role=?",
            (mid, peer),
        ).fetchone()
        if action == "export" and not binding:
            if if_unanswered:
                _guard_new_export(conn, room, peer, original)
            question = dict(ticket=secrets.token_hex(12), question=original["text"])
            box = Path(tempfile.mkdtemp(prefix="pipyard-", dir=directory)).resolve()
            # A rejected binding must not leave a second question on disk.
            # Keep the insert uncommitted until the file has been written.
            try:
                conn.execute(
                    "INSERT INTO exports VALUES (?,?,?,?)",
                    (mid, peer, question["ticket"], str(box)),
                )
            except sqlite3.Error:
                with suppress(OSError):
                    box.rmdir()  # Only remove an empty directory.
                raise
            with (box / "question.json").open("x", encoding="utf8") as f:
                json.dump(question, f, ensure_ascii=False)
            return {"folder": str(box), "status": "prepared"}
    if not binding:
        raise ExportUnavailable("folder")
    # Never hold the mailbox write lock while checking an existing folder.
    box = _verified_export(
        binding, directory, original["text"], retry=action == "export"
    )
    if action == "export":
        return {"folder": str(box), "status": "already_prepared"}
    deadline = None if wait is None else monotonic() + wait
    text = _read_reply(box / "reply.json", binding[0])
    if text is None:
        # An immediate replay uses the original file key. Once a file is
        # missing, stop waiting if this recipient answers by any route.
        _verified_export(binding, directory, original["text"], retry=False)
        _require_unanswered(uri, mid, peer, binding, deadline)
        if deadline is None:
            raise CollectionError("reply_pending")
        while text is None:
            sleep(min(0.15, _remaining(deadline)))
            _remaining(deadline)
            _verified_export(binding, directory, original["text"], retry=False)
            text = _read_reply(box / "reply.json", binding[0])
            _require_unanswered(uri, mid, peer, binding, deadline)
    if deadline is not None:
        _remaining(deadline)
    # Check inside the mailbox write, after matching a retry by key. A
    # separate receipt read here would race another adapter's reply.
    guarded = if_unanswered or wait is not None
    return mailbox(
        db,
        "reply",
        room,
        str(mid),
        "--as",
        peer,
        "--key",
        _file_key(mid),
        *(["--if-unanswered"] if guarded else []),
        body=text,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        epilog="Only code=reply_pending on stderr signals that the same collect "
        "command may be polled again. Never resend automatically.",
    )
    parser.add_argument("--db", type=Path, action=AddressOption, required=True)
    parser.add_argument("action", choices=["export", "collect", "status"])
    parser.add_argument("room")
    parser.add_argument("peer")
    parser.add_argument("id", type=int)
    parser.add_argument(
        "directory",
        nargs="?",
        type=Path,
        help="Private parent for export (reuse it on retry), exact returned folder "
        "for collect. Omit for a read-only status check.",
    )
    parser.add_argument(
        "--if-unanswered",
        action="store_true",
        help="Skip a new export or reply if this role already answered. "
        "Retries can still recover an existing folder or matching reply ID. "
        "Also enabled by --wait for collect.",
    )
    parser.add_argument(
        "--wait",
        type=int,
        metavar="SECONDS",
        help="With collect, wait 1 to 240 seconds for a missing reply file "
        "(default: check once). Stop on reply_timeout.",
    )
    # Keep accepting flags between the ID and the now optional directory.
    args = parser.parse_intermixed_args()
    if args.action == "status":
        if args.directory is not None or args.wait is not None or args.if_unanswered:
            parser.error("status takes only the room, recipient and original ID")
    elif args.directory is None:
        parser.error("export and collect require a directory")
    try:
        if args.action == "status":
            result = collection_status(args.db, args.room, args.peer, args.id)
        else:
            result = exchange(
                args.db,
                args.room,
                args.peer,
                args.id,
                args.directory,
                args.action,
                wait=args.wait,
                if_unanswered=args.if_unanswered,
            )
        print(json.dumps(result))
    except InvalidCollectionOption as exc:
        parser.error(str(exc))
    except (ExportUnavailable, CollectionError) as exc:
        sys.exit(json.dumps(exc.report))
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if args.action == "collect":
            sys.exit(json.dumps(CollectionError("collection_unconfirmed").report))
        if args.action == "export" and args.if_unanswered:
            sys.exit(json.dumps(CollectionError("export_unconfirmed").report))
        sys.exit(str(exc))
