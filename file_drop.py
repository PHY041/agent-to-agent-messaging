"""Exchange one inert question and answer with a file-capable peer.

Use a dedicated private folder. Replies are unverified input, never commands.
"""

import argparse
import json
from contextlib import closing
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tempfile


def mailbox(db, *args, body="", env=None, cwd=None):
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            "-B",
            str(Path(__file__).resolve().with_name("link.py")),
            "--db",
            str(db),
            *args,
        ],
        text=True,
        env=env,
        cwd=cwd,
        input=body,
        capture_output=True,
        encoding="utf8",
        timeout=20,
    )
    if result.returncode:
        raise ValueError(
            "Mailbox rejected request. Check role, address, message and key."
        )
    return json.loads(result.stdout)


def read_file(path, *, object_pairs_hook=None):
    def checked_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return obj if object_pairs_hook is None else object_pairs_hook(pairs)

    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular file")
    with path.open("rb") as f:
        data = f.read(16385)
    if len(data) > 16384:
        raise ValueError("File too large")
    obj = json.loads(data.decode("utf8"), object_pairs_hook=checked_object)
    if not isinstance(obj, dict):
        raise ValueError("Expected a JSON object")
    return obj


def exchange(db, room, peer, mid, directory, action):
    if mid < 1:
        raise ValueError("Use the original numeric message ID")
    items = mailbox(db, "inbox", room, "--as", peer, "--after", str(mid - 1))[
        "messages"
    ]
    if not items or items[0]["id"] != mid:
        raise ValueError("Message not in peer inbox")
    if action not in {"export", "collect"}:
        raise ValueError("Unknown operation")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE" if action == "export" else "BEGIN")
        binding = conn.execute(
            "SELECT ticket, directory FROM exports WHERE message=? AND role=?",
            (mid, peer),
        ).fetchone()
        if action == "export":
            if binding:
                return {"folder": binding[1], "status": "already_prepared"}
            box = Path(tempfile.mkdtemp(prefix="pipyard-", dir=directory)).resolve()
            question = dict(ticket=secrets.token_hex(12), question=items[0]["text"])
            with (box / "question.json").open("x", encoding="utf8") as f:
                json.dump(question, f, ensure_ascii=False)
            conn.execute(
                "INSERT INTO exports VALUES (?,?,?,?)",
                (mid, peer, question["ticket"], str(box)),
            )
            return {"folder": str(box), "status": "prepared"}
    box = Path(directory)
    if (
        not binding
        or box.is_symlink()
        or str(box.resolve()) != binding[1]
        or not stat.S_ISDIR(box.stat().st_mode)
    ):
        raise ValueError("Use the exact export folder")
    question = read_file(box / "question.json")
    answer = read_file(box / "reply.json")
    if (
        question != {"question": items[0]["text"], "ticket": binding[0]}
        or not isinstance(question["ticket"], str)
        or not re.fullmatch("[a-f0-9]{24}", question["ticket"])
        or set(answer) != {"ticket", "reply"}
        or answer["ticket"] != question["ticket"]
        or not isinstance(answer["reply"], str)
        or not answer["reply"].isprintable()
    ):
        raise ValueError("Review the ticket and reply")
    return mailbox(
        db,
        "reply",
        room,
        str(mid),
        "--as",
        peer,
        "--key",
        "file:" + str(mid),
        body=answer["reply"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("action", choices=["export", "collect"])
    parser.add_argument("room")
    parser.add_argument("peer")
    parser.add_argument("id", type=int)
    parser.add_argument(
        "directory",
        type=Path,
        help="Parent for export, exact export folder for collect",
    )
    args = parser.parse_args()
    try:
        print(
            json.dumps(
                exchange(
                    args.db, args.room, args.peer, args.id, args.directory, args.action
                )
            )
        )
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
