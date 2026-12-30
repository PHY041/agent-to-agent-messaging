"""Compare handoff or direct reply reads in disposable SQLite mailboxes."""

from argparse import ArgumentParser, Namespace
import asyncio
from contextlib import closing
from importlib.util import find_spec
import json
from math import ceil
from pathlib import Path
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from connection import server
from handoff_demo import _history
from link import (
    REPLY_INDEX,
    RESUME_INDEX,
    check_schema,
    cli,
    handle,
    require,
    resume,
    run_mailbox_command,
)
from mail_check import _same_json, call, client, isolated_mailbox


def _settled(path, history):
    # Create a pre-index room in a new disposable file.
    with closing(sqlite3.connect(path)) as db, db:
        check_schema(db, create=True)
        db.execute(
            "INSERT INTO rooms VALUES (?,?)",
            ("demo", json.dumps(["planner", "reviewer", "editor"])),
        )
    _history(path, history)


def _seed(path, history):
    _settled(path, history)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")

        def note(i, action, role, **fields):
            return handle(
                db,
                Namespace(
                    room="demo",
                    action=action,
                    role=role,
                    key=f"new-{i}",
                    text="x" * 128,
                    **fields,
                ),
            )

        for i in range(101):
            mid = note(i, "send", "planner", to=["reviewer", "editor"])["id"]
            note(i, "reply", "reviewer", id=mid)
            note(i, "send", "editor", to=["planner"])


def _read(path, cursor):
    start = perf_counter_ns()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        page = resume(db, "demo", "planner", 20, cursor)
    return page, (perf_counter_ns() - start) / 1_000_000


def _copy_with_index(source, destination, index):
    with (
        closing(sqlite3.connect(source)) as src,
        closing(sqlite3.connect(destination)) as dst,
    ):
        src.backup(dst)
        dst.execute(index)


def compare(history):
    with TemporaryDirectory() as folder:
        plain = Path(folder).resolve() / "plain.db"
        indexed = plain.with_name("indexed.db")
        _seed(plain, history)
        _copy_with_index(plain, indexed, RESUME_INDEX)

        paths = {"plain": plain, "indexed": indexed}
        result = dict(
            settled_pairs=history,
            file_bytes={k: p.stat().st_size for k, p in paths.items()},
        )
        cursor = None
        for i in range(6):
            page, _ = _read(plain, cursor)
            require(_read(indexed, cursor)[0] == page, "Index changed a page")
            expected = 20 if i < 5 else 1
            for field in ("incoming", "waiting_on", "replies"):
                require(
                    len(page[field]) == expected and page["totals"][field] == 101,
                    "Wrong page length or total",
                )
            if i in (0, 5):
                times = {k: [] for k in paths}
                for trial in range(7):
                    for key in paths if trial % 2 else reversed(paths):
                        output, elapsed = _read(paths[key], cursor)
                        require(output == page, "Unstable results")
                        times[key].append(elapsed)
                name = "first_ms" if i == 0 else "last_ms"
                result[name] = {k: round(median(v), 3) for k, v in times.items()}
            cursor = page.get("next_cursor")
            require(bool(cursor) == (i < 5), "Unexpected pagination boundary")
        return result


def compare_replies(history, batch=100):
    """Measure the extra index alone using the same queries and settled pairs."""
    require(history >= 2 and batch >= 1, "Use at least two pairs and a positive batch")
    with TemporaryDirectory() as folder:
        base = Path(folder).resolve() / "resume.db"
        indexed = base.with_name("replies.db")
        _settled(base, history)
        with closing(sqlite3.connect(base)) as db:
            db.execute(RESUME_INDEX)
        _copy_with_index(base, indexed, REPLY_INDEX)
        paths = {"resume_only": base, "with_replies": indexed}
        trials = 7
        report = dict(
            settled_pairs=history,
            pairs_per_write=batch,
            trials=trials,
            file_bytes={k: p.stat().st_size for k, p in paths.items()},
        )
        parser = cli()
        last = 2 * history - 1
        inbox = "inbox demo --as planner --replies-to"
        cases = {
            "oldest_ms": f"{inbox} 1",
            "newest_ms": f"{inbox} {last}",
            "full_page_ms": f"{inbox} 1 --limit 1",
            "details_ms": "status demo 1 --as planner --details",
            "batch_details_ms": f"statuses demo {last} 1 --as planner --details",
        }
        for label, command in cases.items():
            args = parser.parse_args(command.split())
            times = {k: [] for k in paths}
            expected = None
            for trial in range(trials):
                for key in paths if trial % 2 else reversed(paths):
                    args.db = paths[key]
                    start = perf_counter_ns()
                    output = run_mailbox_command(args)
                    times[key].append((perf_counter_ns() - start) / 1_000_000)
                    if expected is None:
                        expected = output
                    require(output == expected, f"Unstable result for {label}")
            if args.action == "inbox":
                [answer] = expected["messages"]
                require(
                    answer["id"] == args.replies_to + 1
                    and answer["reply_to"] == args.replies_to
                    and "next_after" not in expected,
                    "Unexpected reply page",
                )
            else:
                if args.action == "statuses":
                    rows, parents = expected["statuses"], args.ids
                else:
                    rows, parents = [expected], [args.id]
                require(
                    [(row["id"], row["reply_ids"]["reviewer"]) for row in rows]
                    == [(mid, [mid + 1]) for mid in parents],
                    "Unexpected direct reply IDs",
                )
            report[label] = {k: round(median(v), 3) for k, v in times.items()}

        times = {k: [] for k in paths}
        for trial in range(trials):
            for key in paths if trial % 2 else reversed(paths):
                start = perf_counter_ns()
                _history(paths[key], batch, start=history + trial * batch)
                times[key].append((perf_counter_ns() - start) / 1_000_000)
        for path in paths.values():
            with closing(sqlite3.connect(path)) as db:
                count = db.execute("SELECT count(*) FROM messages").fetchone()[0]
                require(count == 2 * (history + trials * batch), "Incomplete writes")
        report["write_ms"] = {k: round(median(v), 3) for k, v in times.items()}
        return report


