"""Restart a synthetic Pipyard host before importing either answer."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from link import require
from mail_check import isolated_env, isolated_mailbox
from pipyard_mail import pin_exchange, resume_exchange


def _prepare(root, route):
    """Stand in for a host with private task records and enabled history."""
    generation = uuid4().hex
    worker = str(uuid4())
    pins = {}
    tickets = []
    for operation in ("first", "second"):
        ticket = dict(
            id=worker,
            provider="worker",
            receipt=uuid4().hex,
            key=uuid4().hex,
            text="Check the boundary at 45",
        )
        pins[operation] = pin_exchange(*route, ticket, generation=generation)
        tickets.append(ticket)

    # Only synthetic, immutable fixtures live here. Save pins before any reply.
    with (root / "tasks.json").open("x", encoding="utf8") as stream:
        json.dump(pins, stream)
    rows = {
        t["key"]: dict(t, status="answered", reply="45 is valid. Use >=.")
        for t in reversed(tickets)
    }
    with (root / "history.json").open("x", encoding="utf8") as stream:
        json.dump(dict(generation=generation, rows=rows), stream)


def _restore(root, route):
    pins = json.loads((root / "tasks.json").read_text(encoding="utf8"))
    history = json.loads((root / "history.json").read_text(encoding="utf8"))
    pairs = []
    for operation in ("first", "second"):
        pin = pins[operation]
        saved = history["rows"][pin["key"]]
        pairs.append(
            resume_exchange(*route, pin, saved, generation=history["generation"])
        )
    return pairs


def _step(action):
    root = Path.cwd()
    route = (root / "demo.db", "review", "lead", "reviewer")
    if action == "prepare":
        _prepare(root, route)
    else:
        require(action == "restore", "Unknown demo step")
        print(json.dumps(_restore(root, route)))


def _host(root, action):
    # Only the checkout location and a fixed step cross the process boundary.
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-S",
        "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from pipyard_handoff import _step; _step(sys.argv[2])",
        str(Path(__file__).resolve().parent),
        action,
    ]
    child = subprocess.run(
        cmd,
        cwd=root,
        env=isolated_env(root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
        check=True,
    )
    if action == "prepare":
        require(not child.stdout, "Unexpected host output")
        return
    return json.loads(child.stdout)


def run_handoff():
    """Keep a disposable mailbox alive across independent host and CLI calls."""
    with TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        mail = isolated_mailbox(root)
        mail("create", "review", "lead", "reviewer")
        _host(root, "prepare")
        before = mail("thread", "review")["messages"]
        require(not before, "Expected an empty mailbox after the host exited")

        pairs = _host(root, "restore")
        first, second = pairs
        q1, q2 = first["question_id"], second["question_id"]
        r1, r2 = first["reply_id"], second["reply_id"]
        require(
            q1 < r1 < q2 < r2 and not any(p["duplicate"] for p in pairs),
            "Expected two new reviews",
        )
        inbox = ("inbox", "review", "--as", "lead")
        [note] = mail(
            *inbox,
            "--replies-to",
            str(q1),
            "--replies-from",
            "reviewer",
            "--pending-replies",
        )["messages"]
        require(note["id"] == r1 and note["reply_to"] == q1, "Wrong original")
        ack = mail("ack", "review", str(note["id"]), "--as", "lead")
        require(ack == dict(id=r1, role="lead", status="acknowledged"), "Wrong receipt")

        replayed = _host(root, "restore")
        require(replayed == [dict(p, duplicate=True) for p in pairs], "IDs changed")
        page = mail(*inbox, "--ids", str(r1), str(r2), "--pending-replies")
        [pending] = page["messages"]
        states = mail("status", "review", str(r1))["recipients"]
        count = len(mail("thread", "review")["messages"])
        require(
            page["handled_ids"] == [r1]
            and states == {"lead": "acknowledged"}
            and pending["id"] == r2
            and pending["reply_to"] == q2
            and pending["source"] == "reviewer"
            and count == 4,
            "Unexpected replay state",
        )
        return dict(
            before_import=len(before),
            imported=pairs,
            acknowledged=ack["id"],
            replayed=replayed,
            pending_reply_ids=[pending["id"]],
            message_count=count,
        )
