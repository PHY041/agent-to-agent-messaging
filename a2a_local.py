"""Run two disposable A2A 1.0 agents over loopback or in memory."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import replace
import json
from pathlib import Path
import secrets
import socket
import sys
import tempfile
from uuid import uuid4

from adapter_check import A2A, A2A_EXCHANGE_HINTS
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


def _agent_service(agent, pair, port, token, *, skill=None):
    """Serve a demo skill or an explicit (id, description, receive) for this pair."""
    from a2a_service import service

    if skill is None:
        skill_id, description, action = SKILLS[agent]

        def receive(pair, message):
            return pair.receive(message, action)
    else:
        skill_id, description, receive = skill

    async def respond(message):
        return await asyncio.to_thread(receive, pair, message)

    return service(port, token, agent, skill_id, description, respond)


@asynccontextmanager
async def listening(agent, pair, token, *, skill=None):
    import uvicorn

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        async with _agent_service(agent, pair, port, token, skill=skill) as app:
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


class ExchangeError(Exception):
    """Only fixed demo roles and exchange steps may reach the launcher."""

    def __init__(self, sender, stage):
        require(type(sender) is str and sender in SKILLS, "Unknown demo agent")
        require(
            type(stage) is str and stage in A2A_EXCHANGE_HINTS, "Unknown exchange step"
        )
        self.sender = sender
        self.stage = stage


@contextmanager
def _step(pair, stage):
    # Each direction owns its own context, even when both share an event loop.
    try:
        yield
    except Exception:
        raise ExchangeError(pair.role, stage) from None


async def exchange(pair, port, token, *, transport=None):
    from a2a_peer import peer_client, send

    async with AsyncExitStack() as stack:
        with _step(pair, "a2a_card"):
            card, client = await stack.enter_async_context(
                peer_client(port, token, transport=transport)
            )
            skill = card.skills[0].id
            require(
                card.name == pair.peer and skill in EXAMPLES,
                "Unexpected agent or skill",
            )
            question, expected = EXAMPLES[skill]
        with _step(pair, "a2a_prepare"):
            mid, request = await asyncio.to_thread(pair.prepare, "example", question)
        with _step(pair, "a2a_rpc"):
            first = await send(client, request)
        with _step(pair, "a2a_retry"):
            # Simulate losing the response before recording it. Rebuild from disk.
            retry = await asyncio.to_thread(pair.request, mid)
            second = await send(client, retry)
            require(
                request == retry and first == second, "A2A replay changed the answer"
            )
        with _step(pair, "a2a_accept"):
            posted = await asyncio.to_thread(pair.accept, mid, second)
            repeated = await asyncio.to_thread(pair.accept, mid, first)
            rid = posted["id"]
            require(
                not posted["duplicate"] and repeated == {"id": rid, "duplicate": True},
                "Reply replay was not deduplicated",
            )

    with _step(pair, "a2a_accept"):
        answer = await asyncio.to_thread(
            read_one, pair.local, pair.room, pair.role, rid
        )
        require(
            answer
            == dict(
                id=rid, source=pair.peer, to=[pair.role], text=expected, reply_to=mid
            ),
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


def _mail_pair(db, pairing):
    from a2a_mail import MailPair

    agent = pairing["name"]
    require(agent in SKILLS, "Unknown demo agent")
    (peer,) = set(SKILLS) - {agent}
    mailbox(db, "create", "demo", agent, peer)
    return MailPair(
        db,
        "demo",
        agent,
        peer,
        pairing["scope"],
        incoming_context=pairing["incoming_context"],
    )


def _stored(pair):
    # Both directions have finished. Check the receiver's store for replays too.
    rows = pair.local("thread", pair.room)["messages"]
    require(
        len(rows) == 4 and sum(m["reply_to"] is None for m in rows) == 2,
        "Unexpected number of stored messages",
    )
    return len(rows)


async def worker():
    pairing = await read_control()
    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as folder:
        pair = _mail_pair(Path(folder) / "agent.db", pairing)
        async with listening(pair.role, pair, token) as port:
            # Private parent-child pipe only. No token in argv, card, logs or report.
            print(json.dumps(dict(port=port, token=token)), flush=True)
            bootstrap = await read_control()
            try:
                report = await exchange(pair, **bootstrap)
            except ExchangeError as exc:
                # Signal before closing the listener can disrupt the other direction.
                print(
                    json.dumps({"error": "exchange_failed", "stage": exc.stage}),
                    flush=True,
                )
                return 1
            print(json.dumps(report), flush=True)
            require(await read_control() == {"finish": True}, "Expected shutdown")
        print(json.dumps({"stored": _stored(pair)}), flush=True)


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


def _unique_fields(items):
    fields = dict(items)
    require(len(fields) == len(items), "Duplicate worker field")
    return fields


async def command(proc, request, *, sender=None):
    proc.stdin.write((json.dumps(request) + "\n").encode())
    await proc.stdin.drain()
    line = await proc.stdout.readline()
    require(line.endswith(b"\n"), "Local agent stopped unexpectedly")
    response = json.loads(line, object_pairs_hook=_unique_fields)
    require(isinstance(response, dict), "Invalid worker response")
    if "error" in response or "stage" in response:
        if (
            sender is not None
            and response.keys() == {"error", "stage"}
            and response["error"] == "exchange_failed"
        ):
            # The launcher knows which worker asked. Never copy a claimed sender.
            raise ExchangeError(sender, response["stage"])
        raise ValueError("Local agent failed")
    return response


def _pairings():
    from a2a_wire import peer_context

    # Pair each private mailbox scope with its peer's public context before
    # starting either agent. Never trust the first message to choose a context.
    scopes = {name: uuid4() for name in SKILLS}

    left, right = SKILLS
    return [
        dict(
            name=name,
            scope=str(scopes[name]),
            incoming_context=str(peer_context(scopes[peer], name)),
        )
        for name, peer in ((left, right), (right, left))
    ]


async def run_pair(root):
    first, second = _pairings()
    async with AsyncExitStack() as stack:
        a, b = [await stack.enter_async_context(child(root / name)) for name in SKILLS]
        require(a.pid != b.pid, "Expected separate agent processes")
        await confirm_imports(a, b)
        left, right = await asyncio.gather(command(a, first), command(b, second))
        require(left["port"] != right["port"], "Expected distinct listeners")
        results = await asyncio.gather(
            command(a, right, sender=first["name"]),
            command(b, left, sender=second["name"]),
        )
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


async def run_in_memory(root):
    """Route both Agent Card discovery and SendMessage to the paired ASGI app."""
    import httpx

    pairs = []
    endpoints = {}
    async with AsyncExitStack() as stack:
        # These ports distinguish card URLs only. No socket is bound.
        for port, pairing in enumerate(_pairings(), start=50123):
            name = pairing["name"]
            pair = _mail_pair(root / f"{name}.db", pairing)
            pairs.append(pair)
            token = secrets.token_urlsafe(32)
            app = await stack.enter_async_context(
                _agent_service(name, pair, port, token)
            )
            endpoints[name] = dict(
                port=port, token=token, transport=httpx.ASGITransport(app=app)
            )

        # Let both exchanges finish before closing either service on error.
        results = await asyncio.gather(
            *(exchange(pair, **endpoints[pair.peer]) for pair in pairs),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    return dict(
        protocol="A2A 1.0",
        transport="JSONRPC",
        http_transport="asgi",
        processes=1,
        listeners_opened=False,
        exchanges=results,
        mailbox_rows=[_stored(pair) for pair in pairs],
    )


def check(*, in_memory=False):
    run = run_in_memory if in_memory else run_pair
    with tempfile.TemporaryDirectory(prefix="a2a-check-") as tmp:
        return asyncio.run(asyncio.wait_for(run(Path(tmp).resolve()), 60))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check-deps",
        action="store_true",
        help="Check adapter imports and exit without starting either agent.",
    )
    mode.add_argument(
        "--in-memory",
        action="store_true",
        help="Run both agents in one process without listeners, using temporary SQLite files.",
    )
    args = parser.parse_args(argv)
    demo = replace(A2A, command=A2A.command + " --in-memory") if args.in_memory else A2A
    demo.check_imports(only=args.check_deps)
    if args.check_deps:
        A2A.report_imports()
        return
    try:
        print(json.dumps(check(in_memory=args.in_memory), ensure_ascii=False))
    except ExchangeError as exc:
        sys.exit(
            demo.run_error(in_memory=args.in_memory, stage=exc.stage, sender=exc.sender)
        )
    except WorkerImportError as exc:
        sys.exit(exc.report())
    except Exception:
        sys.exit(demo.run_error(in_memory=args.in_memory))


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        issue = A2A.import_issue()
        if issue is not None:
            print(json.dumps({"missing_modules": issue}), flush=True)
            sys.exit(1)
        print(json.dumps({"imports": "ok"}), flush=True)
        try:
            sys.exit(asyncio.run(worker()))
        except Exception as exc:
            # Avoid exposing SDK request data, access tokens or local paths.
            print(json.dumps({"error": type(exc).__name__}), flush=True)
            sys.exit(1)
    else:
        main()
