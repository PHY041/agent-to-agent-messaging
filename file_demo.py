"""Rehearse local file handoffs in disposable mailboxes without a model."""

import asyncio
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from connection import server
from file_drop import CollectionError, read_file, read_object
from link import require
from mail_check import _same_json, call, isolated_env, isolated_mailbox


_DEMO_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
    subprocess.SubprocessError,
)


class FileDemoFailed(ValueError):
    """Expose only the failed step, never subprocess output or temporary paths."""

    def __init__(self, stage, *, peer=False):
        super().__init__("Could not verify the temporary file handoff.")
        self.report = {
            "code": "file_demo_failed",
            "stage": stage,
            "error": str(self),
            "hint": "Check temporary directory access and use the same checkout "
            "for link.py and file_drop.py. Rerun the demo with Python 3.10+.",
        }
        if peer:
            self.report["hint"] = (
                "Use link.py, file_demo.py, file_drop.py and file_peer.py from "
                "the same revision. Check hard link support in the temporary directory."
            )


def _run(root, cmd, *, discard=False):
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
        return read_object(BytesIO(child.stdout))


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
    return _run(root, cmd, discard=discard)


def _peer(root, action, folder, rid=None):
    # file_peer imports its siblings. Keep the checkout on sys.path and
    # use the same clean environment as the standalone file_drop process.
    cmd = [
        sys.executable,
        "-B",
        "-S",
        "-X",
        "utf8",
        str(Path(__file__).resolve().with_name("file_peer.py")),
        "--db",
        str(root / "demo.db"),
        action,
        "demo",
        "planner",
        "reviewer",
        str(folder),
    ]
    if rid is not None:
        cmd.extend(["--reply-id", str(rid)])
    return _run(root, cmd)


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


def _send(mail, source, target, key, text):
    return mail(
        "send", "demo", "--from", source, "--to", target, "--key", key, body=text
    )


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
            mid = _send(mail, "planner", "reviewer", "draft", question)["id"]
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
    except _DEMO_ERRORS:
        raise FileDemoFailed(stage) from None


def _expect(actual, **expected):
    require(_same_json(actual, expected), "Unexpected handoff result")
    return actual


def _transfer(source, target, filename):
    path = source / filename
    require(not path.is_symlink() and path.is_file(), "Expected a regular file")
    with (target / filename).open("xb") as out:
        out.write(path.read_bytes())


def run_peer_demo():
    """Exercise both public file adapters with distinct local message IDs."""
    stage = "setup"
    try:
        with TemporaryDirectory() as first, TemporaryDirectory() as second:
            a, b = Path(first).resolve(), Path(second).resolve()
            sender, reviewer = isolated_mailbox(a), isolated_mailbox(b)
            for mail in (sender, reviewer):
                mail("create", "demo", "planner", "reviewer")
            # Keep a local note on B so blindly copying A's IDs would fail.
            _send(reviewer, "reviewer", "planner", "note", "Local note")
            question, answer = "Can we publish the draft?", "Please verify the totals."
            stage = "send"
            sent = _send(sender, "planner", "reviewer", "draft", question)
            mid = _expect(sent, id=1, duplicate=False)["id"]
            stage = "export"
            original = _export(a, mid)
            copied = b / "exchange"
            copied.mkdir(mode=0o700)
            _transfer(original, copied, "question.json")

            stage = "receive"
            received = _peer(b, "receive", copied)
            local = _expect(received, id=2, duplicate=False)["id"]
            _expect(_peer(b, "receive", copied), id=local, duplicate=True)
            prompt = dict(
                id=local,
                source="planner",
                to=["reviewer"],
                reply_to=None,
                text=question,
            )
            _expect(
                reviewer("inbox", "demo", "--as", "reviewer"),
                room="demo",
                messages=[prompt],
            )

            stage = "reply"
            reply = reviewer(
                "reply",
                "demo",
                str(local),
                "--as",
                "reviewer",
                "--key",
                "totals",
                "--if-unanswered",
                body=answer,
            )
            rid = _expect(reply, id=3, duplicate=False)["id"]
            stage = "pack"
            for state in ("prepared", "already_prepared"):
                _expect(
                    _peer(b, "pack", copied, rid), id=rid, reply_to=local, status=state
                )
            _transfer(copied, original, "reply.json")

            stage = "collect"
            saved = _adapter(a, "collect", mid, original)
            collected = _expect(saved, id=2, duplicate=False)["id"]
            _expect(_adapter(a, "collect", mid, original), id=collected, duplicate=True)
            stage = "inbox"
            delivered = dict(
                id=collected,
                source="reviewer",
                to=["planner"],
                reply_to=mid,
                text=answer,
            )
            inbox = sender("inbox", "demo", "--as", "planner")
            _expect(inbox, room="demo", messages=[delivered])

            stage = "ack"
            ack = sender("ack", "demo", str(collected), "--as", "planner")
            _expect(ack, id=collected, role="planner", status="acknowledged")
            stage = "receipt"
            for state in ("prepared", "already_prepared"):
                _expect(
                    _peer(a, "receipt", original, collected),
                    id=collected,
                    reply_to=mid,
                    status=state,
                    receipt="handled",
                )
            _transfer(original, copied, "handoff-receipt.json")
            stage = "verify"
            checked = _peer(b, "verify", copied, rid)
            _expect(
                checked, id=rid, reply_to=local, status="matched", receipt="handled"
            )
            # Start another process with only the three files and mailbox.
            stage = "recover"
            recovered = _peer(b, "verify", copied)
            require(_same_json(recovered, checked), "Wrong recovered reply")
            # Verification reports a remote acknowledgment. Local delivery
            # on B must still show exactly one pending reply to B's question.
            stage = "sent-replies"
            pending = dict(
                id=rid, reply_to=local, recipient="planner", status="pending"
            )
            _expect(
                reviewer("sent-replies", "demo", "--as", "reviewer"),
                room="demo",
                role="reviewer",
                replies=[pending],
            )
            stage = "cleanup"
        return dict(
            scope="temporary",
            sender=dict(question=mid, reply=collected),
            reviewer=dict(question=local, reply=rid),
            receipt=checked["status"],
            retry="deduplicated",
            duplicate_replies=len(inbox["messages"]) - 1,
        )
    except _DEMO_ERRORS:
        raise FileDemoFailed(stage, peer=True) from None


def explain_file_demo(report, language):
    if "reviewer" in report:
        a, b = report["sender"], report["reviewer"]
        count = report["duplicate_replies"]
        if language == "zh":
            return (
                "本机两个临时信箱通过复制文件交接。\n"
                f"提问方的问题 #{a['question']} 在复核方是 #{b['question']}。"
                f"复核方的回信 #{b['reply']} 在提问方是 #{a['reply']}。\n"
                f"提问方已签收。复核方核对收据时省略编号，也找回了回信 #{b['reply']}。"
                f"重试后重复回信 {count} 封。"
            )
        return (
            "Files were copied between two temporary mailboxes on this computer.\n"
            f"The sender's question #{a['question']} became #{b['question']} for the reviewer. "
            f"The reviewer's reply #{b['reply']} became #{a['reply']} for the sender.\n"
            f"After acknowledgment, the reviewer checked the receipt again "
            f"and recovered reply #{b['reply']} without supplying an ID. "
            f"Retries produced {count} duplicate replies."
        )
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
