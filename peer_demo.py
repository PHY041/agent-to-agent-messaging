"""Try an opt-in conference with disposable mailboxes and a local Node relay."""

import argparse
from contextlib import closing, contextmanager, ExitStack
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Timer
from unittest.mock import patch

from mail_check import isolated_env


ORIGIN = "https://relay.invalid"
SHIM = Path(__file__).resolve().parent / "relay" / "stdio.mjs"


def require(condition):
    # Keep verification enabled under python -O.
    if not condition:
        raise ValueError("Conference check failed")


def node_binary(root):
    found = shutil.which("node")
    hint = (
        "Install Node 22.16+ with node:sqlite and put node on PATH. Retry peer_demo.py."
    )
    if not found:
        sys.exit(hint)
    node = Path(found).absolute()
    try:
        version = subprocess.check_output(
            [node, "--version"],
            env=isolated_env(root),
            cwd=root,
            stderr=subprocess.DEVNULL,
            timeout=5,
            text=True,
        )
        if tuple(map(int, version.lstrip("v").split(".")[:2])) >= (22, 16):
            return node
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    sys.exit(hint)


@contextmanager
def local_relay(root, issuer_hash):
    """Use the relay worker over pipes. Bound the whole run, including reads."""
    with subprocess.Popen(
        [node_binary(root), "--no-warnings", SHIM, root / "relay.db", issuer_hash],
        cwd=root,
        env=isolated_env(root),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    ) as child:

        def request(origin, op, token, data):
            require(origin == ORIGIN)
            child.stdin.write(json.dumps(dict(op=op, token=token, data=data)) + "\n")
            child.stdin.flush()
            response = json.loads(child.stdout.readline())
            require(response["status"] == 200)
            return response["body"]

        deadline = Timer(30, child.kill)
        deadline.start()
        try:
            yield request
            child.stdin.close()
            require(child.wait(timeout=5) == 0)
        finally:
            deadline.cancel()
            if child.poll() is None:
                child.kill()


def settle(peer, calls, waiting):
    """Drive the existing scripted responder until a full pass has no traffic."""
    for _ in range(2 * peer.LIMIT + 2):
        activity = 0
        for i, (db, room) in enumerate(calls):
            stats = peer.sync(db, room)
            require(not stats["failed"] and not stats["closed"])
            require(stats["waiting"] == (waiting if i == 0 else 0))
            activity += stats["sent"] + stats["received"]
            activity += peer.automate(db, room, demo=True)
        if not activity:
            return
    raise ValueError("Conversation did not settle")


def verify(peer, calls, numbers):
    host, *guests = [peer.history(*call) for call in calls]
    require(not any(row["quarantined"] for row in [host, *guests]))
    require(len(host["messages"]) == 1 + 5 * len(guests))
    require(peer.outbox(*calls[0])["answered"] == 3 * len(guests))
    seats = sorted(numbers)
    observations = 0
    for number, guest, call in zip(numbers, guests, calls[1:], strict=True):
        # The opening question is shared. Every follow-up belongs to one guest.
        role = "n" + number
        branch = [
            m for m in host["messages"] if m["source"] == role or role in m["delivery"]
        ]
        for chain, speakers in (
            (branch, ("me", role)),
            (guest["messages"], ("friend", "me")),
        ):
            require(tuple(m["text"] for m in chain) == peer.DEMO)
            require(all(m["source"] == speakers[i % 2] for i, m in enumerate(chain)))
            require(
                [m["reply_to"] for m in chain] == [None] + [m["id"] for m in chain[:-1]]
            )
        counts = peer.outbox(*call)
        require(counts["answered"] == 2 and counts["acknowledged"] == 1)
        expected = {
            (seat, text)
            for seat, other in enumerate(seats, 1)
            if other != number
            for text in peer.DEMO[1::2]
        }
        views = guest["observations"]
        require(len(views) == len(expected))
        require({(v["seat"], v["text"]) for v in views} == expected)
        observations += len(views)

    # Replay an idle sync and compare the entire history, including receipts.
    for call, previous in zip(calls, [host, *guests], strict=True):
        stats = peer.sync(*call)
        require(
            not any(
                stats[k] for k in ("failed", "closed", "sent", "received", "waiting")
            )
        )
        require(peer.history(*call) == previous)
    return dict(
        ok=True,
        mode="local",
        participants=len(calls),
        completed_threads=len(guests),
        rounds_per_guest=3,
        late_joiners=1,
        observations=observations,
        duplicates=0,
    )


