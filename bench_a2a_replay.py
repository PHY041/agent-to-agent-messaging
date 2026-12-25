"""Replay one synthetic A2A request through 24 local receivers without sockets."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier, Lock
from time import perf_counter, sleep
from unittest.mock import patch
from uuid import UUID

from adapter_check import REPLAY
from file_drop import mailbox
from link import require
from mail_check import isolated_env


def _burst(db):
    from a2a_mail import MailPair, _WORKER_LOCKS, reply_id
    from a2a_wire import to_request

    if not _WORKER_LOCKS:
        raise SystemExit("Run on macOS or Linux with a local temporary directory.")
    count = 24
    gate, lock = Barrier(count), Lock()
    calls = 0
    request = to_request(
        dict(id=7, source="a", to=["b"], text="Same question", reply_to=None),
        peer="b",
        scope=UUID(int=1),
    ).message
    mailbox(db, "create", "room", "a", "b")
    pairs = [
        MailPair(db, "room", "b", "a", UUID(int=2), incoming_context=request.context_id)
        for _ in range(count)
    ]

    def skill(text):
        nonlocal calls
        with lock:
            calls += 1
        sleep(0.06)
        return text.upper()

    def receive(pair):
        question = deepcopy(request)
        gate.wait(timeout=10)
        try:
            return pair.receive(question, skill)
        except TimeoutError:
            return None

    start = perf_counter()
    with ThreadPoolExecutor(max_workers=count) as pool:
        results = list(pool.map(receive, pairs))
    elapsed = perf_counter() - start
    replies = [result for result in results if result is not None]
    require(replies and all(r == replies[0] for r in replies), "Replies disagree")
    answer = replies[0]
    require(
        answer.context_id == request.context_id
        and answer.message_id == reply_id(request.message_id)
        and answer.parts[0].text == "SAME QUESTION",
        "Wrong wire reply",
    )
    rows = mailbox(db, "thread", "room")["messages"]
    question, saved = rows
    require(
        question["text"] == request.parts[0].text
        and question["reply_to"] is None
        and saved["source"] == "b"
        and saved["to"] == ["a"]
        and saved["reply_to"] == question["id"]
        and saved["text"] == answer.parts[0].text,
        "Wrong stored reply",
    )
    return dict(
        receivers=count,
        completed=len(replies),
        timeouts=count - len(replies),
        skill_calls=calls,
        stored_replies=sum(row["reply_to"] == question["id"] for row in rows),
        elapsed_ms=round(elapsed * 1000),
    )


if __name__ == "__main__":
    REPLAY.check_imports()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        with patch.dict(os.environ, isolated_env(root), clear=True):
            report = _burst(root / "receiver.db")
    print(json.dumps(report))
    if report["timeouts"] or report["skill_calls"] != 1:
        raise SystemExit(1)
