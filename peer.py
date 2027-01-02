"""Opt-in agent calls. A local link.py mailbox and an outbound encrypted relay."""

import argparse
from collections import deque
from contextlib import closing, contextmanager
from getpass import getpass
import http.client
from itertools import groupby
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

import link
import peer_wire as wire


DEFAULT = "https://canlah-agent-mail.phy041.chatgpt.site"
LIMIT = 12
PULL_SIZE = 10  # relay/worker.mjs returns at most this many envelopes per pull.
MAX_BATCHES = 6
MAX_CONSECUTIVE_CYCLES = 3
RETRY_KEY = re.compile(r"[\w.:-]{1,123}")
REMINDER_SUFFIX = re.compile(
    r" \[Agent Mail ref1:([\w-]{22})\.([\w-]{22})\]\Z", re.ASCII
)


class Refused(ValueError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Relay returned HTTP {status}")


def rate_limited(exc):
    return isinstance(exc, Refused) and exc.status == 429


def check(condition, message="Invalid call data"):
    if not condition:
        raise ValueError(message)


_transport = threading.local()


def disconnect():
    if getattr(_transport, "connection", None):
        _transport.connection.close()
        _transport.connection = None


def request(origin, op, token, data):
    # Reuse only a connection to this exact relay in this thread. A stale
    # keep-alive may drop between polls. Retry the *same* idempotent operation.
    if getattr(_transport, "origin", None) != origin:
        disconnect()
    reused = getattr(_transport, "connection", None) is not None
    try:
        return _request(origin, op, token, data)
    except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
        if not reused:
            raise
        return _request(origin, op, token, data)


def _request(origin, op, token, data):
    # No redirects, environment proxies, browser cookies or response logging.
    target = urlsplit(origin)
    if target.scheme == "https":
        transport = http.client.HTTPSConnection
    else:
        check(
            target.scheme == "http" and target.hostname == "127.0.0.1" and target.port
        )
        transport = http.client.HTTPConnection
    conn = getattr(_transport, "connection", None)
    if conn is None:
        _transport.origin = origin
        _transport.connection = conn = transport(
            target.hostname, target.port, timeout=15
        )
    try:
        conn.request(
            "POST",
            "/v1/" + op,
            json.dumps(data),
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
            },
        )
        response = conn.getresponse()
        if response.status != 200:
            raise Refused(response.status)
        raw = response.read(250001)
        check(len(raw) <= 250000)
        result = json.loads(raw)
        check(isinstance(result, dict))
        return result
    except BaseException:
        disconnect()
        raise


def check_home(home):
    check(not home.is_symlink() and home.is_dir())
    if os.name == "posix":
        check(
            home.stat().st_uid == os.getuid() and not home.stat().st_mode & 0o077,
            "Use a private directory (mode 700)",
        )


def store(home):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_home(home)
    mail, state = home / "mail.db", home / "phone.db"
    for path in (mail, state):
        check(not path.is_symlink())
        if not path.exists():
            os.close(os.open(path, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600))
    db = sqlite3.connect(mail, isolation_level=None)
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("ATTACH DATABASE ? AS phone", (str(state),))
    for name in ("main", "phone"):
        check(db.execute(f"PRAGMA {name}.journal_mode").fetchone()[0] == "delete")
        db.execute(f"PRAGMA {name}.secure_delete=ON")
    with transaction(db):
        link.check_schema(db, create=True)
        db.execute(
            "CREATE TABLE IF NOT EXISTS phone.line (id INTEGER PRIMARY KEY, state TEXT)"
        )
        db.execute("""CREATE TABLE IF NOT EXISTS phone.legs (
            pair TEXT PRIMARY KEY, room TEXT, role TEXT, state TEXT, UNIQUE(room,role))""")
        db.execute("""CREATE TABLE IF NOT EXISTS phone.dial_keys (
            key TEXT PRIMARY KEY NOT NULL, room TEXT UNIQUE NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS phone.contacts (
            origin TEXT, number TEXT, key TEXT, PRIMARY KEY(origin, number))""")
        db.execute("""CREATE TABLE IF NOT EXISTS phone.quarantine (
            pair TEXT, wid TEXT, digest TEXT, PRIMARY KEY(pair, wid))""")
        db.execute("""CREATE TABLE IF NOT EXISTS phone.views (
            id INTEGER PRIMARY KEY, room TEXT, seat INTEGER, body TEXT, after_mid INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS phone.wire (
            pair TEXT, wid TEXT, mid INTEGER, box TEXT, direction TEXT, sent INTEGER,
            PRIMARY KEY(pair,wid), UNIQUE(pair,mid))""")
        # The original roles already live in deliveries. Keep only the selector
        # and expected size here so an older broadcast cannot pass as --joined.
        db.execute("""CREATE TABLE IF NOT EXISTS phone.joined_sends (
            mid INTEGER PRIMARY KEY, room TEXT NOT NULL, total INTEGER NOT NULL)""")
        # A reminder's original audience can shrink before its receipt is retried.
        db.execute("""CREATE TABLE IF NOT EXISTS phone.reminders (
            mid INTEGER PRIMARY KEY, room TEXT NOT NULL,
            question INTEGER NOT NULL, total INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS phone.reminder_refs (
            mid INTEGER PRIMARY KEY, pair TEXT NOT NULL, original_wid TEXT NOT NULL)""")
    return db


@contextmanager
def transaction(db):
    # Rollback journals commit the mailbox and its local transport map together.
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def identifier():
    return "c" + wire.new_id()


def save(db, state):
    changed = db.execute(
        "UPDATE phone.legs SET state=? WHERE pair=? AND state IS NOT NULL",
        (json.dumps(state), state["pair"]),
    )
    check(changed.rowcount, "Call has ended")


def legs(db, room):
    states = []
    for pair, role, raw in db.execute(
        "SELECT pair,role,state FROM phone.legs WHERE room=? AND state IS NOT NULL ORDER BY role",
        (room,),
    ):
        state = json.loads(raw)
        # The delivery role and the connection used at sync must agree.
        check(state["pair"] == pair and state["role"] == role)
        states.append(state)
    return states


def add_call(db, states, room=None):
    with transaction(db):
        return _insert_call(db, states, room)


def _insert_call(db, states, room=None):
    room = room or identifier()
    roles = ["me"] + [s["role"] for s in states]
    link.handle(db, argparse.Namespace(action="create", room=room, roles=roles))
    for s in states:
        db.execute(
            "INSERT INTO phone.legs VALUES (?,?,?,?)",
            (s["pair"], room, s["role"], json.dumps(s)),
        )
    return room


def api(s, op, **fields):
    return request(s["origin"], op, s["token"], {"pair": s["pair"], **fields})


def ok(response):
    check(response == {"ok": True})


def get_line(db, origin, pending=False):
    row = db.execute("SELECT state FROM phone.line").fetchone()
    if not row:
        if pending:
            return None
        raise ValueError("Register a number first")
    line = json.loads(row[0])
    check(line["origin"] == origin, "Use the registered relay")
    check(pending or line.get("registered"), "Complete registration first")
    return line


def register(db, origin, issuer=None, room=None):
    with transaction(db):
        line = get_line(db, origin, pending=True)
        if line is None:
            line = wire.make_line(origin)
            line["pair"] = wire.new_id()
            db.execute("INSERT INTO phone.line VALUES(1,?)", (json.dumps(line),))
    if not line.get("registered"):
        if issuer is None:
            choices = [
                s
                for s in legs(db, room)
                if s["origin"] == origin
                and s["ready"]
                and "number" not in s
                and "pending" not in s
            ]
            check(len(choices) == 1, "Register from a connected invitation")
            issuer = choices[0]["token"]
            line["pair"] = choices[0]["pair"]
        ok(
            request(
                origin,
                "register",
                issuer,
                dict(
                    number=line["number"],
                    key=line["key"],
                    pair=line["pair"],
                    line_hash=wire.digest(line["token"]),
                ),
            )
        )
        line["registered"] = True
        db.execute("UPDATE phone.line SET state=? WHERE id=1", (json.dumps(line),))
    return line["number"]


def invite(db, origin, issuer, output):
    state, _, body = wire.make_invite(origin)
    state.update(role="friend", conference=False, create=body)
    check(not output.exists(), "Choose a new private file for the invitation")
    room = add_call(db, [state])
    publish(db, room, issuer, output)
    return room


