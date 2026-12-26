"""Check files from a stopped desktop exchange without starting a new one.

Matching files cannot attest to the sender, the deadline or a successful close.
"""

from datetime import datetime
import re

from link import require
from poppy_files import private_directory, read_at
from poppy_mail import supervised_request_id, valid_id, valid_text
from poppy_watch import check_receipt, request_sum


_READ_ERRORS = (OSError, ValueError, KeyError, TypeError, RecursionError)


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


def _reply_event(result, conversation, seen):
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
        and valid_id(msg["as_of_request"])
        and valid_text(msg["text"]),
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
    return cid, msg


def _reply(result, rid, expected, conversation, seen):
    cid, msg = _reply_event(result, conversation, seen)
    require(msg["as_of_request"] == rid, "Unexpected request")
    match = re.fullmatch(rf"{expected} \| ([0-9A-F]{{8}})", msg["text"])
    require(match, "Unexpected answer")
    return cid, match[1]


def inspect_exchange(folder):
    """Check the supervised ticket and its reply, even if export confirmation was lost."""
    stage = "exchange_setup"
    scope = "exchange_files"

    def failure(check):
        return dict(scope=scope, check=check, matched_replies=0, stage=stage)

    try:
        with private_directory(folder) as directory:
            stage = "exchange_question"
            rid = read_at(directory, "question.json")["id"]
            require(valid_id(rid), "Invalid ticket")
            stage = "exchange_request"
            if supervised_request_id(read_at(directory, "muse.json")) != rid:
                return failure("mismatch")
            stage = "exchange_reply"
            _, msg = _reply_event(read_at(directory, "events.json"), None, set())
            if msg["as_of_request"] != rid:
                return failure("mismatch")
    except _READ_ERRORS as exc:
        missing = isinstance(exc, FileNotFoundError) and stage != "exchange_setup"
        return failure("incomplete" if missing else "invalid")
    return dict(scope=scope, check="consistent", matched_replies=1)


def inspect_watch(folder):
    """Report only the validated prefix. Never echo peer data or exception text."""
    stage = "watch_setup"
    matched = 0
    scope = "watch_files"
    try:
        with private_directory(folder) as directory:
            stage = "watch_question"
            rid, code, expected = _question(read_at(directory, "question.json"))
            conversation = None
            seen = set()
            for turn in (1, 2):
                if turn == 2:
                    rid += "-2"
                stage = f"watch_request_{turn}"
                request = read_at(directory, f"muse-{turn}.json")
                expected = request_sum(request, rid, code, expected)
                stage = f"watch_publish_{turn}"
                result = read_at(directory, f"events-{turn}.json")
                conversation, code = _reply(result, rid, expected, conversation, seen)
                matched += 1
            stage = "watch_receipt"
            check_receipt(read_at(directory, "receipt.json"), rid, code, expected)
    except _READ_ERRORS as exc:
        missing = isinstance(exc, FileNotFoundError) and stage != "watch_setup"
        return dict(
            scope=scope,
            check="incomplete" if missing else "invalid",
            matched_replies=matched,
            stage=stage,
        )
    return dict(scope=scope, check="consistent", matched_replies=matched)
