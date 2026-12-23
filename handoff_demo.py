"""Reproduce a restart, a partial group reply and a retry without a model."""

from argparse import Namespace
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from link import handle, require
from mail_check import isolated_mailbox


def _history(path, count):
    # Only seed old, settled mail in-process. Use the same delivery rules as the CLI.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        for i in range(count):
            original = handle(
                db,
                Namespace(
                    room="demo",
                    action="send",
                    role="planner",
                    to=["reviewer"],
                    text="Review the draft?",
                    key=f"old-{i}",
                ),
            )
            reply = handle(
                db,
                Namespace(
                    room="demo",
                    action="reply",
                    role="reviewer",
                    id=original["id"],
                    text=f"Draft {i} reviewed.",
                    key=f"old-{i}",
                ),
            )
            handle(
                db, Namespace(room="demo", action="ack", role="planner", id=reply["id"])
            )


def _size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf8"))


def run_demo(history=0):
    """All steps after fixture setup use separate, short-lived processes."""
    require(0 <= history <= 500, "Use 0 to 500 previous replies")
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        mail = isolated_mailbox(root)
        mail("create", "demo", "planner", "reviewer", "editor")
        if history:
            _history(root / "demo.db", history)
        mid = mail(
            "send",
            "demo",
            "--from",
            "planner",
            "--to",
            "reviewer",
            "editor",
            "--key",
            "draft",
            body="Can we publish the draft?",
        )["id"]
        mail("ack", "demo", str(mid), "--as", "editor")
        args = ("reply", "demo", str(mid), "--as", "reviewer", "--key", "review")
        response = mail(*args, body="Please verify the totals.")
        retry = mail(*args, body="Please verify the totals.")
        question = mail(
            "send",
            "demo",
            "--from",
            "editor",
            "--to",
            "planner",
            "--key",
            "source",
            body="Which source should I check?",
        )

        # Resume with just the address. No cursor or previous IDs are available.
        view = mail("resume", "demo", "--as", "planner")
        require(
            view["incoming"]
            == [dict(id=question["id"], source="editor", status="pending")]
            and view["waiting_on"]
            == [dict(id=mid, recipient="editor", status="acknowledged")]
            and view["replies"]
            == [dict(id=response["id"], source="reviewer", reply_to=mid)]
            and retry == dict(id=response["id"], duplicate=True),
            "Handoff or retry mismatch",
        )
        selected = mail(
            "inbox", "demo", "--as", "planner", "--only", str(view["replies"][0]["id"])
        )
        [note] = selected["messages"]
        require(
            note["reply_to"] == mid and note["text"] == "Please verify the totals.",
            "Wrong reply",
        )
        result = dict(resume=view, selected_reply=note, retry="deduplicated")
        if history:
            full = mail("inbox", "demo", "--as", "planner")
            require(
                len(full["messages"]) == history + 2 and note in full["messages"],
                "Invalid baseline",
            )
            result["json_bytes"] = dict(
                prior_acknowledged_replies=history,
                full_inbox=_size(full),
                resume_and_one_reply=_size(view) + _size(selected),
            )
        return result
