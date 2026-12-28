"""Exchange one question, a selected reply and an optional receipt offline.

Use a private folder and mailbox. Both roles are local choices. A ticket
correlates files and does not authenticate the sender. Transfer files separately.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from time import monotonic, sleep

from file_drop import AddressOption, _receipt, read_file
from link import (
    _outstanding_ids,
    handle,
    mailbox_transaction,
    name,
    read_snapshot,
    recipients,
    require,
)


RECEIPT_FILE = "handoff-receipt.json"


def _note(text):
    return (
        isinstance(text, str)
        and 0 < len(text) <= 2000
        and text.strip()
        and text.isprintable()
    )


def _question(folder):
    require(not folder.is_symlink() and folder.is_dir(), "Use a private folder")
    return _read_question(folder / "question.json")


def _read_question(path):
    data = read_file(path)
    require(
        set(data) == {"question", "ticket"}
        and _note(data["question"])
        and isinstance(data["ticket"], str)
        and re.fullmatch("[0-9a-f]{24}", data["ticket"]),
        "Invalid question",
    )
    return data


def _incoming_message(args, question, key):
    # Keep both the ticket and the text out of subprocess arguments.
    return argparse.Namespace(
        db=args.db,
        action="send",
        room=args.room,
        role=args.sender,
        to=[args.reviewer],
        text=question["question"],
        key=key,
    )


class _MultipleReplies(Exception):
    """The reviewer needs to choose which direct reply to pack."""


def _selected_reply(args, question, key, *, recovery_text=None, timeout=5.0):
    # Local IDs can overlap across mailboxes. Bind the selected answer to
    # the imported question, including its exact text and both local roles.
    with read_snapshot(args.db, timeout=timeout) as db:
        questions = db.execute(
            """SELECT id FROM messages WHERE room=? AND source=? AND token=?
               AND body=? AND reply_to IS NULL LIMIT 2""",
            (args.room, args.sender, key, question["question"]),
        ).fetchall()
        require(len(questions) == 1, "Expected one imported question")
        parent = questions[0][0]
        require(type(parent) is int and parent > 0, "Invalid question ID")
        require(
            recipients(db, parent) == {args.reviewer: "answered"},
            "Unexpected question receipt",
        )
        rid, text = args.reply_id, recovery_text
        if rid is not None:
            row = db.execute(
                """SELECT body FROM messages WHERE room=? AND reply_to=?
                   AND source=? AND id=?""",
                (args.room, parent, args.reviewer, rid),
            ).fetchone()
            require(row, "Select a direct reply")
            text = row[0]
        if args.action in ("pack-status", "stage-receipt", "verify"):
            # Before packing, only a sole direct reply can be recovered.
            # A packed file narrows the match by text, never by a remote ID.
            require(text is not None or args.action == "pack-status", "Missing reply")
            matches = db.execute(
                """SELECT id, body FROM messages WHERE room=? AND reply_to=?
                   AND source=? AND (? IS NULL OR body=?) LIMIT 2""",
                (args.room, parent, args.reviewer, text, text),
            ).fetchall()
            if text is None and len(matches) > 1:
                raise _MultipleReplies(parent)
            require(len(matches) == 1, "Expected one matching reply")
            require(rid is None or rid == matches[0][0], "Wrong local reply")
            rid, text = matches[0]
        require(_note(text), "Invalid reply")
        require(type(rid) is int and rid > parent, "Invalid reply ID")
        targets = recipients(db, rid)
        require(
            set(targets) == {args.sender}
            and targets[args.sender] in ("pending", "acknowledged", "answered"),
            "Unexpected receipts",
        )
    return parent, rid, dict(ticket=question["ticket"], reply=text)


def _export_record(db, args, question):
    """Match the sender's original folder and envelope before trusting a ticket."""
    rows = db.execute(
        """SELECT q.id FROM exports AS e JOIN messages AS q ON q.id=e.message
           WHERE e.ticket=? AND e.directory=? AND e.role=?
             AND q.room=? AND q.source=? AND q.body=?""",
        (
            question["ticket"],
            str(args.directory.resolve(strict=True)),
            args.reviewer,
            args.room,
            args.sender,
            question["question"],
        ),
    ).fetchmany(2)
    require(len(rows) == 1, "Use the original export")
    parent = rows[0][0]
    require(type(parent) is int and parent > 0, "Invalid question ID")
    return _receipt(db, args.room, args.reviewer, parent)