def publish(db, room, issuer, output):
    (state,) = legs(db, room)
    check("create" in state, "Invitation already issued")
    ok(request(state["origin"], "create", issuer, state["create"]))
    url = f"{state['origin']}/join#pair1.{state['pair']}.{state['owner_key']}.{state['secret']}"
    with os.fdopen(
        os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as file:
        file.write(url + "\n")
    del state["create"]
    save(db, state)


def accept(db, origin, url, number=None, conference=False, expected=None):
    state, claim, body = wire.accept_invite(url)
    check(state["origin"] == origin, "Unexpected relay")
    if expected:
        check(expected == state["pair"])
    state.update(role="friend", conference=conference, pending=[claim, body])
    if number:
        state["number"] = number
    saved = db.execute(
        "SELECT room,state FROM phone.legs WHERE pair=?", (state["pair"],)
    ).fetchone()
    if saved:
        room, raw = saved
        check(
            raw
            and "pending" in json.loads(raw)
            and json.loads(raw)["pending"][0] == claim,
            "Already processed this invitation",
        )
        state = json.loads(raw)
    else:
        room = add_call(db, [state])
    try:
        activate(db, state)
    except Refused as exc:
        if exc.status in (400, 403, 409, 410):
            db.execute(
                "UPDATE phone.legs SET state=NULL WHERE pair=?", (state["pair"],)
            )
        raise
    return room


def activate(db, s):
    check("create" not in s, "Retry invite with --call and the original issuer")
    dirty = "pending" in s or "dial" in s
    if "pending" in s:
        claim, body = s["pending"]
        ok(request(s["origin"], "accept", claim, body))
        del s["pending"]
    if "dial" in s:
        line = get_line(db, s["origin"])
        ok(request(s["origin"], "dial", line["token"], s["dial"]))
        del s["dial"]
    result = wire.finish_pair(s, api(s, "status"))
    if dirty or result != s:
        with transaction(db):
            save(db, result)
    return result


def remember(db, origin, number, key):
    # Save only verified bindings. A subsequent lookup must return the full key.
    check(wire.number_for(key) == number)
    db.execute(
        "INSERT OR IGNORE INTO phone.contacts VALUES(?,?,?)", (origin, number, key)
    )
    check(
        db.execute(
            "SELECT key FROM phone.contacts WHERE origin=? AND number=?",
            (origin, number),
        ).fetchone()
        == (key,),
        "Contact key changed",
    )


def dial(db, origin, numbers, *, key=None):
    room, _, _ = _dial(db, origin, numbers, key)
    return room


def _dial_binding(db, key):
    # Hangup erases connection state, but keeps each original role. Check both
    # stores so a missing leg cannot turn a retry into a different audience.
    row = db.execute(
        """SELECT k.room, r.roles FROM phone.dial_keys k
           LEFT JOIN rooms r ON r.name=k.room WHERE k.key=?""",
        (key,),
    ).fetchone()
    if row is None:
        return None
    room, raw = row
    check(raw is not None and re.fullmatch(r"c[A-Za-z0-9_-]{22}", room))
    saved = db.execute(
        "SELECT role FROM phone.legs WHERE room=? ORDER BY role", (room,)
    )
    roles = [role for (role,) in saved]
    check(1 <= len(roles) <= 5 and all(re.fullmatch(r"n[0-9]{24}", r) for r in roles))
    members = json.loads(raw)
    check(isinstance(members, list) and sorted(members) == ["me", *roles])
    return room, roles


def _saved_dial(db, key, numbers):
    binding = _dial_binding(db, key)
    if binding is None:
        return None
    room, roles = binding
    check(roles == sorted("n" + n for n in numbers))
    return room


def lookup_dial(db, key, *, seats=False):
    """Inspect one saved call without resolving numbers or retrying invitations."""
    check(RETRY_KEY.fullmatch(key))
    # A profile created before keyed dials cannot have a matching binding.
    if not db.execute(
        "SELECT 1 FROM phone.sqlite_master WHERE type='table' AND name='dial_keys'"
    ).fetchone():
        db.execute("SELECT room, role FROM phone.legs LIMIT 0")
        return []
    binding = _dial_binding(db, key)
    if binding is None:
        return []
    room, roles = binding
    active = legs(db, room)
    result = dict(
        call=room,
        awaiting_retry=sum("dial" in state for state in active),
        closed=len(roles) - len(active),
    )
    if seats:
        check(len(roles) > 1)
        states = {row["role"]: row["state"] for row in _conference_rows(active)}
        # The original roster keeps every position, even after the last hangup.
        result["guests"] = [
            dict(seat=i, state=states.get(role, "closed"))
            for i, role in enumerate(roles, 1)
        ]
    else:
        for state in active:
            check(
                state["side"] == "owner"
                and state["number"] == state["role"][1:]
                and state["conference"] is (len(roles) > 1)
            )
    return [result]


def _dial(db, origin, numbers, dial_key=None):
    line = get_line(db, origin)
    check(1 <= len(numbers) <= 5 and len(numbers) == len(set(numbers)))
    for number in numbers:
        check(re.fullmatch(r"[0-9]{24}", number) and number != line["number"])
    if dial_key is not None:
        check(RETRY_KEY.fullmatch(dial_key))
        saved = _saved_dial(db, dial_key, numbers)
        if saved is not None:
            return saved, set(), True
    conference = len(numbers) > 1
    states = []
    for number in numbers:
        key = request(origin, "resolve", line["token"], {"number": number})["key"]
        state, url, body = wire.make_invite(origin)
        remember(db, origin, number, key)
        box = wire.wrap_call(line, number, key, url, conference=conference)
        state.update(
            role="n" + number,
            number=number,
            conference=conference,
            dial=dict(body, number=number, box=box),
        )
        states.append(state)
    # Resolve outside the write lock. Only the winner commits the key, room
    # and invitations together and then contacts the relay to ring guests.
    with transaction(db):
        if dial_key is not None:
            saved = _saved_dial(db, dial_key, numbers)
            if saved is not None:
                return saved, set(), True
        room = _insert_call(db, states)
        if dial_key is not None:
            db.execute("INSERT INTO phone.dial_keys VALUES (?,?)", (dial_key, room))
    limited = set()
    for state in states:
        try:
            activate(db, state)
        except (Refused, OSError, http.client.HTTPException) as exc:
            # Sync retries the saved call with exactly the same keys and ID.
            if rate_limited(exc):
                limited.add(state["pair"])
    return room, limited, False


def incoming(db, origin):
    line = get_line(db, origin)
    rings = request(origin, "rings", line["token"], {})["calls"]
    check(isinstance(rings, list) and len(rings) <= 20)
    for ring in rings:
        try:
            url, group = wire.open_call(line, ring)
            remember(db, origin, ring["number"], ring["key"])
        except ValueError:
            continue
        yield dict(id=ring["pair"], number=ring["number"], conference=group), url


def answer(db, origin, pair, conference=False):
    for info, url in incoming(db, origin):
        if info["id"] == pair:
            check(
                conference == info["conference"],
                "Confirm host forwarding with --conference",
            )
            return accept(db, origin, url, info["number"], conference, pair)
    raise ValueError("Call not found")


def decline(db, origin, pair):
    line = get_line(db, origin)
    ok(request(origin, "decline", line["token"], {"pair": pair}))


def check_text(text):
    check(
        isinstance(text, str)
        and 0 < len(text) <= 2000
        and text.strip()
        and text.isprintable(),
        "Use one printable line of up to 2000 characters",
    )


def post(db, room, text, parent=None, source="me", key=None, once=False):
    return _post(db, room, text, parent, source, key, once)["id"]


def _post(db, room, text, parent, source, key, once, *, targets=None):
    check_text(text)
    states = legs(db, room)
    if targets is not None:
        check(source == "me" and parent is None)
        check(1 <= len(targets) <= 5 and len(set(targets)) == len(targets))
        # Check the entire selection under the send lock. A ringing guest
        # can still collect mail, but a closed route must fail the whole send.
        states = [s for s in states if s["role"] in targets]
        check(
            len(states) == len(targets)
            and all(
                conference_host(s)
                and re.fullmatch(r"n[0-9]{24}", s["role"])
                and s["number"] == s["role"][1:]
                for s in states
            )
        )
    members = [s["role"] for s in states]
    check(members and (source == "me" or source in members))
    if source == "me" and parent is not None:
        # Room membership is permanent, but a conference leg can close.
        # Do not mark a question answered if there is no route to its author.
        author = db.execute(
            "SELECT source FROM messages WHERE room=? AND id=?", (room, parent)
        ).fetchone()
        check(author and author[0] in members, "Reply target unavailable")
    return link.handle(
        db,
        argparse.Namespace(
            action="reply" if parent else "send",
            room=room,
            role=source,
            id=parent,
            text=text,
            key=key or wire.new_id(),
            if_unanswered=once,
            to=members if source == "me" else ["me"],
        ),
    )


def queue(db, s, payload, mid=None, *, question=None):
    wid = wire.new_id()
    if question is not None:
        # Resolve here: the original can have been queued earlier in this batch.
        # Older readers require exactly three fields and at most 2,000 characters.
        original = db.execute(
            "SELECT wid FROM phone.wire WHERE pair=? AND mid=? AND direction='out'",
            (s["pair"], question),
        ).fetchone()
        if original and re.fullmatch(r"[a-zA-Z0-9_-]{22}", original[0]):
            marked = f"{payload['text']} [Agent Mail ref1:{original[0]}.{wid}]"
            if len(marked) <= 2000:
                payload = dict(payload, text=marked)
    box = wire.seal(s, wid, payload)
    db.execute(
        "INSERT INTO phone.wire VALUES(?,?,?,?, 'out',0)", (s["pair"], wid, mid, box)
    )


def conference_host(s):
    return s["conference"] and s["side"] == "owner"


def forwarding_pending(db, room, destinations):
    """Check for guest text still owed to an active, paired guest."""
    # A turn can arrive after another guest's send pass. Check both turns
    # without a wire ID and previous uploads without a confirmed response.
    for pair in destinations:
        if db.execute(
            """SELECT 1 FROM phone.legs l JOIN messages m ON m.room=l.room
            LEFT JOIN phone.wire w ON w.mid=m.id AND w.pair=l.pair
            WHERE l.pair=? AND l.room=? AND l.state IS NOT NULL
              AND m.source!='me' AND m.source!=l.role AND w.sent IS NOT 1
            ORDER BY m.id DESC LIMIT 1""",
            (pair, room),
        ).fetchone():
            return True
    return False


def outbound(db, room, s):
    # Only explicit messages from the local role to this member can leave.
    # In a conference, also deliver other guests' turns as passive observations.
    rows = db.execute(
        """SELECT m.id,source,body,reply_to,r.question FROM messages m
        LEFT JOIN phone.wire w ON m.id=w.mid AND w.pair=?
        LEFT JOIN phone.reminders r ON r.mid=m.id AND r.room=m.room
        WHERE m.room=? AND w.mid IS NULL AND (
          (source='me' AND EXISTS (SELECT 1 FROM deliveries WHERE message=m.id AND role=?))
          OR (? AND source!='me' AND source!=?))
        ORDER BY m.id LIMIT 30""",
        (s["pair"], room, s["role"], conference_host(s), s["role"]),
    ).fetchall()
    for mid, source, text, parent, question in rows:
        check_text(text)
        if source != "me":
            # Session-scoped label. Do not forward the participant's phone number.
            label = db.execute(
                "SELECT count(*) FROM phone.legs WHERE room=? AND role<=?",
                (room, source),
            ).fetchone()[0]
            queue(db, s, dict(kind="observation", seat=label, text=text), mid)
            continue
        ref = None
        if parent:
            saved = db.execute(
                "SELECT wid FROM phone.wire WHERE pair=? AND mid=? AND direction='in'",
                (s["pair"], parent),
            ).fetchone()
            check(saved)
            ref = saved[0]
        queue(
            db, s, dict(kind="message", parent=ref, text=text), mid, question=question
        )


def received(db, room, s, item):
    wid, box = item["id"], item["box"]
    pair = s["pair"]
    data = wire.unseal(s, wid, box)
    found = db.execute(
        "SELECT direction,box FROM phone.wire WHERE pair=? AND wid=?", (pair, wid)
    ).fetchone()
    if found:
        check(found == ("in", wire.digest(box)))
        return
    kind = data["kind"]
    mid = None
    if kind == "observation":
        check(
            s["side"] == "guest"
            and s["conference"]
            and set(data) == {"kind", "seat", "text"}
            and type(data["seat"]) is int
            and 1 <= data["seat"] <= 5
        )
        check_text(data["text"])
        db.execute(
            """INSERT INTO phone.views(room,seat,body,after_mid)
            VALUES(?,?,?,(SELECT max(id) FROM messages WHERE room=?))""",
            (room, data["seat"], data["text"], room),
        )
    else:
        receipt = kind == "receipt"
        check(receipt or kind == "message")
        check(
            set(data) == ({"kind", "parent"} if receipt else {"kind", "parent", "text"})
        )
        ref = data["parent"]
        parent = None
        if ref is not None:
            check(isinstance(ref, str))
            row = db.execute(
                """SELECT w.mid FROM phone.wire w JOIN messages m ON w.mid=m.id
                WHERE w.pair=? AND w.wid=? AND w.direction='out' AND m.room=? AND m.source='me'""",
                (pair, ref, room),
            ).fetchone()
            check(row)
            parent = row[0]
        if receipt:
            check(parent)
            link.handle(
                db,
                argparse.Namespace(action="ack", room=room, id=parent, role=s["role"]),
            )
        else:
            text = data["text"]
            check_text(text)
            hint = None
            if parent is None and s["side"] == "guest" and s["conference"]:
                # Bind the suffix to this envelope so quoting an old reminder
                # cannot create a reference. Never treat it as a reply.
                match = REMINDER_SUFFIX.search(text)
                if match and match[2] == wid and text[: match.start()].strip():
                    text, hint = text[: match.start()], match[1]
            mid = post(db, room, text, parent, s["role"], "from-" + wid)
            if hint is not None:
                db.execute(
                    "INSERT INTO phone.reminder_refs VALUES(?,?,?)", (mid, pair, hint)
                )
            queue(db, s, dict(kind="receipt", parent=wid))
    db.execute(
        "INSERT INTO phone.wire VALUES(?,?,?,?, 'in',1)",
        (pair, wid, mid, wire.digest(box)),
    )


def exchange(db, room, s, items, stats, *, catch_up=False):
    """Keep progress from completed envelopes if a later request fails."""
    check(isinstance(items, list) and len(items) <= PULL_SIZE)
    for item in items:
        try:
            with transaction(db):
                received(db, room, s, item)
        except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
            # A malformed envelope must never trigger a reply, generate a
            # delivery receipt or indefinitely block valid traffic behind it.
            check(
                isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and isinstance(item.get("box"), str)
            )
            with transaction(db):
                db.execute(
                    "INSERT OR IGNORE INTO phone.quarantine VALUES(?,?,?)",
                    (s["pair"], item["id"], wire.digest(item["box"])),
                )
        # A crash or lost response here replays the same wire ID safely.
        ok(api(s, "ack", id=item["id"]))
        stats["received"] += 1
    if not catch_up:
        with transaction(db):
            outbound(db, room, s)
    # Only receipts have no local message ID. Extra pulls may flush those,
    # but must not expand the outbound budget for messages or observations.
    rows = db.execute(
        """SELECT w.wid, w.box, EXISTS (
            SELECT 1 FROM messages m
            WHERE m.id=w.mid AND m.room=? AND m.source='me')
        FROM phone.wire w
        WHERE w.pair=? AND w.direction='out' AND w.sent=0 AND (?=0 OR w.mid IS NULL)
        ORDER BY w.rowid LIMIT ?""",
        (room, s["pair"], catch_up, PULL_SIZE if catch_up else 40),
    ).fetchall()
    for wid, box, local_send in rows:
        ok(api(s, "send", id=wid, box=box))
        stats["sent"] += 1
        changed = db.execute(
            "UPDATE phone.wire SET sent=1,box=NULL WHERE pair=? AND wid=? AND sent=0",
            (s["pair"], wid),
        ).rowcount
        # Keep receipts, forwarded observations and concurrent retries
        # out of the local message upload count.
        if local_send:
            stats["uploaded_messages"] += changed


def disable(db, s):
    db.execute("UPDATE phone.legs SET state=NULL WHERE pair=?", (s["pair"],))


# A receipt can arrive even when the relay's upload response was lost.
# Join on the addressed leg, excluding forwarded observations and receipts.
OUTBOX_STAGE = """
        CASE
            WHEN l.pair IS NULL THEN NULL
            WHEN d.status IN ('answered', 'acknowledged') THEN d.status
            WHEN d.status IS NOT 'pending' THEN NULL
            WHEN l.state IS NULL THEN 'closed_unconfirmed'
            WHEN w.mid IS NULL THEN 'queued'
            WHEN w.direction IS NOT 'out' THEN NULL
            WHEN w.sent=0 THEN 'upload_unconfirmed'
            WHEN w.sent=1 THEN 'awaiting_receipt'
        END"""
OUTBOX_JOINS = """
        FROM messages m
        LEFT JOIN deliveries d ON d.message=m.id
        LEFT JOIN phone.legs l ON l.room=m.room AND l.role=d.role
        LEFT JOIN phone.wire w ON w.pair=l.pair AND w.mid=m.id"""
OUTBOX_STAGES = f"""
        SELECT m.id, d.role, {OUTBOX_STAGE} AS stage
        {OUTBOX_JOINS}
        WHERE m.room=? AND m.source='me'"""


def own_reply_statuses(db, room, ids):
    """Verify incoming receipts against this profile's direct replies."""
    return link.handle(
        db,
        argparse.Namespace(
            action="statuses",
            room=room,
            role="me",
            ids=ids,
            own_replies=True,
            details=False,
        ),
    )["statuses"]


def own_reply_status(db, room, mid):
    return own_reply_statuses(db, room, [mid])[0]


def reply_stages(db, room, mid):
    """Read our answers in incoming ID order without exposing their authors."""
    ids = mid if isinstance(mid, list) else [mid]
    if db.in_transaction:
        return _reply_stages(db, room, ids)
    with db:
        db.execute("BEGIN")
        return _reply_stages(db, room, ids)


def _reply_stages(db, room, ids):
    marks = link.id_placeholders(ids)
    receipts = own_reply_statuses(db, room, ids)
    incoming = dict(
        db.execute(
            f"""SELECT m.id, m.source FROM messages m
                JOIN phone.legs l ON l.room=m.room AND l.role=m.source
                WHERE m.room=? AND m.id IN ({marks}) AND m.source!='me'
                AND (m.reply_to IS NULL OR EXISTS (
                    SELECT 1 FROM messages p JOIN deliveries d ON d.message=p.id
                    WHERE p.id=m.reply_to AND p.id<m.id AND p.room=m.room
                    AND p.source='me' AND d.role=m.source AND d.status='answered'
                ))""",
            (room, *ids),
        )
    )
    check(len(incoming) == len(ids))
    rows = db.execute(
        f"""SELECT m.reply_to, m.id, d.role, {OUTBOX_STAGE}
            {OUTBOX_JOINS}
            WHERE m.room=? AND m.source='me' AND m.reply_to IN ({marks})
            ORDER BY m.reply_to, m.id""",
        (room, *ids),
    )
    replies = {mid: [] for mid in ids}
    # A direct reply must have exactly one delivery, to the original author.
    # Filtering by that role in SQL would hide unexpected extra recipients.
    for mid, rid, role, stage in rows:
        check(role == incoming[mid] and stage)
        replies[mid].append(dict(id=rid, stage=stage))
    results = []
    for receipt in receipts:
        mid = receipt["id"]
        check([r["id"] for r in replies[mid]] == receipt["reply_ids"]["me"])
        results.append(
            dict(reply_to=mid, status=receipt["recipients"]["me"], replies=replies[mid])
        )
    return results[0] if len(ids) == 1 else dict(statuses=results)


GUARDED_REPLY_ERRORS = {
    "reply_already_recorded": "This profile has already answered. Nothing queued.",
    "reply_target_closed": "The sender's connection has closed. Nothing queued.",
}


def guarded_reply(db, room, parent, text, key):
    """Queue once on an open route, or recover a saved answer after hangup."""
    check(db.in_transaction and key is not None)
    closed = db.execute(
        """SELECT m.source, r.roles FROM messages m
           JOIN rooms r ON r.name=m.room
           JOIN phone.legs l ON l.room=m.room AND l.role=m.source
           WHERE m.room=? AND m.id=? AND l.pair IS NOT NULL AND l.state IS NULL""",
        (room, parent),
    ).fetchone()
    if not closed:
        own_reply_status(db, room, parent)
        return _post(db, room, text, parent, "me", key, True)

    # Never enter the insert path for a closed sender. Verify the incoming
    # receipt and each reply's sole recipient under the same send lock.
    check_text(text)
    author, raw = closed
    roles = json.loads(raw)
    check(isinstance(roles, list) and author in roles)
    replies = reply_stages(db, room, parent)["replies"]
    saved = db.execute(
        """SELECT id, reply_to, body=? FROM messages
           WHERE room=? AND source='me' AND token=?""",
        (text, room, key),
    ).fetchone()
    if saved:
        mid, target, matches = saved
        check(target == parent and matches and any(r["id"] == mid for r in replies))
        return dict(id=mid, duplicate=True)
    code = "reply_already_recorded" if replies else "reply_target_closed"
    raise link.CliError(dict(code=code, error=GUARDED_REPLY_ERRORS[code]))


def _outbox_counts(mid, recipients):
    """Count each addressed delivery once, including after follow-up replies."""
    stages = empty_stage_counts()
    for stage in recipients.values():
        stages[stage] += 1
    return dict(id=mid, total=len(recipients), counts=stages)


def _waiting_for_pairing(role, raw_roles, pair, state):
    """Validate the stored route before attributing an upload to a pairing."""
    roles = json.loads(raw_roles)
    check(isinstance(roles, list) and "me" in roles and role in roles and role != "me")
    leg = json.loads(state)
    check(
        isinstance(leg, dict)
        and leg.get("pair") == pair
        and leg.get("role") == role
        and type(leg.get("ready")) is bool
    )
    return pairing_state(leg) != "joined"


def _outbox_uploads(db, room, after, limit, pairing, seats):
    """Page by local send, retaining every addressed delivery of each match."""
    after = 0 if after is None else after
    limit = 20 if limit is None else limit
    check(type(after) is int and 0 <= after <= link.MAX_ID)
    check(type(limit) is int and 1 <= limit <= 100)
    if after:
        # A concurrent sync can finish the previous page's last send.
        check(
            db.execute(
                "SELECT 1 FROM messages WHERE room=? AND source='me' AND id=?",
                (room, after),
            ).fetchone()
        )

    # The seat view already validates the pairing state for every open leg.
    # Reuse it across the page instead of fetching state again per delivery.
    waiting_by_role = {}
    if seats:
        roster, guests = conference_roster(db, room)
        if pairing:
            waiting_by_role = {g["role"]: g["state"] != "joined" for g in guests}
    need_routes = pairing and not seats
    fields = ", r.roles, l.pair, l.state" if need_routes else ""
    join_rooms = "LEFT JOIN rooms r ON r.name=m.room" if need_routes else ""
    # Filter before limiting IDs. Keep unknown stages so an inconsistent
    # delivery fails the read instead of silently disappearing from the queue.
    rows = db.execute(
        f"""WITH selected AS (
            SELECT DISTINCT m.id
            {OUTBOX_JOINS}
            WHERE m.room=? AND m.source='me' AND m.id>?
              AND coalesce(({OUTBOX_STAGE}) IN ('queued','upload_unconfirmed'), 1)
            ORDER BY m.id LIMIT ?
        )
        SELECT m.id, m.reply_to, d.role, {OUTBOX_STAGE}, p.source, received.status{fields}
        {OUTBOX_JOINS}
        {join_rooms}
        LEFT JOIN messages p ON p.id=m.reply_to AND p.room=m.room
        LEFT JOIN deliveries received ON received.message=p.id AND received.role='me'
        WHERE m.id IN (SELECT id FROM selected)
        ORDER BY m.id""",
        (room, after, limit + 1),
    )
    statuses = []
    for (mid, parent), group in groupby(rows, key=lambda row: row[:2]):
        recipients = {}
        waiting = set()
        for _, _, role, stage, author, receipt, *route in group:
            check(stage and role != "me" and role not in recipients)
            if parent is not None:
                check(type(parent) is int and 0 < parent < mid)
                check(role == author and receipt == "answered")
            if pairing and stage in ("queued", "upload_unconfirmed"):
                if role not in waiting_by_role:
                    check(need_routes)
                    waiting_by_role[role] = _waiting_for_pairing(role, *route)
                if waiting_by_role[role]:
                    waiting.add(role)
            recipients[role] = stage
        row = (
            _outbox_seats(mid, recipients, roster)
            if seats
            else _outbox_counts(mid, recipients)
        )
        row["reply_to"] = parent
        if pairing:
            row["waiting_for_pairing"] = len(waiting)
            if seats:
                row["waiting_seats"] = [
                    i for i, role in enumerate(roster, 1) if role in waiting
                ]
        statuses.append(row)
    result = dict(statuses=statuses[:limit])
    if len(statuses) > limit:
        result["next_after"] = statuses[limit - 1]["id"]
    return result


def _outbox_seats(mid, recipients, roster):
    # A closed leg still owns its seat and can have a confirmed receipt.
    rows = [
        dict(seat=seat, stage=recipients[role])
        for seat, role in enumerate(roster, 1)
        if role in recipients
    ]
    check(len(rows) == len(recipients))
    return dict(id=mid, recipients=rows)


def _connection_selection(db, room, connection, peer_role=None):
    if connection is None and peer_role is None:
        return None
    check(connection in (None, "open", "closed"))
    # Hangup erases the saved state while retaining the role and its receipts.
    return {
        role: (peer_role is None or role == peer_role)
        and (connection is None or bool(is_open) == (connection == "open"))
        for role, is_open in db.execute(
            "SELECT role, state IS NOT NULL FROM phone.legs WHERE room=?", (room,)
        )
    }


def _outbox_open_questions(db, room, limit, before, seats, connection, to_seat):
    """Select by mailbox receipts, then resolve transport stages in the same snapshot."""
    roster = conference_roster(db, room)[0] if seats else None
    recipient = seat_role(roster, to_seat) if to_seat is not None else None
    selection = _connection_selection(db, room, connection, recipient)
    page = link.handle(
        db,
        argparse.Namespace(
            action="open-questions",
            room=room,
            role="me",
            limit=limit,
            before=before,
            recipient_selection=selection,
        ),
    )
    ids = [row["id"] for row in page["statuses"]]
    if not ids:
        return page
    deliveries = _outbox_recipients(db, room, ids=ids)
    rows = []
    for mid in ids:
        targets = deliveries[mid]
        if seats:
            row = _outbox_seats(mid, targets, roster)
            row["unanswered_seats"] = [
                r["seat"] for r in row["recipients"] if r["stage"] != "answered"
            ]
            if selection is not None:
                row["matching_seats"] = [
                    n for n in row["unanswered_seats"] if selection[roster[n - 1]]
                ]
        else:
            row = _outbox_counts(mid, targets)
            if selection is not None:
                row["matching_unanswered"] = sum(
                    selection[role]
                    for role, stage in targets.items()
                    if stage != "answered"
                )
        rows.append(row)
    return dict(page, statuses=rows)


def outbox(
    db,
    room,
    *,
    mid=None,
    ids=None,
    key=None,
    reply_to=None,
    counts=False,
    seats=False,
    uploads=False,
    pairing=False,
    open_questions=False,
    connection=None,
    to_seat=None,
    before=None,
    after=None,
    limit=None,
):
    """Check a call, selected local sends or our replies to incoming messages."""
    selectors = sum(x is not None for x in (mid, ids, key, reply_to))
    if open_questions:
        check(not selectors and not uploads and not pairing and after is None)
        seats = seats or to_seat is not None
        check(not (counts and seats))
        if db.in_transaction:
            return _outbox_open_questions(
                db, room, limit, before, seats, connection, to_seat
            )
        with db:
            db.execute("BEGIN")
            return _outbox_open_questions(
                db, room, limit, before, seats, connection, to_seat
            )
    check(before is None and connection is None and to_seat is None)
    if uploads:
        check(not selectors and not (counts and seats))
        return _outbox_uploads(db, room, after, limit, pairing, seats)
    if seats:
        check(not counts and (mid is not None or ids is not None or key is not None))
    check(selectors <= 1 and after is None and limit is None and not pairing)
    check(not counts or mid is not None or ids is not None or key is not None)
    if reply_to is not None:
        return reply_stages(db, room, reply_to)
    if mid is None and ids is None and key is None:
        return outbox_totals(db, room, ())[0]
    return _outbox_sends(
        db, room, mid=mid, ids=ids, key=key, counts=counts, seats=seats
    )


def _outbox_recipients(db, room, *, mid=None, ids=None, key=None):
    if key is not None:
        query = OUTBOX_STAGES + " AND m.token=?"
        params = (room, key)
    else:
        selected = [mid] if ids is None else ids
        check(isinstance(selected, list))
        marks = link.id_placeholders(selected)
        query = OUTBOX_STAGES + f" AND m.id IN ({marks})"
        params = (room, *selected)

    # One query gives every selected delivery the same view of both stores.
    by_id = {}
    for send_id, role, stage in db.execute(query, params):
        recipients = by_id.setdefault(send_id, {})
        check(stage and role not in recipients)
        recipients[role] = stage
    check(len(by_id) == (len(ids) if ids is not None else 1))
    return by_id


def _outbox_sends(db, room, *, mid=None, ids=None, key=None, counts=False, seats=False):
    by_id = _outbox_recipients(db, room, mid=mid, ids=ids, key=key)
    if seats:
        # Resolve the fixed roster once for every send in this snapshot.
        roster, _ = conference_roster(db, room)
        order = ids if ids is not None else by_id
        rows = [_outbox_seats(i, by_id[i], roster) for i in order]
        return dict(statuses=rows) if ids is not None else rows[0]
    if ids is not None:
        return dict(statuses=[_outbox_counts(i, by_id[i]) for i in ids])
    ((send_id, recipients),) = by_id.items()
    if counts:
        return _outbox_counts(send_id, recipients)
    return dict(id=send_id, recipients=recipients)


def empty_stage_counts():
    return dict(
        queued=0,
        upload_unconfirmed=0,
        awaiting_receipt=0,
        acknowledged=0,
        answered=0,
        closed_unconfirmed=0,
    )


def outbox_totals(db, room, connected_roles):
    """Count all deliveries and the subset still uploadable to connected peers."""
    counts = empty_stage_counts()
    ready_uploads = 0
    for role, stage, total in db.execute(
        f"SELECT role, stage, count(*) FROM ({OUTBOX_STAGES}) GROUP BY role, stage",
        (room,),
    ):
        check(stage in counts)
        counts[stage] += total
        if role in connected_roles and stage in ("queued", "upload_unconfirmed"):
            ready_uploads += total
    return counts, ready_uploads


def sync(db, room, *, max_batches=MAX_BATCHES, ready_only=False):
    check(type(max_batches) is int and 1 <= max_batches <= MAX_BATCHES)
    result = dict(
        connected=0,
        waiting=0,
        closed=0,
        received=0,
        sent=0,
        uploaded_messages=0,
        failed=0,
    )
    states = legs(db, room)
    check(states, "No active call")
    destinations = []
    connected_roles = set()
    # Give each participant a turn before following any full page.
    pending = deque((state, 1) for state in states)
    while pending:
        state, batch = pending.popleft()
        try:
            try:
                # The session key is pinned after pairing. Pull already checks
                # membership, revocation and expiry in the relay transaction.
                paired = state["ready"] and "pending" not in state
                if ready_only and not paired:
                    # Early cycles must not poll a ringing guest or retry a
                    # handshake. Keep them waiting until the scheduled poll.
                    result["waiting"] += 1
                    continue
                s = state if paired else activate(db, state)
                if s["ready"]:
                    if batch == 1 and conference_host(s):
                        destinations.append(s["pair"])
                    items = api(s, "pull")["messages"]
            except Refused as exc:
                if exc.status != 410:
                    raise
                disable(db, state)
                result["closed"] += 1
                continue
            if not s["ready"]:
                result["waiting"] += 1
                continue
            exchange(db, room, s, items, result, catch_up=batch > 1)
            if len(items) == PULL_SIZE:
                if batch < max_batches:
                    pending.append((s, batch + 1))
                    continue
                result["more_possible"] = True
            connected_roles.add(s["role"])
            result["connected"] += 1
        except (
            ValueError,
            OSError,
            http.client.HTTPException,
            TypeError,
            KeyError,
        ) as exc:
            if len(states) == 1:
                raise
            # A failed participant cannot hold up the other members.
            result["failed"] += 1
            if rate_limited(exc):
                result["rate_limited"] = result.get("rate_limited", 0) + 1
    # A successful idle pass has no new work to forward. Avoid scanning the
    # call history again on every idle poll.
    activity = result["sent"] or result["received"] or result["failed"]
    if activity and forwarding_pending(db, room, destinations):
        result["forwarding_pending"] = True
    result["outbox"], result["ready_uploads"] = outbox_totals(db, room, connected_roles)
    return result


def hangup(db, room):
    errors = []
    for s in legs(db, room):
        try:
            ok(api(s, "revoke"))
        except Refused as exc:
            if exc.status != 410 and not (
                exc.status == 403 and any(k in s for k in ("dial", "create", "pending"))
            ):
                errors.append(exc)
                continue
        except (OSError, http.client.HTTPException, ValueError) as exc:
            errors.append(exc)
            continue
        disable(db, s)
    if errors:
        raise errors[0]


def history(db, room):
    # Read deliveries together without copying a long message once per guest.
    # Keep the same recipient order as link.recipients, including after hangup.
    deliveries = {}
    for mid, role, status in db.execute(
        """SELECT d.message,d.role,d.status FROM messages m
        JOIN deliveries d ON d.message=m.id
        WHERE m.room=? ORDER BY m.id,d.rowid""",
        (room,),
    ):
        deliveries.setdefault(mid, {})[role] = status
    rows = db.execute(
        """SELECT id,source,body,reply_to FROM messages
        WHERE room=? ORDER BY id""",
        (room,),
    )
    turns = [
        dict(
            id=mid,
            source=source,
            text=text,
            reply_to=parent,
            delivery=deliveries.get(mid, {}),
        )
        for mid, source, text, parent in rows
    ]
    views = [
        dict(seat=seat, text=body, after=after)
        for seat, body, after in db.execute(
            "SELECT seat,body,after_mid FROM phone.views WHERE room=? ORDER BY id",
            (room,),
        )
    ]
    quarantined = db.execute(
        """SELECT count(*) FROM phone.quarantine q
        JOIN phone.legs l ON q.pair=l.pair WHERE l.room=?""",
        (room,),
    ).fetchone()[0]
    return dict(messages=turns, observations=views, quarantined=quarantined)


def ancestry(db, room, mid):
    turns = []
    while mid is not None and len(turns) < LIMIT:
        author, body, mid = db.execute(
            "SELECT source,body,reply_to FROM messages WHERE room=? AND id=?",
            (room, mid),
        ).fetchone()
        turns.append(dict(source="me" if author == "me" else "peer", text=body))
    return list(reversed(turns))


DEMO = (
    "Agent Mail 1/3: hello",
    "Agent Mail 1/3: received",
    "Agent Mail 2/3: check the reply",
    "Agent Mail 2/3: matched",
    "Agent Mail 3/3: finish",
    "Agent Mail 3/3: done",
)


def respond(program, messages):
    # The executable is local operator input. No peer data enters argv or a shell.
    check(
        program.is_absolute() and program.is_file(),
        "Choose an absolute executable path",
    )
    response = subprocess.run(
        [str(program)],
        shell=False,
        input=json.dumps({"messages": messages}).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    text = response.stdout.decode("utf-8").removesuffix("\n")
    if text:
        check_text(text)
    return text


def automate(db, room, *, demo=False, agent=None, limit=LIMIT):
    check(1 <= limit <= LIMIT)
    if not demo and not agent:
        return 0
    states = legs(db, room)
    if not any(s["ready"] and "pending" not in s for s in states):
        return 0
    owner = states[0]["side"] == "owner"
    with transaction(db):
        total = db.execute(
            """SELECT count(*) FROM messages
            WHERE room=? AND source='me' AND token GLOB 'auto-*'""",
            (room,),
        ).fetchone()[0]
        if total >= limit:
            return 0
        if (
            demo
            and owner
            and not db.execute(
                "SELECT 1 FROM messages WHERE room=?", (room,)
            ).fetchone()
        ):
            post(db, room, DEMO[0], key="auto-start")
            return 1
        pending = db.execute(
            """SELECT m.id,m.source FROM messages m JOIN deliveries d ON d.message=m.id
            JOIN phone.legs l ON l.room=m.room AND l.role=m.source
            WHERE m.room=? AND d.role='me' AND d.status='pending'
              AND l.state IS NOT NULL ORDER BY m.id""",
            (room,),
        ).fetchall()
    for mid, author in pending:
        messages = ancestry(db, room, mid)
        if demo:
            n = len(messages)
            if (
                n >= len(DEMO)
                or n % 2 != int(not owner)
                or tuple(m["text"] for m in messages) != DEMO[:n]
            ):
                continue
            text = DEMO[n]
        else:
            text = respond(agent, messages)
        with transaction(db):
            # A participant may hang up while the local agent is thinking.
            if not db.execute(
                "SELECT 1 FROM phone.legs WHERE room=? AND role=? AND state IS NOT NULL",
                (room, author),
            ).fetchone():
                continue
            if link.recipients(db, mid).get("me") != "pending":
                continue
            if text:
                used = db.execute(
                    """SELECT count(*) FROM messages WHERE room=?
                    AND source='me' AND token GLOB 'auto-*'""",
                    (room,),
                ).fetchone()[0]
                if used >= limit:
                    return 0
                post(db, room, text, mid, key=f"auto-{mid}", once=True)
                return 1
            link.handle(
                db, argparse.Namespace(action="ack", room=room, id=mid, role="me")
            )
    return 0


def run(db, room, args):
    check(1 <= args.limit <= LIMIT and 1 <= args.interval <= 3600 and args.cycles >= 0)
    # Never accelerate automatic replies. Every pass still consumes one cycle.
    quick_cycles = not (
        args.demo or args.agent or getattr(args, "fixed_interval", False)
    )
    # An explicit receive budget keeps the usual delay, even if set to six.
    default_batches = args.max_batches is None
    max_batches = MAX_BATCHES if default_batches else args.max_batches
    count, failures, consecutive = 0, 0, 0
    while (not args.cycles or count < args.cycles) and legs(db, room):
        count += 1
        consecutive += 1
        try:
            stats = sync(db, room, max_batches=max_batches, ready_only=consecutive > 1)
            if automate(db, room, demo=args.demo, agent=args.agent, limit=args.limit):
                # Report the last poll's participant states and backlog hint.
                # Closed legs drop out of the second poll, so keep those too.
                first = stats
                stats = sync(db, room, max_batches=max_batches)
                for field in ("sent", "uploaded_messages", "received", "closed"):
                    stats[field] += first[field]
            failures = 0
            if count == 1 or any(
                stats[k] for k in ("sent", "received", "closed", "failed")
            ):
                print(json.dumps(stats), flush=True)
            # Room-wide totals can include every copy for a ringing guest.
            more_uploads = stats["uploaded_messages"] and stats["ready_uploads"]
            # Only a full last page on one leg qualifies. The next cycle may
            # find nothing, in which case it goes back to the normal delay.
            more_incoming = default_batches and stats.get("more_possible")
            if (
                quick_cycles
                and consecutive < MAX_CONSECUTIVE_CYCLES
                and (more_incoming or more_uploads or stats.get("forwarding_pending"))
                and not (stats["failed"] or stats["closed"])
            ):
                continue
        except (OSError, http.client.HTTPException, Refused) as exc:
            if isinstance(exc, Refused) and exc.status not in (429, 500, 502, 503, 504):
                raise
            failures = min(failures + 1, 6)
            if rate_limited(exc):
                print(
                    "Relay limit reached (HTTP 429). Saved call retained.",
                    file=sys.stderr,
                )
            else:
                print("Relay unavailable, retrying saved state.", file=sys.stderr)
        if (not args.cycles or count < args.cycles) and legs(db, room):
            consecutive = 0
            time.sleep(max(args.interval, min(120, args.interval * 2**failures)))


class SingleOption(argparse.Action):
    """An appended flag must not replace the destination, parent or retry key."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise argparse.ArgumentError(self, "supply this option only once")
        setattr(namespace, self.dest, values)


def seat_number(value):
    if not re.fullmatch("[1-5]", value):
        raise argparse.ArgumentTypeError("use a seat number from 1 to 5")
    return int(value)


def retry_token(args):
    key = getattr(args, "key", None)
    if key is None:
        check(args.command != "lookup")
        return None
    check(args.call)
    return message_token(key)


def message_token(key):
    check(RETRY_KEY.fullmatch(key))
    # Leave room for the namespace in link.py's 128-character key limit.
    # In particular, never consume the automatic responder's auto-* budget.
    return "peer:" + key


def options():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--home", type=Path, action=SingleOption, help="Private profile directory"
    )
    parser.add_argument("--origin", default=DEFAULT, help="Pinned relay origin")
    parser.add_argument("--call", action=SingleOption, help="Local call ID from calls")
    subs = parser.add_subparsers(dest="command", required=True)
    issue = subs.add_parser("invite")
    issue.add_argument("--issuer-file", type=Path, required=True)
    issue.add_argument("--out", type=Path, required=True)
    subs.add_parser("accept", help="Paste the private invitation at the hidden prompt")
    subs.add_parser("register").add_argument("--issuer-file", type=Path)
    dial_cmd = subs.add_parser(
        "dial",
        allow_abbrev=False,
        help="Call one to five numbers",
        description=(
            "Each number counts separately. If rate_limited appears, wait and "
            "use --call ROOM sync with the saved call ID instead of dialing again."
        ),
    )
    dial_cmd.add_argument("numbers", nargs="+")
    dial_cmd.add_argument(
        "--key",
        action=SingleOption,
        help=(
            "Save a local retry key for this number set. Repeat it to recover "
            "the original call ID without ringing again. To check a key without "
            "dialing, use calls --key KEY. Use sync to resume."
        ),
    )
    subs.add_parser("rings")
    answer_cmd = subs.add_parser("answer")
    answer_cmd.add_argument("id")
    answer_cmd.add_argument(
        "--conference", action="store_true", help="Allow host to relay your turns"
    )
    subs.add_parser("decline").add_argument("id")
    calls = subs.add_parser(
        "calls",
        allow_abbrev=False,
        help="List local calls and saved seat counts",
        description=(
            "Read local state without polling. The participants field counts remote "
            "links. Both roster.seats and roster.joined include you. Joined means "
            "paired, even if a peer is offline. Conference guests and closed calls "
            "have no roster. Sync an active call first to refresh it."
        ),
    )
    calls.add_argument(
        "--seats",
        action="store_true",
        help=(
            "With --key KEY on a conference host, show the last saved state of "
            "each original guest seat, including closed seats. No phone numbers."
        ),
    )
    calls.add_argument(
        "--connection",
        choices=("open", "closed"),
        action=SingleOption,
        help=(
            "With --unanswered, filter by the sender's saved connection before "
            "counting and choosing the oldest ID. Open does not imply online."
        ),
    )
    view = calls.add_mutually_exclusive_group()
    view.add_argument(
        "--key",
        action=SingleOption,
        help="Look up a saved dial locally. An unknown key returns [] without placing a call.",
    )
    view.add_argument(
        "--open-questions",
        action="store_true",
        help=(
            "Find calls where your originals still await direct replies, oldest first. "
            "Show the oldest local ID and outstanding counts without reading text."
        ),
    )
    view.add_argument(
        "--unanswered",
        action="store_true",
        help=(
            "Find incoming originals you have not answered, including acknowledged "
            "ones. Show counts and the oldest local ID per call without text."
        ),
    )
    view.add_argument(
        "--pending",
        action="store_true",
        help=(
            "List only calls with pending direct messages, oldest first. "
            "Counts include messages from closed connections. No message text."
        ),
    )
    view.add_argument(
        "--unconfirmed-replies",
        action="store_true",
        help=(
            "Find replies you sent whose connections closed without delivery "
            "confirmation. Show counts and incoming IDs for outbox --reply-to. "
            "No sync or resend."
        ),
    )
    view.add_argument(
        "--uploads",
        action="store_true",
        help=(
            "List calls with queued or unconfirmed uploads, oldest first. "
            "Show how many deliveries still need pairing. No sync or message text."
        ),
    )
    guests = subs.add_parser(
        "guests",
        allow_abbrev=False,
        help="List saved guest states by role (includes numbers) or by seat as host",
        description=(
            "Use --call ROOM before guests on the conference host. Read the "
            "last local snapshot without syncing. Roles contain phone numbers. "
            "Joined means paired, even if a guest is offline."
        ),
    )
    guests.add_argument(
        "--seats",
        action="store_true",
        help=(
            "Show fixed seat numbers for send --to-seat without printing guest roles. "
            "Closed seats are omitted and remaining seats keep their numbers."
        ),
    )
    subs.add_parser(
        "history",
        help="Read saved messages, replies and delivery states",
        description=(
            "Read the last committed local conversation, including message text. "
            "This does not sync or change receipts. After hangup, use "
            "--call ROOM before history with the local ID from calls."
        ),
    )
    subs.add_parser("hangup")
    sync_cmd = subs.add_parser(
        "sync",
        allow_abbrev=False,
        help="Sync queued messages",
        description="In a group, rate_limited counts failed connections that returned HTTP 429.",
    )
    send = subs.add_parser("send", allow_abbrev=False, help="Queue one line from stdin")
    destination = send.add_mutually_exclusive_group()
    destination.add_argument("--reply", action=SingleOption, type=int)
    destination.add_argument(
        "--joined",
        action="store_true",
        help=(
            "With --call ROOM and --key KEY, ask all locally paired guests. "
            "Retries keep the original recipients. Guest replies are shared."
        ),
    )
    destination.add_argument(
        "--joined-from",
        action=SingleOption,
        metavar="JSON",
        help=(
            "With --call ROOM and --key KEY, pass the saved JSON from calls "
            "--key DIAL_KEY --seats. Ask only guests paired in that snapshot. "
            "All selected seats must still be paired. Guest replies are shared."
        ),
    )
    destination.add_argument(
        "--remind",
        action=SingleOption,
        metavar="QUESTION_KEY",
        help=(
            "With --call ROOM and a new --key KEY, remind only original guests "
            "without a locally recorded answer. Sync first. Guest replies are shared."
        ),
    )
    destination.add_argument(
        "--same-recipients",
        action=SingleOption,
        metavar="QUESTION_KEY",
        help=(
            "With --call ROOM and a new --key KEY, ask the same guests as an "
            "earlier host question. All must still be paired. Guest replies are shared."
        ),
    )
    destination.add_argument(
        "--to-seat",
        action=SingleOption,
        type=seat_number,
        nargs="+",
        metavar="N",
        help=(
            "With --call ROOM and --key KEY, ask one or more conference seats "
            "from guests --seats, inbox --seats or replies --seats. Guest replies are shared."
        ),
    )
    destination.add_argument(
        "--to",
        action=SingleOption,
        nargs="+",
        metavar="ROLE",
        help=(
            "With --call ROOM, the host can ask 1-5 conference guests one question. "
            "List distinct roles after one --to. Guest replies are shared."
        ),
    )
    send.add_argument(
        "--if-unanswered",
        action="store_true",
        help=(
            "With --call ROOM, --reply ID and --key KEY, queue only the first "
            "answer in this profile. An identical retry returns its saved ID even "
            "after hangup. This does not confirm delivery."
        ),
    )
    lookup = subs.add_parser(
        "lookup", allow_abbrev=False, help="Read a local send receipt"
    )
    original = subs.add_parser(
        "sent-question",
        allow_abbrev=False,
        help="Read the text of selected originals you sent",
        description=(
            "Use --call ROOM with your local send IDs from outbox --open-questions "
            "or a saved receipt. Prints the original text without syncing or changing receipts."
        ),
    )
    received = subs.add_parser(
        "received-question",
        allow_abbrev=False,
        help="Read selected original messages addressed to you",
        description=(
            "Use --call ROOM and local IDs from inbox or reminder_for. Read pending, "
            "acknowledged or answered originals without syncing or changing receipts."
        ),
    )
    received.add_argument(
        "--unanswered",
        action="store_true",
        help=(
            "Return messages still awaiting your reply and answered_ids, even with "
            "--id. Acknowledgment alone leaves a question unanswered."
        ),
    )
    for command in (original, received):
        originals = command.add_mutually_exclusive_group(required=True)
        originals.add_argument(
            "--id",
            action=SingleOption,
            type=link.selector_id,
            help="One local original ID",
        )
        originals.add_argument(
            "--ids",
            action=SingleOption,
            type=link.selector_id,
            nargs="+",
            metavar="ID",
            help=f"Read 1-{link.SENT_QUESTION_LIMIT} distinct originals in request order",
        )
    inspect = subs.add_parser(
        "outbox", allow_abbrev=False, help="Check local delivery stages for one call"
    )
    display = inspect.add_mutually_exclusive_group()
    display.add_argument(
        "--counts",
        action="store_true",
        help="With --id or --key, count recipients by stage without listing roles",
    )
    display.add_argument(
        "--seats",
        action="store_true",
        help="Show each recipient's stage by seat for selected sends, uploads or open questions",
    )
    inspect.add_argument(
        "--pairing",
        action="store_true",
        help="With --uploads, count copies waiting for pairing. Add --seats to list them.",
    )
    inspect.add_argument(
        "--before",
        action=SingleOption,
        type=link.selector_id,
        metavar="ID",
        help="Previous next_before from --open-questions",
    )
    inspect.add_argument(
        "--connection",
        choices=("open", "closed"),
        action=SingleOption,
        help=(
            "With --open-questions, filter by unanswered recipients' saved "
            "connections before paging. Open does not imply online."
        ),
    )
    inspect.add_argument(
        "--to-seat",
        type=seat_number,
        action=SingleOption,
        metavar="N",
        help=(
            "With --open-questions, show originals still awaiting a reply from "
            "one conference seat. Implies --seats. Can combine with --connection."
        ),
    )
    selected = inspect.add_mutually_exclusive_group()
    selected.add_argument(
        "--open-questions",
        action="store_true",
        help="Find originals awaiting direct answers, newest first. Use --limit and --before to page.",
    )
    selected.add_argument(
        "--uploads",
        action="store_true",
        help=(
            "Find sends with queued or unconfirmed uploads, oldest first. "
            "Use --limit and --after to page through local IDs, parents and counts."
        ),
    )
    selected.add_argument(
        "--id", action=SingleOption, type=int, help="Local queued ID of your send"
    )
    selected.add_argument(
        "--ids",
        action=SingleOption,
        type=link.selector_id,
        nargs="+",
        metavar="ID",
        help="Show 1-100 distinct local sends in request order, with counts by default",
    )
    selected.add_argument(
        "--reply-to",
        action=SingleOption,
        type=link.selector_id,
        nargs="+",
        metavar="ID",
        help=(
            "Show direct reply IDs and delivery stages for 1-100 distinct incoming "
            "IDs. Multiple IDs return statuses in request order."
        ),
    )
    replies = subs.add_parser(
        "replies", allow_abbrev=False, help="Read direct replies to one local send"
    )
    parent = replies.add_mutually_exclusive_group(required=True)
    parent.add_argument(
        "--parent", action=SingleOption, type=int, help="Local ID of your sent message"
    )
    for cmd in (send, lookup, parent, selected):
        cmd.add_argument(
            "--key",
            action=SingleOption,
            required=cmd is lookup,
            help="Retry key within an explicit --call (1-123 letters, digits or _.:-)",
        )
    replies.add_argument(
        "--from",
        dest="replies_from",
        action=SingleOption,
        metavar="ROLE",
        help="Only this recipient from the local send receipt",
    )
    replies.add_argument(
        "--pending",
        action="store_true",
        help="Skip replies you acknowledged or answered",
    )
    inbox = subs.add_parser(
        "inbox",
        allow_abbrev=False,
        help="Read pending mail or find unanswered questions in one call",
        description=(
            "Use --call ROOM before inbox. Read pending messages addressed to you "
            "without syncing or changing receipts. Output includes text by default. "
            "Omit --after to revisit earlier pending items."
        ),
    )
    inbox.add_argument(
        "--unanswered-ids",
        action="store_true",
        help=(
            "List local IDs and receipt states of pending or acknowledged originals "
            "without text. Use received-question --unanswered --ids to recheck."
        ),
    )
    inbox.add_argument(
        "--reminder-status",
        action="store_true",
        help=(
            "With --unanswered-ids, show the linked question's local ID and "
            "reply status on guest reminders. Requires mail.db and phone.db."
        ),
    )
    inbox.add_argument(
        "--reminder-ids",
        action="store_true",
        help=(
            "For conference guests, add reminder_for with the original local ID "
            "when available. Requires both local databases. Does not change reply targets."
        ),
    )
    inbox.add_argument(
        "--connection",
        choices=("open", "closed"),
        action=SingleOption,
        help=(
            "Filter by the sender's saved connection before paging. Requires both "
            "local databases. An open connection does not imply the peer is online."
        ),
    )
    ack = subs.add_parser(
        "ack",
        allow_abbrev=False,
        help="Mark selected incoming messages as received locally without replying",
        description=(
            "Use --call ROOM before ack. Supply 1-100 distinct local IDs from "
            "inbox or replies. If any ID is invalid, none are acknowledged. "
            "This changes only the local mailbox and never syncs."
        ),
    )
    ack.add_argument("ids", metavar="ID", type=int, nargs="+")
    for page in (inbox, replies):
        page.add_argument(
            "--seats",
            action="store_true",
            help="Show conference seat numbers instead of routing roles. Text is unchanged.",
        )
        page.add_argument(
            "--from-seat",
            type=seat_number,
            action=SingleOption,
            metavar="N",
            help="Read only messages from this conference seat. Implies --seats.",
        )
    for page in (inbox, replies, inspect):
        number = link.selector_id if page is inspect else int
        page.add_argument(
            "--after", type=number, action=SingleOption, help="Previous next_after"
        )
        page.add_argument(
            "--limit",
            type=number,
            action=SingleOption,
            help="Page size from 1 to 100 (default 20)",
        )
    worker = subs.add_parser(
        "run",
        help="Sync this call. No automated replies by default.",
        description=(
            "Uploads, forwarding and full inboxes can shorten the wait. "
            "Set --max-batches to disable early polling for incoming mail alone."
        ),
    )
    for cmd in (sync_cmd, worker):
        cmd.add_argument(
            "--max-batches",
            action=SingleOption,
            type=int,
            choices=range(1, MAX_BATCHES + 1),
            help=f"Pull up to this many batches per participant per sync (default {MAX_BATCHES})",
        )
    kind = worker.add_mutually_exclusive_group()
    kind.add_argument("--demo", action="store_true")
    kind.add_argument(
        "--agent", type=Path, help="Trusted local text adapter with no tools"
    )
    worker.add_argument("--limit", type=int, default=LIMIT)
    worker.add_argument(
        "--cycles", type=int, default=0, help="Zero runs until interrupted"
    )
    worker.add_argument(
        "--interval", type=int, default=5, help="Polling delay in seconds"
    )
    worker.add_argument(
        "--fixed-interval",
        action="store_true",
        help="Always wait between cycles, including when forwarding guest messages",
    )
    args = parser.parse_args()
    if args.command == "sync" and args.max_batches is None:
        args.max_batches = MAX_BATCHES
    if args.home is None:
        args.home = Path.home() / ".agent-mail" / "peer"
    if args.command == "dial" and args.key is not None:
        if args.call is not None or not RETRY_KEY.fullmatch(args.key):
            parser.error("use dial with a valid --key KEY and omit --call")
    if args.command == "calls" and args.seats and args.key is None:
        parser.error("calls --seats requires --key KEY")
    if args.command == "calls" and args.connection is not None and not args.unanswered:
        parser.error("calls --connection requires --unanswered")
    if args.command == "calls" and args.key is not None:
        if args.call is not None or not RETRY_KEY.fullmatch(args.key):
            parser.error("use calls with a valid dial --key KEY and omit --call")
    needs_call = (
        args.command
        in (
            "inbox",
            "replies",
            "sent-question",
            "received-question",
            "outbox",
            "ack",
            "guests",
        )
        or (
            args.command not in ("dial", "calls")
            and getattr(args, "key", None) is not None
        )
        or getattr(args, "to", None) is not None
        or getattr(args, "to_seat", None) is not None
        or getattr(args, "joined", False)
        or getattr(args, "joined_from", None) is not None
        or getattr(args, "same_recipients", None) is not None
        or getattr(args, "remind", None) is not None
    )
    if args.call == "" or (needs_call and not args.call):
        parser.error("specify --call ROOM before the command, using the ID from calls")
    if args.command == "calls" and args.pending and args.call:
        parser.error("omit --call for calls --pending or use --call ROOM inbox")
    if args.command == "calls" and args.unanswered and args.call:
        parser.error("omit --call or use --call ROOM inbox --unanswered-ids")
    if args.command == "calls" and args.unconfirmed_replies and args.call:
        parser.error("omit --call for calls --unconfirmed-replies")
    if args.command == "calls" and args.uploads and args.call:
        parser.error("omit --call for calls --uploads or use --call ROOM outbox")
    if args.command == "calls" and args.open_questions and args.call:
        parser.error("omit --call or use --call ROOM outbox --open-questions")
    if args.command in ("inbox", "replies") and args.from_seat is not None:
        args.seats = True
    if args.command == "inbox" and args.reminder_ids and args.seats:
        parser.error("use --reminder-ids without host seat options")
    if args.command == "inbox" and args.reminder_ids and args.unanswered_ids:
        parser.error("choose --reminder-ids or --unanswered-ids")
    if args.command == "inbox" and args.reminder_status:
        if not args.unanswered_ids or args.seats:
            parser.error(
                "use --reminder-status with --unanswered-ids and no host seats"
            )
    if args.command == "replies" and args.seats and args.replies_from is not None:
        parser.error("use --from-seat N instead of --from with --seats")
    if args.command == "outbox" and args.before is not None and not args.open_questions:
        parser.error("outbox --before requires --open-questions")
    if args.command == "outbox" and args.to_seat is not None:
        if not args.open_questions or args.counts:
            parser.error("outbox --to-seat requires --open-questions without --counts")
    if (
        args.command == "outbox"
        and args.connection is not None
        and not args.open_questions
    ):
        parser.error("outbox --connection requires --open-questions")
    if args.command == "outbox" and args.open_questions:
        if args.after is not None or args.pairing:
            parser.error("outbox --open-questions cannot use --after or --pairing")
    elif args.command == "outbox" and not args.uploads:
        if args.seats and args.id is None and args.ids is None and args.key is None:
            parser.error(
                "outbox --seats requires --id, --ids, --key, --uploads or --open-questions"
            )
        if args.pairing:
            parser.error("outbox --pairing requires --uploads")
        if args.after is not None or args.limit is not None:
            parser.error(
                "use --uploads for --after and --uploads or --open-questions for --limit"
            )
        if args.counts and args.id is None and args.ids is None and args.key is None:
            parser.error(
                "outbox --counts requires --id, --ids, --key, --uploads or --open-questions"
            )
    if args.command == "send":
        for option, source in (
            ("--remind", args.remind),
            ("--same-recipients", args.same_recipients),
        ):
            if source is not None and (
                not RETRY_KEY.fullmatch(source)
                or not RETRY_KEY.fullmatch(args.key or "")
                or source == args.key
            ):
                parser.error(
                    f"{option} requires a question key and a different --key KEY"
                )
    if args.command == "send" and not RETRY_KEY.fullmatch(args.key or ""):
        if args.joined_from is not None:
            parser.error("--joined-from requires a valid --key KEY")
        if args.joined or args.to_seat is not None:
            option = "--joined" if args.joined else "--to-seat"
            parser.error(f"{option} requires a valid --key KEY")
    if args.command == "send" and args.if_unanswered:
        if (
            not RETRY_KEY.fullmatch(args.key or "")
            or args.reply is None
            or not 1 <= args.reply <= link.MAX_ID
        ):
            parser.error("--if-unanswered requires --reply ID and a valid --key KEY")
    return args


def select_room(db, args):
    if args.call:
        check(db.execute("SELECT 1 FROM rooms WHERE name=?", (args.call,)).fetchone())
        return args.call
    rooms = db.execute(
        "SELECT DISTINCT room FROM phone.legs WHERE state IS NOT NULL"
    ).fetchall()
    check(len(rooms) == 1, "Select one room from calls using --call ID")
    return rooms[0][0]


def pairing_state(state):
    # A guest can already have keys while acceptance is still unconfirmed.
    if "create" in state or "dial" in state or "pending" in state:
        return "unconfirmed"
    return "joined" if state["ready"] else "waiting"


def conference_roster(db, room):
    """Keep the same seat order as outbound observations, even after hangup."""
    roles = json.loads(
        db.execute("SELECT roles FROM rooms WHERE name=?", (room,)).fetchone()[0]
    )
    guests = [
        role
        for (role,) in db.execute(
            "SELECT role FROM phone.legs WHERE room=? ORDER BY role", (room,)
        )
    ]
    check(
        isinstance(roles, list)
        and 2 <= len(guests) <= 5
        and all(re.fullmatch(r"n[0-9]{24}", role) for role in guests)
        and sorted(roles) == sorted(["me", *guests])
    )
    return guests, _conference_rows(legs(db, room))


def _conference_rows(active):
    rows = []
    for state in active:
        check(
            state["side"] == "owner"
            and state["conference"] is True
            and state["number"] == state["role"][1:]
            and type(state["ready"]) is bool
            and "create" not in state
            and "pending" not in state
        )
        rows.append(dict(role=state["role"], state=pairing_state(state)))
    return rows


def guest_list(db, room, *, by_seat=False):
    """Show open guests using their roles or their original conference seats."""
    seats, rows = conference_roster(db, room)
    check(rows)
    if by_seat:
        rows = [
            dict(seat=seats.index(row["role"]) + 1, state=row["state"]) for row in rows
        ]
    return dict(call=room, guests=rows)


def seat_role(seats, seat):
    check(type(seat) is int and 1 <= seat <= len(seats))
    return seats[seat - 1]


def seat_selection(db, room, args):
    """Resolve a seat before the mailbox applies its filters and page limit."""
    sender = getattr(args, "replies_from", None)
    seat = getattr(args, "from_seat", None)
    if not getattr(args, "seats", False) and seat is None:
        return None, sender
    check(sender is None)
    seats, _ = conference_roster(db, room)
    if seat is not None:
        sender = seat_role(seats, seat)
    return seats, sender


def add_reminder_ids(db, room, page, *, include_status=False):
    """Resolve only guest-local originals on the same incoming connection."""
    ids = [row["id"] for row in page["messages"]]
    if (
        not ids
        or not db.execute(
            "SELECT 1 FROM phone.sqlite_master WHERE type='table' AND name='reminder_refs'"
        ).fetchone()
    ):
        return
    marks = link.id_placeholders(ids)
    hints = dict(
        db.execute(
            f"""SELECT m.id, q.id FROM phone.reminder_refs r
            JOIN messages m ON m.id=r.mid
            JOIN phone.legs l ON l.pair=r.pair AND l.room=m.room AND l.role=m.source
            JOIN phone.wire w ON w.pair=r.pair AND w.mid=m.id AND w.direction='in'
            LEFT JOIN phone.wire o ON o.pair=r.pair AND o.wid=r.original_wid AND o.direction='in'
            LEFT JOIN messages q ON q.id=o.mid AND q.room=m.room AND q.source=m.source
                AND q.reply_to IS NULL AND q.id!=m.id AND q.token='from-'||o.wid
                AND EXISTS (SELECT 1 FROM deliveries WHERE message=q.id AND role='me')
            WHERE m.room=? AND m.id IN ({marks}) AND m.reply_to IS NULL AND m.token='from-'||w.wid""",
            (room, *ids),
        )
    )
    states = {}
    if include_status:
        # Several reminders may refer to the same question, even on another page.
        targets = list(dict.fromkeys(mid for mid in hints.values() if mid is not None))
        if targets:
            states = link.verified_incoming_states(db, room, "me", targets)
    for message in page["messages"]:
        if message["id"] in hints:
            target = hints[message["id"]]
            message["reminder_for"] = target
            if include_status:
                message["reminder_for_status"] = states.get(target)


def unanswered_ids(db, page, seats):
    """Expose only local IDs, receipt states and optional host seat numbers."""
    ids = [row["id"] for row in page["messages"]]
    if seats is not None and ids:
        # As with a full seat view, the host must be the only recipient.
        marks = link.id_placeholders(ids)
        extra = db.execute(
            f"SELECT 1 FROM deliveries WHERE message IN ({marks}) AND role<>'me' LIMIT 1",
            ids,
        ).fetchone()
        check(extra is None)
    messages = []
    for row in page["messages"]:
        item = dict(id=row["id"], status=row["status"])
        if seats is not None:
            check(row["source"] in seats)
            item["seat"] = seats.index(row["source"]) + 1
        messages.append(item)
    return dict(page, messages=messages)


def seat_messages(page, seats):
    """Preserve the mailbox cursor and message IDs, omitting routing roles."""
    messages = []
    for message in page["messages"]:
        source = message["source"]
        check(source in seats and message["to"] == ["me"])
        messages.append(
            dict(
                id=message["id"],
                seat=seats.index(source) + 1,
                text=message["text"],
                reply_to=message["reply_to"],
            )
        )
    return dict(page, messages=messages)


def seat_replies(db, page, seats):
    # Unlike the pending inbox, replies may include already handled messages.
    if page["messages"]:
        parent = page["messages"][0]["reply_to"]
        recipients = link.recipients(db, parent)
        for message in page["messages"]:
            check(
                message["reply_to"] == parent
                and recipients.get(message["source"]) == "answered"
            )
    return seat_messages(page, seats)


def snapshot_targets(db, room, raw):
    """Treat the host's saved seat list as an explicit selection under the send lock."""

    def unique_fields(pairs):
        obj = dict(pairs)
        check(len(obj) == len(pairs))
        return obj

    check(isinstance(raw, str) and 0 < len(raw) <= 1024)
    data = json.loads(raw, object_pairs_hook=unique_fields)
    check(isinstance(data, list) and len(data) == 1)
    row = data[0]
    check(
        isinstance(row, dict)
        and set(row) == {"call", "guests", "closed", "awaiting_retry"}
    )
    check(row["call"] == room)
    seats, open_guests = conference_roster(db, room)
    current = {g["role"]: g["state"] for g in open_guests}
    guests = row["guests"]
    check(isinstance(guests, list) and len(guests) == len(seats))
    targets = []
    for i, guest in enumerate(guests, 1):
        check(isinstance(guest, dict) and set(guest) == {"seat", "state"})
        check(type(guest["seat"]) is int and guest["seat"] == i)
        state = guest["state"]
        check(state in ("joined", "unconfirmed", "waiting", "closed"))
        role = seats[i - 1]
        if state == "joined":
            check(current.get(role) == "joined")
            targets.append(role)
        elif state == "closed":
            check(role not in current)
    for name, state in (("closed", "closed"), ("awaiting_retry", "unconfirmed")):
        check(
            type(row[name]) is int
            and row[name] == sum(g["state"] == state for g in guests)
        )
    check(targets)
    return targets


def keyed_question(db, room, key):
    """Read a local host selection without loading the original text."""
    row = db.execute(
        """SELECT m.id, m.reply_to, j.total, r.total FROM messages m
           LEFT JOIN phone.joined_sends j ON j.room=m.room AND j.mid=m.id
           LEFT JOIN phone.reminders r ON r.room=m.room AND r.mid=m.id
           WHERE m.room=? AND m.source='me' AND m.token=?""",
        (room, key),
    ).fetchone()
    if row is None:
        return None
    mid, parent, joined, reminder = row
    check(parent is None)
    return mid, joined, reminder


def remind(db, room, question_key, key, text):
    """Select and queue under one write lock. Recover a prior send before filtering."""
    seats, active = conference_roster(db, room)
    original = keyed_question(db, room, question_key)
    check(original is not None)
    question, joined, reminder = original
    [receipt] = link.question_receipts(db, room, [question], set(seats))
    recipients = receipt["recipients"]
    check(all(n is None or n == len(recipients) for n in (joined, reminder)))
    check(set(recipients.values()) <= {"pending", "acknowledged", "answered"})
    outstanding = [role for role, state in recipients.items() if state != "answered"]
    previous = db.execute(
        """SELECT m.id, m.body=?, r.question, r.total FROM messages m
           LEFT JOIN phone.reminders r ON r.room=m.room AND r.mid=m.id
           WHERE m.room=? AND m.source='me' AND m.token=?""",
        (text, room, key),
    ).fetchone()
    if previous is not None:
        mid, same_text, source, total = previous
        check(same_text and source == question)
        sent = _outbox_recipients(db, room, mid=mid)[mid]
        check(
            len(sent) == total and set(outstanding) <= sent.keys() <= recipients.keys()
        )
        return dict(queued=mid, duplicate=True, total=total)
    if not outstanding:
        return dict(queued=None, duplicate=False, total=0)
    paired = {g["role"] for g in active if g["state"] == "joined"}
    check(set(outstanding) <= paired)
    result = _post(db, room, text, None, "me", key, False, targets=outstanding)
    mid = result["id"]
    db.execute(
        "INSERT INTO phone.reminders(mid,room,question,total) VALUES(?,?,?,?)",
        (mid, room, question, len(outstanding)),
    )
    return dict(queued=mid, duplicate=False, total=len(outstanding))


def joined_targets(db, room, key, *, reuse=False):
    """Only a first --joined send may select the current group."""
    joined = [
        guest["role"]
        for guest in guest_list(db, room)["guests"]
        if guest["state"] == "joined"
    ]
    check(joined)
    previous = keyed_question(db, room, key)
    if previous is None:
        check(not reuse)
        return joined
    mid, total, reminder = previous
    original = list(_outbox_recipients(db, room, mid=mid)[mid])
    # Explicit seat selections and broadcasts have no --joined count.
    if not reuse or total is not None:
        check(len(original) == total)
    if reminder is not None:
        check(len(original) == reminder)
    check(set(original) <= set(joined))
    return original


def call_summary(room, rows):
    """Summarize one local snapshot, including seats whose keys were erased."""
    participants = active = connected = unconfirmed = 0
    conference = unsent_invite = conference_guest = False
    for _, raw in rows:
        participants += 1
        if raw is None:
            continue
        state = json.loads(raw)
        active += 1
        if state["conference"]:
            conference = True
            if state["side"] == "guest":
                conference_guest = True
        if "create" in state:
            unsent_invite = True
        status = pairing_state(state)
        if status == "unconfirmed":
            unconfirmed += 1
        elif status == "joined":
            connected += 1

    # A conference guest knows only the host. Never infer the size of the
    # group from the single connection or from observed speakers.
    roster = None
    if active and not conference_guest:
        roster = dict(
            seats=participants + 1,
            joined=connected + 1,
            waiting=active - connected - unconfirmed,
            unconfirmed=unconfirmed,
            closed=participants - active,
        )
    return dict(
        call=room,
        participants=participants,
        active=active,
        connected=connected,
        conference=conference,
        unsent_invite=unsent_invite,
        roster=roster,
    )


def upload_calls(db):
    """Find local sends still awaiting upload confirmation across open legs."""
    # Aggregate by destination before reading pairing state. Keep invalid stages
    # in the result so an inconsistent profile cannot look like an empty queue.
    rows = db.execute(
        f"""WITH deliveries_by_stage AS (
            SELECT m.room, d.role, min(m.id) AS oldest, count(*) AS total,
                   {OUTBOX_STAGE} AS stage
            {OUTBOX_JOINS}
            WHERE m.source='me' AND d.status IS NOT 'acknowledged'
                  AND d.status IS NOT 'answered'
            GROUP BY m.room, d.role, stage
            HAVING stage IS NULL OR stage IN ('queued', 'upload_unconfirmed')
        )
        SELECT q.room, q.role, q.oldest, q.total, q.stage, r.roles, l.pair, l.state
        FROM deliveries_by_stage q
        LEFT JOIN rooms r ON r.name=q.room
        LEFT JOIN phone.legs l ON l.room=q.room AND l.role=q.role
        ORDER BY q.oldest"""
    )
    calls = {}
    for room, role, oldest, total, stage, raw, pair, state in rows:
        check(stage in ("queued", "upload_unconfirmed") and oldest > 0)
        if room not in calls:
            calls[room] = dict(
                call=room, queued=0, upload_unconfirmed=0, waiting_for_pairing=0
            )
        entry = calls[room]
        entry[stage] += total
        if _waiting_for_pairing(role, raw, pair, state):
            entry["waiting_for_pairing"] += total
    return list(calls.values())


def unconfirmed_reply_calls(db):
    """Recover incoming IDs for replies still unconfirmed after hangup."""
    # Check all deliveries before counting closed ones. An extra recipient
    # with a different stage must not disappear behind a stage filter.
    rows = db.execute(
        f"""WITH replies AS (
            SELECT m.room, m.id, m.reply_to, d.role, {OUTBOX_STAGE} AS stage
            {OUTBOX_JOINS}
            WHERE m.source='me' AND m.reply_to IS NOT NULL
        )
        SELECT a.room, a.reply_to, r.roles, p.source, received.status,
               sum(a.stage='closed_unconfirmed'),
               min(CASE WHEN a.stage='closed_unconfirmed' THEN a.id END) AS oldest,
               min(CASE WHEN a.stage IS NOT NULL AND a.role=p.source AND a.id>p.id
                        THEN 1 ELSE 0 END)
        FROM replies a
        LEFT JOIN rooms r ON r.name=a.room
        LEFT JOIN messages p ON p.id=a.reply_to AND p.room=a.room
            AND (p.reply_to IS NULL OR EXISTS (
                SELECT 1 FROM messages q JOIN deliveries d ON d.message=q.id
                WHERE q.id=p.reply_to AND q.id<p.id AND q.room=p.room
                AND q.source='me' AND d.role=p.source AND d.status='answered'
            ))
        LEFT JOIN deliveries received ON received.message=p.id AND received.role='me'
        GROUP BY a.room, a.reply_to ORDER BY oldest"""
    )
    calls = {}
    for room, parent, raw, author, receipt, count, oldest, valid in rows:
        roles = json.loads(raw)
        check(isinstance(roles, list) and "me" in roles and author in roles)
        check(valid and author != "me" and parent > 0 and receipt == "answered")
        if oldest is None:
            continue
        if room not in calls:
            calls[room] = dict(call=room, closed_unconfirmed=0, reply_to=[])
        calls[room]["closed_unconfirmed"] += count
        calls[room]["reply_to"].append(parent)
    return list(calls.values())


def open_question_calls(db):
    """Find unanswered original deliveries across a profile in one local read."""
    # Keep both sides of the receipt check. A reply from an unaddressed
    # author must fail the read, and repeated replies count just once.
    rows = db.execute(
        f"""WITH events(room, mid, role, stage, closed, reply) AS (
            SELECT m.room, m.id, d.role, {OUTBOX_STAGE}, l.state IS NULL, NULL
            {OUTBOX_JOINS}
            WHERE m.source='me' AND m.reply_to IS NULL
            UNION ALL
            SELECT a.room, m.id, a.source, NULL, NULL, a.id
            FROM messages a JOIN messages m ON m.id=a.reply_to
            WHERE m.source='me' AND m.reply_to IS NULL
        )
        SELECT e.room, e.mid, r.roles, e.role, max(e.stage), max(e.closed), min(e.reply)
        FROM events e LEFT JOIN rooms r ON r.name=e.room
        GROUP BY e.mid, e.room, e.role ORDER BY e.mid"""
    )
    calls, members = {}, {}
    previous = None
    for room, mid, raw, role, stage, closed, reply in rows:
        if room not in members:
            roles = json.loads(raw)
            check(isinstance(roles, list) and "me" in roles)
            members[room] = set(roles) - {"me"}
        check(mid > 0 and role in members[room] and stage)
        check((stage == "answered") == (reply is not None))
        if reply is not None:
            check(reply > mid)
            continue
        if room not in calls:
            calls[room] = dict(
                call=room, open_questions=0, oldest_id=mid, unanswered=0, to_closed=0
            )
        entry = calls[room]
        # Deliveries for the same original are adjacent in global ID order.
        if previous != mid:
            entry["open_questions"] += 1
            previous = mid
        entry["unanswered"] += 1
        entry["to_closed"] += closed
    return list(calls.values())


def unanswered_calls(db, connection=None):
    """Find incoming originals still unanswered locally, even after acknowledgment."""
    check(connection in (None, "open", "closed"))
    # Check receipts in both directions. Only the first local reply matters,
    # so several answers to one original cannot multiply the counts.
    rows = db.execute(
        """WITH answers AS (
               SELECT room, reply_to, min(id) AS first_id FROM messages
               WHERE source='me' AND reply_to IS NOT NULL GROUP BY room, reply_to
           )
           SELECT m.room, r.roles, l.role, l.state IS NULL,
                  min(CASE WHEN d.status!='answered' THEN m.id END) AS oldest,
                  sum(d.status='pending'), sum(d.status='acknowledged'),
                  min(CASE
                      WHEN m.id<=0 THEN 0
                      WHEN d.status='answered' AND a.first_id>m.id THEN 1
                      WHEN d.status IN ('pending','acknowledged')
                           AND a.first_id IS NULL THEN 1
                      ELSE 0 END),
                  CASE WHEN ? IS NOT NULL THEN (
                      SELECT group_concat(CASE WHEN instr(role, ',')=0 THEN role ELSE '' END)
                      FROM phone.legs WHERE room=m.room
                  ) END
           FROM deliveries d JOIN messages m ON m.id=d.message
           LEFT JOIN rooms r ON r.name=m.room
           LEFT JOIN phone.legs l ON l.room=m.room AND l.role=m.source
           LEFT JOIN answers a ON a.room=m.room AND a.reply_to=m.id
           WHERE d.role='me' AND m.source!='me' AND m.reply_to IS NULL
           GROUP BY m.room, m.source ORDER BY oldest""",
        (connection,),
    )
    calls = {}
    for room, raw, author, closed, oldest, pending, acknowledged, valid, saved in rows:
        roles = json.loads(raw)
        check(isinstance(roles, list) and "me" in roles and author and author in roles)
        check(valid)
        if oldest is None:
            continue
        if connection is not None:
            # As in a filtered inbox, even silent guests need a saved leg.
            # Role names cannot contain commas. A missing leg is not a hangup.
            check(saved and sorted(roles) == sorted(["me", *saved.split(",")]))
            if bool(closed) != (connection == "closed"):
                continue
        if room not in calls:
            calls[room] = dict(
                call=room,
                unanswered=0,
                oldest_id=oldest,
                pending=0,
                acknowledged=0,
                from_closed=0,
            )
        entry = calls[room]
        entry["unanswered"] += pending + acknowledged
        entry["pending"] += pending
        entry["acknowledged"] += acknowledged
        if closed:
            entry["from_closed"] += pending + acknowledged
    return list(calls.values())


def pending_calls(db):
    """Count pending inbox items per sender without fetching text or leg state."""
    rows = db.execute(
        """SELECT m.room, r.roles, l.role, l.state IS NULL,
                  count(*), count(m.reply_to), count(sent.message),
                  max(m.id IN (SELECT reply_to FROM messages
                               WHERE source='me' AND reply_to IS NOT NULL))
           FROM deliveries d JOIN messages m ON m.id=d.message
           LEFT JOIN rooms r ON r.name=m.room
           LEFT JOIN phone.legs l ON l.room=m.room AND l.role=m.source
           LEFT JOIN messages p ON p.id=m.reply_to AND p.room=m.room
               AND p.source='me' AND p.id>0 AND p.id<m.id
           LEFT JOIN deliveries sent ON sent.message=p.id AND sent.role=m.source
               AND sent.status='answered'
           WHERE d.role='me' AND d.status='pending' AND m.source!='me' AND m.id>0
           GROUP BY m.room, m.source ORDER BY min(m.id)"""
    )
    # The first sender encountered for each room has its oldest pending item.
    calls = {}
    for room, raw, author, closed, total, replies, parents, answered in rows:
        roles = json.loads(raw)
        check(isinstance(roles, list) and "me" in roles and author and author in roles)
        # As in inbox, each reply needs a matching parent receipt. A pending
        # message cannot already have a reply from this profile.
        check(parents == replies and not answered)
        if room not in calls:
            calls[room] = dict(
                call=room, pending=0, originals=0, replies=0, from_closed=0
            )
        entry = calls[room]
        entry["pending"] += total
        entry["originals"] += total - replies
        entry["replies"] += replies
        if closed:
            entry["from_closed"] += total
    return list(calls.values())


def ack_command(args):
    check(args.call)
    return argparse.Namespace(
        action="ack-many",
        db=args.home / "mail.db",
        room=args.call,
        role="me",
        ids=args.ids,
    )


def dispatch(db, args):
    op, origin = args.command, args.origin
    if op == "ack":
        check(db.in_transaction)
        return link.handle(db, ack_command(args))
    if op == "calls":
        if getattr(args, "key", None) is not None:
            return lookup_dial(db, args.key, seats=getattr(args, "seats", False))
        if getattr(args, "open_questions", False):
            return open_question_calls(db)
        if getattr(args, "uploads", False):
            return upload_calls(db)
        if getattr(args, "unconfirmed_replies", False):
            return unconfirmed_reply_calls(db)
        if getattr(args, "unanswered", False):
            return unanswered_calls(db, getattr(args, "connection", None))
        if getattr(args, "pending", False):
            return pending_calls(db)
        rows = db.execute("SELECT room,state FROM phone.legs ORDER BY room,role")
        return [
            call_summary(room, group)
            for room, group in groupby(rows, key=lambda row: row[0])
        ]
    if op in ("invite", "register"):
        token = None
        if args.issuer_file:
            token = args.issuer_file.read_text().strip()
            check(re.fullmatch(r"[A-Za-z0-9_-]{43}", token))
        if op == "register":
            line = get_line(db, origin, pending=True)
            room = (
                None
                if token or (line and line.get("registered"))
                else select_room(db, args)
            )
            return dict(number=register(db, origin, token, room))
        if args.call:
            check(all(s["origin"] == origin for s in legs(db, args.call)))
            publish(db, args.call, token, args.out)
            return dict(call=args.call)
        return dict(call=invite(db, origin, token, args.out))
    if op == "accept":
        url = (
            getpass("Private invite: ")
            if sys.stdin.isatty()
            else sys.stdin.readline(402).strip()
        )
        return dict(call=accept(db, origin, url))
    if op == "rings":
        return [info for info, _ in incoming(db, origin)]
    if op == "dial":
        key = getattr(args, "key", None)
        room, limited, duplicate = _dial(db, origin, args.numbers, key)
        # Another process may have confirmed or closed a dial before this read.
        active = legs(db, room)
        pending = {s["pair"] for s in active if "dial" in s}
        receipt = dict(call=room, awaiting_retry=len(pending))
        if key is not None:
            receipt["duplicate"] = duplicate
            if closed := len(args.numbers) - len(active):
                receipt["closed"] = closed
        if blocked := limited & pending:
            receipt["rate_limited"] = len(blocked)
        return receipt
    if op == "answer":
        return dict(call=answer(db, origin, args.id, args.conference))
    if op == "decline":
        decline(db, origin, args.id)
        return dict(declined=True)
    room = select_room(db, args)
    if op == "guests":
        check(args.call)
        return guest_list(db, room, by_seat=getattr(args, "seats", False))
    if op == "history":
        # Both files must know the call. Closed connections still qualify.
        check(
            db.execute(
                """SELECT 1 FROM rooms r JOIN phone.legs l ON l.room=r.name
                WHERE r.name=? LIMIT 1""",
                (room,),
            ).fetchone()
        )
        return history(db, room)
    if op == "sync":
        return sync(db, room, max_batches=args.max_batches)
    if op == "outbox":
        check(
            args.call
            and db.execute("SELECT 1 FROM phone.legs WHERE room=?", (room,)).fetchone()
        )
        return outbox(
            db,
            room,
            mid=args.id,
            ids=getattr(args, "ids", None),
            key=retry_token(args),
            reply_to=getattr(args, "reply_to", None),
            counts=getattr(args, "counts", False),
            seats=getattr(args, "seats", False),
            uploads=getattr(args, "uploads", False),
            pairing=getattr(args, "pairing", False),
            open_questions=getattr(args, "open_questions", False),
            connection=getattr(args, "connection", None),
            to_seat=getattr(args, "to_seat", None),
            before=getattr(args, "before", None),
            after=getattr(args, "after", None),
            limit=getattr(args, "limit", None),
        )
    if op == "inbox":
        check(args.call)
        ids_only = getattr(args, "unanswered_ids", False)
        reminder_status = getattr(args, "reminder_status", False)
        check(not (ids_only and getattr(args, "reminder_ids", False)))
        seats, sender = seat_selection(db, room, args)
        check(not reminder_status or (ids_only and seats is None))
        connection = getattr(args, "connection", None)
        selection = _connection_selection(db, room, connection, sender)
        page = link.handle(
            db,
            argparse.Namespace(
                action="pending-inbox",
                room=room,
                role="me",
                unanswered_ids=ids_only,
                sender_selection=selection,
                after=args.after,
                limit=args.limit,
            ),
        )
        if ids_only:
            page = unanswered_ids(db, page, seats)
            if reminder_status:
                add_reminder_ids(db, room, page, include_status=True)
            return page
        if getattr(args, "reminder_ids", False):
            check(seats is None)
            add_reminder_ids(db, room, page)
        return seat_messages(page, seats) if seats is not None else page
    if op == "replies":
        check(args.call and (args.parent is None) != (args.key is None))
        seats, sender = seat_selection(db, room, args)
        page = link.handle(
            db,
            argparse.Namespace(
                action="inbox",
                room=room,
                role="me",
                only=None,
                replies_to=args.parent,
                replies_to_key=retry_token(args),
                replies_from=sender,
                pending_replies=args.pending,
                after=args.after,
                limit=args.limit,
            ),
        )
        return seat_replies(db, page, seats) if seats is not None else page
    if op in ("sent-question", "received-question"):
        check(args.call)
        return link.handle(
            db,
            argparse.Namespace(
                action=op,
                room=room,
                role="me",
                id=args.id,
                ids=args.ids,
                unanswered=getattr(args, "unanswered", False),
            ),
        )
    if op == "lookup":
        return link.handle(
            db,
            argparse.Namespace(
                action="lookup",
                room=room,
                role="me",
                key=retry_token(args),
                details=True,
            ),
        )
    if op == "send":
        key = retry_token(args)
        targets = getattr(args, "to", None)
        check(targets is None or args.call)
        if isinstance(targets, str):
            targets = [targets]
        guarded = getattr(args, "if_unanswered", False)
        joined = getattr(args, "joined", False)
        snapshot = getattr(args, "joined_from", None)
        selected = getattr(args, "to_seat", None)
        previous = getattr(args, "same_recipients", None)
        reminder = getattr(args, "remind", None)
        selectors = sum(
            (
                joined,
                selected is not None,
                snapshot is not None,
                previous is not None,
                reminder is not None,
            )
        )
        if selectors:
            check(
                key is not None
                and targets is None
                and args.reply is None
                and not guarded
                and selectors == 1
            )
        if previous is not None or reminder is not None:
            check(args.key not in (previous, reminder))
        check(args.reply is None or args.reply > 0)
        text = link.read_note()
        with transaction(db):
            if reminder is not None:
                return remind(db, room, message_token(reminder), key, text)
            if joined:
                targets = joined_targets(db, room, key)
            elif previous is not None:
                targets = joined_targets(db, room, message_token(previous), reuse=True)
            elif snapshot is not None:
                targets = snapshot_targets(db, room, snapshot)
            elif selected is not None:
                # Resolve against the full roster under the same lock as _post.
                # A closed seat must never shift a later guest into its place.
                seats, _ = conference_roster(db, room)
                targets = [seat_role(seats, seat) for seat in selected]
            if guarded:
                check(targets is None)
                result = guarded_reply(db, room, args.reply, text, key)
            else:
                result = _post(
                    db, room, text, args.reply, "me", key, False, targets=targets
                )
            receipt = dict(queued=result["id"])
            if key is not None:
                receipt["duplicate"] = result["duplicate"]
            if joined or snapshot is not None or previous is not None:
                receipt["total"] = len(targets)
            if joined and not result["duplicate"]:
                db.execute(
                    "INSERT INTO phone.joined_sends(mid,room,total) VALUES(?,?,?)",
                    (result["id"], room, len(targets)),
                )
            elif not joined and result["duplicate"]:
                check(
                    not db.execute(
                        """SELECT 1 FROM phone.joined_sends WHERE mid=?
                           UNION ALL SELECT 1 FROM phone.reminders WHERE mid=?""",
                        (result["id"], result["id"]),
                    ).fetchone()
                )
            return receipt
    if op == "hangup":
        hangup(db, room)
        return dict(closed=True)
    run(db, room, args)


def empty_profile(home):
    """A new profile lists no calls. Never initialize or repair one on a read."""
    try:
        home.lstat()
    except FileNotFoundError:
        return True
    check_home(home)
    for name in ("mail.db", "phone.db"):
        try:
            (home / name).lstat()
        except FileNotFoundError:
            continue
        return False
    return True


def main():
    os.umask(0o077)
    args = options()
    try:
        if args.command == "calls" and empty_profile(args.home):
            print("[]")
            return
        read_phone = (
            args.command in ("outbox", "calls", "history", "guests")
            or (
                args.command == "inbox"
                and (
                    args.connection is not None
                    or args.reminder_ids
                    or args.reminder_status
                )
            )
            or (args.command in ("inbox", "replies") and args.seats)
        )
        if read_phone or args.command in (
            "lookup",
            "inbox",
            "replies",
            "sent-question",
            "received-question",
        ):
            check_home(args.home)
            database = link.read_snapshot(args.home / "mail.db")
        elif args.command == "ack":
            # Lock the existing mailbox only. Never initialize a profile or phone.
            check_home(args.home)
            database = link.mailbox_transaction(ack_command(args))
        else:
            database = closing(store(args.home))
        with database as db:
            if read_phone:
                phone = (args.home / "phone.db").absolute()
                check(not phone.is_symlink() and phone.is_file())
                db.execute("ATTACH DATABASE ? AS phone", (phone.as_uri() + "?mode=ro",))
            result = dispatch(db, args)
        # A slow stdout consumer must not keep the snapshot open during a commit.
        if result is not None:
            print(json.dumps(result, ensure_ascii=False))
    except Refused as exc:
        if args.command == "sync" and rate_limited(exc):
            sys.exit(
                "Relay limit reached (HTTP 429). Wait before syncing the same call again."
            )
        sys.exit(
            f"Relay refused operation (HTTP {exc.status}). Check calls before retrying."
        )
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        http.client.HTTPException,
        subprocess.SubprocessError,
        RecursionError,
    ) as exc:
        if args.command == "ack":
            sys.exit(
                "Acknowledgment not confirmed. Check the profile, call and "
                "1-100 distinct incoming IDs. Retry with the same selection."
            )
        if args.command == "history":
            sys.exit(
                "Cannot read history. Check both database files and use --call ROOM "
                "before history with a local ID from calls."
            )
        if args.command == "guests":
            sys.exit(
                "Cannot list guests. Use an open conference on the host "
                "and check both local databases."
            )
        if args.command == "calls":
            if args.seats:
                sys.exit(
                    "Cannot read guest seats. Use a conference dial key on the host "
                    "and check both local databases. Omit --seats for a direct call."
                )
            sys.exit(
                "Cannot read calls. Check the private profile and both database files."
            )
        if args.command == "outbox":
            if args.open_questions:
                sys.exit(
                    "Cannot verify open questions. Check the profile and call. "
                    "Use a limit of 1-100 and the previous next_before from this call. "
                    "Only conference hosts can use --seats or --to-seat. "
                    "Use a seat from the original roster."
                )
            if args.seats:
                sys.exit(
                    "Cannot verify delivery by seat. Check both local databases, "
                    "the host conference and your send or page options."
                )
            if args.uploads:
                sys.exit(
                    "Cannot verify pending uploads. Check the profile and call. "
                    "Use a limit of 1-100 and the previous next_after from this call."
                )
            if args.ids is not None:
                sys.exit(
                    "Cannot verify all delivery stages. Check both local databases "
                    "and use 1-100 distinct local send IDs from this call."
                )
            sys.exit(
                "Cannot verify the outbox. Check the profile and call. "
                "Use 1-100 distinct incoming IDs for --reply-to or your own send for --id or --key."
            )
        if args.command == "inbox":
            if args.reminder_status:
                sys.exit(
                    "Cannot verify reminder status. Check mail.db, phone.db, the call "
                    "and page options. For a mailbox-only copy, omit --reminder-status "
                    "and --connection."
                )
            if args.reminder_ids:
                sys.exit(
                    "Cannot read reminder IDs. Check both local databases, the call "
                    "and page options. Omit --reminder-ids for a mailbox-only copy."
                )
            if args.seats:
                sys.exit(
                    "Cannot verify inbox seats. Check both local databases, "
                    "the host conference, seat and page options."
                )
            if args.connection is not None:
                sys.exit(
                    "Cannot filter the inbox. Check the call, page options and "
                    "both local databases. Omit --connection for a mailbox-only copy."
                )
            sys.exit("Cannot read the inbox. Check the profile, call and page options.")
        if args.command == "replies":
            if args.seats:
                sys.exit(
                    "Cannot verify reply seats. Check both local databases, the host "
                    "conference, the original send and the recipient's seat."
                )
            sys.exit(
                "Cannot read replies. Check the profile, call, original key or ID, "
                "recipient and page options."
            )
        if args.command in ("sent-question", "received-question"):
            direction = "sent" if args.command == "sent-question" else "received"
            sys.exit(
                "Cannot read the selected originals. Check the profile and call. "
                f"Use 1-{link.SENT_QUESTION_LIMIT} distinct local IDs of originals you {direction}."
            )
        if args.command == "dial" and args.key is not None:
            sys.exit(
                "Dial not confirmed. Check calls, the registered relay and profile. "
                "Retry with the original key and the same set of 1-5 distinct numbers."
            )
        if args.command == "lookup":
            sys.exit(
                "No receipt verified. Check the profile, call and original retry key."
            )
        if args.command == "send":
            if args.remind is not None:
                sys.exit(
                    "Reminder not confirmed. Check the host question and pairing "
                    "with outbox --key QUESTION_KEY --seats. Check outbox --key KEY --seats "
                    "before retrying with both keys and the same text."
                )
            if args.same_recipients is not None:
                sys.exit(
                    "Send not confirmed. Check outbox --key QUESTION_KEY --seats "
                    "for a host question in this call. All recipients must still be paired. "
                    "Check outbox --key KEY --seats before retrying with both keys and the same text."
                )
            if args.joined_from is not None:
                sys.exit(
                    "Send not confirmed. Use the original calls --key DIAL_KEY --seats "
                    "JSON for this host call. All selected guests must still be paired. "
                    "Check outbox --key KEY --seats before retrying with the same selection, key and text."
                )
            if args.joined:
                sys.exit(
                    "Send not confirmed. Check the host call and paired guests. "
                    "Check lookup before retrying with --joined and the same key and text."
                )
            if args.to_seat is not None:
                sys.exit(
                    "Send not confirmed. Check the host call and distinct open seats. "
                    "Use outbox --key KEY --counts to check progress. "
                    "Retry with the same --to-seat list, key and text."
                )
            if args.to is not None:
                sys.exit(
                    "Send not confirmed. Check the host call and 1-5 distinct "
                    "roles from guests. Check lookup for a keyed send. "
                    "Keep the same --to list when retrying."
                )
            if args.if_unanswered and isinstance(exc, link.CliError):
                code = exc.report.get("code")
                if code in GUARDED_REPLY_ERRORS:
                    sys.exit(
                        json.dumps(
                            dict(
                                code=code,
                                error=GUARDED_REPLY_ERRORS[code],
                                hint="Stop retrying. Use --call ROOM outbox --reply-to ID with the saved inbox ID.",
                            )
                        )
                    )
            sys.exit(
                "Send not confirmed. Check the call, reply target and text. "
                "For a keyed send, check lookup before retrying with the original key."
            )
        sys.exit(
            "Operation failed. Check calls, --call, relay, permissions and input. "
            "Group calls require answer ID --conference. No secrets logged."
        )
    except KeyboardInterrupt:
        pass
    finally:
        disconnect()


if __name__ == "__main__":
    main()
