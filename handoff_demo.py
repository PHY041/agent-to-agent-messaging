"""Reproduce a restart, a partial group reply and a retry without a model."""

from argparse import Namespace
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from link import explain_resume, handle, require
from mail_check import isolated_mailbox


def _history(path, count, *, start=0):
    # Only seed old, settled mail in-process. Use the same delivery rules as the CLI.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        for i in range(start, start + count):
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


def explain_demo(report, language):
    """Explain the verified synthetic exchange without printing message text."""
    zh = language == "zh"
    lines = [explain_resume(report["resume"], language)]
    rid = report["selected_reply"]["id"]
    lines.append(
        f"重试仍返回回信 #{rid}，没有重复入库。"
        if zh
        else f"Retry returned reply #{rid} again. No duplicate was stored."
    )
    if "json_bytes" in report:
        sizes = report["json_bytes"]
        full, selected = sizes["full_inbox"], sizes["resume_and_one_reply"]
        lines.append(
            f"JSON 大小  完整收件箱 {full} 字节 | 摘要加一封回信 {selected} 字节"
            if zh
            else f"JSON size  Full inbox {full} B | Summary and one reply {selected} B"
        )
    return "\n".join(lines)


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
            note["id"] == response["id"]
            and note["source"] == "reviewer"
            and note["to"] == ["planner"]
            and note["reply_to"] == mid
            and note["text"] == "Please verify the totals.",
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