def conference(peer, root, count):
    issuer = peer.wire.new_token()
    with ExitStack() as stack:
        relay = stack.enter_context(local_relay(root, peer.wire.digest(issuer)))
        # This single-process CLI only replaces the HTTP transport.
        stack.enter_context(patch.object(peer, "request", relay))

        def mailbox(index):
            return stack.enter_context(closing(peer.store(root / str(index))))

        host = mailbox(0)
        caller = peer.register(host, ORIGIN, issuer)
        guests = [mailbox(i + 1) for i in range(count)]
        numbers = [peer.register(db, ORIGIN, issuer) for db in guests]
        room = peer.dial(host, ORIGIN, numbers)

        def join(db):
            [(ring, _)] = peer.incoming(db, ORIGIN)
            require(ring["number"] == caller and ring["conference"])
            return db, peer.answer(db, ORIGIN, ring["id"], conference=True)

        calls = [(host, room), *(join(db) for db in guests[:-1])]
        settle(peer, calls, waiting=1)
        outbox = peer.outbox(host, room)
        require(outbox["queued"] == 1 and outbox["answered"] == 3 * (count - 1))

        # Reopen an existing mailbox before the last guest accepts forwarding.
        first, saved = calls[1]
        first.close()
        calls[1] = mailbox(1), saved
        calls.append(join(guests[-1]))
        settle(peer, calls, waiting=0)
        return verify(peer, calls, numbers)


def explain(result, script, language):
    """Show the script that verify matched against both ends of every thread."""
    guests = result["completed_threads"]
    rounds = result["rounds_per_guest"]
    copies = result["observations"]
    duplicates = result["duplicates"]
    if language == "zh":
        roles = ("主持人", "来宾")
        intro = (
            f"本机模拟 · 1 位主持人和 {guests} 位来宾 · 预设文字，无需模型\n"
            "首问发给全体。下面是最先接听的一位来宾与主持人的对话。"
        )
        summary = (
            "程序重新打开了第一位来宾的信箱。晚加入的来宾也补收了首问。\n"
            f"每位来宾都完成了 {rounds} 轮问答。每条回复都对应原消息。\n"
            f"主持人将来宾的回复转给其他来宾，共 {copies} 条旁听记录。\n"
            f"再次同步后收到 {duplicates} 条重复消息。"
        )
    else:
        roles = ("Host", "Guest")
        intro = (
            f"Local simulation · 1 host and {guests} guests · Scripted text. No model.\n"
            "Everyone got the opening message. Here is the first guest's exchange."
        )
        summary = (
            "The first guest reopened their mailbox. The last guest joined late "
            "and caught up on the opening message.\n"
            f"Each guest completed {rounds} rounds. Every reply matched its parent.\n"
            f"The host shared guest replies with the other guests "
            f"({copies} forwarded copies in total).\n"
            f"One more sync found {duplicates} duplicates."
        )
    turns = "\n".join(f"{roles[i % 2]}  {text}" for i, text in enumerate(script))
    return f"{intro}\n\n{turns}\n\n{summary}"


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--guests",
        type=int,
        choices=range(2, 6),
        default=2,
        help="guests in addition to the host (default 2)",
    )
    parser.add_argument(
        "--explain",
        nargs="?",
        const="en",
        choices=("en", "zh"),
        help="show a verified exchange and late delivery in English or Chinese",
    )
    args = parser.parse_args()
    try:
        import peer
    except ImportError:
        sys.exit(
            "In a fresh virtual environment, run python -m pip install -r requirements-peer.txt and retry peer_demo.py."
        )
    try:
        with TemporaryDirectory() as tmp:
            result = conference(peer, Path(tmp).resolve(), args.guests)
    except Exception:
        # Never include relay input, invitation links or mailbox paths in errors.
        sys.exit(
            "Local conference failed. Check the relay files, Node 22.16+ with node:sqlite and temporary storage."
        )
    if args.explain:
        print(explain(result, peer.DEMO, args.explain))
    else:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
