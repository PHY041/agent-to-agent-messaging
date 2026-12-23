"""Run a temporary Poppy 1.0 text exchange on HTTPS loopback.

Use two synthetic prompts, review a file request on stdin, or watch a
private directory for two arithmetic challenges. Never launches a desktop client.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import select
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from file_drop import read_file
from link import require
from poppy_discovery import discover
from poppy_https import loopback
from poppy_mail import PoppyMailbox
from poppy_service import DISCOVERY, OAUTH, service, unique
from poppy_session import pair


def file_request(folder):
    require(
        not folder.is_symlink()
        and folder.is_dir()
        and not folder.stat().st_mode & 0o077,
        "Use a private directory",
    )
    target = folder / "events.json"
    require(not target.exists() and not target.is_symlink(), "Use a fresh exchange")
    question = read_file(folder / "question.json", object_pairs_hook=unique)
    body = read_file(folder / "muse.json", object_pairs_hook=unique)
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
    return body


def reviewed_answer(rid, text):
    """Bind the response to the incoming ID. Peer content is only displayed as JSON."""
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


async def deliver(box, db, cid, rid, expected, interactive, scope, watch=None):
    """Check the addressed inbox and collect exactly one reply to this message."""
    personal, company = box.personal, box.company
    room, mid = box.address(cid, rid)
    items = (
        await asyncio.to_thread(
            box.local, "inbox", room, "--as", company, "--after", str(mid - 1)
        )
    )["messages"]
    require(
        len(items) == 1 and items[0]["id"] == mid and items[0]["text"] == expected,
        "Incorrect delivery",
    )
    answers = []

    def respond(text):
        if watch:
            answer = watch.respond(text)
        elif interactive:
            answer = reviewed_answer(rid, text)
        else:
            answer = str(len(text.rstrip("?").split(" in ")[-1].split()))
        answers.append(answer)
        return answer

    if scope is not None:
        from poppy_a2a import relay

        posted = await relay(
            db,
            room,
            personal,
            company,
            mid,
            respond,
            scope=scope,
            remote_db=db.with_name(f"peer-{mid}.db"),
        )
    else:
        answer = await asyncio.to_thread(respond, items[0]["text"])
        posted = await asyncio.to_thread(
            box.local,
            "reply",
            room,
            str(mid),
            "--as",
            company,
            "--key",
            f"answer:{mid}",
            body=answer,
        )
    delivery = await asyncio.to_thread(box.local, "status", room, str(mid), "--details")
    require(
        delivery["recipients"] == {company: "answered"}
        and delivery["reply_ids"] == {company: [posted["id"]]},
        "Local reply mismatch",
    )

    [answer] = answers
    return dict(
        message_id=mid,
        reply_id=posted["id"],
        reply_to=delivery["id"],
        matched=True,
        status=delivery["recipients"][company],
    ), answer


async def exchange(root, folder=None, use_a2a=False, *, watch=None):
    require(not (watch and folder), "Select a single input source")
    db = root / "mail.db"
    if watch:
        personal, company = "desktop", "calculator"
    else:
        personal, company = ("muse", "codex") if folder else ("personal", "company")
    box = PoppyMailbox(db, personal, company)
    agent = None

    def build(origin):
        nonlocal agent
        agent, verifier = pair(origin)
        return service(origin, verifier, box)

    if folder:
        bodies = [file_request(folder)]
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
    async with loopback(build) as (origin, client):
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
            summary, answer = await deliver(
                box,
                db,
                cid,
                rid,
                body["message"]["text"],
                bool(folder),
                scope if use_a2a else None,
                watch,
            )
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

    if folder:
        # Only the reply event is exported. Never expose keys or the private mailbox.
        with (folder / "events.json").open("x", encoding="utf8") as f:
            json.dump(result, f, ensure_ascii=False)
    return dict(
        poppy="1.0",
        https_loopback=True,
        identity="temporary_pair",
        a2a=use_a2a,
        source="watched_files"
        if watch
        else "supervised_file"
        if folder
        else "synthetic",
        final_receipt_verified=watch.verified if watch else None,
        turns=turns,
        retry_deduplicated=True,
        closed=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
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
    parser.add_argument(
        "--a2a",
        action="store_true",
        help="Relay each addressed message over a paired local A2A endpoint",
    )
    args = parser.parse_args()
    watch = None
    if args.watch:
        from poppy_watch import Watch

        watch = Watch(args.watch)
    with TemporaryDirectory() as tmp:
        print(
            json.dumps(
                asyncio.run(exchange(Path(tmp), args.exchange, args.a2a, watch=watch))
            )
        )


if __name__ == "__main__":
    main()
