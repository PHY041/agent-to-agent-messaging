"""Read the six files from a stopped desktop check without starting a new one.

Matching files cannot attest to the sender, the deadline or a successful close.
"""

from datetime import datetime
import os
import re
import stat

from file_drop import read_object
from link import require
from poppy_watch import check_receipt, request_sum


def _read(directory, name):
    # Resolve only the six fixed names relative to the same private directory.
    # Do not follow links or block on a pipe in place of a JSON file.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with open(
        name, "rb", opener=lambda path, _: os.open(path, flags, dir_fd=directory)
    ) as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "Expected a file")
        return read_object(stream)


def _question(body):
    require(set(body) == {"id", "code", "question"}, "Unexpected question")
    rid, code = body["id"], body["code"]
    match = re.fullmatch(r"([1-9][0-9])\+([1-9][0-9])=\?", body["question"])
    require(
        match
        and re.fullmatch(r"[0-9a-f]{16}", rid)
        and re.fullmatch(r"[0-9A-F]{8}", code),
        "Invalid challenge",
    )
    return rid, code, int(match[1]) + int(match[2])


def _reply(result, rid, expected, conversation, seen):
    """Check the local writer's single reply event and its cursor."""
    cid = result["conversation_id"]
    events = result["events"]
    require(
        set(result)
        == {
            "conversation_id",
            "events",
            "cursor",
            "has_more",
            "working",
            "handoff",
            "responder",
            "closed",
        }
        and (conversation is None or cid == conversation)
        and re.fullmatch(r"[A-Za-z0-9_-]{24}", cid)
        and result["has_more"] is result["working"] is result["closed"] is False
        and result["handoff"] == "none"
        and result["responder"] == "agent"
        and isinstance(events, list)
        and len(events) == 1,
        "Unexpected conversation state",
    )
    event = events[0]
    require(
        set(event) == {"id", "type", "created_at", "message"}
        and event["type"] == "message"
        and result["cursor"] == event["id"]
        and re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{6})?Z", event["created_at"]
        ),
        "Unexpected reply event",
    )
    datetime.fromisoformat(event["created_at"][:-1])
    msg = event["message"]
    require(
        set(msg) == {"id", "role", "author", "as_of_request", "text"}
        and msg["role"] == "company"
        and msg["author"] == {"type": "agent"}
        and msg["as_of_request"] == rid,
        "Unexpected message",
    )
    for token in (event["id"], msg["id"]):
        require(
            re.fullmatch(r"[A-Za-z0-9_-]{24}", token)
            and token != cid
            and token not in seen,
            "Invalid or repeated ID",
        )
        seen.add(token)
    match = re.fullmatch(rf"{expected} \| ([0-9A-F]{{8}})", msg["text"])
    require(match, "Unexpected answer")
    return cid, match[1]


def inspect_watch(folder):
    """Report only the validated prefix. Never echo peer data or exception text."""
    stage = "watch_setup"
    matched = 0
    scope = "watch_files"
    try:
        require(os.name == "posix", "Use a private POSIX folder")
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            require(
                info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "Private folder required",
            )
            stage = "watch_question"
            rid, code, expected = _question(_read(directory, "question.json"))
            conversation = None
            seen = set()
            for turn in (1, 2):
                if turn == 2:
                    rid += "-2"
                stage = f"watch_request_{turn}"
                request = _read(directory, f"muse-{turn}.json")
                expected = request_sum(request, rid, code, expected)
                stage = f"watch_publish_{turn}"
                result = _read(directory, f"events-{turn}.json")
                conversation, code = _reply(result, rid, expected, conversation, seen)
                matched += 1
            stage = "watch_receipt"
            check_receipt(_read(directory, "receipt.json"), rid, code, expected)
        finally:
            os.close(directory)
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        missing = isinstance(exc, FileNotFoundError) and stage != "watch_setup"
        return dict(
            scope=scope,
            check="incomplete" if missing else "invalid",
            matched_replies=matched,
            stage=stage,
        )
    return dict(scope=scope, check="consistent", matched_replies=matched)
