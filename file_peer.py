"""Receive one copied file_drop question and prepare one selected reply offline.

Use a private folder and mailbox. Both roles are local choices. A ticket
correlates files and does not authenticate the sender. Transfer files separately.
"""

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile

from file_drop import AddressOption, read_file
from link import name, read_snapshot, recipients, require, run_mailbox_command


def _note(text):
    return (
        isinstance(text, str)
        and 0 < len(text) <= 2000
        and text.strip()
        and text.isprintable()
    )


def _question(folder):
    require(not folder.is_symlink() and folder.is_dir(), "Use a private folder")
    data = read_file(folder / "question.json")
    require(
        set(data) == {"question", "ticket"}
        and _note(data["question"])
        and isinstance(data["ticket"], str)
        and re.fullmatch("[0-9a-f]{24}", data["ticket"]),
        "Invalid question",
    )
    return data


def _receive(args, question, key):
    # Reuse the normal write transaction and retry checks. Keep both the
    # ticket and the text out of subprocess arguments.
    return run_mailbox_command(
        argparse.Namespace(
            db=args.db,
            action="send",
            room=args.room,
            role=args.sender,
            to=[args.reviewer],
            text=question["question"],
            key=key,
        )
    )


def _selected_reply(args, question, key):
    # Local IDs can overlap across mailboxes. Bind the selected answer to
    # the imported question, including its exact text and both local roles.
    with read_snapshot(args.db) as db:
        row = db.execute(
            """SELECT q.id, r.body FROM messages AS q
               JOIN messages AS r ON r.reply_to=q.id AND r.room=q.room
               WHERE q.room=? AND q.source=? AND q.token=? AND q.body=?
                 AND q.reply_to IS NULL AND r.source=? AND r.id=? AND r.id>q.id""",
            (
                args.room,
                args.sender,
                key,
                question["question"],
                args.reviewer,
                args.reply_id,
            ),
        ).fetchone()
        require(row and row[0] > 0 and _note(row[1]), "Select a direct reply")
        parent, text = row
        targets = recipients(db, args.reply_id)
        require(
            recipients(db, parent) == {args.reviewer: "answered"}
            and set(targets) == {args.sender}
            and targets[args.sender] in ("pending", "acknowledged", "answered"),
            "Unexpected receipts",
        )
    return parent, dict(ticket=question["ticket"], reply=text)


def _publish(folder, question, answer):
    # A reader must never see a partial file. A competing writer can win,
    # but even an identical retry must not overwrite the existing reply.
    target = folder / "reply.json"
    stream = NamedTemporaryFile(
        dir=folder,
        prefix=".file-peer-",
        suffix=".tmp",
        delete=False,
        mode="w",
        encoding="utf8",
    )
    try:
        with stream:
            json.dump(answer, stream, ensure_ascii=False)
        require(_question(folder) == question, "Question changed")
        try:
            os.link(stream.name, target)
        except FileExistsError:
            require(read_file(target) == answer, "Conflicting reply")
            return "already_prepared"
        return "prepared"
    finally:
        Path(stream.name).unlink()


def _reply_id(value):
    if not re.fullmatch("[0-9]{1,19}", value) or not 0 < int(value) < 2**63:
        raise argparse.ArgumentTypeError("use a positive local reply ID")
    return int(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", required=True, type=Path, action=AddressOption)
    parser.add_argument("action", choices=["receive", "pack"])
    parser.add_argument("room")
    parser.add_argument("sender", help="Local role representing the original sender")
    parser.add_argument("reviewer", help="Local recipient who answers the question")
    parser.add_argument(
        "directory", type=Path, help="Private folder with question.json"
    )
    parser.add_argument("--reply-id", type=_reply_id, action=AddressOption)
    args = parser.parse_args()
    if (args.action == "pack") != (args.reply_id is not None):
        parser.error("only pack requires --reply-id")

    stage = "question"
    try:
        for value in (args.room, args.sender, args.reviewer):
            name(value)
        require(args.sender != args.reviewer, "Use two different roles")
        question = _question(args.directory)
        key = "file:peer:" + question["ticket"]
        if args.action == "receive":
            stage = "receive"
            result = _receive(args, question, key)
        else:
            stage = "selection"
            parent, answer = _selected_reply(args, question, key)
            stage = "publish"
            status = _publish(args.directory, question, answer)
            result = dict(id=args.reply_id, reply_to=parent, status=status)
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError):
        hints = {
            "question": "Check the local roles, folder and original question.json.",
            "receive": "Check the local room and inbox before retrying the same import.",
            "selection": "Choose a local reply to this imported question by this reviewer.",
            "publish": "Check the private folder and inspect any existing reply.json before retrying.",
        }
        sys.exit(
            json.dumps(dict(code="file_peer_failed", stage=stage, hint=hints[stage]))
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
