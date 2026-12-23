"""Run two disposable local A2A 1.0 agents, then close both listeners."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
from pathlib import Path
import secrets
import socket
import sys
import tempfile
from uuid import uuid4

from file_drop import mailbox
from link import require
from mail_check import isolated_env


# Both agents are deterministic so a transport check needs no account or model.
SKILLS = {
    "Counter": (
        "count-words",
        "Count whitespace-separated words.",
        lambda s: str(len(s.split())),
    ),
    "Sorter": (
        "sort-words",
        "Sort words in Unicode code point order.",
        lambda s: " ".join(sorted(s.split())),
    ),
}
EXAMPLES = {
    "count-words": ("one small blue planet", "4"),
    "sort-words": ("pear apple lime", "apple lime pear"),
}


@asynccontextmanager
async def listening(agent, pair, token, *, skill=None):
    """Serve a demo skill or an explicit (id, description, receive) for this pair."""
    import uvicorn
    from a2a_service import service

    if skill is None:
        skill_id, description, action = SKILLS[agent]

        def receive(pair, message):
            return pair.receive(message, action)
    else:
        skill_id, description, receive = skill

    async def respond(message):
        return await asyncio.to_thread(receive, pair, message)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        async with service(port, token, agent, skill_id, description, respond) as app:
            config = uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                proxy_headers=False,
                ws="none",
                lifespan="off",
                access_log=False,
                log_config=None,
            )
            server = uvicorn.Server(config)
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if serving.done():
                        await serving
                        raise ValueError("Local agent failed to start")
                    await asyncio.sleep(0.01)
                yield port
            finally:
                server.should_exit = True
                await asyncio.wait_for(serving, 5)


async def exchange(pair, port, token):
    from a2a_peer import peer_client, send

    async with peer_client(port, token) as (card, client):
        skill = card.skills[0].id
        require(
            card.name == pair.peer and skill in EXAMPLES, "Unexpected agent or skill"
        )
        question, expected = EXAMPLES[skill]
        mid, request = await asyncio.to_thread(pair.prepare, "example", question)
        first = await send(client, request)
        # Simulate losing the response before recording it. Rebuild from disk.
        retry = await asyncio.to_thread(pair.request, mid)
        second = await send(client, retry)
        require(request == retry and first == second, "A2A replay changed the answer")
        posted = await asyncio.to_thread(pair.accept, mid, second)
        repeated = await asyncio.to_thread(pair.accept, mid, first)
        rid = posted["id"]
        require(
            not posted["duplicate"] and repeated == {"id": rid, "duplicate": True},
            "Reply replay was not deduplicated",
        )

    inbox = await asyncio.to_thread(pair.local, "inbox", pair.room, "--as", pair.role)
    answers = [m for m in inbox["messages"] if m["reply_to"] == mid]
    require(
        answers
        == [
            dict(id=rid, source=pair.peer, to=[pair.role], text=expected, reply_to=mid)
        ],
        "Unexpected local reply",
    )
    state = await asyncio.to_thread(
        pair.local, "status", pair.room, str(mid), "--details"
    )
    require(
        state
        == dict(
            id=mid, recipients={pair.peer: "answered"}, reply_ids={pair.peer: [rid]}
        ),
        "Inconsistent local delivery",
    )
    return dict(
        sender=pair.role,
        discovered=card.name,
        skill=skill,
        question=question,
        answer=answers[0]["text"],
        local_id=mid,
        reply_id=rid,
        reply_to=answers[0]["reply_to"],
        status="answered",
        retry="deduplicated",
    )


async def read_control():
    line = await asyncio.to_thread(sys.stdin.buffer.readline, 2048)
    if not line:
        raise EOFError
    return json.loads(line)


async def worker():
    from a2a_mail import MailPair

    pairing = await read_control()
    agent = pairing["name"]
    require(agent in SKILLS, "Unknown demo agent")
    (peer,) = set(SKILLS) - {agent}
    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as folder:
        db = Path(folder) / "agent.db"
        mailbox(db, "create", "demo", agent, peer)
        pair = MailPair(
            db,
            "demo",
            agent,
            peer,
            pairing["scope"],
            incoming_context=pairing["incoming_context"],
        )
        async with listening(agent, pair, token) as port:
            # Private parent-child pipe only. No token in argv, card, logs or report.
            print(json.dumps(dict(port=port, token=token)), flush=True)
            bootstrap = await read_control()
            report = await exchange(pair, **bootstrap)
            print(json.dumps(report), flush=True)
            require(await read_control() == {"finish": True}, "Expected shutdown")
        # Both directions have finished. Check the receiver's store for replays too.
        rows = pair.local("thread", pair.room)["messages"]
        require(
            len(rows) == 4 and sum(m["reply_to"] is None for m in rows) == 2,
            "Unexpected number of stored messages",
        )
        print(json.dumps({"stored": len(rows)}), flush=True)


@asynccontextmanager
async def child(root):
    root.mkdir()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-E",
        "-s",
        "-B",
        "-X",
        "utf8",
        str(Path(__file__).resolve()),
        "--worker",
        env=isolated_env(root),
        cwd=root,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield proc
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()


async def command(proc, request):
    proc.stdin.write((json.dumps(request) + "\n").encode())
    await proc.stdin.drain()
    line = await proc.stdout.readline()
    require(line, "Local agent stopped unexpectedly")
    response = json.loads(line)
    if "error" in response:
        raise ValueError(response["error"])
    return response


async def run_pair(root):
    from a2a_wire import peer_context

    # Pair each private mailbox scope with its peer's public context before
    # starting either agent. Never trust the first message to choose a context.
    scopes = {name: uuid4() for name in SKILLS}

    def pairing(name, peer):
        return dict(
            name=name,
            scope=str(scopes[name]),
            incoming_context=str(peer_context(scopes[peer], name)),
        )

    async with AsyncExitStack() as stack:
        a, b = [await stack.enter_async_context(child(root / name)) for name in SKILLS]
        require(a.pid != b.pid, "Expected separate agent processes")
        left, right = await asyncio.gather(
            command(a, pairing("Counter", "Sorter")),
            command(b, pairing("Sorter", "Counter")),
        )
        require(left["port"] != right["port"], "Expected distinct listeners")
        results = await asyncio.gather(command(a, right), command(b, left))
        counts = await asyncio.gather(
            command(a, {"finish": True}), command(b, {"finish": True})
        )
        require(
            await asyncio.gather(a.wait(), b.wait()) == [0, 0], "Agent shutdown failed"
        )
    return dict(
        protocol="A2A 1.0",
        transport="JSONRPC",
        host="127.0.0.1",
        processes=2,
        exchanges=results,
        mailbox_rows=[c["stored"] for c in counts],
        listeners_closed=True,
    )


def check():
    with tempfile.TemporaryDirectory(prefix="a2a-check-") as tmp:
        return asyncio.run(asyncio.wait_for(run_pair(Path(tmp).resolve()), 60))


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--worker"]:
            asyncio.run(worker())
        elif len(sys.argv) == 1:
            print(json.dumps(check(), ensure_ascii=False))
        else:
            sys.exit("Run python a2a_local.py without arguments.")
    except Exception as exc:
        if sys.argv[1:] == ["--worker"]:
            # Avoid exposing SDK request data, access tokens or local paths.
            print(json.dumps({"error": type(exc).__name__}), flush=True)
            sys.exit(1)
        sys.exit(
            "Local A2A check failed. Check optional dependencies and loopback access. "
            + str(exc)
        )
