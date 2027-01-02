"""A durable, pull-only room mailbox for one trusted OS user.

Roles are stable labels, not authenticated identities. Only check --dsh opens
a fresh, isolated session. Existing sessions are never contacted.
"""

import argparse
from collections import deque
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from contextlib import closing, contextmanager
from time import monotonic, sleep


SCHEMA = (
    "CREATE TABLE rooms (name TEXT PRIMARY KEY, roles TEXT NOT NULL)",
    """CREATE TABLE messages (
        id INTEGER PRIMARY KEY, room TEXT NOT NULL REFERENCES rooms(name),
        source TEXT NOT NULL, token TEXT NOT NULL, body TEXT NOT NULL,
        reply_to INTEGER REFERENCES messages(id), UNIQUE(room, source, token))""",
    """CREATE TABLE deliveries (
        message INTEGER REFERENCES messages(id), role TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY(message, role))""",
    """CREATE TABLE exports (
        message INTEGER NOT NULL, role TEXT NOT NULL, ticket TEXT UNIQUE NOT NULL,
        directory TEXT UNIQUE NOT NULL, PRIMARY KEY(message,role),
        FOREIGN KEY(message,role) REFERENCES deliveries(message,role))""",
)

# Read a room in message order without walking the text and retry-key columns.
# Build both indexes only on an explicit room creation, never on reads.
RESUME_INDEX = """CREATE INDEX IF NOT EXISTS resume_messages
                  ON messages(room, id, source, reply_to)"""
# Skip originals. Keep replies in ID order within a parent and cover the
# author lookup for status --details without indexing bodies or retry keys.
REPLY_INDEX = """CREATE INDEX IF NOT EXISTS replies_by_parent
                 ON messages(room, reply_to, id, source) WHERE reply_to IS NOT NULL"""

LOOKUP_NOT_FOUND = {
    "code": "lookup_not_found",
    "error": "No message found for this room, sender and key",
    "hint": "Check the mailbox, room, sender and exact key. An in-flight write may still complete.",
}
LOOKUP_UNAVAILABLE = {
    "code": "lookup_unavailable",
    "error": "Could not verify the message in the mailbox",
    "hint": "Restore access and repeat the lookup before considering a resend.",
}
REPLY_TIMEOUT = {
    "code": "reply_timeout",
    "error": "No matching reply was returned before the wait ended.",
    "hint": "Check again with the same parent and cursor. A reply may still arrive.",
}
ACK_SELECTION_MISMATCH = {
    "code": "ack_selection_mismatch",
    "error": "The selected IDs do not all match the requested direct replies.",
    "hint": "This attempt changed no receipts. Check the inbox for the same parent and any specified responder before selecting IDs again.",
}
MESSAGE_CHANGED = {
    "code": "message_changed",
    "error": "The selected message does not match the saved fingerprint.",
    "hint": "This attempt made no changes. Check the original mailbox, room, role and message before retrying.",
}


def require(condition, error):
    if not condition:
        raise ValueError(error)


def name(value):
    require(re.fullmatch(r"[^\W_][\w.-]{0,63}", value), "Invalid room or role name")
    return value


