"""A durable, pull-only room mailbox for one trusted OS user.

Roles are stable labels, not authenticated identities. No session is contacted.
"""

import argparse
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


def cli():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--db", type=Path, required=True, help="Explicit path to a private SQLite file"
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("create", "send", "inbox", "reply", "ack", "status", "thread"):
        cmd = commands.add_parser(action, allow_abbrev=False)
        cmd.add_argument("room", metavar="ROOM")
        if action == "create":
            cmd.add_argument("roles", nargs="+", metavar="ROLE")
        if action in ("reply", "ack", "status"):
            cmd.add_argument("id", type=int, metavar="N")
        if action == "send":
            cmd.add_argument("--from", dest="role", required=True)
            cmd.add_argument("--to", nargs="+", required=True, metavar="ROLE")
        if action in ("inbox", "reply", "ack"):
            cmd.add_argument("--as", dest="role", required=True)
        if action in ("send", "reply"):
            cmd.add_argument("--key", required=True, metavar="TOKEN")
        if action in ("inbox", "thread"):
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
        require(args.after >= 0, "Invalid cursor")
        messages = []
        rows = db.execute(
            "SELECT id,source,body,reply_to FROM messages WHERE room=? AND id>? ORDER BY id",
            (room, args.after),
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
        return {"id": args.id, "recipients": states}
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
    args = cli().parse_args(argv)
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
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if args.action == "create" and not tables:
            for sql in SCHEMA:
                db.execute(sql)
        else:
            require(
                tables
                in (
                    {"rooms", "messages", "deliveries"},
                    {"rooms", "messages", "deliveries", "exports"},
                ),
                "Expected an agent mailbox database",
            )
            if args.action == "create" and "exports" not in tables:
                db.execute(SCHEMA[-1])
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