def _saved_text(db, rid):
    text = db.execute("SELECT body FROM messages WHERE id=?", (rid,)).fetchone()[0]
    require(_note(text), "Invalid reply")
    return text


def _stage_target(args, question):
    """A retry may restore a missing file only with the collected text."""
    with read_snapshot(args.db) as db:
        record = _export_record(db, args, question)
        rid = record["file_key_reply_id"]
        if rid is None:
            require(not record["reply_ids"], "Already answered by another route")
            return record["message_id"], None
        return record["message_id"], _saved_text(db, rid)


def _handled_reply(args, question):
    """Check the export, collected file reply and sender's disposition together."""
    with read_snapshot(args.db) as db:
        receipt = _export_record(db, args, question)
        parent = receipt["message_id"]
        rid = receipt["file_key_reply_id"]
        require(type(rid) is int and rid > parent, "No collected file reply")
        if args.action == "receipt":
            require(rid == args.reply_id, "Wrong file reply")
        # Use the inbox's definition of handled. A successful collect alone
        # leaves the reply pending and must not issue a receipt.
        pending, _ = _outstanding_ids(db, args.room, args.sender, [rid], replies=True)
        require(not pending, "Reply still pending")
        text = _saved_text(db, rid)
    return parent, rid, dict(ticket=question["ticket"], reply=text)


