"""Run two disposable local A2A 1.0 agents, then close both listeners."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
from pathlib import Path
import secrets
import socket
import sys
import tempfile
from uuid import uuid4

from adapter_check import A2A
from file_drop import mailbox, read_one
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

    answer = await asyncio.to_thread(read_one, pair.local, pair.room, pair.role, rid)
    require(
        answer
        == dict(id=rid, source=pair.peer, to=[pair.role], text=expected, reply_to=mid),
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
        answer=answer["text"],
        local_id=mid,
        reply_id=rid,
        reply_to=answer["reply_to"],
        status="answered",
        retry="deduplicated",
    )


async def read_control():
    line = await asyncio.to_thread(sys.stdin.buffer.readline, 2048)
    if not line:
        raise EOFError
    return json.loads(line)


class WorkerImportError(Exception):
    """The launcher loaded A2A but an isolated worker could not."""

    def __init__(self, missing):
        self.missing = missing

    def report(self):
        data = A2A.setup_error(self.missing)
        data.update(
            stage="worker_imports",
            verify="python -E -s a2a_local.py --check-deps",
            hint="Launcher imports passed. Workers ignore PYTHONPATH and user-site "
            "packages. Install the dependencies in the virtual environment itself.",
        )
        return json.dumps(data)


async def confirm_imports(*workers):
    """Wait for both fresh interpreters before either receives pairing data."""

    def one_field(items):
        require(len(items) == 1, "Invalid worker response")
        return dict(items)

    lines = await asyncio.wait_for(
        asyncio.gather(*(proc.stdout.readline() for proc in workers)), timeout=15
    )
    for line in lines:
        require(line.endswith(b"\n") and len(line) <= 512, "Invalid worker response")
        frame = json.loads(line, object_pairs_hook=one_field)
        if frame == {"imports": "ok"}:
            continue
        require(
            isinstance(frame, dict) and set(frame) == {"missing_modules"},
            "Invalid worker response",
        )
        missing = frame["missing_modules"]
        # Only names from the launcher's own manifest may reach the diagnostic.
        require(
            isinstance(missing, list)
            and missing == [name for name in A2A.modules if name in missing],
            "Invalid worker module list",
        )
        raise WorkerImportError(missing)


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
        await confirm_imports(a, b)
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--check-deps",
        action="store_true",
        help="Check adapter imports and exit without starting either agent.",
    )
    args = parser.parse_args(argv)
    A2A.check_imports(only=args.check_deps)
    if args.check_deps:
        A2A.report_imports()
        return
    try:
        print(json.dumps(check(), ensure_ascii=False))
    except WorkerImportError as exc:
        sys.exit(exc.report())
    except Exception:
        sys.exit(A2A.run_error())


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        issue = A2A.import_issue()
        if issue is not None:
            print(json.dumps({"missing_modules": issue}), flush=True)
            sys.exit(1)
        print(json.dumps({"imports": "ok"}), flush=True)
        try:
            asyncio.run(worker())
        except Exception as exc:
            # Avoid exposing SDK request data, access tokens or local paths.
            print(json.dumps({"error": type(exc).__name__}), flush=True)
            sys.exit(1)
    else:
        main()
