"""Verify a file reply after losing the collector's output, without a model."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from connection import server
from file_drop import CollectionError, read_file
from link import require
from mail_check import _same_json, call, isolated_env, isolated_mailbox


class FileDemoFailed(ValueError):
    """Expose only the failed step, never subprocess output or temporary paths."""

    def __init__(self, stage):
        super().__init__("Could not verify the temporary file handoff.")
        self.report = {
            "code": "file_demo_failed",
            "stage": stage,
            "error": str(self),
            "hint": "Check temporary directory access and use the same checkout "
            "for link.py and file_drop.py. Rerun the demo with Python 3.10+.",
        }


def _adapter(root, action, mid, folder=None, *, discard=False):
    """Run each file operation in a fresh process with an isolated profile."""
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-S",
        str(Path(__file__).resolve().with_name("file_drop.py")),
        "--db",
        str(root / "demo.db"),
        action,
        "demo",
        "reviewer",
        str(mid),
    ]
    if folder is not None:
        cmd.extend([str(folder), "--if-unanswered"])
    child = subprocess.run(
        cmd,
        cwd=root,
        env=isolated_env(root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL if discard else subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
        check=True,
    )
    if not discard:
        return json.loads(child.stdout)


def _export(root, mid):
    exported = _adapter(root, "export", mid, root)
    folder = Path(exported["folder"])
    require(
        exported["status"] == "prepared"
        and folder.parent == root
        and folder.resolve(strict=True) == folder
        and not folder.is_symlink(),
        "Invalid export",
    )
    return folder


def _write_reply(folder, question, answer):
    note = read_file(folder / "question.json")
    require(note["question"] == question, "Wrong question")
    with (folder / "reply.json").open("x", encoding="utf8") as stream:
        json.dump(dict(ticket=note["ticket"], reply=answer), stream)


def run_file_demo():
    """Write only a synthetic answer. Use the public CLIs for all mailbox work."""
    stage = "setup"
    try:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            mail = isolated_mailbox(root)
            mail("create", "demo", "planner", "reviewer")
            question = "Can we publish the draft?"
            answer = "Please verify the totals."
            stage = "send"
            mid = mail(
                "send",
                "demo",
                "--from",
                "planner",
                "--to",
                "reviewer",
                "--key",
                "draft",
                body=question,
            )["id"]
            require(type(mid) is int and mid > 0, "Invalid question ID")

            stage = "export"
            folder = _export(root, mid)
            stage = "reply"
            _write_reply(folder, question, answer)

            stage = "collect"
            _adapter(root, "collect", mid, folder, discard=True)
            stage = "status"
            receipt = _adapter(root, "status", mid)
            rid = receipt["file_key_reply_id"]
            require(
                type(rid) is int
                and rid > mid
                and type(receipt["message_id"]) is int
                and receipt["message_id"] == mid
                and receipt["delivery"] == "answered"
                and receipt["reply_ids"] == [rid]
                and type(receipt["reply_ids"][0]) is int,
                "Wrong file receipt",
            )
            stage = "retry"
            retry = _adapter(root, "collect", mid, folder)
            require(
                retry["duplicate"] is True
                and type(retry["id"]) is int
                and retry["id"] == rid,
                "Retry did not recover the same reply",
            )

            # Check the sender independently. A successful retry alone cannot
            # show that the right parent received exactly one copy.
            stage = "inbox"
            page = mail("inbox", "demo", "--as", "planner", "--replies-to-key", "draft")
            expected = dict(
                id=rid, source="reviewer", to=["planner"], reply_to=mid, text=answer
            )
            require(
                page == dict(room="demo", messages=[expected])
                and type(page["messages"][0]["id"]) is int
                and type(page["messages"][0]["reply_to"]) is int,
                "Unexpected delivery",
            )
            stage = "cleanup"
        return dict(
            scope="temporary",
            message_id=mid,
            file_key_reply_id=rid,
            reply_to=page["messages"][0]["reply_to"],
            retry="deduplicated",
            duplicate_replies=len(page["messages"]) - 1,
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        raise FileDemoFailed(stage) from None


def explain_file_demo(report, language):
    mid, rid = report["message_id"], report["file_key_reply_id"]
    count = report["duplicate_replies"]
    if language == "zh":
        return (
            f"planner 在临时信箱导出问题 #{mid}，演示程序模拟 reviewer 用文件回复。\n"
            f"模拟首次收取结果丢失后，查询回执找到了回信 #{rid}。重试仍返回 #{rid}。\n"
            f"planner 已核对收件箱。回信 #{rid} 对应原信 #{mid}，重复回信 {count} 封。"
        )
    return (
        f"Temporary handoff. The planner exported question #{mid}. "
        "A simulated reviewer replied by file.\n"
        f"After discarding the collection result, status recovered reply #{rid}. "
        f"Retry returned #{rid} again.\n"
        f"The planner verified that reply #{rid} answers #{mid}. "
        f"The inbox contains {count} duplicate replies."
    )


def _expect_file_refusal(root, mid, folder):
    # A broken command, partial output or an unrelated failure does not
    # establish that the collector recognized the competing answer.
    expected = CollectionError("reply_already_recorded").report
    try:
        _adapter(root, "collect", mid, folder)
    except subprocess.CalledProcessError as exc:
        if (
            exc.returncode == 1
            and exc.stdout == b""
            and exc.stderr.splitlines() == [json.dumps(expected).encode()]
        ):
            return
    raise ValueError("Expected a refusal from the file collector")


async def file_round_trip(root, progress):
    """Try both delivery orders with the same role and distinct retry keys."""
    mail = isolated_mailbox(root)
    await asyncio.to_thread(mail, "create", "demo", "planner", "reviewer")
    config = server(root / "demo.db", "demo", "reviewer", "reply-only")
    expected = []
    async with progress.session(root, config, "prepare_file") as reviewer:
        for first in ("file", "mcp"):
            progress.stage = "prepare_file"
            question = f"Review the {first} example?"
            answer = f"Reviewed the {first} example."
            sent = await asyncio.to_thread(
                mail,
                "send",
                "demo",
                "--from",
                "planner",
                "--to",
                "reviewer",
                "--key",
                first,
                body=question,
            )
            mid = sent["id"]
            folder = await asyncio.to_thread(_export, root, mid)
            _write_reply(folder, question, answer)
            args = dict(
                message_id=mid, text=answer, key=f"review-{mid}", if_unanswered=True
            )

            progress.stage = first + "_first"
            if first == "file":
                saved = await asyncio.to_thread(_adapter, root, "collect", mid, folder)
            else:
                saved = await call(reviewer, "reply", **args)
            rid = saved["id"]
            require(
                type(rid) is int and rid > mid and saved["duplicate"] is False,
                "Expected a new reply",
            )
            if first == "file":
                progress.stage = "mcp_guard"
                late = await reviewer.call_tool("reply", args)
                require(
                    late.isError is True
                    and late.structuredContent
                    == CollectionError("reply_already_recorded").report,
                    "Expected a refusal from MCP",
                )
                progress.stage = "retry_reply"
                replay = await asyncio.to_thread(_adapter, root, "collect", mid, folder)
            else:
                progress.stage = "file_guard"
                await asyncio.to_thread(_expect_file_refusal, root, mid, folder)
                progress.stage = "retry_reply"
                replay = await call(reviewer, "reply", **args)
            require(_same_json(replay, dict(id=rid, duplicate=True)), "Wrong retry")

            progress.stage = "verify_storage"
            receipt = await asyncio.to_thread(_adapter, root, "status", mid)
            wanted = dict(
                message_id=mid,
                delivery="answered",
                reply_ids=[rid],
                file_key_reply_id=rid if first == "file" else None,
            )
            require(_same_json(receipt, wanted), "Wrong receipt")
            expected.append(
                dict(
                    id=rid, source="reviewer", to=["planner"], reply_to=mid, text=answer
                )
            )
    page = await asyncio.to_thread(mail, "inbox", "demo", "--as", "planner")
    require(_same_json(page, dict(room="demo", messages=expected)), "Wrong inbox")
    return dict(
        questions=len(expected),
        file_first="verified",
        mcp_first="verified",
        recovered=len(expected),
        duplicate_replies=len(page["messages"]) - len(expected),
    )
