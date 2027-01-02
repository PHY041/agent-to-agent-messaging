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


def run_conversation(language):
    """Display the two verified inbox reads from the disposable demo."""
    report = run_demo(conversation=language)
    question = report["selected_question"]
    reply = report["selected_reply"]
    if language == "zh":
        return (
            f"Planner（发起人）  {question['text']}\n"
            f"Reviewer（复核人） {reply['text']}\n\n"
            f"重启后，Planner 找回了第 {reply['reply_to']} 题的回信。\n"
            "Reviewer 重试了一次，信箱里仍只有一封回信。\n\n"
            "本机模拟，使用预设消息，无需 AI 账号。"
        )
    return (
        f"Planner   {question['text']}\n"
        f"Reviewer  {reply['text']}\n\n"
        f"After restart, Planner found the reply to question #{reply['reply_to']}.\n"
        "Reviewer retried. Only one reply was stored.\n\n"
        "Local simulation with scripted messages. No AI account required."
    )


def run_demo(history=0, *, conversation=None):
    """All steps after fixture setup use separate, short-lived processes."""
    require(0 <= history <= 500, "Use 0 to 500 previous replies")
    require(
        conversation is None or (conversation in ("en", "zh") and not history),
        "Use the conversation demo on its own",
    )
    zh = conversation == "zh"
    draft = "这份草稿可以发布了吗？" if zh else "Can we publish the draft?"
    answer = "请先核对总数。" if zh else "Please verify the totals."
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
            body=draft,
        )["id"]
        if conversation:
            received = mail("inbox", "demo", "--as", "reviewer", "--only", str(mid))
            [original] = received["messages"]
            require(
                original
                == dict(
                    id=mid,
                    source="planner",
                    to=["reviewer", "editor"],
                    reply_to=None,
                    text=draft,
                ),
                "Wrong review request",
            )
        mail("ack", "demo", str(mid), "--as", "editor")
        args = ("reply", "demo", str(mid), "--as", "reviewer", "--key", "review")
        response = mail(*args, body=answer)
        retry = mail(*args, body=answer)
        question = mail(
            "send",
            "demo",
            "--from",
            "editor",
            "--to",
            "planner",
            "--key",
            "source",
            body="我该核对哪个来源？" if zh else "Which source should I check?",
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
            and note["text"] == answer,
            "Wrong reply",
        )
        result = dict(resume=view, selected_reply=note, retry="deduplicated")
        if conversation:
            result["selected_question"] = original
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