async def _sent_trial(session):
    """Keep every reply receipt but fetch each addressed question only once."""
    start = perf_counter_ns()
    summary = await call(session, "status", sent_replies=True)
    middle = perf_counter_ns()
    rows = summary["replies"]
    parents = list(dict.fromkeys(row["reply_to"] for row in rows))
    page = await call(session, "inbox", only=parents)
    end = perf_counter_ns()

    expected = dict(
        room="demo",
        role="reviewer",
        replies=[
            dict(id=5, reply_to=1, recipient="planner", status="pending"),
            dict(id=4, reply_to=3, recipient="planner", status="acknowledged"),
            dict(id=2, reply_to=1, recipient="planner", status="acknowledged"),
        ],
    )
    require(_same_json(summary, expected), "Unexpected sent reply receipts")
    questions = [
        dict(
            id=i,
            source="planner",
            to=["reviewer"],
            reply_to=None,
            text=f"Approve build {label}?",
        )
        for i, label in ((1, "A"), (3, "B"))
    ]
    inbox = dict(room="demo", role="reviewer", access="read", messages=questions)
    require(_same_json(page, inbox), "Unexpected original questions")
    return (middle - start, end - middle, end - start), rows


async def _parent_trial(session):
    """Time two independent ways to reopen answers to the first question."""
    start = perf_counter_ns()
    history = await call(session, "inbox", replies_to=1)
    middle = perf_counter_ns()
    pending = await call(
        session, "inbox", replies_to_key="question-A", pending_replies=True
    )
    end = perf_counter_ns()

    fields = dict(source="reviewer", to=["planner"], reply_to=1)
    first = dict(fields, id=2, text="OK")
    update = dict(fields, id=5, text="Rechecked A.")
    page = dict(room="demo", role="planner", access="read")
    require(
        _same_json(history, dict(page, messages=[first, update])),
        "Unexpected direct reply history",
    )
    require(
        _same_json(pending, dict(page, messages=[update])),
        "Unexpected pending direct replies",
    )
    return (middle - start, end - middle), (history["messages"], pending["messages"])


async def _inbox_trial(session):
    """Start without saved IDs and follow the first page's cursor."""
    start = perf_counter_ns()
    first = await call(session, "inbox", limit=2)
    middle = perf_counter_ns()
    last = await call(session, "inbox", after=first["next_after"], limit=2)
    end = perf_counter_ns()

    page = dict(room="demo", role="planner", access="read")
    fields = dict(source="reviewer", to=["planner"])
    initial = [dict(fields, id=i, reply_to=i - 1, text="OK") for i in (2, 4)]
    update = dict(fields, id=5, reply_to=1, text="Rechecked A.")
    require(
        _same_json(first, dict(page, messages=initial, next_after=4)),
        "Unexpected first inbox page",
    )
    require(
        _same_json(last, dict(page, messages=[update])), "Unexpected final inbox page"
    )
    rows = first["messages"] + last["messages"]
    return (middle - start, end - middle, end - start), rows


