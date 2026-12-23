"""One opt-in, on-device DSH turn in a disposable mailbox. No cloud fallback."""

import asyncio
import json
from pathlib import Path
import secrets
import shutil
import subprocess

from connection import acp_server, server
from dsh_probe import acp_process, blank_session, bundle_cli
from link import require
from mail_check import isolated_env, isolated_mailbox


SOURCE = Path(__file__).resolve().parent
MODEL = {"provider": "local-fixture", "model": "mail-test"}
TASK = "Task: Read your mail and return its receipt code."


def selected_local_model(session):
    """Require both the selected model and the entire available model list."""
    expected = json.dumps([MODEL["provider"], MODEL["model"]], separators=(",", ":"))
    try:
        options = session["configOptions"]
        if not isinstance(options, list):
            return False
        (model,) = [option for option in options if option["id"] == "model"]
        (group,) = model["options"]
        (choice,) = group["options"]
        return (
            model["currentValue"] == expected
            and group["group"] == MODEL["provider"]
            and choice["value"] == expected
        )
    except (ValueError, KeyError, TypeError):
        return False


def verify_receipt(root, mid, answer):
    local = isolated_mailbox(root)
    messages = local("inbox", "demo", "--as", "sender")["messages"]
    require(len(messages) == 1, "Expected exactly one delivered reply")
    rid = messages[0]["id"]
    require(
        messages[0]
        == dict(id=rid, source="reader", to=["sender"], text=answer, reply_to=mid),
        "Sender received an unexpected reply",
    )
    state = local("status", "demo", str(mid), "--details")
    require(
        state
        == dict(id=mid, recipients={"reader": "answered"}, reply_ids={"reader": [rid]}),
        "Delivery and sender inbox disagree",
    )
    return rid


def prepare_model(root, env):
    """Build the local provider in a fresh directory with no shared model settings."""
    swift = Path("/usr/bin/swiftc")
    require(swift.is_file(), "Install the macOS Swift command line tools first")
    try:
        subprocess.run(
            [
                str(swift),
                "-parse-as-library",
                "-target",
                "arm64-apple-macos26.0",
                "-module-cache-path",
                str(root / "modules"),
                str(SOURCE / "dsh_model.swift"),
                "-o",
                str(root / "model"),
            ],
            check=True,
            env=env,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
        )
    except subprocess.SubprocessError as exc:
        raise ValueError(
            "Could not compile the on-device model helper with the macOS 26 SDK"
        ) from exc
    shutil.copyfile(SOURCE / "dsh_local.mjs", root / "local.mjs")
    overlay = root / "model.yml"
    entries = [
        {"id": "llm-deepseek", "disabled": True},
        {"id": "llm-deepseek-account", "disabled": True},
        {"id": "llm-pi-ai", "disabled": True},
        {"id": "agent-default-model", "config": MODEL},
        {"id": "acp", "config": MODEL},
        {"insert": [{"id": "mail-fixture", "name": "./local.mjs"}]},
    ]
    overlay.write_text(json.dumps(entries), encoding="utf8")
    return overlay


async def prompt(proc, session, mid, answer):
    # No free-form prompts. Neither the code nor the target ID enters the task.
    require(selected_local_model(session), "Expected the on-device model only")
    sid = session["sessionId"]
    payload = dict(
        jsonrpc="2.0",
        id=5,
        method="session/prompt",
        params=dict(sessionId=sid, prompt=[dict(type="text", text=TASK)]),
    )
    proc.stdin.write((json.dumps(payload) + "\n").encode())
    await proc.stdin.drain()

    calls = [("inbox", {}), ("reply", dict(message_id=mid, text=answer, key="receipt"))]
    completed = 0
    active = None
    rid = None
    while True:
        line = await proc.stdout.readline()
        if not line:
            raise EOFError
        frame = json.loads(line)
        if "method" not in frame and frame.get("id") == 5:
            require(
                frame.get("result", {}).get("stopReason") == "end_turn",
                "Local turn failed. Check on-device model availability and DSH compatibility.",
            )
            require(completed == 2, "DSH did not complete both mailbox calls")
            return rid
        require("id" not in frame, "Unexpected ACP request. No permission granted.")
        if frame.get("method") != "session/update":
            continue
        require(frame["params"]["sessionId"] == sid, "Wrong ACP session")
        update = frame["params"]["update"]
        kind = update["sessionUpdate"]
        if kind == "tool_call":
            require(
                active is None and completed < len(calls), "Unexpected extra tool call"
            )
            tool, args = calls[completed]
            require(
                update["title"] == "mcp__agent_mail__" + tool
                and update["rawInput"] == args,
                "Unexpected tool or arguments",
            )
            active = update["toolCallId"]
        elif kind == "tool_call_update":
            require(active and active == update["toolCallId"], "Mismatched tool result")
            require(update.get("status") != "failed", "DSH tool call failed")
            if update.get("status") == "completed":
                (part,) = update["content"]
                result = json.loads(part["content"]["text"])
                if completed == 0:
                    note = dict(
                        id=mid,
                        source="sender",
                        to=["reader"],
                        text="Receipt code: " + answer,
                        reply_to=None,
                    )
                    require(
                        result
                        == dict(
                            room="demo",
                            role="reader",
                            access="reply-only",
                            messages=[note],
                        ),
                        "Unexpected DSH inbox contents",
                    )
                else:
                    rid = result["id"]
                    require(
                        type(rid) is int and rid > mid and result["duplicate"] is False,
                        "Expected a fresh DSH reply",
                    )
                active = None
                completed += 1


async def turn(command, root, env, config, mid, answer):
    workspace = root / "empty"
    workspace.mkdir()
    async with acp_process(command, root, env) as proc:
        async with blank_session(proc, workspace, [acp_server(config)]) as session:
            return await prompt(proc, session, mid, answer)


def exchange(root):
    cli = bundle_cli()
    env = dict(isolated_env(root), DSH_PERMISSION_MODE="read-only")
    overlay = prepare_model(root, env)
    local = isolated_mailbox(root)
    local("create", "demo", "sender", "reader", "other")
    # Vary the ID and keep unrelated mail out of the reader's inbox.
    for i in range(1 + secrets.randbelow(4)):
        local(
            "send",
            "demo",
            "--from",
            "sender",
            "--to",
            "other",
            "--key",
            str(i),
            body="Unrelated",
        )
    answer = secrets.choice(("ELM", "OAK", "ASH", "FIR")) + str(
        100 + secrets.randbelow(900)
    )
    mid = local(
        "send",
        "demo",
        "--from",
        "sender",
        "--to",
        "reader",
        "--key",
        "question",
        body="Receipt code: " + answer,
    )["id"]
    config = server(root / "demo.db", "demo", "reader", "reply-only")
    command = [str(cli), "--profile", "acp", "--patch", str(overlay)]
    try:
        reported = asyncio.run(
            asyncio.wait_for(turn(command, root, env, config, mid, answer), 100)
        )
    except asyncio.TimeoutError as exc:
        raise ValueError("Local DSH exchange timed out") from exc
    rid = verify_receipt(root, mid, answer)
    require(rid == reported, "DSH reply ID and persisted delivery disagree")
    return dict(
        mode="exchange",
        inference="apple-on-device",
        called_tools=["inbox", "reply"],
        session_closed=True,
        inbox="verified",
        reply="verified",
        message_id=mid,
        reply_id=rid,
        reply_to=mid,
        code_matched=True,
        replies=1,
        status="answered",
    )
