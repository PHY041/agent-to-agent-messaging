"""Run the installed MCP Inspector CLI against fresh stdio mailbox processes."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from link import require
from mail_check import _same_json, isolated_env, isolated_mailbox


def check(root, inspector):
    node = shutil.which("node")
    require(node and inspector, "Install Node and MCP Inspector")
    env = isolated_env(root)
    launcher = [str(Path(node).resolve()), str(Path(inspector).resolve()), "--cli"]
    server = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve().with_name("mailbox_mcp.py")),
    ]
    room = ["--db", str(root / "demo.db"), "--room", "review"]
    starts = 0

    def request(role, method, *options):
        nonlocal starts
        access = "--write" if role == "lead" else "--reply-only"
        cmd = launcher + server + room + ["--as", role, access, "--method", method]
        cmd.extend(options)
        starts += 1
        proc = subprocess.run(
            cmd,
            cwd=root,
            env=env,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=True,
            timeout=40,
        )
        return json.loads(proc.stdout)

    def call(role, tool, *args):
        result = request(role, "tools/call", "--tool-name", tool, "--tool-arg", *args)
        require(not result.get("isError"), "Tool failed")
        if "structuredContent" in result:
            return result["structuredContent"]
        return json.loads(result["content"][0]["text"])

    def expect(value, **expected):
        require(_same_json(value, expected), "Unexpected result")

    local = isolated_mailbox(root)
    local("create", "review", "lead", "reviewer")
    init = request("lead", "initialize")
    require(init["serverInfo"]["name"] == "Agent-to-Agent Messaging", "Wrong server")
    require("tools" in init["capabilities"], "No tools")
    for role in ("lead", "reviewer"):
        tools = {t["name"] for t in request(role, "tools/list")["tools"]}
        require({"inbox", "reply", "acknowledge"} <= tools, "Missing tools")
        require(("send" in tools) == (role == "lead"), "Wrong access")

    sent = call("lead", "send", 'to=["reviewer"]', "text=Draft?", "key=first")
    expect(sent, id=1, duplicate=False)
    [question] = call("reviewer", "inbox", "only=1")["messages"]
    expect(question, id=1, source="lead", to=["reviewer"], text="Draft?", reply_to=None)
    # A second message in the lead's inbox makes an ignored filter observable.
    note = ("send", "review", "--from", "reviewer", "--to", "lead", "--key", "note")
    local(*note, body="Other")
    args = ("message_id=1", "text=Reviewed", "key=answer", "if_unanswered=true")
    for retry in (False, True):
        expect(call("reviewer", "reply", *args), id=3, duplicate=retry)
    [answer] = call("lead", "inbox", "replies_to_key=first")["messages"]
    expect(answer, id=3, source="reviewer", to=["lead"], text="Reviewed", reply_to=1)
    ack = call("lead", "acknowledge", "message_id=3")
    expect(ack, id=3, role="lead", status="acknowledged")
    saved = call("reviewer", "status", "key=answer")
    expect(saved, id=3, reply_to=1, recipients={"lead": "acknowledged"})
    rows = local("thread", "review")["messages"]
    replies = [row for row in rows if row["reply_to"] == 1]
    require(len(rows) == 3 and replies == [answer], "Duplicate or missing reply")
    return dict(
        protocol=init["protocolVersion"],
        transport="stdio",
        inspector_runs=starts,
        question=1,
        reply=3,
        retry="deduplicated",
        acknowledged=3,
        duplicate_replies=len(replies) - 1,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inspector", nargs="?", default=shutil.which("mcp-inspector"))
    args = parser.parse_args()
    try:
        with TemporaryDirectory() as tmp:
            result = check(Path(tmp).resolve(), args.inspector)
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
    ):
        sys.exit(
            "Inspector check failed. Check Node, Inspector and requirements-mcp.txt."
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
