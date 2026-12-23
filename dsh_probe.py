"""Opt-in macOS DSH tool listing. The listing probe never submits a prompt."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from connection import ENTRY, PYTHON_ARGS, acp_server, render
from discovery import DSH_BUNDLE_CLI, SYSTEM_APPLICATIONS
from link import require


def bundle_cli():
    # Installation markers (including PATH and per-user bundles) are never launch targets.
    cli = SYSTEM_APPLICATIONS / DSH_BUNDLE_CLI
    if (
        sys.platform != "darwin"
        or not cli.is_file()
        or cli.resolve() != cli
        or not os.access(cli, os.X_OK)
    ):
        raise ValueError("DSH check requires the standard macOS application bundle")
    return cli


def relay(capture, args):
    """Run the ordinary mailbox server, forwarding stdio and recording only tool names."""
    with subprocess.Popen(
        [sys.executable, *PYTHON_ARGS, str(ENTRY), *args],
        stdin=sys.stdin,
        stdout=subprocess.PIPE,
    ) as proc:
        for line in proc.stdout:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            result = json.loads(line).get("result")
            if isinstance(result, dict) and "tools" in result and not capture.exists():
                with capture.open("x", encoding="utf8") as out:
                    json.dump(sorted(tool["name"] for tool in result["tools"]), out)


async def request(proc, number, method, params):
    require(
        method in {"initialize", "session/list", "session/new", "session/close"},
        "Unsupported ACP method",
    )
    payload = dict(jsonrpc="2.0", id=number, method=method, params=params)
    proc.stdin.write((json.dumps(payload) + "\n").encode())
    await proc.stdin.drain()
    while True:
        line = await proc.stdout.readline()
        if not line:
            raise EOFError
        message = json.loads(line)
        if message.get("id") == number and "method" not in message:
            require(
                "result" in message and "error" not in message, f"DSH rejected {method}"
            )
            return message["result"]


@asynccontextmanager
async def blank_session(proc, workspace, servers):
    initialized = await request(
        proc, 1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}}
    )
    require(initialized["protocolVersion"] == 1, "Unsupported ACP version")
    initial = await request(proc, 2, "session/list", {})
    require(
        initial["sessions"] == [] and not initial.get("nextCursor"),
        "Expected an empty DSH home",
    )
    params = dict(cwd=str(workspace), mcpServers=servers)
    session = await request(proc, 3, "session/new", params)
    require(
        isinstance(session["sessionId"], str) and session["sessionId"],
        "Invalid session",
    )
    try:
        yield session
    finally:
        await asyncio.wait_for(
            request(proc, 4, "session/close", {"sessionId": session["sessionId"]}), 5
        )


async def handshake(proc, workspace, servers, capture, expected):
    async with blank_session(proc, workspace, servers):
        for _ in range(100):
            if capture.is_file() and capture.stat().st_size:
                tools = json.loads(capture.read_text(encoding="utf8"))
                require(tools == expected, "Unexpected DSH tool permissions")
                return tools
            await asyncio.sleep(0.1)
        raise ValueError("DSH did not list the mailbox tools")


async def probe(root, env, config, mode, expected):
    require(mode in {"acp", "patch"}, "Unknown DSH check mode")
    command = [str(bundle_cli()), "--profile", "acp"]
    workspace = root / "empty"
    workspace.mkdir()
    capture = root / "tools.json"
    args = config["args"]
    index = args.index(str(ENTRY))
    traced = {
        **config,
        "args": [
            *args[:index],
            str(Path(__file__).resolve()),
            str(capture),
            *args[index + 1 :],
        ],
    }
    if mode == "patch":
        overlay = root / "mail.yml"
        overlay.write_text(render(traced, "dsh-patch"), encoding="utf8")
        command.extend(("--patch", str(overlay)))
        servers = []
    else:
        servers = [acp_server(traced)]

    async with acp_process(command, root, env) as proc:
        tools = await asyncio.wait_for(
            handshake(proc, workspace, servers, capture, expected), 40
        )
    return dict(
        mode=mode,
        tools=tools,
        session_closed=True,
        inbox="unverified",
        reply="unverified",
    )


@asynccontextmanager
async def acp_process(command, root, env):
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=root,
        env=env,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield proc
    except (
        asyncio.TimeoutError,
        EOFError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        raise ValueError("DSH session failed or timed out") from exc
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.communicate(), 4)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.communicate(), 4)
            except asyncio.TimeoutError as exc:
                raise ValueError("Timed out closing temporary DSH process") from exc


if __name__ == "__main__":
    relay(Path(sys.argv[1]), sys.argv[2:])