def _receipt_data(question, answer):
    # Compare content across different local IDs and JSON encodings. This
    # checksum detects a mix-up, but anyone with both files can produce it.
    ticket = question["ticket"]
    payload = json.dumps(
        ["handoff-v1", ticket, question["question"], answer["reply"]],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf8")).hexdigest()
    return dict(ticket=ticket, status="handled", sha256=digest)


def _check_files(folder, question, answer):
    require(_question(folder) == question, "Question changed")
    require(read_file(folder / "reply.json") == answer, "Reply changed")


def _packed_answer(path, question):
    """Read a complete reply bound to this question before publishing or verifying."""
    answer = read_file(path)
    require(
        set(answer) == {"ticket", "reply"}
        and answer["ticket"] == question["ticket"]
        and _note(answer["reply"]),
        "Invalid reply",
    )
    return answer


def _present(path):
    # A dangling symlink is still an occupied name.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _receipt_present(path, expected):
    # Only a missing directory entry can start or continue a wait.
    if not _present(path):
        return False
    require(read_file(path) == expected, "Receipt mismatch")
    return True


class _ReceiptMissing(Exception):
    """Distinguish an absent receipt from an invalid or unreadable handoff."""


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise _ReceiptMissing("receipt_timeout")
    return seconds


def _same_entry(path, original):
    require(os.path.samestat(original, path.lstat()), "Handoff location changed")


def _place_question(folder, question):
    require(not folder.is_symlink() and folder.is_dir(), "Use a private folder")
    original = folder.lstat()
    if not _present(folder / "question.json"):
        require(
            not _present(folder / "reply.json") and not _present(folder / RECEIPT_FILE),
            "Previous handoff needs its original question",
        )
        _publish(folder, question)
    _same_entry(folder, original)
    _existing_reply(folder, question)


def _existing_reply(folder, question):
    """Return the packed reply only if all existing handoff files agree."""
    reply, receipt = folder / "reply.json", folder / RECEIPT_FILE
    require(_question(folder) == question, "Conflicting question")
    if _present(reply):
        answer = _packed_answer(reply, question)
        _receipt_present(receipt, _receipt_data(question, answer))
        return answer
    require(not _present(receipt), "Receipt needs its original reply")
    return None


def _collect_status(args, question):
    """Recover the sender's next step without staging or collecting a reply."""
    folder = args.directory.lstat()
    mailbox = args.db.lstat()
    packed = _existing_reply(args.directory, question)
    with read_snapshot(args.db) as db:
        record = _export_record(db, args, question)
        rid = record["file_key_reply_id"]
        if rid is None:
            require(not record["reply_ids"], "Already answered by another route")
            status = "waiting" if packed is None else "staged"
        else:
            require(
                packed is not None and packed["reply"] == _saved_text(db, rid),
                "Missing or changed file reply",
            )
            pending, _ = _outstanding_ids(
                db, args.room, args.sender, [rid], replies=True
            )
            status = "pending" if pending else "handled"

    require(_existing_reply(args.directory, question) == packed, "Reply changed")
    if status != "handled":
        require(not _present(args.directory / RECEIPT_FILE), "Unexpected receipt")
    _same_entry(args.db, mailbox)
    _same_entry(args.directory, folder)
    result = dict(reply_to=record["message_id"], status=status)
    if rid is not None:
        result["id"] = rid
    return result


def _pack_status(args, question, key):
    folder = args.directory.lstat()
    mailbox = args.db.lstat()
    packed = _existing_reply(args.directory, question)
    try:
        parent, rid, answer = _selected_reply(
            args, question, key, recovery_text=packed["reply"] if packed else None
        )
    finally:
        # Also recheck before disclosing a parent ID for manual selection.
        _same_entry(args.db, mailbox)
        _same_entry(args.directory, folder)
        require(_existing_reply(args.directory, question) == packed, "Reply changed")
    if packed is not None:
        require(answer == packed, "Wrong local reply")
    status = "already_prepared" if packed else "ready"
    return dict(id=rid, reply_to=parent, status=status)


def _publish(folder, question, answer=None, *, receipt=None):
    # A reader must never see a partial file. A competing writer can win,
    # but even an identical retry must not overwrite an existing file.
    if receipt is not None:
        target, data = folder / RECEIPT_FILE, receipt
    elif answer is not None:
        target, data = folder / "reply.json", answer
    else:
        target, data = folder / "question.json", question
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
            json.dump(data, stream, ensure_ascii=False)
        if receipt is not None:
            _check_files(folder, question, answer)
        elif answer is not None:
            require(_question(folder) == question, "Question changed")
        try:
            os.link(stream.name, target)
        except FileExistsError:
            require(read_file(target) == data, "Conflicting file")
            return "already_prepared"
        return "prepared"
    finally:
        Path(stream.name).unlink()


def _reply_id(value):
    if not re.fullmatch("[0-9]{1,19}", value) or not 0 < int(value) < 2**63:
        raise argparse.ArgumentTypeError("use a positive local reply ID")
    return int(value)


def _wait_seconds(value):
    if not re.fullmatch("[0-9]{1,3}", value) or not 1 <= int(value) <= 240:
        raise argparse.ArgumentTypeError("use 1 to 240 whole seconds")
    return int(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", required=True, type=Path, action=AddressOption)
    parser.add_argument(
        "action",
        choices=[
            "receive",
            "pack-status",
            "pack",
            "stage-reply",
            "collect-status",
            "receipt-status",
            "receipt",
            "stage-receipt",
            "verify",
        ],
        help="The reviewer uses receive and pack. Use pack-status to look up "
        "a reply ID without writing a file. The sender checks the returned "
        "file with stage-reply before collection. Use collect-status to find "
        "the sender's next step without writing. After handling the reply, the "
        "sender can look up local IDs with receipt-status and prepare a receipt "
        "with receipt. The reviewer uses stage-receipt and verify.",
    )
    parser.add_argument("room")
    parser.add_argument("sender", help="Local role representing the original sender")
    parser.add_argument("reviewer", help="Local recipient who answers the question")
    parser.add_argument(
        "directory",
        type=Path,
        help="Private handoff folder, initially empty for receive --from-file",
    )
    parser.add_argument(
        "--from-file",
        type=Path,
        action=AddressOption,
        metavar="PATH",
        help="With receive, save a transferred question and import it. "
        "Required for stage-reply and stage-receipt. Existing files stay "
        "in place. Waiting readers can see a newly published file immediately.",
    )
    parser.add_argument(
        "--reply-id",
        type=_reply_id,
        action=AddressOption,
        help="Local reply ID. Required for pack and receipt. Omit for "
        "stage-receipt or verify to recover a unique matching reply.",
    )
    parser.add_argument(
        "--wait",
        metavar="SECONDS",
        type=_wait_seconds,
        action=AddressOption,
        help="With verify, wait 1 to 240 seconds for a missing receipt in "
        "the local folder. By default, check once. No files are sent.",
    )
    args = parser.parse_args()
    if args.action in ("stage-reply", "stage-receipt"):
        if args.from_file is None:
            parser.error(f"{args.action} requires --from-file PATH")
    elif args.from_file is not None and args.action != "receive":
        parser.error("only receive, stage-reply and stage-receipt accept --from-file")
    if args.wait is not None and args.action != "verify":
        parser.error("only verify accepts --wait")
    if args.reply_id is not None and (
        args.action.endswith("-status") or args.action in ("receive", "stage-reply")
    ):
        parser.error(f"omit --reply-id for {args.action}")
    if args.action == "pack" and args.reply_id is None:
        parser.error("pack requires --reply-id. Use pack-status to look it up.")
    if args.action == "receipt" and args.reply_id is None:
        parser.error("receipt requires --reply-id. Use receipt-status to look it up.")

    importing = args.action == "receive" and args.from_file is not None
    stage = "receive" if importing else "question"
    try:
        for value in (args.room, args.sender, args.reviewer):
            name(value)
        require(args.sender != args.reviewer, "Use two different roles")
        if importing:
            stage = "incoming"
            question = _read_question(args.from_file)
        else:
            question = _question(args.directory)
        key = "file:peer:" + question["ticket"]
        if args.action == "receive":
            stage = "receive"
            message = _incoming_message(args, question, key)
            with mailbox_transaction(message) as db:
                result = handle(db, message)
                if importing:
                    # A conflict rolls the insert back. If the commit fails
                    # after publication, a retry can reuse the matching file.
                    stage = "publish"
                    _place_question(args.directory, question)
                    stage = "receive"
        elif args.action == "stage-reply":
            stage = "export"
            folder = args.directory.lstat()
            mailbox = args.db.lstat()
            parent, saved = _stage_target(args, question)
            stage = "incoming"
            answer = _packed_answer(args.from_file, question)
            require(saved is None or answer["reply"] == saved, "Different reply")
            stage = "publish"
            _same_entry(args.db, mailbox)
            _same_entry(args.directory, folder)
            status = _publish(args.directory, question, answer)
            result = dict(reply_to=parent, status=status)
        elif args.action == "collect-status":
            stage = "collection"
            result = _collect_status(args, question)
        elif args.action in ("receipt-status", "receipt"):
            stage = "receipt"
            folder = args.directory.lstat()
            mailbox = args.db.lstat()
            parent, rid, answer = _handled_reply(args, question)
            receipt = _receipt_data(question, answer)
            present = args.action == "receipt-status" and _receipt_present(
                args.directory / RECEIPT_FILE, receipt
            )
            _check_files(args.directory, question, answer)
            _same_entry(args.db, mailbox)
            _same_entry(args.directory, folder)
            if args.action == "receipt-status":
                result = dict(
                    id=rid,
                    reply_to=parent,
                    status="already_prepared" if present else "ready",
                )
            else:
                stage = "publish"
                status = _publish(args.directory, question, answer, receipt=receipt)
                result = dict(id=rid, reply_to=parent, status=status, receipt="handled")
        elif args.action == "pack-status":
            stage = "selection"
            result = _pack_status(args, question, key)
        elif args.action == "pack":
            stage = "selection"
            parent, rid, answer = _selected_reply(args, question, key)
            stage = "publish"
            status = _publish(args.directory, question, answer)
            result = dict(id=rid, reply_to=parent, status=status)
        elif args.action == "stage-receipt":
            stage = "verify"
            folder = args.directory.lstat()
            answer = _packed_answer(args.directory / "reply.json", question)
            stage = "incoming"
            receipt = read_file(args.from_file)
            require(receipt == _receipt_data(question, answer), "Receipt mismatch")
            stage = "selection"
            mailbox = args.db.lstat()
            parent, rid, local = _selected_reply(
                args, question, key, recovery_text=answer["reply"]
            )
            require(local == answer, "Wrong local reply")
            _same_entry(args.db, mailbox)
            stage = "publish"
            _same_entry(args.directory, folder)
            status = _publish(args.directory, question, answer, receipt=receipt)
            result = dict(id=rid, reply_to=parent, status=status)
        else:
            stage = "verify"
            deadline = monotonic() + args.wait if args.wait is not None else None
            folder = args.directory.lstat()
            answer = _packed_answer(args.directory / "reply.json", question)
            expected = _receipt_data(question, answer)
            path = args.directory / RECEIPT_FILE
            stage = "selection"
            mailbox = args.db.lstat()
            binding = None
            while True:
                stage = "verify"
                if deadline is not None:
                    _remaining(deadline)
                _same_entry(args.directory, folder)
                present = _receipt_present(path, expected)
                # Each probe uses a fresh snapshot. Never hold a database
                # transaction while sleeping or switch IDs during a wait.
                stage = "selection"
                _same_entry(args.db, mailbox)
                timeout = 5.0 if deadline is None else min(5.0, _remaining(deadline))
                parent, rid, local = _selected_reply(
                    args, question, key, recovery_text=answer["reply"], timeout=timeout
                )
                _same_entry(args.db, mailbox)
                require(binding in (None, (parent, rid)), "Local selection changed")
                binding = (parent, rid)
                stage = "verify"
                require(local == answer, "Wrong local reply")
                _same_entry(args.directory, folder)
                _check_files(args.directory, question, answer)
                if present:
                    require(read_file(path) == expected, "Receipt changed")
                    if deadline is not None:
                        _remaining(deadline)
                    break
                if deadline is None:
                    raise _ReceiptMissing("receipt_pending")
                sleep(min(0.15, _remaining(deadline)))
            result = dict(id=rid, reply_to=parent, status="matched", receipt="handled")
    except _MultipleReplies as exc:
        sys.exit(
            json.dumps(
                dict(
                    code="file_peer_failed",
                    stage="selection",
                    reason="multiple_replies",
                    reply_to=exc.args[0],
                    hint="Use statuses with --own-replies for this question. "
                    "Choose the intended reply with pack --reply-id.",
                )
            )
        )
    except _ReceiptMissing as exc:
        reason = str(exc)
        hint = (
            "The receipt has not arrived. Add --wait SECONDS to check this folder."
            if reason == "receipt_pending"
            else "The wait ended. Confirm the transfer with the sender before retrying."
        )
        sys.exit(
            json.dumps(
                dict(code="file_peer_failed", stage="verify", reason=reason, hint=hint)
            )
        )
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError):
        hints = {
            "question": "Check the local roles, folder and original question.json.",
            "receive": "Check the local room and inbox before retrying the same import.",
            "export": "Check the sender's original export, roles and any replies already saved in the mailbox.",
            "collection": "Check the original export, roles, reply file and any saved answer or receipt before retrying.",
            "incoming": "Check the complete transferred file, its ticket and any original handoff files.",
            "selection": "Check the imported question, reviewer and local reply ID. Verification needs one matching direct reply and cannot distinguish identical answers.",
            "receipt": "Check the original export, matching file reply and any existing receipt. The sender must have acknowledged or answered that reply.",
            "publish": "Check the private folder and inspect any existing output before retrying.",
            "verify": "Check handoff-receipt.json against the selected reply and both original files. Confirm with the sender before retrying.",
        }
        if args.action == "pack-status":
            hints["selection"] = (
                "Check the imported question, reviewer and existing files. "
                "A packed reply must match exactly one direct answer."
            )
        sys.exit(
            json.dumps(dict(code="file_peer_failed", stage=stage, hint=hints[stage]))
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