def check_schema(db, *, create=False):
    tables = {
        row[0]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if create and not tables:
        for sql in SCHEMA:
            db.execute(sql)
        return
    required = {"rooms", "messages", "deliveries"}
    require(
        tables in (required, required | {"exports"}),
        "Expected an agent mailbox database",
    )
    if create and "exports" not in tables:
        db.execute(SCHEMA[-1])


def mailbox_file_id(path: Path, *, pin=False) -> str | None:
    """Identify a regular file without following a final symlink or opening SQLite."""
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if pin:
        require(info.st_ino != 0, "Cannot pin a mailbox without a file number")
    return f"{info.st_dev}:{info.st_ino}"


def checked_mailbox_file(path: Path, expected: str | None = None, *, pin=False) -> str:
    """Check a saved file identity before opening the database at this path."""
    current = mailbox_file_id(path, pin=pin)
    if expected is not None and current != expected:
        raise CliError(
            {
                "code": "mailbox_changed",
                "error": "Mailbox changed or unavailable.",
                "hint": "Restore the original file. To switch, verify the intended mailbox and run connect --pin-file again.",
            }
        )
    require(current is not None, "Use an existing mailbox file")
    return current


def check_address(db: Path, room: str, role: str) -> list[str]:
    """Validate the address and return the fixed roster without loading messages."""
    name(room)
    name(role)
    path = db.absolute()
    require(not path.is_symlink() and path.is_file(), "Use an existing mailbox file")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        check_schema(conn)
        row = conn.execute("SELECT roles FROM rooms WHERE name=?", (room,)).fetchone()
        require(row, "Unknown room")
        roles = json.loads(row[0])
        require(isinstance(roles, list) and role in roles, "Unknown role")
        require(all(isinstance(member, str) for member in roles), "Invalid membership")
        return [name(member) for member in roles]


class _SingleSelector(argparse.Action):
    """A second selector must never replace an address, read target or retry key."""

    def __init__(self, *args, hint, **kwargs):
        super().__init__(*args, **kwargs)
        self.hint = hint

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise CliError(
                {
                    "code": "repeated_selector",
                    "option": option_string,
                    "error": f"Supply {option_string} only once for this command.",
                    "hint": self.hint,
                }
            )
        setattr(namespace, self.dest, values)


def selector_id(value):
    # argparse's default integer conversion includes the supplied value.
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a numeric message ID") from None


def _page_size(value):
    if not re.fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= 100:
        raise argparse.ArgumentTypeError("expected a page size from 1 to 100")
    return int(value)


def _wait_seconds(value):
    if not re.fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= 240:
        raise argparse.ArgumentTypeError("expected 1 to 240 whole seconds")
    return int(value)


def _add_role(parser, *, required=True, **kwargs):
    parser.add_argument(
        "--as",
        dest="role",
        action=_SingleSelector,
        hint="Choose one role for this operation. Run separate commands for other roles.",
        required=required,
        **kwargs,
    )


def cli():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--db",
        type=Path,
        action=_SingleSelector,
        hint="Choose one mailbox path before the command.",
        help="Private SQLite file (except demo, discover, check and check-folder)",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    demo = commands.add_parser(
        "demo", allow_abbrev=False, help="Recover a handoff in disposable CLI processes"
    )
    example = demo.add_mutually_exclusive_group()
    example.add_argument(
        "--chat",
        nargs="?",
        choices=("en", "zh"),
        const="en",
        help="Show a scripted local question and answer, then verify restart and retry. "
        "No AI account needed. Use alone, without --explain.",
    )
    example.add_argument(
        "--history",
        type=int,
        help="Add 0-500 previously acknowledged replies",
    )
    example.add_argument(
        "--file",
        action="store_true",
        help="Recover a lost file reply receipt and verify a retry without an SDK.",
    )
    example.add_argument(
        "--file-peer",
        action="store_true",
        help="Exchange a question, reply and receipt between two temporary "
        "mailboxes on this computer. No network or SDK needed.",
    )
    example.add_argument(
        "--shared-folder",
        action="store_true",
        help="Use one private temporary folder on this computer. Both sides "
        "wait for files while keeping their own mailboxes. Takes no path.",
    )
    commands.add_parser(
        "discover", help="Find installation markers without launching clients"
    )
    folder = commands.add_parser(
        "check-folder",
        allow_abbrev=False,
        help="Check local file handoffs in a proposed exchange folder",
        description="Try publishing synthetic files in a fresh temporary child "
        "directory. Checks local hard links, overwrite protection, reading and "
        "cleanup. No mailbox, SDK or peer is involved.",
    )
    folder.add_argument("path", metavar="PATH", help="Existing private local directory")
    check = commands.add_parser(
        "check",
        allow_abbrev=False,
        help="Test MCP in a disposable room",
        description="Test MCP with requirements-mcp.txt in a Python 3.11 virtual "
        "environment. For a mailbox demo without the SDK, use link.py demo.",
    )
    scenario = check.add_mutually_exclusive_group()
    scenario.add_argument(
        "--read-sent",
        action="store_true",
        help="Also verify reading an original sent by the configured role.",
    )
    scenario.add_argument(
        "--file",
        action="store_true",
        help="With --reply-only, verify that file collection and MCP reject "
        "a second answer in either order.",
    )
    scenario.add_argument(
        "--batch",
        action="store_true",
        help="With --write, recover out-of-order replies and retry after discarding tool results.",
    )
    scenario.add_argument(
        "--dsh",
        nargs="?",
        choices=("acp", "patch", "exchange"),
        const="acp",
        help="List tools with acp or patch. exchange runs one on-device turn with --reply-only.",
    )
    connect = commands.add_parser(
        "connect", allow_abbrev=False, help="Print a role-bound client configuration"
    )
    connect.add_argument("room", metavar="ROOM")
    _add_role(connect)
    connect.add_argument(
        "--read-sent",
        action="store_true",
        help="Allow the MCP client to reopen this role's original messages by ID.",
    )
    connect.add_argument(
        "--format", choices=("mcp", "codex", "acp", "dsh-patch"), default="mcp"
    )
    connect.add_argument(
        "--pin-file",
        action="store_true",
        help="Require this same local mailbox file when the MCP server restarts.",
    )
    connect.add_argument(
        "--verify",
        action="store_true",
        help="Print settings only after the configured Python passes a disposable "
        "MCP check with the selected permissions. No assistant is launched.",
    )
    for cmd in (check, connect):
        access = cmd.add_mutually_exclusive_group()
        access.add_argument(
            "--reply-only",
            dest="access",
            action="store_const",
            const="reply-only",
            help="Also acknowledge and reply",
        )
        access.add_argument(
            "--write",
            dest="access",
            action="store_const",
            const="write",
            help="Also acknowledge, reply and send",
        )
        cmd.set_defaults(access="read")
    resume_cmd = commands.add_parser(
        "resume",
        allow_abbrev=False,
        help="Find outstanding messages and replies without reading bodies",
    )
    resume_cmd.add_argument("room", metavar="ROOM")
    _add_role(resume_cmd)
    resume_cmd.add_argument(
        "--limit", type=int, default=20, help="Maximum per list (1-100)"
    )
    resume_cmd.add_argument(
        "--cursor", help="Continue a prior resume using its next_cursor"
    )
    resume_cmd.epilog = (
        "With --explain, copy the inbox command beside a recipient to wait up to "
        "30 seconds for a pending reply. To check that recipient's history right "
        "away, omit --pending-replies and --wait 30. The command for incoming questions skips "
        "those you have answered. Recheck pending replies together or read "
        "individual replies from history. "
        "Reuse the same link.py --db PATH prefix."
    )
    for command in (demo, resume_cmd):
        command.add_argument(
            "--explain",
            nargs="?",
            choices=("en", "zh"),
            const="en",
            help="Explain the result in English (en) or Chinese (zh). "
            "Omit this option for JSON.",
        )
    sent = commands.add_parser(
        "sent-replies",
        allow_abbrev=False,
        help="Find replies you sent without a message ID or retry key",
        description="List your replies newest first, with their parent IDs and "
        "the recipient's delivery state. No text or retry keys are read.",
    )
    original = commands.add_parser(
        "sent-question",
        allow_abbrev=False,
        help="Read selected original messages sent by your role",
    )
    original.add_argument("room", metavar="ROOM")
    select = original.add_mutually_exclusive_group(required=True)
    select.add_argument("id", metavar="ID", type=selector_id, nargs="?")
    select.add_argument(
        "--ids",
        action=_SingleSelector,
        hint="Supply all selected IDs after one --ids.",
        type=selector_id,
        nargs="+",
        metavar="ID",
        help=f"Read 1-{SENT_QUESTION_LIMIT} distinct originals in request order",
    )
    _add_role(original, metavar="ROLE")
    questions = commands.add_parser(
        "open-questions",
        allow_abbrev=False,
        help="Find questions you sent that still need answers",
        description="List your original messages still waiting on a recipient, "
        "newest first. Show counts without names, text or retry keys.",
    )
    for command, kind in ((sent, "replies"), (questions, "questions")):
        command.add_argument("room", metavar="ROOM")
        _add_role(command, metavar="ROLE")
        command.add_argument(
            "--limit",
            type=_page_size,
            action=_SingleSelector,
            hint="Choose one page size from 1 to 100.",
            help=f"{kind.title()} per page (1-100, default 20)",
        )
        command.add_argument(
            "--before",
            type=selector_id,
            action=_SingleSelector,
            hint="Use the previous page's next_before once.",
            metavar="ID",
            help=f"Show older {kind} using next_before from the same room and role",
        )
    for action, help_text in (
        ("lookup", "Recover a sent message or reply by its retry key"),
        (
            "lookup-many",
            "Recover receipts in key order. Repeat --key for 1-100 distinct keys.",
        ),
    ):
        lookup = commands.add_parser(
            action,
            allow_abbrev=False,
            help=help_text,
            description=help_text + " No message bodies are read or sent.",
        )
        lookup.add_argument("room", metavar="ROOM")
        _add_role(lookup, metavar="SENDER")
        if action == "lookup-many":
            lookup.add_argument(
                "--key", dest="keys", required=True, action="append", metavar="TOKEN"
            )
        else:
            lookup.add_argument(
                "--key",
                action=_SingleSelector,
                hint="Use lookup-many with one --key per distinct retry key.",
                required=True,
                metavar="TOKEN",
                help="Exact key used for send or reply",
            )
        lookup.add_argument(
            "--details", action="store_true", help="Include direct reply IDs"
        )
    for action in (
        "create",
        "send",
        "inbox",
        "reply",
        "ack",
        "ack-many",
        "status",
        "statuses",
        "thread",
    ):
        cmd = commands.add_parser(action, allow_abbrev=False)
        cmd.add_argument("room", metavar="ROOM")
        if action == "create":
            cmd.add_argument("roles", nargs="+", metavar="ROLE")
        if action in ("reply", "ack", "status"):
            cmd.add_argument("id", type=int, metavar="N")
        if action in ("statuses", "ack-many"):
            cmd.add_argument(
                "ids",
                type=int,
                nargs="+",
                metavar="ID",
                help="Check 1-100 distinct message IDs in request order"
                if action == "statuses"
                else "Acknowledge 1-100 distinct addressed messages in one transaction",
            )
        if action in ("status", "statuses"):
            cmd.epilog = (
                "Lost the numeric ID? Use lookup ROOM --as SENDER --key TOKEN. "
                "For replies without a saved key, use sent-replies ROOM --as ROLE."
            )
            view = cmd.add_mutually_exclusive_group()
            view.add_argument(
                "--details", action="store_true", help="Include reply IDs"
            )
            view.add_argument(
                "--own-replies",
                action="store_true",
                help="With --as RECIPIENT, show only this role's receipts and direct reply IDs",
            )
            _add_role(
                cmd,
                metavar="ROLE",
                required=action == "statuses",
                default=argparse.SUPPRESS,
                help="Select the original sender, or the recipient with --own-replies",
            )
        if action == "send":
            cmd.add_argument(
                "--from",
                dest="role",
                action=_SingleSelector,
                hint="Choose one sender. For a retry, keep the original sender and key.",
                required=True,
            )
            cmd.add_argument(
                "--to",
                nargs="+",
                action=_SingleSelector,
                hint="List all intended recipients together, as in --to ROLE1 ROLE2.",
                required=True,
                metavar="ROLE",
                help="List all recipients after one --to, for example --to dev docs",
            )
        if action in ("inbox", "reply", "ack", "ack-many"):
            _add_role(cmd)
        if action in ("inbox", "reply", "ack"):
            cmd.add_argument(
                "--expect-fingerprint",
                action=_SingleSelector,
                hint="Use the saved fingerprint of one addressed message.",
                metavar="HEX",
                help="Require the message to match a previous inbox --only fingerprint.",
            )
        if action in ("send", "reply", "ack", "ack-many"):
            # Pass the MCP process's original file identity to its writer.
            cmd.add_argument(
                "--expect-file",
                action=_SingleSelector,
                hint="Choose one mailbox file.",
                help=argparse.SUPPRESS,
            )
        if action in ("ack", "ack-many"):
            cmd.add_argument(
                "--replies-to",
                action=_SingleSelector,
                hint="Choose one parent ID. Acknowledge each parent's replies separately.",
                type=selector_id,
                metavar="PARENT",
                help="Require every selected ID to be a direct reply to this message "
                "you sent. A mismatch leaves all deliveries unchanged.",
            )
            cmd.add_argument(
                "--replies-from",
                action=_SingleSelector,
                hint="Choose one responder or omit --replies-from for several responders.",
                metavar="ROLE",
                help="With --replies-to, require every reply to come from this role. "
                "Keep both filters on retry.",
            )
        if action in ("send", "reply"):
            cmd.add_argument(
                "--key",
                action=_SingleSelector,
                hint="Use one key per message. For a retry, reuse the original key and text.",
                required=True,
                metavar="TOKEN",
            )
        if action == "reply":
            cmd.add_argument(
                "--if-unanswered",
                action="store_true",
                help="Skip a new reply if this role has already answered this message. "
                "An identical retry still returns its original ID.",
            )
        if action == "inbox":
            cmd.add_argument(
                "--fingerprint",
                action="store_true",
                help="Include a fingerprint of one message selected with --only.",
            )
            select = cmd.add_mutually_exclusive_group()
            select.add_argument("--after", type=int, metavar="N")
            select.add_argument(
                "--only",
                action=_SingleSelector,
                hint="Use inbox with --ids to read several addressed messages.",
                type=selector_id,
                metavar="ID",
                help="Read one addressed message by its own ID. For a reply, "
                "use the id in resume. Its reply_to identifies the parent.",
            )
            select.add_argument(
                "--ids",
                type=int,
                action="extend",
                nargs="+",
                metavar="ID",
                help="Read 1-100 distinct addressed messages in request order",
            )
            cmd.add_argument(
                "--unanswered",
                action="store_true",
                help="With --ids or --only, read original questions still awaiting "
                "this role's reply. Return skipped IDs in answered_ids.",
            )
            cmd.add_argument(
                "--pending-replies",
                action="store_true",
                help="Read replies still pending for this role. With --replies-to "
                "or --replies-to-key, filter before paging or waiting. With --ids "
                "or --only, return skipped IDs in handled_ids.",
            )
            cmd.add_argument(
                "--replies-to",
                action=_SingleSelector,
                hint="Use statuses with --details for several parent IDs, "
                "then inbox with --ids for the returned reply IDs.",
                type=selector_id,
                metavar="PARENT",
                help="Read direct replies to a message you sent, including acknowledged "
                "ones. Defaults to 20 per page. Keep this filter with --after. "
                "Incompatible with --only or --ids.",
            )
            cmd.add_argument(
                "--replies-to-key",
                action=_SingleSelector,
                hint="Use lookup-many with --details for several keys, "
                "then inbox with --ids for the returned reply IDs.",
                metavar="TOKEN",
                help="Read direct replies using your original send or reply key "
                "instead of a parent ID. Keep the same key with --after. "
                "Omit --replies-to, --only and --ids.",
            )
            cmd.add_argument(
                "--replies-from",
                action=_SingleSelector,
                hint="Choose one original recipient or omit --replies-from to read all replies.",
                metavar="ROLE",
                help="With --replies-to or --replies-to-key, read or wait for direct "
                "replies from one recipient. Keep a separate cursor for each recipient.",
            )
            cmd.add_argument(
                "--wait",
                action=_SingleSelector,
                hint="Choose one deadline for this read.",
                type=_wait_seconds,
                metavar="SECONDS",
                help="With --replies-to or --replies-to-key, wait 1-240 seconds "
                "for the first nonempty page. Use --after to skip replies already "
                "processed. By default, check once.",
            )
            cmd.add_argument(
                "--limit",
                type=int,
                metavar="N",
                help="Return 1-100 messages per page. Incompatible with --only or --ids.",
            )
        if action == "thread":
            cmd.add_argument("--after", type=int, default=0, metavar="N")
    return parser


def read_note():
    # Read input before opening a transaction so a human cannot block other writers.
    line = sys.stdin.readline(2002) if sys.stdin.isatty() else sys.stdin.read(2002)
    line = line.removesuffix("\n")
    require(
        0 < len(line) <= 2000 and line.strip() and line.isprintable(),
        "Use one nonblank line of up to 2000 printable characters",
    )
    return line


def recipients(db, mid):
    return dict(
        db.execute(
            "SELECT role, status FROM deliveries WHERE message=? ORDER BY rowid", (mid,)
        )
    )


def saved_reply_matches(path, *, room, role, parent, key, text, mid):
    """Confirm the reply and its only recipient in one read-only snapshot."""
    with read_snapshot(path) as db:
        sender = db.execute(
            """SELECT p.source FROM messages AS r
               JOIN messages AS p ON p.id=r.reply_to AND p.room=r.room
               JOIN deliveries AS d ON d.message=p.id AND d.role=r.source
               WHERE r.id=? AND r.room=? AND r.source=? AND r.token=?
                 AND r.reply_to=? AND r.body=? AND d.status='answered'
                 AND p.source<>r.source""",
            (mid, room, role, key, parent, text),
        ).fetchone()
        if not sender:
            return False
        # The sender may already have acknowledged or answered this reply.
        states = recipients(db, mid)
        return len(states) == 1 and states.get(sender[0]) in (
            "pending",
            "acknowledged",
            "answered",
        )


def post(db, args, targets, parent=None, *, delivery_status=None):
    params = (args.room, args.role, args.key)
    previous = db.execute(
        "SELECT id, body, reply_to FROM messages WHERE room=? AND source=? AND token=?",
        params,
    ).fetchone()
    if previous:
        mid, body, reply_to = previous
        require(
            (body, reply_to) == (args.text, parent)
            and set(recipients(db, mid)) == set(targets),
            "Key already used for a different message",
        )
        return {"id": mid, "duplicate": True}

    # The delivery and the insert share the same write transaction. Check
    # after key replay so a lost receipt can still be recovered.
    if parent is not None and getattr(args, "if_unanswered", False):
        if delivery_status == "answered":
            raise CliError(
                {
                    "code": "reply_already_recorded",
                    "error": "This recipient has already answered.",
                    "hint": "Stop. Check status for the original ID with --as RECIPIENT --own-replies or MCP own_replies=true.",
                }
            )
        require(
            delivery_status in ("pending", "acknowledged"), "Unknown delivery state"
        )

    mid = db.execute(
        "INSERT INTO messages(room,source,token,body,reply_to) VALUES (?,?,?,?,?)",
        (*params, args.text, parent),
    ).lastrowid
    db.executemany(
        "INSERT INTO deliveries(message,role) VALUES (?,?)",
        [(mid, role) for role in targets],
    )
    if parent is not None:
        db.execute(
            "UPDATE deliveries SET status='answered' WHERE message=? AND role=?",
            (parent, args.role),
        )
    return {"id": mid, "duplicate": False}


MAX_ID = 2**63 - 1
SENT_QUESTION_LIMIT = 20


def _resume_bounds(db, room, role, cursor):
    """Keep new mail for the next refresh. Resolve the tie even if it was answered."""
    if cursor is None:
        return MAX_ID, 0, (0, 0), MAX_ID + 1

    error = "Invalid resume cursor for this room and role"
    require(isinstance(cursor, str) and len(cursor) <= 300, error)
    parts = cursor.split(":")
    require(len(parts) == 8 and parts[:3] == ["v1", room, role], error)
    _, _, _, ceiling, incoming, waiting, recipient, replies = parts
    fields = (ceiling, incoming, waiting, replies)
    require(all(re.fullmatch(r"0|[1-9][0-9]{0,18}", x) for x in fields), error)
    high, incoming_id, mid, reply_id = map(int, fields)
    require(0 < max(incoming_id, mid, reply_id) <= high <= MAX_ID, error)
    require(bool(mid) == bool(recipient), error)

    # Zero marks a finished list. Never store a SQLite rowid across calls.
    after = (high, MAX_ID)
    if mid:
        row = db.execute(
            """SELECT d.rowid FROM deliveries d JOIN messages m ON m.id=d.message
               WHERE m.room=? AND m.source=? AND m.reply_to IS NULL
                 AND m.id=? AND d.role=?""",
            (room, role, mid, recipient),
        ).fetchone()
        require(row, error)
        after = (mid, row[0])
    return high, incoming_id or high, after, reply_id


def resume(db, room, role, limit, cursor=None):
    """Return one consistent, role-specific snapshot. Never select text or keys."""
    require(1 <= limit <= 100, "Use a limit from 1 to 100")
    high, incoming_after, waiting_after, replies_before = _resume_bounds(
        db, room, role, cursor
    )
    totals = dict(incoming=0, waiting_on=0, replies=0)
    incoming, waiting = [], []
    replies = deque(maxlen=limit + 1)
    rows = db.execute(
        """SELECT m.id, m.source, m.reply_to, d.role, d.status, d.rowid
           FROM messages AS m JOIN deliveries AS d ON d.message=m.id
           WHERE m.room=:room AND m.id<=:high AND (
              (m.reply_to IS NULL AND d.status IN ('pending','acknowledged')
               AND (m.source=:role OR d.role=:role))
              OR (m.reply_to IS NOT NULL AND d.role=:role AND d.status='pending')
           )
           ORDER BY m.id, d.rowid""",
        {"room": room, "role": role, "high": high},
    )
    # Look ahead one row per list. Count open items across all pages. On the
    # first read, the last matching ID sets the ceiling without inspecting
    # unrelated mail. Subsequent pages exclude messages sent after that read.
    for mid, source, parent, recipient, status, position in rows:
        if cursor is None:
            high = mid
        if parent is not None:
            totals["replies"] += 1
            if mid < replies_before:
                replies.appendleft(dict(id=mid, source=source, reply_to=parent))
        elif source == role:
            totals["waiting_on"] += 1
            if (mid, position) > waiting_after and len(waiting) <= limit:
                waiting.append(dict(id=mid, recipient=recipient, status=status))
        else:
            totals["incoming"] += 1
            if mid > incoming_after and len(incoming) <= limit:
                incoming.append(dict(id=mid, source=source, status=status))
    result = dict(
        room=room,
        role=role,
        incoming=incoming[:limit],
        waiting_on=waiting[:limit],
        replies=list(replies)[:limit],
        totals=totals,
    )
    if max(len(incoming), len(waiting), len(replies)) > limit:
        last_in = incoming[limit - 1]["id"] if len(incoming) > limit else 0
        last_out = waiting[limit - 1] if len(waiting) > limit else None
        last_reply = replies[limit - 1]["id"] if len(replies) > limit else 0
        delivery = f"{last_out['id']}:{last_out['recipient']}" if last_out else "0:"
        result["next_cursor"] = (
            f"v1:{room}:{role}:{high}:{last_in}:{delivery}:{last_reply}"
        )
    return result


def explain_resume(view, language, *, reply_commands=False):
    """Format only the delivery metadata already returned for this page."""
    zh = language == "zh"
    room, role = name(view["room"]), name(view["role"])
    lines = [f"房间 {room} | 当前角色 {role}" if zh else f"Room {room} | Role {role}"]

    def section(key, title):
        rows = view[key]
        total = view["totals"][key]
        lines.append(
            f"{title}（本页 {len(rows)} 项，共 {total} 项）"
            if zh
            else f"{title} ({len(rows)} shown, {total} total)"
        )
        return rows

    waiting = section("waiting_on", "等对方回复" if zh else "Waiting on others")
    for row in waiting:
        mid, recipient = row["id"], name(row["recipient"])
        require(type(mid) is int and 0 < mid <= MAX_ID, "Invalid question ID")
        if row["status"] == "acknowledged":
            state = (
                "已确认收件，尚未回复。"
                if zh
                else "acknowledged receipt and still owes a reply."
            )
        else:
            state = "尚未确认收件或回复。" if zh else "has not acknowledged or replied."
        if reply_commands:
            state += (
                f" | inbox {room} --as {role} --replies-to {mid}"
                f" --replies-from {recipient} --pending-replies --wait 30"
            )
        lines.append(f"  #{mid}  {recipient} {state}")

    if reply_commands and waiting:
        lines.append(
            "  只等未处理的回信。若遇到 reply_timeout，复制命令到收件人名称为止，先查历史再决定是否重发。"
            if zh
            else "  Waits skip handled replies. On reply_timeout, copy the command "
            "through the recipient name to check history before resending."
        )

    incoming = section("incoming", "待我回复" if zh else "Awaiting your reply")
    for row in incoming:
        source = name(row["source"])
        if row["status"] == "acknowledged":
            state = (
                "我已确认收件，尚未回复。"
                if zh
                else "You acknowledged it. Your reply is pending."
            )
        else:
            state = "我还没有确认收件。" if zh else "You have not acknowledged it yet."
        sender = f"来自 {source}，" if zh else f"From {source}. "
        lines.append(f"  #{row['id']}  {sender}{state}")

    if reply_commands and incoming:
        ids = [row["id"] for row in incoming]
        _validate_ids(ids)
        label = (
            "读取仍待我回复的原信" if zh else "Read questions still awaiting your reply"
        )
        lines.append(
            f"  {label} | inbox {room} --as {role} --unanswered --ids {' '.join(map(str, ids))}"
        )

    replies = section("replies", "收到的回信" if zh else "Replies to review")
    for row in replies:
        mid, source, parent = row["id"], name(row["source"]), row["reply_to"]
        require(
            type(mid) is int and type(parent) is int and 0 < parent < mid <= MAX_ID,
            "Invalid reply reference",
        )
        detail = (
            f"{source} 回复了 #{parent}。" if zh else f"{source} replied to #{parent}."
        )
        if reply_commands:
            detail += f" | inbox {room} --as {role} --only {mid}"
        lines.append(f"  #{mid}  {detail}")

    if reply_commands and replies:
        ids = [row["id"] for row in replies]
        _validate_ids(ids)
        label = "读取仍待处理的回信" if zh else "Read replies still pending review"
        lines.append(
            f"  {label} | inbox {room} --as {role} --pending-replies --ids {' '.join(map(str, ids))}"
        )

    if "next_cursor" in view:
        label = "下一页" if zh else "Next page"
        lines.append(f"{label}  --cursor {view['next_cursor']}")
    return "\n".join(lines)


def _valid_ids(ids, limit):
    return (
        1 <= len(ids) <= limit
        and all(type(mid) is int and 1 <= mid <= MAX_ID for mid in ids)
        and len(set(ids)) == len(ids)
    )


def _validate_ids(ids, *, limit=100):
    require(_valid_ids(ids, limit), f"Use 1-{limit} distinct positive message IDs")


def id_placeholders(ids, *, limit=100):
    """Validate a bounded selection before building a parameterized IN clause."""
    _validate_ids(ids, limit=limit)
    return ",".join("?" for _ in ids)


def _sent_by_key(db, room, sender, key):
    """Resolve the same unique address used for retries without reading the body."""
    row = db.execute(
        "SELECT id, reply_to FROM messages WHERE room=? AND source=? AND token=?",
        (room, sender, key),
    ).fetchone()
    if row is None:
        raise CliError(LOOKUP_NOT_FOUND)
    return row


def _lookup_many(db, args):
    """Resolve scoped keys and all matching receipts in the caller's snapshot."""
    marks = ",".join("?" for _ in args.keys)
    matches = {
        token: (mid, parent)
        for token, mid, parent in db.execute(
            f"""SELECT token, id, reply_to FROM messages
                WHERE room=? AND source=? AND token IN ({marks})""",
            (args.room, args.role, *args.keys),
        )
    }
    ids = [mid for mid, _ in matches.values()]
    receipts = {}
    if ids:
        for row in _status_rows(db, args.room, ids, id_placeholders(ids), args.details):
            require(row["recipients"], "Missing delivery receipts")
            receipts[row["id"]] = row
    rows = []
    for index, key in enumerate(args.keys):
        if key in matches:
            mid, parent = matches[key]
            rows.append(dict(index=index, reply_to=parent, **receipts[mid]))
        else:
            rows.append(dict(index=index, code=LOOKUP_NOT_FOUND["code"]))
    return {"statuses": rows}


def _check_page(after, limit):
    require(0 <= after <= MAX_ID, "Invalid cursor")
    if limit is not None:
        require(type(limit) is int and 1 <= limit <= 100, "Use a limit from 1 to 100")


def valid_sent_question(row, mid):
    """Only the selected original's local ID and one printable line may leave."""
    return (
        isinstance(row, dict)
        and set(row) == {"id", "text"}
        and type(row["id"]) is int
        and row["id"] == mid
        and isinstance(row["text"], str)
        and 0 < len(row["text"]) <= 2000
        and bool(row["text"].strip())
        and row["text"].isprintable()
    )


def valid_sent_questions(data, ids):
    """Check the complete selection before returning any of its text."""
    return (
        isinstance(ids, list)
        and _valid_ids(ids, SENT_QUESTION_LIMIT)
        and isinstance(data, dict)
        and set(data) == {"messages"}
        and isinstance(data["messages"], list)
        and len(data["messages"]) == len(ids)
        and all(
            valid_sent_question(row, mid) for row, mid in zip(data["messages"], ids)
        )
    )


def _read_questions(db, args, roles):
    room, role = args.room, args.role
    mid, ids = getattr(args, "id", None), getattr(args, "ids", None)
    require((mid is None) != (ids is None), "Choose one ID or --ids")
    selected = [mid] if ids is None else ids
    require(isinstance(selected, list), "Use a list of message IDs")
    marks = id_placeholders(selected, limit=SENT_QUESTION_LIMIT)
    answered_ids = None
    if args.action == "sent-question":
        query = f"""SELECT id, body FROM messages
            WHERE room=? AND source=? AND reply_to IS NULL AND id IN ({marks})"""
        unavailable = "Original unavailable for this sender"
    else:
        # Check every sender and receipt before omitting answered originals.
        outstanding, answered = _outstanding_ids(
            db, room, role, selected, replies=False
        )
        senders = db.execute(
            f"SELECT source FROM messages WHERE room=? AND id IN ({marks})",
            (room, *selected),
        )
        require(
            all(sender in roles and sender != role for (sender,) in senders),
            "Invalid sender",
        )
        if getattr(args, "unanswered", False):
            selected, answered_ids = outstanding, answered
            if not selected:
                return dict(messages=[], answered_ids=answered_ids)
            marks = id_placeholders(selected, limit=SENT_QUESTION_LIMIT)
        query = f"""SELECT m.id, m.body FROM messages m
            JOIN deliveries d ON d.message=m.id
            WHERE m.room=? AND d.role=? AND m.reply_to IS NULL AND m.id IN ({marks})"""
        unavailable = "Original unavailable for this recipient"
    bodies = dict(db.execute(query, (room, role, *selected)))
    require(len(bodies) == len(selected), unavailable)
    data = dict(messages=[dict(id=i, text=bodies[i]) for i in selected])
    require(valid_sent_questions(data, selected), "Invalid original message")
    if answered_ids is not None:
        data["answered_ids"] = answered_ids
        return data
    return data["messages"][0] if ids is None else data


def recipient_counts(row):
    """Count each original delivery once, regardless of follow-up replies."""
    counts = dict(pending=0, acknowledged=0, answered=0)
    for state in row["recipients"].values():
        require(state in counts, "Invalid delivery state")
        counts[state] += 1
    return dict(id=row["id"], total=len(row["recipients"]), counts=counts)


def open_questions(db, room, role, roles, limit, before, *, recipient_selection=None):
    """Page sent originals with outstanding recipients, in one read snapshot."""
    _check_page(0, limit)
    limit = 20 if limit is None else limit
    ceiling = MAX_ID
    if before is not None:
        _validate_ids([before])
        # The cursor remains valid if the last recipient has since replied.
        anchor = db.execute(
            """SELECT 1 FROM messages WHERE room=? AND source=? AND id=?
               AND reply_to IS NULL""",
            (room, role, before),
        ).fetchone()
        require(
            anchor, "Use an original ID sent by this role in this room for --before"
        )
        ceiling = before - 1

    # Filter the page and lookahead by unanswered recipients, keeping the
    # complete delivery list for receipt checks on each selected original.
    peers = roles - {role}
    excluded = ()
    target_filter = ""
    if recipient_selection is not None:
        require(recipient_selection.keys() == peers, "Incomplete recipient selection")
        excluded = tuple(p for p in peers if not recipient_selection[p])
        if excluded:
            # Unknown or missing recipients must still reach validation.
            marks = ",".join("?" for _ in excluded)
            target_filter = f"AND (d.role IS NULL OR d.role NOT IN ({marks}))"
    rows = db.execute(
        f"""SELECT m.id FROM messages m LEFT JOIN deliveries d ON d.message=m.id
           WHERE m.room=? AND m.source=? AND m.reply_to IS NULL AND m.id<=?
           GROUP BY m.id HAVING max(d.status IS NOT 'answered' {target_filter})
           ORDER BY m.id DESC LIMIT ?""",
        (room, role, ceiling, *excluded, limit + 1),
    ).fetchall()
    if not rows:
        return dict(statuses=[])
    ids = [mid for (mid,) in rows[:limit]]
    receipts = question_receipts(db, room, ids, peers)
    result = dict(statuses=[recipient_counts(row) for row in receipts])
    if len(rows) > limit:
        result["next_before"] = ids[-1]
    return result


def question_receipts(db, room, ids, peers):
    """Cross-check direct replies for original IDs already scoped to this sender."""
    marks = id_placeholders(ids)
    receipts = _status_rows(db, room, ids, marks, False)
    answered = set()
    for parent, author, first in db.execute(
        f"""SELECT reply_to, source, min(id) FROM messages
            WHERE room=? AND reply_to IN ({marks}) GROUP BY reply_to, source""",
        (room, *ids),
    ):
        require(first > parent, "Invalid reply order")
        answered.add((parent, author))
    expected = set()
    for row in receipts:
        targets = row["recipients"]
        require(targets and targets.keys() <= peers, "Invalid question recipients")
        expected.update(
            (row["id"], peer) for peer, state in targets.items() if state == "answered"
        )
    require(expected == answered, "Inconsistent reply receipt")
    return receipts


def sent_replies(db, room, role, roles, limit, before):
    """Recover one role's outgoing reply receipts in a single read snapshot."""
    _check_page(0, limit)
    if limit is None:
        limit = 20
    ceiling = MAX_ID
    if before is not None:
        _validate_ids([before])
        anchor = db.execute(
            """SELECT 1 FROM messages WHERE room=? AND source=? AND id=?
               AND reply_to IS NOT NULL""",
            (room, role, before),
        ).fetchone()
        require(anchor, "Use a reply ID sent by this role in this room for --before")
        ceiling = before - 1

    # Page by the reply ID, not the parent. A recipient can send multiple
    # replies to one question, even after newer questions have been answered.
    rows = db.execute(
        """SELECT r.id, r.reply_to, p.source, d.status FROM messages AS r
           LEFT JOIN messages AS p ON p.id=r.reply_to AND p.room=r.room
           LEFT JOIN deliveries AS d ON d.message=p.id AND d.role=r.source
           WHERE r.room=? AND r.source=? AND r.reply_to IS NOT NULL AND r.id<=?
           ORDER BY r.id DESC LIMIT ?""",
        (room, role, ceiling, limit + 1),
    ).fetchall()
    result = dict(room=room, role=role, replies=[])
    if not rows:
        return result
    ids = [row[0] for row in rows[:limit]]
    marks = id_placeholders(ids)
    receipts = _status_rows(db, room, ids, marks, False)
    # Check for a follow-up without bringing back a whole discussion.
    followups = {}
    for parent, author, first in db.execute(
        f"""SELECT reply_to, source, min(id) FROM messages
            WHERE room=? AND reply_to IN ({marks}) GROUP BY reply_to, source""",
        (room, *ids),
    ):
        require(
            parent not in followups and first > parent, "Inconsistent reply receipt"
        )
        followups[parent] = author
    for (rid, parent, recipient, original_state), receipt in zip(
        rows[:limit], receipts
    ):
        targets = receipt["recipients"]
        status = targets.get(recipient)
        require(
            type(parent) is int
            and 0 < parent < rid
            and recipient in roles
            and recipient != role
            and original_state == "answered"
            and len(targets) == 1
            and status in ("pending", "acknowledged", "answered")
            and (status == "answered") == (rid in followups)
            and (rid not in followups or followups[rid] == recipient),
            "Inconsistent reply receipt",
        )
        result["replies"].append(
            dict(id=rid, reply_to=parent, recipient=recipient, status=status)
        )
    if len(rows) > limit:
        result["next_before"] = ids[-1]
    return result


def _outstanding_ids(db, room, role, ids, *, replies):
    """Recheck the exact handoff selection before fetching any message text."""
    marks = id_placeholders(ids)
    states = _addressed_states(
        db, room, ids, marks, role, kind="replies" if replies else "originals"
    )
    # The first response per selected message is enough to check its receipt, even for
    # a long discussion. Another recipient's reply never settles this role.
    first = dict(
        db.execute(
            f"""SELECT reply_to, min(id) FROM messages
                WHERE room=? AND source=? AND reply_to IN ({marks})
                GROUP BY reply_to""",
            (room, role, *ids),
        )
    )
    pending, skipped = [], []
    for mid in ids:
        require(
            states[mid] in ("pending", "acknowledged", "answered")
            and (states[mid] == "answered") == (mid in first)
            and (mid not in first or first[mid] > mid),
            "Inconsistent reply receipt",
        )
        # Acknowledging a reply removes it from resume. An acknowledged
        # original still needs an answer, even after another recipient replied.
        handled = states[mid] != "pending" if replies else mid in first
        (skipped if handled else pending).append(mid)
    return pending, skipped


def _pending_inbox(db, args, roles):
    """Page pending mail or list unanswered originals in one read transaction."""
    after = 0 if args.after is None else args.after
    limit = 20 if args.limit is None else args.limit
    _check_page(after, limit)
    selection = getattr(args, "sender_selection", None)
    source_filter = ""
    sources = ()
    if selection is not None:
        # Missing metadata must not look like an empty inbox. Apply the
        # selection to the lookahead too, before any message text is read.
        require(selection.keys() == roles - {args.role}, "Incomplete sender selection")
        sources = tuple(role for role, include in selection.items() if include)
        if not sources:
            return dict(room=args.room, messages=[])
        marks = ",".join("?" for _ in sources)
        source_filter = f"AND m.source IN ({marks})"
    ids_only = getattr(args, "unanswered_ids", False)
    condition = (
        "m.reply_to IS NULL AND d.status IN ('pending', 'acknowledged')"
        if ids_only
        else "d.status='pending'"
    )
    candidates = db.execute(
        f"""SELECT m.id, m.source, m.reply_to, d.status FROM messages m
           JOIN deliveries d ON d.message=m.id
           WHERE m.room=? AND m.id>? AND m.source<>?
           AND d.role=? AND {condition} {source_filter}
           ORDER BY m.id LIMIT ?""",
        (args.room, after, args.role, args.role, *sources, limit + 1),
    ).fetchall()
    if not candidates:
        return dict(room=args.room, messages=[])

    # Check the whole selected page before reading any bodies. Replies also
    # need a matching parent receipt. The lookahead contributes only a cursor.
    page = candidates[:limit]
    require(all(source in roles for _, source, _, _ in page), "Unknown sender")
    for replies in (False, True):
        ids = [mid for mid, _, parent, _ in page if (parent is not None) == replies]
        if ids:
            _, skipped = _outstanding_ids(
                db, args.room, args.role, ids, replies=replies
            )
            require(not skipped, "Inconsistent pending delivery")
    if ids_only:
        result = dict(
            room=args.room,
            messages=[
                dict(id=mid, source=source, status=status)
                for mid, source, _, status in page
            ],
        )
    else:
        result = read_messages(
            db,
            argparse.Namespace(
                action="inbox",
                room=args.room,
                role=args.role,
                only=None,
                after=None,
                ids=[mid for mid, _, _, _ in page],
            ),
        )
    if len(candidates) > limit:
        result["next_after"] = page[-1][0]
    return result


def read_messages(db, args):
    """Select addressed mail in SQLite and preserve each group's delivery order."""
    inbox = args.action == "inbox"
    role = args.role if inbox else None
    after = 0 if args.after is None else args.after
    only = args.only if inbox else None
    ids = getattr(args, "ids", None) if inbox else None
    replies_to = getattr(args, "replies_to", None) if inbox else None
    key = getattr(args, "replies_to_key", None) if inbox else None
    responder = getattr(args, "replies_from", None) if inbox else None
    limit = getattr(args, "limit", None) if inbox else None
    if responder is not None:
        require(replies_to is not None or key is not None, "Choose a parent message")
    _check_page(after, limit)
    if limit is not None:
        require(only is None and ids is None, "Omit --limit for an exact selection")

    unanswered = getattr(args, "unanswered", False)
    pending_replies = getattr(args, "pending_replies", False)
    extras = {}
    pending_page = pending_replies and (replies_to is not None or key is not None)
    require(not (unanswered and pending_replies), "Choose questions or replies")
    if pending_page:
        require(only is None and ids is None, "Choose a parent or exact reply IDs")
    elif inbox and (unanswered or pending_replies):
        require(
            (only is not None) != (ids is not None)
            and args.after is None
            and replies_to is None
            and key is None
            and getattr(args, "wait", None) is None,
            "Use --pending-replies with --replies-to, --replies-to-key, --ids or --only"
            if pending_replies
            else "Use --unanswered with --ids or --only for original questions",
        )
        ids, omitted = _outstanding_ids(
            db,
            args.room,
            role,
            [only] if only is not None else ids,
            replies=pending_replies,
        )
        extras["handled_ids" if pending_replies else "answered_ids"] = omitted
        if not ids:
            return dict(room=args.room, messages=[], **extras)
        only = None

    # Scope both the page and its lookahead to the same parent. Check ownership
    # before touching any bodies, even for an empty page or an old cursor.
    parent_filter, parent_args = "", ()
    if key is not None:
        require(replies_to is None, "Choose one parent selector")
        replies_to, _ = _sent_by_key(db, args.room, role, key)
    elif replies_to is not None:
        require(
            type(replies_to) is int and 1 <= replies_to <= MAX_ID, "Invalid parent ID"
        )
        sent = db.execute(
            "SELECT 1 FROM messages WHERE id=? AND room=? AND source=?",
            (replies_to, args.room, role),
        ).fetchone()
        require(sent, "Parent message unavailable for this sender")
    if replies_to is not None:
        require(only is None and ids is None, "Omit --only and --ids with --replies-to")
        parent_filter, parent_args = "AND m.reply_to=?", (replies_to,)
        if responder is not None:
            # Room membership alone does not mean this role got the question.
            # Check the delivery in every snapshot, before reading any bodies.
            addressed = db.execute(
                "SELECT 1 FROM deliveries WHERE message=? AND role=?",
                (replies_to, responder),
            ).fetchone()
            require(addressed, "The selected role did not receive this message")
            parent_filter += " AND m.source=?"
            parent_args += (responder,)
        after = max(after, replies_to)
        if limit is None:
            limit = 20

    if pending_page:
        # Page by delivery state before fetching text. One extra ID settles
        # the cursor even if a long tail of handled replies follows this page.
        candidates = db.execute(
            f"""SELECT m.id FROM messages AS m JOIN deliveries AS d ON d.message=m.id
                WHERE m.room=? AND m.id>? {parent_filter}
                  AND d.role=? AND d.status='pending'
                ORDER BY m.id LIMIT ?""",
            (args.room, after, *parent_args, role, limit + 1),
        ).fetchall()
        if not candidates:
            return dict(room=args.room, messages=[])
        ids = [row[0] for row in candidates[:limit]]
        # Apply the same parent and follow-up consistency checks as a saved
        # list, within this snapshot. Only the selected bodies may be read.
        ids, omitted = _outstanding_ids(db, args.room, role, ids, replies=True)
        require(not omitted, "Inconsistent reply receipt")
        if len(candidates) > limit:
            extras["next_after"] = ids[-1]
        limit = None

    selector, positions = "> ?", (after,)
    if only is not None:
        require(1 <= only <= MAX_ID, "Invalid message ID")
        selector, positions = "= ?", (only,)
    elif ids is not None:
        marks = id_placeholders(ids)
        # The handoff filters already checked every delivery in this snapshot.
        if not (unanswered or pending_replies):
            count = db.execute(
                f"""SELECT count(*) FROM messages AS m
                    JOIN deliveries AS d ON d.message=m.id
                    WHERE m.room=? AND d.role=? AND m.id IN ({marks})""",
                (args.room, role, *ids),
            ).fetchone()[0]
            require(count == len(ids), "Message not in this inbox")
        selector, positions = f"IN ({marks})", ids

    rows = db.execute(
        f"""SELECT m.id, m.source, m.body, m.reply_to,
                   (SELECT group_concat(role, ',') FROM
                       (SELECT role FROM deliveries
                        WHERE message=m.id ORDER BY rowid))
            FROM messages AS m
            WHERE m.room=? AND m.id {selector} {parent_filter}
              AND (? IS NULL OR EXISTS (
                  SELECT 1 FROM deliveries AS d
                  WHERE d.message=m.id AND d.role=?))
            ORDER BY m.id LIMIT ?""",
        (
            args.room,
            *positions,
            *parent_args,
            role,
            role,
            -1 if limit is None else limit,
        ),
    )
    messages = []
    for mid, source, text, parent, joined in rows:
        # name() excludes commas. Each body crosses into Python only once,
        # even when the selected message has many recipients.
        targets = joined.split(",") if joined else []
        messages.append(
            dict(id=mid, source=source, to=targets, text=text, reply_to=parent)
        )
    if only is not None:
        require(messages, "Message not in this inbox")
    if ids is not None:
        by_id = {message["id"]: message for message in messages}
        require(len(by_id) == len(ids), "Message not in this inbox")
        messages = [by_id[mid] for mid in ids]
    result = {"room": args.room, "messages": messages, **extras}
    if limit is not None and len(messages) == limit:
        # Check for another delivery in the same transaction without decoding
        # any body beyond the requested batch or advancing past unseen mail.
        last = messages[-1]["id"]
        more = db.execute(
            f"""SELECT 1 FROM messages AS m JOIN deliveries AS d ON d.message=m.id
                WHERE m.room=? AND m.id>? {parent_filter} AND d.role=? LIMIT 1""",
            (args.room, last, *parent_args, role),
        ).fetchone()
        if more:
            result["next_after"] = last
    return result


def _addressed_states(
    db, room, ids, marks, role, *, kind=None, replies_to=None, replies_from=None
):
    """Verify the entire selection in the caller's read or write transaction."""
    condition = ""
    params = (room, role, *ids)
    if kind == "originals":
        condition = "AND m.reply_to IS NULL"
    elif kind == "replies":
        condition = """AND m.reply_to > 0 AND m.reply_to < m.id AND EXISTS (
            SELECT 1 FROM messages AS parent
            JOIN deliveries AS sent ON sent.message=parent.id AND sent.role=m.source
            WHERE parent.id=m.reply_to AND parent.room=m.room AND parent.source=d.role
                AND sent.status='answered' AND m.source<>d.role
        )"""
    if replies_to is not None:
        require(
            kind == "replies" and type(replies_to) is int and 1 <= replies_to <= MAX_ID,
            "Invalid parent ID",
        )
        condition += " AND m.reply_to=?"
        params += (replies_to,)
    if replies_from is not None:
        require(replies_to is not None, "Use --replies-from with --replies-to")
        condition += " AND m.source=?"
        params += (name(replies_from),)
    states = dict(
        db.execute(
            f"""SELECT m.id, d.status FROM messages AS m
            JOIN deliveries AS d ON d.message=m.id
            WHERE m.room=? AND d.role=? AND m.id IN ({marks}) {condition}""",
            params,
        )
    )
    if len(states) != len(ids):
        if replies_to is not None:
            # Only this pre-write check can guarantee no receipt changed.
            raise CliError(ACK_SELECTION_MISMATCH)
        raise ValueError("Message not in this inbox")
    return states


def _own_reply_rows(db, room, ids, marks, role):
    states = _addressed_states(db, room, ids, marks, role)
    replies = {mid: [] for mid in ids}
    for mid, rid in db.execute(
        f"""SELECT reply_to, id FROM messages
            WHERE room=? AND source=? AND reply_to IN ({marks})
            ORDER BY reply_to, id""",
        (room, role, *ids),
    ):
        require(rid > mid, "Inconsistent reply receipt")
        replies[mid].append(rid)
    rows = []
    for mid in ids:
        state = states[mid]
        require(
            state in ("pending", "acknowledged", "answered")
            and (state == "answered") == bool(replies[mid]),
            "Inconsistent reply receipt",
        )
        rows.append(
            dict(id=mid, recipients={role: state}, reply_ids={role: replies[mid]})
        )
    return rows


def read_status(db, args):
    """Verify the entire selection before looking up receipts or direct replies."""
    if args.action == "lookup":
        mid, parent = _sent_by_key(db, args.room, args.role, args.key)
        result = _status_rows(db, args.room, [mid], "?", args.details)[0]
        return dict(result, reply_to=parent)

    batch = args.action == "statuses"
    ids = args.ids if batch else [args.id]
    role = getattr(args, "role", None)
    require(not batch or role is not None, "Use --as ROLE with statuses")
    marks = id_placeholders(ids)
    if getattr(args, "own_replies", False):
        require(
            role is not None and not args.details,
            "Use --own-replies with --as RECIPIENT and omit --details",
        )
        rows = _own_reply_rows(db, args.room, ids, marks, role)
    else:
        sources = db.execute(
            f"SELECT source FROM messages WHERE room=? AND id IN ({marks})",
            (args.room, *ids),
        ).fetchall()
        require(len(sources) == len(ids), "Unknown message in room")
        # MCP always binds a current room member. Only a single delivery
        # receipt is visible room-wide. CLI --as still selects the sender.
        if getattr(args, "room_receipt", False):
            require(
                args.action == "status" and not args.details and role is not None,
                "Use a single message ID without details for a room receipt",
            )
        elif role is not None:
            require(
                all(source == role for (source,) in sources),
                "This role did not send the message",
            )
        rows = _status_rows(db, args.room, ids, marks, args.details)
    return {"statuses": rows} if batch else rows[0]


def _status_rows(db, room, ids, marks, details):
    """Return delivery state in request order for already scoped message IDs."""
    results = {mid: {"id": mid, "recipients": {}} for mid in ids}
    for mid, role, state in db.execute(
        f"""SELECT message, role, status FROM deliveries
            WHERE message IN ({marks}) ORDER BY message, rowid""",
        ids,
    ):
        results[mid]["recipients"][role] = state
    if details:
        for item in results.values():
            item["reply_ids"] = {role: [] for role in item["recipients"]}
        # Only the order within each parent matters. The results dict keeps
        # the caller's parent order even when the index visits them differently.
        for parent, mid, author in db.execute(
            f"""SELECT reply_to, id, source FROM messages
                WHERE room=? AND reply_to IN ({marks}) ORDER BY reply_to, id""",
            (room, *ids),
        ):
            replies = results[parent]["reply_ids"]
            require(author in replies, "Unexpected reply author")
            replies[author].append(mid)
    return list(results.values())


def acknowledge(db, args):
    """Validate every delivery under the write lock before changing any of them."""
    batch = args.action == "ack-many"
    ids = args.ids if batch else [args.id]
    marks = id_placeholders(ids)
    parent = getattr(args, "replies_to", None)
    responder = getattr(args, "replies_from", None)
    if parent is not None or responder is not None:
        # Check handled IDs too. A retry cannot silently skip a mismatched ID.
        states = _addressed_states(
            db,
            args.room,
            ids,
            marks,
            args.role,
            kind="replies",
            replies_to=parent,
            replies_from=responder,
        )
    else:
        states = dict(
            db.execute(
                f"""SELECT m.id, d.status FROM messages AS m
                    LEFT JOIN deliveries AS d ON d.message=m.id AND d.role=?
                    WHERE m.room=? AND m.id IN ({marks})""",
                (args.role, args.room, *ids),
            )
        )
        require(len(states) == len(ids), "Unknown message in room")
        require(None not in states.values(), "Message was not addressed to this role")
    require(
        set(states.values()) <= {"pending", "acknowledged", "answered"},
        "Unexpected delivery state",
    )
    pending = [mid for mid in ids if states[mid] == "pending"]
    if pending:
        updated = db.execute(
            f"""UPDATE deliveries SET status='acknowledged'
                WHERE role=? AND status='pending' AND message IN ({marks})""",
            (args.role, *ids),
        )
        require(updated.rowcount == len(pending), "Incomplete acknowledgment")
        for mid in pending:
            states[mid] = "acknowledged"
    receipts = [dict(id=mid, role=args.role, status=states[mid]) for mid in ids]
    return {"receipts": receipts} if batch else receipts[0]


def _fingerprinted_inbox(db, args, expected):
    """Compare the visible message in the caller's snapshot or write transaction."""
    if expected is not None:
        require(re.fullmatch("[0-9a-f]{64}", expected), "Invalid message fingerprint")
    if args.action == "inbox":
        require(
            args.only is not None
            and not getattr(args, "unanswered", False)
            and not getattr(args, "pending_replies", False),
            "Use a single --only ID without delivery filters for a fingerprint",
        )
        request = args
    else:
        require(args.action in ("reply", "ack"), "Select one inbox message")
        request = argparse.Namespace(
            action="inbox", room=args.room, role=args.role, only=args.id, after=None
        )
    page = read_messages(db, request)
    # Bind the role and the complete addressed row. Receipt state and later
    # replies change normally and are deliberately absent from this record.
    message = page["messages"][0]
    record = ["agent-mail/inbox/v1", args.room, args.role, message]
    parent = message["reply_to"]
    if parent is not None:
        # Two different requests may have the same short answer. Include only
        # the immediate parent this role sent to the responder, without returning it.
        row = db.execute(
            """SELECT p.body, p.reply_to FROM messages AS p
               JOIN deliveries AS d ON d.message=p.id
               WHERE p.room=? AND p.source=? AND p.id=? AND p.id<? AND d.role=?""",
            (args.room, args.role, parent, message["id"], message["source"]),
        ).fetchone()
        require(row and message["to"] == [args.role], "Cannot verify reply parent")
        record.append(
            dict(text=row[0], reply_to=row[1], to=list(recipients(db, parent)))
        )
    data = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    fingerprint = sha256(data.encode("utf-8")).hexdigest()
    if expected is not None and expected != fingerprint:
        raise CliError(MESSAGE_CHANGED)
    return dict(page, fingerprint=fingerprint)


def handle(db, args):
    room, action = args.room, args.action
    entry = db.execute("SELECT roles FROM rooms WHERE name=?", (room,)).fetchone()
    if action == "create":
        require(entry is None, "Room already exists. Membership is fixed.")
        roles = [name(role) for role in args.roles]
        require(
            len(roles) == len(set(roles)) >= 2, "Choose at least two distinct roles"
        )
        db.execute("INSERT INTO rooms VALUES (?,?)", (room, json.dumps(roles)))
        db.execute(RESUME_INDEX)
        db.execute(REPLY_INDEX)
        return {"room": room, "roles": roles}

    require(entry, "Unknown room")
    roles = set(json.loads(entry[0]))
    if hasattr(args, "role"):
        require(args.role in roles, "Unknown role")
    expected = getattr(args, "expect_fingerprint", None)
    if expected is not None or getattr(args, "fingerprint", False):
        page = _fingerprinted_inbox(db, args, expected)
        if action == "inbox":
            return page
    if action == "resume":
        return resume(db, room, args.role, args.limit, args.cursor)
    if action == "sent-replies":
        return sent_replies(db, room, args.role, roles, args.limit, args.before)
    if action == "open-questions":
        return open_questions(
            db,
            room,
            args.role,
            roles,
            args.limit,
            args.before,
            recipient_selection=getattr(args, "recipient_selection", None),
        )
    if action in ("sent-question", "received-question"):
        return _read_questions(db, args, roles)
    if action == "send":
        targets = set(args.to)
        require(
            len(targets) == len(args.to)
            and targets <= roles
            and args.role not in targets,
            "Select distinct room members other than the sender",
        )
        return post(db, args, args.to)
    if action in ("inbox", "thread"):
        return read_messages(db, args)
    if action == "pending-inbox":
        return _pending_inbox(db, args, roles)
    if action == "lookup-many":
        return _lookup_many(db, args)
    if action in ("status", "statuses", "lookup"):
        return read_status(db, args)
    if action in ("ack", "ack-many"):
        return acknowledge(db, args)

    require(action == "reply", "Unknown mailbox operation")
    source = db.execute(
        "SELECT source FROM messages WHERE room=? AND id=?", (room, args.id)
    ).fetchone()
    require(source, "Unknown message in room")
    states = recipients(db, args.id)
    require(args.role in states, "Message was not addressed to this role")
    return post(db, args, [source[0]], args.id, delivery_status=states[args.role])


class CliError(ValueError):
    """A diagnostic with public, structured recovery steps."""

    def __init__(self, report: dict):
        super().__init__(report["error"])
        self.report = report


def main(argv=None):
    parser = cli()
    args = parser.parse_args(argv)
    if args.action in ("demo", "discover", "check", "check-folder"):
        if args.db is not None:
            parser.error(f"{args.action} does not accept --db")
        if args.action == "demo" and (
            args.file or args.file_peer or args.shared_folder
        ):
            try:
                from file_demo import FileDemoFailed, explain_file_demo

                if args.shared_folder:
                    from file_demo import run_shared_demo as run_example
                elif args.file_peer:
                    from file_demo import run_peer_demo as run_example
                else:
                    from file_demo import run_file_demo as run_example
            except ImportError:
                raise CliError(
                    dict(
                        code="file_demo_failed",
                        stage="setup",
                        error="Could not load the file demo.",
                        hint="Run from a clean checkout with all files from the same revision.",
                    )
                ) from None

            try:
                result = run_example()
            except FileDemoFailed as exc:
                raise CliError(exc.report) from None
            if args.explain:
                print(explain_file_demo(result, args.explain))
                return
        elif args.action == "demo":
            from handoff_demo import explain_demo, run_conversation, run_demo

            if args.chat:
                if args.explain:
                    parser.error("choose --chat or --explain")
                print(run_conversation(args.chat))
                return

            result = run_demo(args.history or 0)
            if args.explain:
                print(explain_demo(result, args.explain))
                return
        elif args.action == "check-folder":
            try:
                from folder_check import FolderCheckFailed, check_folder
            except ImportError:
                raise CliError(
                    dict(
                        code="folder_check_failed",
                        stage="setup",
                        error="Could not load the folder check.",
                        hint="Run from a clean checkout with all files from the same revision.",
                    )
                ) from None
            try:
                result = check_folder(args.path)
            except FolderCheckFailed as exc:
                raise CliError(exc.report) from None
        elif args.action == "discover":
            from discovery import discover

            result = dict(
                scope="installation_markers",
                assistants=discover(),
                inbox="unverified",
                reply="unverified",
            )
        else:
            from mail_check import CheckFailed, MissingMcpSdk, run_check

            if args.dsh == "exchange" and args.access != "reply-only":
                parser.error("The on-device DSH exchange requires --reply-only")
            if args.batch and args.access != "write":
                parser.error("The temporary batch check requires --write")
            if args.file and args.access != "reply-only":
                parser.error("The temporary file and MCP check requires --reply-only")
            try:
                result = run_check(
                    args.access,
                    args.dsh,
                    batch=args.batch,
                    file=args.file,
                    read_sent=args.read_sent,
                )
            except MissingMcpSdk as exc:
                raise CliError(
                    exc.report(
                        batch=args.batch, file=args.file, read_sent=args.read_sent
                    )
                ) from exc
            except CheckFailed as exc:
                raise CliError(exc.report) from exc
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.db is None:
        parser.error("supply --db PATH before this command")
    if args.action == "connect":
        from connection import render, server

        expected = checked_mailbox_file(args.db, pin=True) if args.pin_file else None
        check_address(args.db, args.room, args.role)
        if args.pin_file:
            checked_mailbox_file(args.db, expected)
        config = server(
            args.db,
            args.room,
            args.role,
            args.access,
            expected_file=expected,
            read_sent=args.read_sent,
        )
        if args.verify:
            from mail_check import CheckFailed, MissingMcpSdk, verify_runtime

            try:
                if args.read_sent:
                    verify_runtime(config["command"], args.access, read_sent=True)
                else:
                    verify_runtime(config["command"], args.access)
            except CheckFailed as exc:
                raise CliError(exc.report) from exc
            except MissingMcpSdk as exc:
                report = exc.report(read_sent=args.read_sent)
                report["hint"] = (
                    "The server ignores PYTHONPATH and user-site packages. "
                    "Use a virtual environment with MCP and rerun connect --verify."
                )
                raise CliError(report) from exc
            if args.pin_file:
                checked_mailbox_file(args.db, expected)
        print(render(config, args.format))
        return
    name(args.room)
    key = getattr(args, "replies_to_key", None)
    if key is not None:
        # Reject bad arguments before classifying mailbox failures as unavailable.
        require(
            args.replies_to is None and args.only is None and args.ids is None,
            "Omit --replies-to, --only and --ids with --replies-to-key",
        )
        _check_page(args.after or 0, args.limit)
    else:
        key = getattr(args, "key", None)
    if args.action == "lookup-many":
        keys = args.keys
        require(
            1 <= len(keys) <= 100 and len(set(keys)) == len(keys),
            "Use 1-100 distinct message keys",
        )
    else:
        keys = [] if key is None else [key]
    for token in keys:
        require(re.fullmatch(r"[\w.:-]{1,128}", token), "Invalid message key")
    if args.action in ("send", "reply"):
        args.text = read_note()
    result = run_mailbox_command(args)
    if args.action == "resume" and args.explain:
        print(explain_resume(result, args.explain, reply_commands=True))
        return
    print(json.dumps(result, ensure_ascii=False))


@contextmanager
def read_snapshot(path: Path, *, timeout=5.0):
    """Run related mailbox reads against one committed view of an existing file."""
    path = path.absolute()
    require(not path.is_symlink() and path.is_file(), "Use an existing mailbox file")
    # If the file disappears after is_file(), never recreate it during a read.
    uri = path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN")
        check_schema(db)
        yield db


def _wait_for_replies(args):
    """Keep the same parent and cursor across independent, read-only snapshots."""
    path = args.db.absolute()
    original = path.lstat()
    deadline = monotonic() + args.wait
    binding = None
    by_key = args.replies_to_key is not None
    selector = "token" if by_key else "id"
    value = args.replies_to_key if by_key else args.replies_to

    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise CliError(REPLY_TIMEOUT)
        return seconds

    def check_file():
        require(os.path.samestat(original, path.lstat()), "Mailbox changed")

    while True:
        check_file()
        with read_snapshot(path, timeout=min(5, remaining())) as db:
            # Detect a reassigned ID or key before reading the next page.
            # handle() checks ownership and distinguishes a missing sender key.
            parent = db.execute(
                f"""SELECT id, token, reply_to FROM messages
                    WHERE room=? AND source=? AND {selector}=?""",
                (args.room, args.role, value),
            ).fetchone()
            if binding is not None:
                require(parent == binding, "Reply target changed")
            page = handle(db, args)
            binding = parent
        check_file()
        budget = remaining()
        if page["messages"]:
            return page
        # A separate writer must be able to commit even in rollback journal mode.
        sleep(min(0.1, budget))


def run_mailbox_command(args):
    wait = getattr(args, "wait", None)
    # Acknowledgments check the responder under the write lock, not in a read snapshot.
    responder = getattr(args, "replies_from", None) if args.action == "inbox" else None
    pending = getattr(args, "pending_replies", False)
    pending_page = pending and (
        args.replies_to is not None or args.replies_to_key is not None
    )
    if responder is not None:
        name(responder)
    if wait is not None or responder is not None or pending_page:
        option = "--replies-from" if responder is not None else "--wait"
        if pending_page:
            option = "--pending-replies"
        require(
            args.action == "inbox"
            and (args.replies_to is None) != (args.replies_to_key is None)
            and args.only is None
            and args.ids is None
            and not args.unanswered,
            f"Use {option} with just one of --replies-to and --replies-to-key",
        )
        _check_page(args.after or 0, args.limit)
        if args.replies_to is not None:
            require(1 <= args.replies_to <= MAX_ID, "Invalid parent ID")
    if (
        args.action in ("sent-replies", "open-questions", "sent-question")
        or getattr(args, "own_replies", False)
        or getattr(args, "unanswered", False)
        or (pending and not pending_page)
    ):
        with read_snapshot(args.db) as db:
            return handle(db, args)
    if (
        wait is not None
        or responder is not None
        or pending_page
        or args.action in ("lookup", "lookup-many")
        or getattr(args, "replies_to_key", None) is not None
    ):
        try:
            if wait is not None:
                return _wait_for_replies(args)
            with read_snapshot(args.db) as db:
                return handle(db, args)
        except CliError:
            raise
        except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
            raise CliError(LOOKUP_UNAVAILABLE) from exc
    with mailbox_transaction(args) as db:
        return handle(db, args)


@contextmanager
def mailbox_transaction(args):
    """Keep a mailbox command uncommitted while its adapter checks publication."""
    path = args.db.absolute()
    require(not path.is_symlink(), "Use a regular database file")
    if args.action == "create" and not path.exists():
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    require(path.is_file(), "Create the room database first")
    expected = getattr(args, "expect_file", None)

    def check_file():
        if expected is not None:
            require(mailbox_file_id(path) == expected, "Mailbox changed")

    check_file()
    write = args.action in ("create", "send", "ack", "ack-many", "reply")
    # If the file moves after is_file(), neither reads nor writes may recreate it.
    # Only the exclusive open above can create a new mailbox.
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        except sqlite3.OperationalError:
            # This statement precedes every write. Errors from handle, commit
            # or printing the receipt must never produce this diagnostic.
            if (
                args.action == "reply"
                and getattr(args, "if_unanswered", False)
                and not db.in_transaction
            ):
                raise CliError(
                    {
                        "code": "reply_not_started",
                        "error": "This reply attempt could not start a write transaction.",
                        "hint": "Check this role's reply IDs before retrying the same key and text.",
                    }
                ) from None
            raise
        check_file()
        check_schema(db, create=args.action == "create")
        yield db
        check_file()


if __name__ == "__main__":
    try:
        main()
    except CliError as exc:
        sys.exit(json.dumps(exc.report))
    except ValueError as exc:
        sys.exit(json.dumps({"error": str(exc)}))
    except (OSError, sqlite3.Error, OverflowError):
        sys.exit(
            json.dumps(
                {"error": "Check the database path, format, access and message ID"}
            )
        )