async def _mcp_trial(session, operation="resume"):
    if operation == "inbox":
        return await _inbox_trial(session)
    if operation == "parent":
        return await _parent_trial(session)
    if operation == "sent":
        return await _sent_trial(session)
    by_id = operation == "status"
    options = dict(message_ids=[3, 1], details=True) if by_id else {}
    start = perf_counter_ns()
    summary = await call(session, operation, **options)
    middle = perf_counter_ns()
    if by_id:
        ids = [i for row in summary["statuses"] for i in row["reply_ids"]["reviewer"]]
    else:
        ids = [row["id"] for row in summary["replies"]]
    page = await call(session, "inbox", only=ids)
    end = perf_counter_ns()

    # Both answers say OK. Check the parent and order independently of the text.
    replies = [dict(id=i, source="reviewer", reply_to=i - 1) for i in (4, 2)]
    if by_id:
        expected = dict(
            statuses=[
                dict(
                    id=i,
                    recipients={"reviewer": "answered"},
                    reply_ids={"reviewer": [i + 1]},
                )
                for i in (3, 1)
            ]
        )
    else:
        expected = dict(
            room="demo",
            role="planner",
            incoming=[],
            waiting_on=[],
            replies=replies,
            totals=dict(incoming=0, waiting_on=0, replies=2),
        )
    require(_same_json(summary, expected), "Unexpected handoff metadata")
    messages = [dict(row, to=["planner"], text="OK") for row in replies]
    answers = dict(room="demo", role="planner", access="read", messages=messages)
    require(_same_json(page, answers), "Unexpected handoff answers")
    return (middle - start, end - middle, end - start), page["messages"]


def _milliseconds(values):
    ordered = sorted(values)
    return dict(
        median=round(median(ordered) / 1_000_000, 3),
        p95=round(ordered[ceil(0.95 * len(ordered)) - 1] / 1_000_000, 3),
    )


async def measure_mcp(operation="resume"):
    """Time a warm read-only stdio session against a disposable mailbox."""
    with TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        db = root / "demo.db"
        local = isolated_mailbox(root)
        local("create", "demo", "planner", "reviewer")
        for label in ("A", "B"):
            question = local(
                *"send demo --from planner --to reviewer --key".split(),
                f"question-{label}",
                body=f"Approve build {label}?",
            )
            mid = question["id"]
            local(
                *f"reply demo {mid} --as reviewer --key answer-{label}".split(),
                body="OK",
            )
        mixed = operation in ("parent", "inbox")
        if operation in ("status", "sent") or mixed:
            # Mix acknowledged and pending answers for parent and inbox reads.
            handled = ("2",) if mixed else ("2", "4")
            local("ack-many", "demo", *handled, "--as", "planner")
            pending = local("resume", "demo", "--as", "planner")
            expected = [4] if mixed else []
            require(
                [row["id"] for row in pending["replies"]] == expected,
                "Unexpected pending replies",
            )
        if operation == "sent" or mixed:
            # A lost result leads to a retry. A later update has its own key.
            retry = local(
                *"reply demo 1 --as reviewer --key answer-A".split(), body="OK"
            )
            require(_same_json(retry, dict(id=2, duplicate=True)), "Unexpected retry")
            local(
                *"reply demo 1 --as reviewer --key update-A".split(),
                body="Rechecked A.",
            )
        role = "reviewer" if operation == "sent" else "planner"
        before = db.read_bytes()
        warmups, trials = 4, 40
        samples = []
        async with client(root, server(db, "demo", role, "read")) as session:
            for i in range(warmups + trials):
                sample, answers = await _mcp_trial(session, operation)
                require(db.read_bytes() == before, "Handoff changed the mailbox")
                if i >= warmups:
                    samples.append(sample)
        require(len(samples) == trials, "Incomplete handoff trials")
        require(db.read_bytes() == before, "Shutdown changed the mailbox")
        fields = (f"{operation}_ms", "inbox_ms", "total_ms")
        extra = {}
        if operation == "parent":
            answers, pending = answers
            extra["pending_reply_ids"] = [row["id"] for row in pending]
            fields = ("by_id_ms", "pending_by_key_ms")
        elif operation == "inbox":
            fields = ("first_page_ms", "next_page_ms", "total_ms")
        for field, values in zip(fields, zip(*samples), strict=True):
            extra[field] = _milliseconds(values)
        return dict(
            warmups=warmups,
            completed=len(samples),
            reply_ids=[row["id"] for row in answers],
            reply_to=[row["reply_to"] for row in answers],
            unchanged=True,
            **extra,
        )


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--replies",
        action="store_true",
        help="Measure direct reply reads and the cost of indexing replies",
    )
    mode.add_argument(
        "--mcp",
        nargs="?",
        choices=("resume", "status", "sent", "parent", "inbox"),
        const="resume",
        help="Time inbox paging or recovery of pending, acknowledged, sent or direct replies with the optional MCP SDK",
    )
    args = parser.parse_args()
    if args.mcp:
        if find_spec("mcp") is None:
            parser.error(
                "Install the optional SDK with python -m pip install -r requirements-mcp.txt"
            )
        try:
            report = asyncio.run(asyncio.wait_for(measure_mcp(args.mcp), timeout=60))
        except Exception:
            parser.exit(
                1, "Could not verify the local MCP handoff. Run python link.py check.\n"
            )
        results = dict(sqlite=sqlite3.sqlite_version, mcp=report)
    elif args.replies:
        results = dict(sqlite=sqlite3.sqlite_version, replies=compare_replies(20000))
    else:
        results = dict(
            sqlite=sqlite3.sqlite_version, samples=[compare(0), compare(20000)]
        )
    print(json.dumps(results, indent=2))
