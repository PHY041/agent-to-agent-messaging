"""Run a temporary Poppy 1.0 exchange over HTTPS loopback or in memory.

Use two synthetic prompts, review a file request on stdin, or watch a
private directory for two arithmetic challenges. Never launches a desktop client.
"""

import argparse
import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import partial
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import select
import sys
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from adapter_check import POPPY, RELAY, PoppyProgress
from file_drop import CollectionError, read_one
from link import require
from poppy_discovery import discover
from poppy_files import check_directory, private_directory, publish_at, read_at
from poppy_mail import PoppyMailbox, mailbox_identity, saved_answer


def _inputs(directory):
    question = read_at(directory, "question.json")
    body = read_at(directory, "muse.json")
    msg = body.get("message")
    require(
        set(body) == {"id", "message"}
        and isinstance(body["id"], str)
        and body["id"] == question.get("id")
        and isinstance(msg, dict)
        and set(msg) == {"author", "text"}
        and msg["author"] == {"type": "agent"}
        and isinstance(msg["text"], str),
        "Expected a matching file ticket and one agent message",
    )
    return question, body


def _start_review(directory):
    try:
        os.stat("events.json", dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return _inputs(directory)
    raise ValueError("Use a fresh exchange")


def file_request(folder):
    with private_directory(folder) as directory:
        return _start_review(directory)[1]


def reviewed_answer(rid, text):
    """Bind the response to the incoming ID. Peer content is only displayed as JSON."""
    from poppy_service import unique

    print(json.dumps(dict(id=rid, received=text)), flush=True)
    if os.name == "posix" and sys.stdin.isatty():
        require(select.select([sys.stdin], [], [], 120)[0], "Reply timed out")
    line = sys.stdin.readline(16385)
    require(line and len(line) <= 16384, "Expected one JSON reply line on stdin")
    obj = json.loads(line, object_pairs_hook=unique)
    require(
        isinstance(obj, dict)
        and set(obj) == {"id", "text"}
        and obj["id"] == rid
        and isinstance(obj["text"], str)
        and obj["text"].strip()
        and obj["text"].isprintable()
        and len(obj["text"]) <= 2000,
        "Expected the same request ID and a printable reply",
    )
    return obj["text"]


async def deliver(
    box,
    db,
    cid,
    rid,
    expected,
    interactive,
    scope,
    watch=None,
    *,
    in_memory=False,
    progress=None,
):
    """Check the addressed inbox and collect exactly one reply to this message."""
    require(Path(db).absolute() == box.db, "Unexpected Poppy mailbox")
    require(isinstance(expected, str) and type(interactive) is bool, "Invalid review")
    require(
        not in_memory or (not interactive and watch is None), "Synthetic input only"
    )
    if scope is not None:
        scope = UUID(str(scope))
    room, mid = box.address(cid, rid, for_delivery=True)
    return await box.review_once(
        (room, mid),
        (expected, interactive, scope, in_memory),
        watch,
        lambda: _review(
            box,
            room,
            mid,
            rid,
            expected,
            interactive,
            scope,
            watch,
            in_memory,
            progress,
        ),
    )


@dataclass(repr=False)
class _DirectReview:
    binding: tuple
    watch: object
    text: str
    write_not_started: bool = False


async def _direct_answer(box, room, mid, rid, question, interactive, watch, respond):
    address = (room, mid)
    require(address not in box.pending_relays, "Resume the original A2A relay")
    key = f"poppy:answer:{mid}"
    identity = mailbox_identity(box.db)
    binding = (identity, box.personal, box.company, rid, question, interactive)
    review = box.pending_direct.get(address)
    if review is not None:
        require(
            review.binding == binding and review.watch is watch, "Changed Poppy review"
        )

    saved = await asyncio.to_thread(
        saved_answer, box.db, room, box.personal, box.company, mid, key
    )
    if saved is not None:
        require(
            review is None or saved[1] == review.text, "Cannot verify the saved review"
        )
        return saved
    if review is None:
        text = await asyncio.to_thread(respond, question)
        require(
            isinstance(text, str)
            and text.strip()
            and text.isprintable()
            and len(text) <= 2000,
            "Invalid reviewed answer",
        )
        review = _DirectReview(binding, watch, text)
    else:
        require(review.write_not_started, "Cannot verify the previous review")

    # Keep an uncertain result available for comparison, never as permission
    # to retry. Only a refusal from this exact write enables one more attempt.
    review.write_not_started = False
    require(mailbox_identity(box.db) == identity, "Changed Poppy mailbox")

    def commit():
        with box.writing(room, mid, rid):
            box.pending_direct[address] = review
            return box.local(
                "reply",
                room,
                str(mid),
                "--as",
                box.company,
                "--key",
                key,
                "--if-unanswered",
                body=review.text,
            )

    try:
        posted = await asyncio.to_thread(commit)
    except CollectionError as exc:
        review.write_not_started = exc.report["code"] == "reply_not_started"
        raise
    return posted, review.text


async def _review(
    box, room, mid, rid, expected, interactive, scope, watch, in_memory, progress
):
    personal, company = box.personal, box.company
    original = await asyncio.to_thread(read_one, box.local, room, company, mid)
    require(
        original["source"] == personal
        and original["to"] == [company]
        and original["reply_to"] is None
        and original["text"] == expected,
        "Incorrect delivery",
    )

    def respond(text):
        box.active_request(room, mid, rid)
        if watch:
            return watch.respond(text)
        if interactive:
            return reviewed_answer(rid, text)
        return str(len(text.rstrip("?").split(" in ")[-1].split()))

    if scope is not None:
        require(
            (room, mid) not in box.pending_direct, "Resume the original direct review"
        )
        from poppy_a2a import relay_answer

        posted, answer = await relay_answer(
            box.db,
            room,
            personal,
            company,
            mid,
            respond,
            scope=scope,
            remote_db=box.db.with_name(f"peer-{mid}.db"),
            pending=box.pending_relays,
            write_guard=partial(box.writing, room, mid, rid),
            interactive=interactive,
            watch=watch,
            in_memory=in_memory,
            progress=progress,
        )
        box.pending_relays.pop((room, mid), None)
    else:
        posted, answer = await _direct_answer(
            box, room, mid, rid, original["text"], interactive, watch, respond
        )
    delivery = await asyncio.to_thread(box.local, "status", room, str(mid), "--details")
    require(
        delivery["recipients"] == {company: "answered"}
        and delivery["reply_ids"] == {company: [posted["id"]]},
        "Local reply mismatch",
    )
    box.pending_direct.pop((room, mid), None)

    return dict(
        message_id=mid,
        reply_id=posted["id"],
        reply_to=delivery["id"],
        matched=True,
        status=delivery["recipients"][company],
    ), answer


async def exchange(
    root, folder=None, use_a2a=False, *, watch=None, in_memory=False, progress=None
):
    require(not (watch and folder), "Select a single input source")
    require(not in_memory or (folder is None and watch is None), "Synthetic input only")
    if progress is None:
        progress = PoppyProgress()
    if folder:
        progress.stage = "exchange_input"
    with private_directory(folder) if folder else nullcontext() as directory:
        request = None
        if folder:
            question, request = _start_review(directory)
        report, result = await _conversation(
            root, request, use_a2a, watch, in_memory, progress
        )
        if folder:
            # Check both before writing and at the publication boundary. An
            # identical request ID alone cannot bind a changed question.
            def check_inputs():
                progress.stage = "exchange_changed"
                check_directory(folder, directory)
                require(_inputs(directory) == (question, request), "Changed exchange")
                progress.stage = "exchange_publish"

            check_inputs()
            publish_at(directory, "events.json", result, before_link=check_inputs)
            progress.stage = "cleanup"
    return report


async def _conversation(root, request, use_a2a, watch, in_memory, progress):
    from poppy_https import in_process, loopback
    from poppy_service import DISCOVERY, OAUTH, service
    from poppy_session import pair

    db = root / "mail.db"
    if watch:
        personal, company = "desktop", "calculator"
    else:
        personal, company = ("muse", "codex") if request else ("personal", "company")
    box = PoppyMailbox(db, personal, company)
    agent = None

    def build(origin):
        nonlocal agent
        agent, verifier = pair(origin)
        return service(origin, verifier, box)

    if request:
        bodies = [request]
    elif watch:
        bodies = [None, None]
    else:
        bodies = [
            dict(
                id=token_urlsafe(18), message=dict(author={"type": "agent"}, text=text)
            )
            for text in ("How many words in blue moon?", "And in one small planet?")
        ]
    scope = uuid4()
    turns = []
    transport = in_process if in_memory else loopback
    progress.stage = "poppy_start"
    async with transport(build) as (origin, client):
        progress.stage = "poppy_discovery"
        doc = await client.get(DISCOVERY)
        require(doc.status_code == 200, "Discovery failed")
        endpoint = discover(origin, doc.json())
        require((await client.get(OAUTH)).status_code == 404, "Expected no issuer")

        async def call(method, url, status, **kwargs):
            headers = agent.headers(method, url)
            response = await client.request(method, url, headers=headers, **kwargs)
            require(
                response.status_code == status, f"Poppy HTTP {response.status_code}"
            )
            return response.json()

        cursor = None
        cid = None
        for n, body in enumerate(bodies):
            if watch:
                body = await watch.request(n)
            if cursor:
                body["message"]["as_of_cursor"] = cursor
            url = endpoint if not cid else f"{endpoint}/{cid}/messages"
            status = 201 if not cid else 202
            progress.stage = "poppy_send"
            created = await call("POST", url, status, json=body)
            require(
                created == await call("POST", url, status, json=body), "Unstable retry"
            )
            require(
                set(created) == {"conversation_id"}
                and (not cid or cid == created["conversation_id"]),
                "Unexpected conversation",
            )
            cid = created["conversation_id"]
            events = f"{endpoint}/{cid}/events"
            progress.stage = "poppy_receipt"
            receipt = await call(
                "GET", events, 200, params={"cursor": cursor} if cursor else {}
            )
            rid = body["id"]
            require(
                receipt["working"]
                and len(receipt["events"]) == 1
                and receipt["events"][0]["message"]
                == dict(body["message"], id=rid, role="user"),
                "Expected one accepted message",
            )
            progress.stage = "mailbox_reply"
            summary, answer = await deliver(
                box,
                db,
                cid,
                rid,
                body["message"]["text"],
                bool(request),
                scope if use_a2a else None,
                watch,
                in_memory=in_memory,
                progress=progress,
            )
            progress.stage = "poppy_reply"
            result = await call(
                "GET", events, 200, params={"cursor": receipt["cursor"]}
            )
            require(
                result["conversation_id"] == cid
                and not result["working"]
                and not result["has_more"]
                and len(result["events"]) == 1,
                "Missing or duplicate reply",
            )
            reply = result["events"][0]["message"]
            require(
                reply["role"] == "company"
                and reply["as_of_request"] == rid
                and reply["text"] == answer,
                "Wrong reply",
            )
            cursor = result["cursor"]
            empty = await call("GET", events, 200, params={"cursor": cursor, "wait": 0})
            require(empty["events"] == [] and empty["cursor"] == cursor, "Event replay")
            turns.append(summary)
            if watch:
                await watch.received(result)
        progress.stage = "poppy_close"
        closed = await call(
            "POST",
            f"{endpoint}/{cid}/close",
            202,
            json={"id": token_urlsafe(18)},
            params={"cursor": cursor, "wait": 0},
        )
        require(
            closed["closed"]
            and not closed["working"]
            and [item["type"] for item in closed["events"]] == ["state"],
            "Close failed",
        )
        progress.stage = "cleanup"

    report = dict(
        poppy="1.0",
        transport="asgi" if in_memory else "loopback",
        https_loopback=not in_memory,
        identity="temporary_pair",
        a2a=use_a2a,
        source="watched_files"
        if watch
        else "supervised_file"
        if request
        else "synthetic",
        final_receipt_verified=watch.verified if watch else None,
        turns=turns,
        retry_deduplicated=True,
        closed=True,
    )
    return report, result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--in-memory",
        action="store_true",
        help="Run two synthetic turns using ASGI on both routes. No network listener or TLS. SQLite files are temporary.",
    )
    source.add_argument(
        "--check-deps",
        action="store_true",
        help="Check imports and exit without opening a mailbox or listener.",
    )
    source.add_argument(
        "--exchange",
        type=Path,
        help="Private folder with question.json and muse.json. Reply on stdin as a JSON object with id and text.",
    )
    source.add_argument(
        "--watch",
        type=Path,
        help="Watch a new empty private directory for two arithmetic test rounds. No stdin.",
    )
    source.add_argument(
        "--inspect-watch",
        type=Path,
        metavar="DIR",
        help="Check retained --watch files offline without replaying either turn. No SDK required.",
    )
    parser.add_argument(
        "--a2a",
        action="store_true",
        help="Relay each addressed message over a paired local A2A endpoint",
    )
    args = parser.parse_args(argv)
    if args.inspect_watch is not None:
        if args.a2a:
            parser.error("--inspect-watch cannot be combined with --a2a")
        from poppy_inspect import inspect_watch

        report = inspect_watch(args.inspect_watch)
        if report["check"] != "consistent":
            sys.exit(json.dumps(report))
        print(json.dumps(report))
        return
    demo = RELAY if args.a2a else POPPY
    if args.in_memory:
        demo = replace(demo, command=demo.command + " --in-memory")
    demo.check_imports(only=args.check_deps)
    if args.check_deps:
        demo.report_imports()
        return
    progress = PoppyProgress()
    try:
        run(args, progress)
    except Exception:
        sys.exit(
            demo.run_error(
                files=bool(args.exchange or args.watch),
                in_memory=args.in_memory,
                stage=progress.stage,
                published_replies=progress.published_replies if args.watch else None,
            )
        )


def run(args, progress=None):
    if progress is None:
        progress = PoppyProgress()
    watch = None
    if args.watch:
        progress.stage = "watch_setup"
        from poppy_watch import Watch

        watch = Watch(args.watch, progress=progress)
        progress.stage = "poppy_start"
    with TemporaryDirectory() as tmp:
        result = asyncio.run(
            exchange(
                Path(tmp),
                args.exchange,
                args.a2a,
                watch=watch,
                in_memory=args.in_memory,
                progress=progress,
            )
        )
    progress.stage = None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
