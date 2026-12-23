"""A durable, pull-only room mailbox for one trusted OS user.

Roles are stable labels, not authenticated identities. Only check --dsh opens
a fresh, isolated session. Existing sessions are never contacted.
"""

import argparse
from collections import deque
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from contextlib import closing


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


def cli():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--db", type=Path, help="Private SQLite file (except demo, discover and check)"
    )
    commands = parser.add_subparsers(dest="action", required=True)
    demo = commands.add_parser(
        "demo", allow_abbrev=False, help="Recover a handoff in disposable CLI processes"
    )
    demo.add_argument(
        "--history",
        type=int,
        default=0,
        help="Add 0-500 previously acknowledged replies",
    )
    commands.add_parser(
        "discover", help="Find installation markers without launching clients"
    )
    check = commands.add_parser(
        "check", allow_abbrev=False, help="Test MCP in a disposable room"
    )
    check.add_argument(
        "--dsh",
        nargs="?",
        choices=("acp", "patch", "exchange"),
        const="acp",
        help="List tools with acp or patch. exchange runs one on-device turn with --reply-only.",
    )
    connect = commands.add_parser(
        "connect", allow_abbrev=False, help="Print a client configuration only"
    )
    connect.add_argument("room", metavar="ROOM")
    connect.add_argument("--as", dest="role", required=True)
    connect.add_argument(
        "--format", choices=("mcp", "codex", "acp", "dsh-patch"), default="mcp"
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
    resume_cmd.add_argument("--as", dest="role", required=True)
    resume_cmd.add_argument(
        "--limit", type=int, default=20, help="Maximum per list (1-100)"
    )
    for action in ("create", "send", "inbox", "reply", "ack", "status", "thread"):
        cmd = commands.add_parser(action, allow_abbrev=False)
        cmd.add_argument("room", metavar="ROOM")
        if action == "create":
            cmd.add_argument("roles", nargs="+", metavar="ROLE")
        if action in ("reply", "ack", "status"):
            cmd.add_argument("id", type=int, metavar="N")
        if action == "status":
            cmd.add_argument("--details", action="store_true", help="Include reply IDs")
        if action == "send":
            cmd.add_argument("--from", dest="role", required=True)
            cmd.add_argument("--to", nargs="+", required=True, metavar="ROLE")
        if action in ("inbox", "reply", "ack"):
            cmd.add_argument("--as", dest="role", required=True)
        if action in ("send", "reply"):
            cmd.add_argument("--key", required=True, metavar="TOKEN")
        if action == "inbox":
            select = cmd.add_mutually_exclusive_group()
            select.add_argument("--after", type=int, metavar="N")
            select.add_argument(
                "--only", type=int, metavar="ID", help="Read one addressed message"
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


def post(db, args, targets, parent=None):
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


def resume(db, room, role, limit):
    """Return one consistent, role-specific snapshot. Never select text or keys."""
    require(1 <= limit <= 100, "Use a limit from 1 to 100")
    totals = dict(incoming=0, waiting_on=0, replies=0)
    incoming, waiting = [], []
    replies = deque(maxlen=limit)
    rows = db.execute(
        """SELECT m.id, m.source, m.reply_to, d.role, d.status
           FROM messages AS m JOIN deliveries AS d ON d.message=m.id
           WHERE m.room=:room AND (
              (m.reply_to IS NULL AND d.status IN ('pending','acknowledged')
               AND (m.source=:role OR d.role=:role))
              OR (m.reply_to IS NOT NULL AND d.role=:role AND d.status='pending')
           )
           ORDER BY m.id, d.rowid""",
        {"room": room, "role": role},
    )
    for mid, source, parent, recipient, status in rows:
        if parent is not None:
            totals["replies"] += 1
            replies.appendleft(dict(id=mid, source=source, reply_to=parent))
        elif source == role:
            totals["waiting_on"] += 1
            if len(waiting) < limit:
                waiting.append(dict(id=mid, recipient=recipient, status=status))
        else:
            totals["incoming"] += 1
            if len(incoming) < limit:
                incoming.append(dict(id=mid, source=source, status=status))
    return dict(
        room=room,
        role=role,
        incoming=incoming,
        waiting_on=waiting,
        replies=list(replies),
        totals=totals,
    )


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
        return {"room": room, "roles": roles}

    require(entry, "Unknown room")
    roles = set(json.loads(entry[0]))
    if hasattr(args, "role"):
        require(args.role in roles, "Unknown role")
    if action == "resume":
        return resume(db, room, args.role, args.limit)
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
        after = 0 if args.after is None else args.after
        require(after >= 0, "Invalid cursor")
        messages = []
        if action == "inbox" and args.only is not None:
            require(1 <= args.only <= 2**63 - 1, "Invalid message ID")
            rows = db.execute(
                """SELECT m.id, m.source, m.body, m.reply_to
                   FROM messages AS m JOIN deliveries AS d ON d.message=m.id
                   WHERE m.room=? AND m.id=? AND d.role=?""",
                (room, args.only, args.role),
            ).fetchall()
            require(rows, "Message not in this inbox")
        else:
            rows = db.execute(
                "SELECT id,source,body,reply_to FROM messages WHERE room=? AND id>? ORDER BY id",
                (room, after),
            )
        for mid, source, text, parent in rows:
            targets = list(recipients(db, mid))
            if action == "thread" or args.role in targets:
                messages.append(
                    dict(id=mid, source=source, to=targets, text=text, reply_to=parent)
                )
        return {"room": room, "messages": messages}

    source = db.execute(
        "SELECT source FROM messages WHERE room=? AND id=?", (room, args.id)
    ).fetchone()
    require(source, "Unknown message in room")
    states = recipients(db, args.id)
    if action == "status":
        result = {"id": args.id, "recipients": states}
        if args.details:
            replies = {role: [] for role in states}
            for mid, sender in db.execute(
                "SELECT id, source FROM messages WHERE room=? AND reply_to=? ORDER BY id",
                (room, args.id),
            ):
                require(sender in states, "Unexpected reply author")
                replies[sender].append(mid)
            result["reply_ids"] = replies
        return result
    require(args.role in states, "Message was not addressed to this role")
    if action == "reply":
        return post(db, args, [source[0]], args.id)
    if states[args.role] == "pending":
        db.execute(
            "UPDATE deliveries SET status='acknowledged' WHERE message=? AND role=?",
            (args.id, args.role),
        )
        states[args.role] = "acknowledged"
    return {"id": args.id, "role": args.role, "status": states[args.role]}


def main(argv=None):
    parser = cli()
    args = parser.parse_args(argv)
    if args.action in ("demo", "discover", "check"):
        if args.db is not None:
            parser.error(f"{args.action} does not accept --db")
        if args.action == "demo":
            from handoff_demo import run_demo

            result = run_demo(args.history)
        elif args.action == "discover":
            from discovery import discover

            result = dict(
                scope="installation_markers",
                assistants=discover(),
                inbox="unverified",
                reply="unverified",
            )
        else:
            from mail_check import run_check

            if args.dsh == "exchange" and args.access != "reply-only":
                parser.error("The on-device DSH exchange requires --reply-only")
            result = run_check(args.access, args.dsh)
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.db is None:
        parser.error("supply --db PATH before this command")
    if args.action == "connect":
        from connection import render, server

        check_address(args.db, args.room, args.role)
        config = server(args.db, args.room, args.role, args.access)
        print(render(config, args.format))
        return
    name(args.room)
    if args.action in ("send", "reply"):
        require(re.fullmatch(r"[\w.:-]{1,128}", args.key), "Invalid message key")
        args.text = read_note()
    path = args.db.absolute()
    require(not path.is_symlink(), "Use a regular database file")
    if args.action == "create" and not path.exists():
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    require(path.is_file(), "Create the room database first")
    write = args.action in ("create", "send", "ack", "reply")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        check_schema(db, create=args.action == "create")
        result = handle(db, args)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except ValueError as exc:
        sys.exit(json.dumps({"error": str(exc)}))
    except (OSError, sqlite3.Error, OverflowError):
        sys.exit(
            json.dumps(
                {"error": "Check the database path, format, access and message ID"}
            )
        )
