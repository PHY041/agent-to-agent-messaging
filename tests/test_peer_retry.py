"""Retry offline peer sends from a new CLI process after losing stdout."""

from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from importlib.util import find_spec
from io import StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

if find_spec("cryptography") is None:
    raise unittest.SkipTest("Optional cryptography dependency missing")

import peer


class PeerRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = peer.store(self.home)
        self.addCleanup(self.db.close)
        self.room = self.new_call()
        self.call = ("--call", self.room)

    def new_call(self):
        return peer.add_call(self.db, [dict(pair=peer.wire.new_id(), role="friend")])

    def invoke(self, *args, text, lose=False, profile=None):
        return subprocess.run(
            [
                sys.executable,
                "-B",
                peer.__file__,
                "--home",
                profile or self.home,
                *args,
            ],
            cwd=self.home,
            env={"HOME": str(self.home), "TMPDIR": str(self.home), "PYTHONUTF8": "1"},
            input=text + "\n",
            text=True,
            encoding="utf-8",
            stdout=subprocess.DEVNULL if lose else subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )

    def cli(self, *args, text="draft two", reject=False, lose=False, profile=None):
        result = self.invoke(*args, text=text, lose=lose, profile=profile)
        if reject:
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn(text, result.stderr)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        if not lose:
            return json.loads(result.stdout)

    def test_lost_send_receipt_and_local_lookup_are_scoped_to_one_call(self):
        send = (*self.call, "send", "--key", "review:2")
        self.cli(*send, lose=True)
        self.assertEqual(self.cli(*send), {"queued": 1, "duplicate": True})
        with peer.transaction(self.db):
            reply = peer.post(self.db, self.room, "ok", 1, source="friend")
        lookup = ("lookup", "--key", "review:2")
        self.cli(*lookup, reject=True)
        self.cli(*self.call, *lookup, "--key", "review:2", reject=True)
        self.assertEqual(
            self.cli(*self.call, *lookup),
            dict(
                id=1,
                reply_to=None,
                recipients={"friend": "answered"},
                reply_ids={"friend": [reply]},
            ),
        )
        other = self.new_call()
        self.cli("--call", other, *lookup, reject=True)
        result = self.cli("--call", other, "send", "--key", "review:2")
        self.assertEqual(result, {"queued": 3, "duplicate": False})

    @staticmethod
    def dialed_leg(index, *, side="owner", conference=True, ready=True):
        number = f"{index:024d}"
        return dict(
            pair=peer.wire.new_id(),
            role="n" + number,
            number=number,
            side=side,
            conference=conference,
            ready=ready,
        )

    def dial_target(self):
        origin = "https://relay.invalid"
        with patch.object(peer, "request", return_value={"ok": True}):
            peer.register(self.db, origin, peer.wire.new_token())
        guest = peer.wire.make_line(origin)
        args = Namespace(
            command="dial", origin=origin, numbers=[guest["number"]], key="review-1"
        )
        return args, guest["key"]

    def test_dial_key_concurrent_resolution_commits_only_one_invitation(self):
        args, public_key = self.dial_target()
        resolving = Barrier(2, timeout=10)
        rings = []

        def request(origin, op, token, data):
            if op == "resolve":
                resolving.wait()
                return dict(key=public_key)
            self.assertEqual(op, "dial")
            rings.append(data["pair"])
            raise TimeoutError

        def attempt():
            with closing(peer.store(self.home)) as db:
                return peer.dispatch(db, args)

        with (
            patch.object(peer, "request", request),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            attempts = [pool.submit(attempt) for _ in range(2)]
            results = [task.result() for task in attempts]
        room = results[0]["call"]
        self.assertCountEqual(
            results,
            [
                dict(call=room, awaiting_retry=1, duplicate=flag)
                for flag in (True, False)
            ],
        )
        self.assertEqual(rings, [s["pair"] for s in peer.legs(self.db, room)])
        self.assertEqual(len(rings), 1)

    def test_dial_key_recovers_closed_call_from_cli_without_reopening_it(self):
        args, public_key = self.dial_target()
        with patch.object(
            peer, "request", side_effect=[dict(key=public_key), TimeoutError()]
        ):
            first = peer.dispatch(self.db, args)
        room = first["call"]
        command = ("--origin", args.origin, "dial", *args.numbers, "--key", args.key)
        self.assertEqual(
            self.cli(*command), dict(call=room, duplicate=True, awaiting_retry=1)
        )
        peer.disable(self.db, peer.legs(self.db, room)[0])
        self.assertEqual(
            self.cli(*command),
            dict(call=room, duplicate=True, awaiting_retry=0, closed=1),
        )
        self.assertEqual(peer.legs(self.db, room), [])
        with patch.object(
            peer, "request", side_effect=[dict(key=public_key), TimeoutError()]
        ):
            new_room = peer.dial(self.db, args.origin, args.numbers, key="review-2")
        self.assertNotEqual(new_room, room)

    def test_dial_key_checks_numbers_relay_and_both_stores_before_network(self):
        args, public_key = self.dial_target()
        with patch.object(
            peer, "request", side_effect=[dict(key=public_key), TimeoutError()]
        ):
            room = peer.dispatch(self.db, args)["call"]
        other = peer.wire.make_line(args.origin)["number"]
        with patch.object(
            peer, "request", side_effect=AssertionError("Unexpected relay request")
        ):
            for numbers in ([other], [*args.numbers, other], args.numbers * 2):
                with self.assertRaises(ValueError):
                    peer.dial(self.db, args.origin, numbers, key=args.key)
            with self.assertRaises(ValueError):
                peer.dial(self.db, "https://other.invalid", args.numbers, key=args.key)
            self.db.execute("DELETE FROM phone.legs WHERE room=?", (room,))
            with self.assertRaises(ValueError):
                peer.dispatch(self.db, args)

    def test_dial_key_failure_rolls_back_room_before_ringing(self):
        args, public_key = self.dial_target()
        self.db.execute(
            """CREATE TRIGGER phone.fail_key BEFORE INSERT ON dial_keys
               BEGIN SELECT RAISE(ABORT, 'unavailable'); END"""
        )
        with patch.object(
            peer, "request", return_value=dict(key=public_key)
        ) as request:
            with self.assertRaises(sqlite3.IntegrityError):
                peer.dispatch(self.db, args)
        self.assertEqual([c.args[1] for c in request.call_args_list], ["resolve"])
        self.assertEqual(
            self.db.execute("SELECT name FROM rooms").fetchall(), [(self.room,)]
        )
        self.assertEqual(
            self.db.execute("SELECT room FROM phone.legs").fetchall(), [(self.room,)]
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM phone.dial_keys").fetchone(), (0,)
        )

    def test_dial_key_rejects_ambiguous_options_before_creating_a_profile(self):
        profile = self.home / "unused"
        dial = ("dial", "0" * 24)
        for options in (
            (*dial, "--key", ""),
            (*dial, "--key", "bad key"),
            (*dial, "--key", "a" * 124),
            (*dial, "--key", "a", "--key", "b"),
            (*dial, "--ke", "review"),
            (*self.call, *dial, "--key", "review"),
        ):
            self.cli(*options, reject=True, profile=profile)
            self.assertFalse(profile.exists())
        error = self.cli(*dial, "--key", "review", reject=True)
        self.assertIn("Retry with the original key", error)
        self.assertNotIn("review", error)
        self.assertNotIn("0" * 24, error)

    def test_calls_key_only_reads_saved_dials_without_numbers_or_retry(self):
        args, public_key = self.dial_target()
        with patch.object(
            peer, "request", side_effect=[dict(key=public_key), TimeoutError()]
        ):
            room = peer.dispatch(self.db, args)["call"]
        read = ("calls", "--key", args.key)
        expected = [dict(call=room, awaiting_retry=1, closed=0)]
        files = [self.home / name for name in ("mail.db", "phone.db")]
        before = [f.read_bytes() for f in files]
        with patch.object(
            peer, "request", side_effect=AssertionError("network access")
        ):
            self.assertEqual(peer.lookup_dial(self.db, args.key), expected)
            self.assertEqual(peer.lookup_dial(self.db, "missing"), [])
        self.assertEqual(self.cli(*read), expected)
        self.assertEqual(self.cli("calls", "--key", "review-01"), [])
        self.assertEqual([f.read_bytes() for f in files], before)
        with peer.transaction(self.db):
            peer.disable(self.db, peer.legs(self.db, room)[0])
            self.assertEqual(self.cli(*read), expected)
        self.assertEqual(self.cli(*read), [dict(call=room, awaiting_retry=0, closed=1)])
        self.db.execute("DELETE FROM phone.legs WHERE room=?", (room,))
        self.cli(*read, reject=True)

    def test_calls_key_does_not_create_a_profile_or_upgrade_an_old_one(self):
        read = ("calls", "--key", "review-1")
        fresh = self.home / "empty"
        self.assertEqual(self.cli(*read, profile=fresh), [])
        for invalid in (
            (*read, "--key", "other"),
            (*read, "--pending"),
            (*read, "--uploads"),
            (*read, "--open-questions"),
            (*self.call, *read),
            ("calls", "--key", "bad key"),
        ):
            self.cli(*invalid, reject=True, profile=fresh)
        self.assertFalse(fresh.exists())
        self.db.execute("DROP TABLE phone.dial_keys")
        phone = self.home / "phone.db"
        previous = phone.read_bytes()
        self.assertEqual(self.cli(*read), [])
        self.assertEqual(phone.read_bytes(), previous)

    def test_calls_key_seats_show_all_original_positions_in_one_snapshot(self):
        joined = self.dialed_leg(2)
        waiting = self.dialed_leg(3, ready=False)
        retry = dict(self.dialed_leg(4, ready=False), dial={"box": "private"})
        first = self.dialed_leg(1)
        room = peer.add_call(self.db, [waiting, first, retry, joined])
        self.db.execute("INSERT INTO phone.dial_keys VALUES ('review',?)", (room,))
        peer.disable(self.db, first)
        read = ("calls", "--key", "review")
        original = dict(call=room, awaiting_retry=1, closed=1)
        guests = [
            dict(seat=1, state="closed"),
            dict(seat=2, state="joined"),
            dict(seat=3, state="waiting"),
            dict(seat=4, state="unconfirmed"),
        ]
        self.assertEqual(self.cli(*read), [original])
        files = [self.home / name for name in ("phone.db", "mail.db")]
        before = [f.read_bytes() for f in files]
        self.assertEqual(self.cli(*read, "--seats"), [dict(original, guests=guests)])
        self.assertEqual([f.read_bytes() for f in files], before)
        with peer.transaction(self.db):
            for state in (joined, waiting, retry):
                peer.disable(self.db, state)
            self.assertEqual(
                self.cli(*read, "--seats"), [dict(original, guests=guests)]
            )
        closed = [dict(seat=i, state="closed") for i in range(1, 5)]
        self.assertEqual(
            self.cli(*read, "--seats"),
            [dict(call=room, awaiting_retry=0, closed=4, guests=closed)],
        )
        self.db.execute("DELETE FROM phone.legs WHERE pair=?", (first["pair"],))
        self.cli(*read, "--seats", reject=True)

    def test_calls_key_seats_require_a_conference_and_never_guess_a_key(self):
        fresh = self.home / "unused"
        read = ("calls", "--seats", "--key", "review")
        self.assertEqual(self.cli(*read, profile=fresh), [])
        for invalid in (
            ("calls", "--seats"),
            ("calls", "--seats", "--pending"),
            ("calls", "--seats", "--uploads"),
            ("calls", "--seats", "--open-questions"),
            (*self.call, *read),
        ):
            self.cli(*invalid, profile=fresh, reject=True)
        self.assertFalse(fresh.exists())
        self.assertEqual(self.cli(*read), [])
        room = peer.add_call(self.db, [self.dialed_leg(1, conference=False)])
        self.db.execute("INSERT INTO phone.dial_keys VALUES ('review',?)", (room,))
        error = self.cli(*read, reject=True)
        self.assertIn("conference", error)
        self.assertNotIn(room, error)
        self.assertNotIn("review", error)
        self.db.execute("DROP TABLE phone.dial_keys")
        self.assertEqual(self.cli(*read), [])

    def test_calls_key_seats_reject_malformed_guest_states_as_a_unit(self):
        first, last = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [first, last])
        self.db.execute("INSERT INTO phone.dial_keys VALUES ('review',?)", (room,))
        read = ("calls", "--key", "review", "--seats")
        self.assertEqual(len(self.cli(*read)[0]["guests"]), 2)
        for change in (dict(ready=1), dict(side="guest"), dict(pending={})):
            peer.save(self.db, dict(last, **change))
            error = self.cli(*read, reject=True)
            self.assertNotIn(first["number"], error)
            self.assertNotIn(last["number"], error)
            self.assertNotIn(room, error)

    def test_peer_rate_limit_counts_only_dials_still_pending_on_this_call(self):
        a, b = [dict(self.dialed_leg(i, ready=False), dial={}) for i in (1, 2)]
        room = peer.add_call(self.db, [a, b])
        args = Namespace(
            command="dial",
            origin="https://relay.invalid",
            numbers=[a["number"], b["number"]],
        )
        with patch.object(peer, "_dial", return_value=(room, {a["pair"]}, False)):
            self.assertEqual(
                peer.dispatch(self.db, args),
                dict(call=room, awaiting_retry=2, rate_limited=1),
            )
            # A second client saved the confirmation before the receipt was read.
            del a["dial"]
            peer.save(self.db, a)
            self.assertEqual(
                peer.dispatch(self.db, args), dict(call=room, awaiting_retry=1)
            )
            peer.disable(self.db, b)
            self.assertEqual(
                peer.dispatch(self.db, args), dict(call=room, awaiting_retry=0)
            )

    def test_peer_rate_limit_counts_only_http_429_among_failed_connections(self):
        guests = [self.dialed_leg(i) for i in range(1, 5)]
        room = peer.add_call(self.db, guests)
        errors = [
            peer.Refused(429),
            TimeoutError("Private 429"),
            peer.Refused(503),
            peer.Refused(429),
        ]
        with patch.object(peer, "api", side_effect=errors):
            result = peer.sync(self.db, room)
        self.assertEqual((result["failed"], result["rate_limited"]), (4, 2))
        for private in ("Private", room, *(s["number"] for s in guests)):
            self.assertNotIn(private, json.dumps(result))
        with patch.object(peer, "api", side_effect=TimeoutError("429")):
            retry = peer.sync(self.db, room)
        self.assertEqual(retry["failed"], 4)
        self.assertNotIn("rate_limited", retry)

    def test_peer_rate_limit_single_sync_keeps_the_failure_and_suggests_waiting(self):
        argv = ["peer.py", "--home", str(self.home), *self.call, "sync"]
        with (
            patch("sys.argv", argv),
            patch.object(peer, "sync", side_effect=peer.Refused(429)),
            self.assertRaises(SystemExit) as stopped,
        ):
            peer.main()
        self.assertIn("HTTP 429", str(stopped.exception))
        self.assertIn("same call", str(stopped.exception))
        self.assertNotIn(self.room, str(stopped.exception))

    def test_peer_rate_limit_single_worker_keeps_retry_delays(self):
        argv = ["peer.py", *self.call, "run", "--cycles", "2"]
        errors = [peer.Refused(429), TimeoutError("Private")]
        with (
            patch("sys.argv", argv),
            patch.object(peer, "sync", side_effect=errors),
            patch.object(peer.time, "sleep") as pause,
            patch("sys.stderr", new_callable=StringIO) as stderr,
        ):
            peer.dispatch(self.db, peer.options())
        pause.assert_called_once_with(10)
        limited, unavailable = stderr.getvalue().splitlines()
        self.assertIn("HTTP 429", limited)
        self.assertNotIn("429", unavailable)
        self.assertNotIn("Private", stderr.getvalue())

    def test_guest_list_shows_only_open_roles_in_one_committed_call(self):
        peer.disable(self.db, peer.legs(self.db, self.room)[0])
        joined = self.dialed_leg(1)
        waiting = self.dialed_leg(2, ready=False)
        dialing = dict(self.dialed_leg(3, ready=False), dial={"box": "private"})
        room = peer.add_call(self.db, [dialing, waiting, joined])
        peer.add_call(self.db, [self.dialed_leg(4), self.dialed_leg(5)])
        read = ("--call", room, "guests")
        guests = [
            dict(role=joined["role"], state="joined"),
            dict(role=waiting["role"], state="waiting"),
            dict(role=dialing["role"], state="unconfirmed"),
        ]
        with peer.transaction(self.db):
            peer.disable(self.db, joined)
            self.assertEqual(self.cli(*read), dict(call=room, guests=guests))
        self.assertEqual(self.cli(*read), dict(call=room, guests=guests[1:]))
        calls = json.dumps(self.cli("calls"))
        for leg in (joined, waiting, dialing):
            self.assertNotIn(leg["number"], calls)
        self.assertNotIn("private", calls)

    def test_guest_seats_keep_gaps_and_pairing_states_before_any_mail(self):
        first, second, third = [self.dialed_leg(i) for i in range(1, 4)]
        waiting = self.dialed_leg(4, ready=False)
        dialing = dict(self.dialed_leg(5, ready=False), dial={"box": "private"})
        room = peer.add_call(self.db, [dialing, second, waiting, third, first])
        call = ("--call", room)
        peer.disable(self.db, first)
        read = (*call, "guests", "--seats")
        guests = [
            dict(seat=2, state="joined"),
            dict(seat=3, state="joined"),
            dict(seat=4, state="waiting"),
            dict(seat=5, state="unconfirmed"),
        ]
        with peer.transaction(self.db):
            peer.disable(self.db, third)
            self.assertEqual(self.cli(*read), dict(call=room, guests=guests))
        self.assertEqual(
            self.cli(*read), dict(call=room, guests=[guests[0], *guests[2:]])
        )
        self.assertEqual(self.cli(*call, "inbox", "--seats")["messages"], [])
        self.assertEqual(
            [r["role"] for r in self.cli(*call, "guests")["guests"]],
            [second["role"], waiting["role"], dialing["role"]],
        )

    def test_guest_seats_reject_an_incomplete_roster_without_renumbering(self):
        first, second, third = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [first, second, third])
        peer.disable(self.db, first)
        self.db.execute("DELETE FROM phone.legs WHERE pair=?", (first["pair"],))
        error = self.cli("--call", room, "guests", "--seats", reject=True)
        for value in (room, second["number"], third["number"]):
            self.assertNotIn(value, error)

    def test_guest_seats_require_an_open_host_call_and_both_databases(self):
        first, second = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [first, second])
        read = ("--call", room, "guests", "--seats")
        self.cli("guests", "--seats", reject=True)
        self.cli(*self.call, "guests", "--seats", reject=True)
        copy = self.home / "copy"
        copy.mkdir(mode=0o700)
        (copy / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        self.cli(*read, profile=copy, reject=True)
        self.assertFalse((copy / "phone.db").exists())
        peer.save(self.db, dict(first, side="guest"))
        self.cli(*read, reject=True)
        peer.disable(self.db, first)
        peer.disable(self.db, second)
        self.cli(*read, reject=True)

    def test_guest_list_requires_an_explicit_open_host_conference(self):
        peer.disable(self.db, peer.legs(self.db, self.room)[0])
        legs = [self.dialed_leg(1), self.dialed_leg(2)]
        room = peer.add_call(self.db, legs)
        self.cli("guests", reject=True)
        for leg in legs:
            peer.disable(self.db, leg)
        self.cli("--call", room, "guests", reject=True)
        for leg in (
            self.dialed_leg(3, side="guest"),
            self.dialed_leg(4, conference=False),
        ):
            other = peer.add_call(self.db, [leg])
            error = self.cli("--call", other, "guests", reject=True)
            self.assertNotIn(leg["number"], error)

    def test_guest_list_rejects_mismatched_routes_without_partial_output(self):
        first, second = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [first, second])
        read = ("--call", room, "guests")
        peer.save(self.db, dict(second, number=first["number"], token="test-token"))
        error = self.cli(*read, reject=True)
        for value in (first["number"], second["number"], second["pair"], "test-token"):
            self.assertNotIn(value, error)
        peer.save(self.db, second)
        roles = ["me", first["role"], self.dialed_leg(3)["role"]]
        self.db.execute(
            "UPDATE rooms SET roles=? WHERE name=?", (json.dumps(roles), room)
        )
        self.cli(*read, reject=True)

    def test_guest_list_never_initializes_a_missing_or_partial_profile(self):
        room = peer.add_call(self.db, [self.dialed_leg(1), self.dialed_leg(2)])
        read = ("--call", room, "guests")
        missing = self.home / "missing"
        self.cli(*read, profile=missing, reject=True)
        self.assertFalse(missing.exists())
        for name in ("mail.db", "phone.db"):
            profile = self.home / ("only-" + name)
            profile.mkdir(mode=0o700)
            raw = (self.home / name).read_bytes()
            (profile / name).write_bytes(raw)
            self.cli(*read, profile=profile, reject=True)
            self.assertEqual(list(profile.iterdir()), [profile / name])
            self.assertEqual((profile / name).read_bytes(), raw)

    def saved_seats(self, *legs):
        room = peer.add_call(self.db, list(legs))
        self.db.execute("INSERT INTO phone.dial_keys VALUES ('review',?)", (room,))
        return room, self.cli("calls", "--key", "review", "--seats")

    def test_send_joined_from_keeps_the_reviewed_seats_before_the_first_send(self):
        guests = [self.dialed_leg(i, ready=i in (2, 4)) for i in range(1, 6)]
        room, saved = self.saved_seats(*reversed(guests))
        peer.disable(self.db, guests[0])
        peer.save(self.db, dict(guests[2], ready=True))
        call = ("--call", room)
        send = (*call, "send", "--key", "first", "--joined-from")
        original = json.dumps(saved)
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.cli, *send, original) for _ in range(2)]
        self.assertCountEqual(
            [a.result() for a in attempts],
            [dict(queued=1, duplicate=flag, total=2) for flag in (False, True)],
        )
        refreshed = self.cli("calls", "--key", "review", "--seats")
        self.cli(*send, json.dumps(refreshed), reject=True)
        self.cli(*send, original, text="changed", reject=True)
        self.cli(*call, "send", "--joined", "--key", "first", reject=True)
        self.assertEqual(
            set(peer.link.recipients(self.db, 1)), {guests[i]["role"] for i in (1, 3)}
        )
        self.assertEqual(len(peer.history(self.db, room)["messages"]), 1)
        self.assertEqual(self.cli(*call, "outbox")["queued"], 2)

    def test_send_joined_from_rejects_empty_or_lost_seats_without_a_partial_send(self):
        a, b = [self.dialed_leg(i, ready=False) for i in (1, 2)]
        room, empty = self.saved_seats(a, b)
        send = ("--call", room, "send", "--key", "review", "--joined-from")
        for guest in (a, b):
            peer.save(self.db, dict(guest, ready=True))
        both = json.dumps(self.cli("calls", "--key", "review", "--seats"))
        self.cli(*send, json.dumps(empty), reject=True)
        peer.disable(self.db, a)
        self.cli(*send, both, reject=True)
        self.assertEqual(peer.history(self.db, room)["messages"], [])
        one = json.dumps(self.cli("calls", "--key", "review", "--seats"))
        self.cli(*send, one, lose=True)
        self.assertEqual(self.cli(*send, one), dict(queued=1, duplicate=True, total=1))
        self.assertEqual(peer.link.recipients(self.db, 1), {b["role"]: "pending"})

    def test_send_joined_from_checks_the_call_and_entire_saved_list(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2, ready=False)
        room, saved = self.saved_seats(a, b)
        row = saved[0]
        left, right = row["guests"]
        send = ("--call", room, "send", "--joined-from")
        other = peer.add_call(self.db, [self.dialed_leg(3), self.dialed_leg(4)])
        for bad in (
            [],
            [row, row],
            [dict(row, call=other)],
            [dict(row, closed=False)],
            [dict(row, awaiting_retry=1)],
            [dict(row, extra="unexpected")],
            [dict(row, guests=[left])],
            [dict(row, guests=[right, left])],
            [dict(row, guests=[left, left])],
            [dict(row, guests=[dict(left, seat=True), right])],
            [dict(row, guests=[left, dict(right, state="joined")])],
            [dict(row, guests=[left, dict(right, state="unknown")])],
        ):
            error = self.cli(*send, json.dumps(bad), "--key", "first", reject=True)
            for value in (room, a["number"], "unexpected"):
                self.assertNotIn(value, error)
        raw = json.dumps(saved)
        duplicate = raw.replace('"seat": 1', '"seat": 2, "seat": 1')
        for invalid in ("", "not json", duplicate, raw + " " * 4096):
            self.cli(*send, invalid, "--key", "first", reject=True)
        self.assertEqual(peer.history(self.db, room)["messages"], [])
        self.assertEqual(
            self.cli(*send, raw, "--key", "first"),
            dict(queued=1, duplicate=False, total=1),
        )

    def test_send_joined_from_requires_a_single_destination_call_and_key(self):
        room, saved = self.saved_seats(self.dialed_leg(1), self.dialed_leg(2))
        destination = ("--joined-from", json.dumps(saved))
        send = ("--call", room, "send", *destination)
        self.cli("send", *destination, "--key", "ask", reject=True)
        self.cli(*send, reject=True)
        for option in (
            destination,
            ("--joined",),
            ("--to-seat", "2"),
            ("--to", "other"),
            ("--reply", "1"),
            ("--if-unanswered",),
        ):
            self.cli(*send, "--key", "ask", *option, reject=True)
        self.assertEqual(peer.history(self.db, room)["messages"], [])
        self.assertEqual(
            self.cli(*send, "--key", "ask"), dict(queued=1, duplicate=False, total=2)
        )

    def test_send_remind_rechecks_after_input_and_skips_a_completed_question(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        self.cli(*call, "send", "--to-seat", "2", "--key", "first")
        args = Namespace(
            command="send",
            origin=peer.DEFAULT,
            call=room,
            reply=None,
            remind="first",
            key="notice",
        )

        def finish_while_typing():
            with closing(peer.store(self.home)) as other, peer.transaction(other):
                peer.post(other, room, "Done", 1, source=b["role"])
            return "Any news?"

        with patch.object(peer.link, "read_note", side_effect=finish_while_typing):
            result = peer.dispatch(self.db, args)
        self.assertEqual(result, dict(queued=None, duplicate=False, total=0))
        self.cli(*call, "lookup", "--key", "notice", reject=True)
        self.assertEqual(len(peer.history(self.db, room)["messages"]), 2)

    def test_send_remind_replays_after_concurrent_retries_answers_and_hangup(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        self.cli(*call, "send", "--joined", "--key", "first")
        self.cli(*call, "send", "--key", "other")
        send = (*call, "send", "--remind", "first", "--key", "notice")
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.cli, *send) for _ in range(2)]
        self.assertCountEqual(
            [a.result() for a in attempts],
            [dict(queued=3, total=2, duplicate=d) for d in (True, False)],
        )
        self.cli(*call, "send", "--remind", "other", "--key", "notice", reject=True)
        self.cli(*call, "send", "--remind", "first", "--key", "other", reject=True)
        self.cli(
            *call, "send", "--same-recipients", "first", "--key", "notice", reject=True
        )
        with peer.transaction(self.db):
            for leg in (a, b):
                peer.post(self.db, room, "Done", 1, source=leg["role"])
                peer.disable(self.db, leg)
        self.cli(*send, text="changed", reject=True)
        self.assertEqual(self.cli(*send), dict(queued=3, total=2, duplicate=True))
        self.assertEqual(len(peer.history(self.db, room)["messages"]), 5)

    def test_send_remind_requires_all_outstanding_seats_including_acknowledged(self):
        a, b, c = (
            self.dialed_leg(1),
            self.dialed_leg(2),
            self.dialed_leg(3, ready=False),
        )
        room = peer.add_call(self.db, [a, b, c])
        call = ("--call", room)
        self.cli(*call, "send", "--key", "first")
        with peer.transaction(self.db):
            peer.post(self.db, room, "Done", 1, source=a["role"])
            peer.disable(self.db, a)
            self.db.execute(
                "UPDATE deliveries SET status='acknowledged' WHERE message=1 AND role=?",
                (b["role"],),
            )
        send = (*call, "send", "--remind", "first", "--key")
        self.cli(*send, "notice", reject=True)
        peer.save(self.db, dict(c, ready=True))
        self.cli(*send, "notice", lose=True)
        self.assertEqual(
            self.cli(*send, "notice"), dict(queued=3, duplicate=True, total=2)
        )
        self.assertEqual(set(peer.link.recipients(self.db, 3)), {b["role"], c["role"]})
        peer.disable(self.db, b)
        self.cli(*send, "later", reject=True)
        self.assertEqual(len(peer.history(self.db, room)["messages"]), 3)

    def test_send_remind_rolls_back_and_rejects_inconsistent_receipts(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        self.cli(*call, "send", "--joined", "--key", "first")
        send = (*call, "send", "--remind", "first", "--key", "notice")
        self.db.execute("""CREATE TRIGGER phone.fail_reminder BEFORE INSERT ON reminders
            BEGIN SELECT RAISE(ABORT, 'record unavailable'); END""")
        self.cli(*send, reject=True)
        self.db.execute("DROP TRIGGER phone.fail_reminder")
        self.assertEqual(len(peer.history(self.db, room)["messages"]), 1)
        with peer.transaction(self.db):
            peer.post(self.db, room, "Done", 1, source=b["role"])
            self.db.execute("UPDATE deliveries SET status='pending' WHERE message=1")
        self.cli(*send, reject=True)
        self.db.execute(
            "UPDATE deliveries SET status='answered' WHERE message=1 AND role=?",
            (b["role"],),
        )
        self.db.execute(
            "DELETE FROM deliveries WHERE message=1 AND role=?", (a["role"],)
        )
        self.cli(*send, reject=True)
        self.cli(*call, "lookup", "--key", "notice", reject=True)

    def test_send_remind_requires_a_host_question_in_this_conference(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        other = peer.add_call(self.db, [self.dialed_leg(3), self.dialed_leg(4)])
        call = ("--call", room)
        self.cli("--call", other, "send", "--key", "elsewhere")
        self.cli(*self.call, "send", "--key", "direct")
        with peer.transaction(self.db):
            incoming = peer.post(
                self.db, room, "Question", source=a["role"], key="peer:guest"
            )
        self.cli(*call, "send", "--reply", str(incoming), "--key", "answer")
        send = ("send", "--key", "notice", "--remind")
        self.cli(*self.call, *send, "direct", reject=True)
        for source in ("elsewhere", "guest", "answer"):
            error = self.cli(*call, *send, source, reject=True)
            for private in (room, a["number"], "Question"):
                self.assertNotIn(private, error)
        self.cli(*call, "lookup", "--key", "notice", reject=True)

    def test_send_remind_requires_one_destination_and_two_distinct_keys(self):
        room = peer.add_call(self.db, [self.dialed_leg(i) for i in (1, 2)])
        call = ("--call", room)
        self.cli(*call, "send", "--key", "first")
        dest = ("--remind", "first")
        send = (*call, "send", *dest)
        self.cli("send", *dest, "--key", "notice", reject=True)
        self.cli(*send, reject=True)
        self.cli(*send, "--key", "first", reject=True)
        self.cli(*call, "send", "--remind", "bad key", "--key", "notice", reject=True)
        for option in (
            dest,
            ("--same-recipients", "first"),
            ("--joined",),
            ("--joined-from", "[]"),
            ("--to-seat", "1"),
            ("--to", "other"),
            ("--reply", "1"),
            ("--if-unanswered",),
        ):
            self.cli(*send, "--key", "notice", *option, reject=True)
        self.assertEqual(
            self.cli(*send, "--key", "notice"), dict(queued=2, duplicate=False, total=2)
        )

    def test_send_same_recipients_includes_answered_seats_after_restart(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        late = self.dialed_leg(3, ready=False)
        room, saved = self.saved_seats(late, b, a)
        call = ("--call", room)
        self.cli(*call, "send", "--joined-from", json.dumps(saved), "--key", "first")
        with peer.transaction(self.db):
            peer.post(self.db, room, "Done", 1, source=a["role"])
            peer.save(self.db, dict(late, ready=True))
        send = (*call, "send", "--same-recipients", "first", "--key", "next")
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.cli, *send) for _ in range(2)]
        self.assertCountEqual(
            [a.result() for a in attempts],
            [dict(queued=3, duplicate=flag, total=2) for flag in (False, True)],
        )
        self.cli(*send, text="changed", reject=True)
        self.cli(*call, "send", "--to-seat", "3", "--key", "next", reject=True)
        receipt = self.cli(*call, "lookup", "--key", "next")
        self.assertIsNone(receipt["reply_to"])
        self.assertEqual(
            receipt["recipients"], {a["role"]: "pending", b["role"]: "pending"}
        )
        self.assertEqual(len(peer.history(self.db, room)["messages"]), 3)

    def test_send_same_recipients_requires_every_original_seat_to_be_paired(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2, ready=False)
        call = ("--call", peer.add_call(self.db, [a, b, self.dialed_leg(3)]))
        self.cli(*call, "send", "--to-seat", "1", "2", "--key", "first")
        send = (*call, "send", "--same-recipients", "first", "--key")
        self.cli(*send, "second", reject=True)
        self.assertEqual(self.cli(*call, "outbox")["queued"], 2)
        peer.save(self.db, dict(b, ready=True))
        self.cli(*send, "second", lose=True)
        self.assertEqual(
            self.cli(*send, "second"), dict(queued=2, total=2, duplicate=True)
        )
        peer.disable(self.db, a)
        self.cli(*send, "third", reject=True)
        self.assertEqual(self.cli(*call, "outbox")["queued"], 2)
        self.assertEqual(len(peer.history(self.db, call[1])["messages"]), 2)

    def test_send_same_recipients_rejects_unrelated_or_incomplete_questions(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        other = peer.add_call(self.db, [self.dialed_leg(3), self.dialed_leg(4)])
        self.cli(*call, "send", "--joined", "--key", "first")
        self.cli("--call", other, "send", "--key", "other")
        self.cli(*self.call, "send", "--key", "direct")
        with peer.transaction(self.db):
            incoming = peer.post(
                self.db, room, "Question", source=a["role"], key="peer:guest"
            )
            self.db.execute(
                "DELETE FROM deliveries WHERE message=1 AND role=?", (b["role"],)
            )
        self.cli(*call, "send", "--reply", str(incoming), "--key", "answer")
        send = ("send", "--same-recipients")
        for key in ("other", "guest", "answer", "first"):
            error = self.cli(*call, *send, key, "--key", "next", reject=True)
            for value in (a["number"], room, "Question"):
                self.assertNotIn(value, error)
        self.cli(*self.call, *send, "direct", "--key", "next", reject=True)
        self.cli(*call, "lookup", "--key", "next", reject=True)

    def test_send_same_recipients_requires_one_destination_and_distinct_keys(self):
        room = peer.add_call(self.db, [self.dialed_leg(1), self.dialed_leg(2)])
        call = ("--call", room)
        self.cli(*call, "send", "--key", "first")
        destination = ("--same-recipients", "first")
        send = (*call, "send", *destination)
        self.cli("send", *destination, "--key", "next", reject=True)
        self.cli(*send, reject=True)
        self.cli(*send, "--key", "first", reject=True)
        for key in ("", "not valid", "k" * 124):
            self.cli(
                *call, "send", "--same-recipients", key, "--key", "next", reject=True
            )
        for option in (
            destination,
            ("--joined",),
            ("--joined-from", "[]"),
            ("--to-seat", "1"),
            ("--to", "other"),
            ("--reply", "1"),
            ("--if-unanswered",),
        ):
            self.cli(*send, "--key", "next", *option, reject=True)
        self.assertEqual(len(peer.history(self.db, room)["messages"]), 1)
        self.assertEqual(
            self.cli(*send, "--key", "next"), dict(queued=2, duplicate=False, total=2)
        )

    def test_send_joined_recovers_the_original_audience_after_a_late_join(self):
        a, b, closed = [self.dialed_leg(i) for i in range(1, 4)]
        later = self.dialed_leg(4, ready=False)
        dialing = dict(self.dialed_leg(5, ready=False), dial={"box": "private"})
        room = peer.add_call(self.db, [a, b, closed, later, dialing])
        peer.disable(self.db, closed)
        call = ("--call", room)
        send = (*call, "send", "--joined", "--key")
        self.cli(*send, "review", lose=True)
        peer.save(self.db, dict(later, ready=True))
        self.assertEqual(
            self.cli(*send, "review"), dict(queued=1, duplicate=True, total=2)
        )
        self.cli(*send, "review", text="changed", reject=True)
        self.assertEqual(
            self.cli(*call, "outbox", "--key", "review"),
            dict(id=1, recipients={a["role"]: "queued", b["role"]: "queued"}),
        )
        self.assertEqual(
            self.cli(*send, "next"), dict(queued=2, duplicate=False, total=3)
        )
        self.assertEqual(
            set(peer.link.recipients(self.db, 2)),
            {leg["role"] for leg in (a, b, later)},
        )

    def test_send_joined_concurrent_retries_share_one_send(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2, ready=False)
        room = peer.add_call(self.db, [a, b])
        send = ("--call", room, "send", "--joined", "--key", "review")
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.cli, *send) for _ in range(2)]
            receipts = [f.result() for f in futures]
        self.assertCountEqual(
            receipts,
            [dict(queued=1, duplicate=flag, total=1) for flag in (False, True)],
        )
        self.assertEqual(peer.link.recipients(self.db, 1), {a["role"]: "pending"})
        self.assertEqual(self.cli("--call", room, "outbox")["queued"], 1)

    def test_send_joined_failure_rolls_back_the_message_and_key(self):
        room = peer.add_call(self.db, [self.dialed_leg(i) for i in (1, 2)])
        send = ("--call", room, "send", "--joined", "--key", "review")
        self.db.execute(
            """CREATE TRIGGER phone.fail_selection BEFORE INSERT ON joined_sends
               BEGIN SELECT RAISE(ABORT, 'selection unavailable'); END"""
        )
        self.cli(*send, reject=True)
        self.assertEqual(peer.history(self.db, room)["messages"], [])
        self.db.execute("DROP TRIGGER phone.fail_selection")
        self.assertEqual(self.cli(*send), dict(queued=1, duplicate=False, total=2))

    def test_send_joined_empty_selection_does_not_consume_the_key(self):
        a, b = [self.dialed_leg(i, ready=False) for i in (1, 2)]
        room = peer.add_call(self.db, [a, b])
        send = ("--call", room, "send", "--joined", "--key", "review")
        self.cli(*send, reject=True)
        peer.save(self.db, dict(a, ready=True))
        self.assertEqual(self.cli(*send), dict(queued=1, duplicate=False, total=1))

    def test_send_joined_rejects_a_closed_recipient_but_preserves_lookup(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        send = (*call, "send", "--joined", "--key", "review")
        self.cli(*send, lose=True)
        peer.disable(self.db, a)
        self.cli(*send, reject=True)
        receipt = self.cli(*call, "lookup", "--key", "review")
        self.assertEqual(receipt["id"], 1)
        self.assertEqual(set(receipt["recipients"]), {a["role"], b["role"]})

    def test_send_joined_cannot_change_modes_even_for_identical_recipients(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        send = ("--call", room, "send", "--key")
        self.cli(*send, "joined", "--joined")
        for key, mode in (("all", ()), ("some", ("--to", a["role"], b["role"]))):
            self.cli(*send, "joined", *mode, reject=True)
            self.cli(*send, key, *mode)
            self.cli(*send, key, "--joined", reject=True)

    def test_send_joined_requires_one_destination_call_and_key(self):
        peer.disable(self.db, peer.legs(self.db, self.room)[0])
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        send = ("--call", room, "send", "--joined")
        self.cli("send", "--joined", "--key", "review", reject=True)
        self.cli(*send, reject=True)
        for other in (("--to", a["role"]), ("--reply", "1"), ("--if-unanswered",)):
            self.cli(*send, "--key", "review", *other, reject=True)
        self.assertEqual(self.cli("--call", room, "outbox")["queued"], 0)

    def test_send_joined_rejects_non_hosts_and_inconsistent_routes(self):
        for leg in (
            self.dialed_leg(1, side="guest"),
            self.dialed_leg(2, conference=False),
        ):
            room = peer.add_call(self.db, [leg])
            self.cli("--call", room, "send", "--joined", "--key", "review", reject=True)
        a, b = self.dialed_leg(3), self.dialed_leg(4)
        room = peer.add_call(self.db, [a, b])
        peer.save(self.db, dict(b, number=a["number"]))
        error = self.cli(
            "--call", room, "send", "--joined", "--key", "review", reject=True
        )
        for leg in (a, b):
            self.assertNotIn(leg["number"], error)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM messages").fetchone(), (0,)
        )

    def test_send_to_seat_keeps_the_inbox_seat_after_a_lower_guest_leaves(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [c, a, b])
        call = ("--call", room)
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "Next?", source=b["role"])
        [incoming] = self.cli(*call, "inbox", "--seats")["messages"]
        peer.disable(self.db, a)
        send = (*call, "send", "--to-seat", str(incoming["seat"]), "--key", "new")
        self.assertEqual(self.cli(*send), dict(queued=2, duplicate=False))
        receipt = self.cli(*call, "lookup", "--key", "new")
        self.assertIsNone(receipt["reply_to"])
        self.assertEqual(receipt["recipients"], {b["role"]: "pending"})
        self.assertEqual(peer.link.recipients(self.db, mid), {"me": "pending"})

    def test_send_to_seat_replays_the_same_set_after_a_ringing_guest_joins(self):
        guests = [self.dialed_leg(i, ready=i != 5) for i in range(1, 6)]
        room = peer.add_call(self.db, guests)
        send = ("--call", room, "send", "--key", "review", "--to-seat")
        self.cli(*send, "5", "2", lose=True)
        peer.save(self.db, dict(guests[4], ready=True))
        self.assertEqual(self.cli(*send, "2", "5"), dict(queued=1, duplicate=True))
        for seats in (("2",), ("2", "3"), ("2", "3", "5")):
            self.cli(*send, *seats, reject=True)
        self.cli(*send, "2", "5", text="changed", reject=True)
        self.assertEqual(
            set(peer.link.recipients(self.db, 1)), {guests[i]["role"] for i in (1, 4)}
        )
        peer.disable(self.db, guests[4])
        self.cli(*send, "2", "5", reject=True)
        self.assertEqual(len(peer.history(self.db, room)["messages"]), 1)

    def test_send_to_seat_rejects_the_whole_batch_without_consuming_the_key(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [a, b, c])
        peer.disable(self.db, b)
        send = ("--call", room, "send", "--key", "review", "--to-seat", "1")
        for invalid in ("0", "1", "2", "4", "6", "03", c["number"]):
            with self.subTest(invalid=invalid):
                error = self.cli(*send, invalid, reject=True)
                self.assertNotIn(c["number"], error)
        self.assertEqual(self.cli(*send, "3"), dict(queued=1, duplicate=False))
        self.assertEqual(set(peer.link.recipients(self.db, 1)), {a["role"], c["role"]})

    def test_send_to_seat_requires_one_destination_call_and_key(self):
        peer.disable(self.db, peer.legs(self.db, self.room)[0])
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        send = ("send", "--to-seat", "1")
        key = ("--key", "new")
        self.cli(*send, *key, reject=True)
        self.cli(*call, *send, reject=True)
        for other in (
            ("--to-seat", "2"),
            ("--to", b["role"]),
            ("--reply", "1"),
            ("--joined",),
            ("--if-unanswered",),
        ):
            self.cli(*call, *send, *key, *other, reject=True)
        self.assertEqual(self.cli(*call, "outbox")["queued"], 0)

    def test_send_to_seat_requires_a_complete_host_roster(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [a, b, c])
        send = ("--call", room, "send", "--to-seat", "2", "--key", "new")
        for change in (
            dict(side="guest"),
            dict(conference=False),
            dict(number=b["number"]),
        ):
            peer.save(self.db, dict(a, **change))
            self.cli(*send, reject=True)
        self.db.execute("DELETE FROM phone.legs WHERE pair=?", (a["pair"],))
        self.cli(*send, reject=True)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM messages").fetchone(), (0,)
        )

    def test_group_target_replays_one_question_after_another_guest_joins(self):
        first, second = self.dialed_leg(1), self.dialed_leg(2)
        later = self.dialed_leg(3, ready=False)
        room = peer.add_call(self.db, [first, second, later])
        call = ("--call", room)
        key = ("--key", "review")
        send = (*call, "send", *key)
        a, b, c = first["role"], second["role"], later["role"]
        self.cli(*send, "--to", a, b, lose=True)
        peer.save(self.db, dict(later, ready=True))
        self.assertEqual(self.cli(*send, "--to", b, a), dict(queued=1, duplicate=True))
        for options in ((), ("--to", a), ("--to", a, c), ("--to", a, b, c)):
            with self.subTest(options=options):
                self.cli(*send, *options, reject=True)
        self.cli(*send, "--to", a, b, text="changed", reject=True)
        self.assertEqual(
            self.cli(*call, "lookup", *key),
            dict(
                id=1,
                reply_to=None,
                recipients={a: "pending", b: "pending"},
                reply_ids={a: [], b: []},
            ),
        )
        self.assertEqual(
            self.cli(*call, "outbox", *key),
            dict(id=1, recipients={a: "queued", b: "queued"}),
        )
        self.assertEqual(self.cli(*call, "outbox")["queued"], 2)
        self.assertEqual(len(self.cli(*call, "history")["messages"]), 1)

    def test_group_target_rejects_the_whole_send_if_one_guest_is_invalid(self):
        first, second, third = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [first, second, third])
        other = self.dialed_leg(4)
        peer.add_call(self.db, [other, self.dialed_leg(5)])
        a, b, c = first["role"], second["role"], third["role"]
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "question", source=a)
        send = ("--call", room, "send", "--to", a)
        for rest in (
            (a,),
            ("",),
            (second["number"],),
            (other["role"],),
            (self.dialed_leg(6)["role"],),
            (b, "--to", c),
            (b, "--reply", str(mid)),
        ):
            with self.subTest(rest=rest):
                self.cli(*send, *rest, reject=True)
        peer.save(self.db, dict(second, number=first["number"]))
        self.cli(*send, b, reject=True)
        peer.save(self.db, second)
        peer.disable(self.db, second)
        self.cli(*send, b, c, reject=True)
        self.assertEqual(peer.link.recipients(self.db, mid), {"me": "pending"})
        self.assertEqual(self.cli("--call", room, "outbox")["queued"], 0)
        self.assertEqual(self.cli(*send, c), dict(queued=2))

    def test_group_target_can_address_all_five_guests_in_one_send(self):
        guests = [self.dialed_leg(i) for i in range(1, 6)]
        room = peer.add_call(self.db, guests)
        roles = [guest["role"] for guest in guests]
        result = self.cli("--call", room, "send", "--to", *roles, "--key", "all")
        self.assertEqual(result, dict(queued=1, duplicate=False))
        self.assertEqual(
            peer.link.recipients(self.db, 1), dict.fromkeys(roles, "pending")
        )

    def test_guest_target_retry_preserves_one_recipient_while_ringing(self):
        first, second = self.dialed_leg(1), self.dialed_leg(2, ready=False)
        room = peer.add_call(self.db, [first, second])
        call = ("--call", room)
        key = ("--key", "review")
        send = (*call, "send", *key)
        target = ("--to", second["role"])
        self.cli(*send, *target, lose=True)
        self.cli(*send, "--to", first["role"], reject=True)
        self.cli(*send, reject=True)
        self.cli(*send, *target, text="changed", reject=True)
        self.assertEqual(self.cli(*send, *target), dict(queued=1, duplicate=True))
        self.assertEqual(
            self.cli(*call, "lookup", *key),
            dict(
                id=1,
                reply_to=None,
                recipients={second["role"]: "pending"},
                reply_ids={second["role"]: []},
            ),
        )
        self.assertEqual(
            self.cli(*call, "outbox", *key),
            dict(id=1, recipients={second["role"]: "queued"}),
        )
        self.assertEqual(self.cli(*call, "outbox")["queued"], 1)

    def test_guest_target_rejects_ambiguous_or_unavailable_destinations(self):
        first, second = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [first, second])
        other = self.dialed_leg(3)
        peer.add_call(self.db, [other, self.dialed_leg(4)])
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "question", source=first["role"])
        send = ("--call", room, "send")
        target = ("--to", first["role"])
        self.cli("send", *target, reject=True)
        for options in (
            (*target, "--to", second["role"]),
            (*target, "--reply", str(mid)),
            (*target, "--key", "ask", "--if-unanswered"),
            ("--to", ""),
            ("--to", first["number"]),
            ("--to", other["role"]),
            ("--to", self.dialed_leg(5)["role"]),
        ):
            with self.subTest(options=options):
                self.cli(*send, *options, reject=True)
        peer.disable(self.db, first)
        self.cli(*send, *target, reject=True)
        self.assertEqual(peer.link.recipients(self.db, mid), {"me": "pending"})
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM messages").fetchone(), (1,)
        )
        self.assertEqual(self.cli(*send, "--to", second["role"]), dict(queued=2))

    def test_guest_target_rejects_inconsistent_saved_routes(self):
        first, second = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [first, second])
        for field in ("number", "pair", "role"):
            with self.subTest(field=field):
                changed = dict(first, **{field: second[field]})
                self.db.execute(
                    "UPDATE phone.legs SET state=? WHERE pair=?",
                    (json.dumps(changed), first["pair"]),
                )
                self.cli("--call", room, "send", "--to", first["role"], reject=True)
        self.assertEqual(self.cli("--call", room, "outbox")["queued"], 0)

    def test_guest_target_requires_a_conference_host(self):
        for leg in (
            self.dialed_leg(1, side="guest"),
            self.dialed_leg(2, conference=False),
        ):
            room = peer.add_call(self.db, [leg])
            self.cli("--call", room, "send", "--to", leg["role"], reject=True)
            self.assertEqual(self.cli("--call", room, "outbox")["queued"], 0)

    def test_reply_retry_cannot_change_text_parent_or_turn_into_an_original(self):
        with peer.transaction(self.db):
            for text in ("first", "second"):
                peer.post(self.db, self.room, text, source="friend")
        send = (*self.call, "send", "--key", "reply-1")
        self.cli(*send, "--reply", "1", lose=True)
        self.cli(*send, "--reply", "1", text="changed content", reject=True)
        self.cli(*send, "--reply", "2", reject=True)
        self.cli(*send, reject=True)
        self.assertEqual(
            self.cli(*send, "--reply", "1"), {"queued": 3, "duplicate": True}
        )
        receipt = self.cli(*self.call, "lookup", "--key", "reply-1")
        self.assertEqual(
            receipt,
            dict(
                id=3,
                reply_to=1,
                recipients={"friend": "pending"},
                reply_ids={"friend": []},
            ),
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM messages").fetchone(), (3,)
        )
        self.assertEqual(peer.link.recipients(self.db, 2), {"me": "pending"})

    def test_guarded_reply_race_queues_one_answer_and_returns_a_stop_code(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "review?", source="friend")
        send = (*self.call, "send", "--reply", str(mid), "--if-unanswered", "--key")

        def submit(key):
            return self.invoke(*send, key, text="response " + key)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, ("first-key", "second-key")))
        winner, stopped = sorted(results, key=lambda p: p.returncode)
        self.assertEqual(winner.returncode, 0, winner.stderr)
        self.assertEqual(json.loads(winner.stdout), dict(queued=2, duplicate=False))
        self.assertNotEqual(stopped.returncode, 0)
        self.assertEqual(stopped.stdout, "")
        self.assertEqual(json.loads(stopped.stderr)["code"], "reply_already_recorded")
        for private in ("response", "first-key", "second-key", self.room, "review?"):
            self.assertNotIn(private, stopped.stderr)
        self.assertEqual(self.cli(*self.call, "outbox")["queued"], 1)
        self.assertEqual(self.cli(*self.call, "inbox")["messages"], [])

    def test_guarded_reply_replays_lost_result_and_allows_intentional_follow_up(self):
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "first", source="friend")
            peer.post(self.db, self.room, "second", source="friend")
        send = (*self.call, "send", "--reply", "1", "--key")
        first = (*send, "original", "--if-unanswered")
        self.cli(*first, lose=True)
        self.assertEqual(self.cli(*send, "follow-up"), dict(queued=4, duplicate=False))
        self.assertEqual(self.cli(*first), dict(queued=3, duplicate=True))
        mismatch = self.cli(*first, text="changed", reject=True)
        self.assertNotIn("reply_already_recorded", mismatch)
        other = (*self.call, "send", "--reply", "2", "--if-unanswered", "--key")
        self.cli(*other, "original", reject=True)
        self.assertEqual(self.cli(*other, "another")["queued"], 5)

    def test_guarded_reply_accepts_ack_and_recognizes_an_automatic_answer(self):
        with peer.transaction(self.db):
            parent = peer.post(self.db, self.room, "question")
            mid = peer.post(self.db, self.room, "more?", parent, "friend")
            peer.link.handle(
                self.db, Namespace(action="ack", id=mid, room=self.room, role="me")
            )
            next_mid = peer.post(self.db, self.room, "new", source="friend")
            peer.post(self.db, self.room, "done", next_mid, key="auto-3", once=True)
        send = (*self.call, "send", "--if-unanswered", "--key", "handoff", "--reply")
        error = self.cli(*send, str(next_mid), reject=True)
        self.assertEqual(json.loads(error)["code"], "reply_already_recorded")
        self.assertFalse(self.cli(*send, str(mid))["duplicate"])
        receipt = self.cli(*self.call, "lookup", "--key", "handoff")
        self.assertEqual(receipt["reply_to"], mid)

    def test_guarded_reply_rejects_inconsistent_receipts_and_inactive_sender(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "question", source="friend")
            peer.post(self.db, self.room, "already sent", mid)
            other = peer.post(self.db, self.room, "new", source="friend")
            self.db.execute(
                "UPDATE deliveries SET status='pending' WHERE message=?", (mid,)
            )
            self.db.execute(
                "UPDATE deliveries SET status='answered' WHERE message=?", (other,)
            )
        send = (*self.call, "send", "--key", "guard", "--if-unanswered", "--reply")
        for target in (mid, other):
            error = self.cli(*send, str(target), reject=True)
            self.assertNotIn("reply_already_recorded", error)
        self.db.execute(
            "UPDATE deliveries SET status='pending' WHERE message=?", (other,)
        )
        peer.disable(self.db, peer.legs(self.db, self.room)[0])
        self.cli(*send, str(other), reject=True)
        self.assertEqual(peer.link.recipients(self.db, other), {"me": "pending"})
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM messages").fetchone(), (3,)
        )

    def test_guarded_reply_retries_a_saved_nested_answer_after_hangup(self):
        with peer.transaction(self.db):
            parent = peer.post(self.db, self.room, "Question")
            mid = peer.post(self.db, self.room, "Follow up", parent, "friend")
        send = (*self.call, "send", "--reply", str(mid), "--if-unanswered", "--key")
        self.cli(*send, "review", lose=True)
        original = self.cli(*self.call, "lookup", "--key", "review")["id"]
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Another answer", mid)
            peer.disable(self.db, peer.legs(self.db, self.room)[0])
        before = self.cli(*self.call, "outbox", "--reply-to", str(mid))
        self.assertEqual(
            self.cli(*send, "review"), dict(queued=original, duplicate=True)
        )
        stopped = self.cli(*send, "fresh", reject=True)
        self.assertEqual(json.loads(stopped)["code"], "reply_already_recorded")
        self.assertEqual(self.cli(*self.call, "outbox", "--reply-to", str(mid)), before)
        self.assertFalse(peer.legs(self.db, self.room))

    def test_guarded_reply_stops_when_the_author_hangs_up_before_save(self):
        with peer.transaction(self.db):
            first, second = [
                peer.post(self.db, self.room, "Private", source="friend")
                for _ in range(2)
            ]
            peer.disable(self.db, peer.legs(self.db, self.room)[0])
        self.cli(*self.call, "ack", str(second))
        for mid, state in [(first, "pending"), (second, "acknowledged")]:
            with self.subTest(state=state):
                send = (*self.call, "send", "--reply", str(mid), "--key", "review")
                error = self.cli(*send, "--if-unanswered", reject=True)
                self.assertEqual(json.loads(error)["code"], "reply_target_closed")
                for value in (self.room, "Private", "friend", "review"):
                    self.assertNotIn(value, error)
                self.assertEqual(peer.link.recipients(self.db, mid), {"me": state})
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM messages").fetchone(), (2,)
        )

    def test_guarded_reply_after_hangup_rejects_key_conflicts_and_bad_receipts(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "Question", source="friend")
            other = peer.post(self.db, self.room, "Question", source="friend")
        args = (*self.call, "send", "--key", "review", "--reply")
        rid = self.cli(*args, str(mid), "--if-unanswered")["queued"]
        peer.disable(self.db, peer.legs(self.db, self.room)[0])
        guarded = (*args, str(mid), "--if-unanswered")
        self.assertEqual(self.cli(*guarded), dict(queued=rid, duplicate=True))
        self.cli(*args, str(mid), reject=True)
        errors = [
            self.cli(*guarded, text="changed", reject=True),
            self.cli(*args, str(other), "--if-unanswered", reject=True),
        ]
        self.db.execute("INSERT INTO deliveries(message,role) VALUES(?,'me')", (rid,))
        errors.append(self.cli(*guarded, reject=True))
        self.db.execute("DELETE FROM deliveries WHERE message=? AND role='me'", (rid,))
        self.db.execute("DELETE FROM phone.legs WHERE room=?", (self.room,))
        errors.append(self.cli(*guarded, reject=True))
        for error in errors:
            self.assertIn("Send not confirmed", error)
        self.assertEqual(peer.link.recipients(self.db, other), {"me": "pending"})

    def test_guarded_reply_requires_call_key_and_parent_before_opening_profile(self):
        missing = self.home / "missing"
        send = ("send", "--if-unanswered")
        for args in (
            (*send, "--reply", "1", "--key", "review"),
            (*self.call, *send, "--reply", "1"),
            (*self.call, *send, "--key", "review"),
            (*self.call, *send, "--key", "review", "--reply", "0"),
            (*self.call, *send, "--key", "review", "--reply", str(2**63)),
            (*self.call, *send, "--key", "", "--reply", "1"),
            (*self.call, *send, "--key", "bad key", "--reply", "1"),
        ):
            with self.subTest(args=args):
                self.cli(*args, profile=missing, reject=True)
                self.assertFalse(missing.exists())

    def test_identical_text_with_distinct_keys_and_unkeyed_sends_stays_distinct(self):
        for mid, key in enumerate(("auto-start", "a" * 123), 1):
            result = self.cli(*self.call, "send", "--key", key)
            self.assertEqual(result, {"queued": mid, "duplicate": False})
        self.assertEqual(self.cli("send"), {"queued": 3})
        self.assertEqual(self.cli("send"), {"queued": 4})
        self.assertEqual(
            self.db.execute("SELECT token FROM messages WHERE id=1").fetchone(),
            ("peer:auto-start",),
        )

    def test_local_receipt_survives_hangup_without_reopening_call(self):
        self.cli(*self.call, "send", "--key", "sent")
        (leg,) = peer.legs(self.db, self.room)
        peer.disable(self.db, leg)
        receipt = self.cli(*self.call, "lookup", "--key", "sent")
        self.assertEqual(receipt["id"], 1)
        self.assertEqual(peer.legs(self.db, self.room), [])
        self.cli(*self.call, "send", "--key", "new", reject=True)

    def test_outbox_scopes_counts_and_one_send_without_changing_either_store(self):
        key = ("--key", "draft")
        mid = self.cli(*self.call, "send", *key)["queued"]
        self.cli("--call", self.new_call(), "send", *key)
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "incoming", source="friend")
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        read = (*self.call, "outbox")
        summary = dict(
            queued=1,
            upload_unconfirmed=0,
            awaiting_receipt=0,
            acknowledged=0,
            answered=0,
            closed_unconfirmed=0,
        )
        counts = self.cli(*read)
        self.assertEqual(counts, summary)
        self.assertTrue(all(type(count) is int for count in counts.values()))
        expected = dict(id=mid, recipients={"friend": "queued"})
        self.assertEqual(self.cli(*read, *key), expected)
        self.assertEqual(self.cli(*read, "--id", str(mid)), expected)
        self.assertEqual([path.read_bytes() for path in stores], before)

        (leg,) = peer.legs(self.db, self.room)
        peer.disable(self.db, leg)
        self.assertEqual(self.cli(*read), dict(summary, queued=0, closed_unconfirmed=1))
        self.assertEqual(
            self.cli(*read, *key),
            dict(id=mid, recipients={"friend": "closed_unconfirmed"}),
        )
        self.assertEqual(peer.legs(self.db, self.room), [])

    def test_outbox_seats_keep_only_addressed_guests_after_hangup(self):
        a, b, c, d = [self.dialed_leg(i) for i in range(1, 5)]
        room = peer.add_call(self.db, [d, a, c, b])
        call = ("--call", room)
        key = ("--key", "review")
        mid = self.cli(*call, "send", "--to-seat", "4", "2", *key)["queued"]
        self.cli(*self.call, "send", *key)
        with peer.transaction(self.db):
            for _ in range(2):
                peer.post(self.db, room, "Done", mid, source=b["role"])
            for leg in (a, b, c, d):
                peer.disable(self.db, leg)
            self.db.execute("UPDATE messages SET body=CAST(X'ff' AS TEXT)")
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [p.read_bytes() for p in stores]
        read = (*call, "outbox", "--seats")
        expected = dict(
            id=mid,
            recipients=[
                dict(seat=2, stage="answered"),
                dict(seat=4, stage="closed_unconfirmed"),
            ],
        )
        self.assertEqual(self.cli(*read, *key), expected)
        self.assertEqual(self.cli(*read, "--id", str(mid)), expected)
        self.assertEqual([p.read_bytes() for p in stores], before)

    def test_outbox_seats_show_the_reply_to_its_original_author(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "When?", source=b["role"])
        key = ("--key", "time")
        rid = self.cli(*call, "send", "--reply", str(mid), *key)["queued"]
        read = (*call, "outbox", "--seats")
        self.cli(*read, "--id", str(mid), reject=True)
        self.assertEqual(
            self.cli(*read, *key),
            dict(id=rid, recipients=[dict(seat=2, stage="queued")]),
        )

    def test_outbox_seats_require_selected_sends_and_a_host_conference(self):
        room = peer.add_call(self.db, [self.dialed_leg(1), self.dialed_leg(2)])
        key = ("--key", "review")
        mid = str(self.cli("--call", room, "send", *key)["queued"])
        self.cli(*self.call, "send", *key)
        self.cli(*self.call, "outbox", "--seats", *key, reject=True)
        read = ("--call", room, "outbox", "--seats")
        for flags in (
            (),
            ("--uploads", "--counts"),
            ("--ids", mid, "--counts"),
            ("--reply-to", mid),
            (*key, "--counts"),
            (*key, "--pairing"),
            ("--id", mid, "--limit", "1"),
        ):
            with self.subTest(flags=flags):
                self.cli(*read, *flags, reject=True)

    def test_outbox_seats_reject_a_missing_unaddressed_leg_without_partial_output(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [a, b, c])
        call = ("--call", room)
        key = ("--key", "private-key")
        self.cli(*call, "send", "--to-seat", "2", "3", *key)
        self.db.execute("DELETE FROM phone.legs WHERE pair=?", (a["pair"],))
        error = self.cli(*call, "outbox", *key, "--seats", reject=True)
        for value in (room, key[1], b["number"], c["number"]):
            self.assertNotIn(value, error)

    def test_outbox_counts_distinct_responders_per_question(self):
        legs = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, legs)
        call = ("--call", room)
        a, b = legs[0]["role"], legs[1]["role"]
        send = (*call, "send", "--to", a, b)
        first = self.cli(*send, "--key", "first")["queued"]
        second = self.cli(*send, "--key", "second")["queued"]
        with peer.transaction(self.db):
            for mid, role in ((first, a), (first, a), (second, a), (second, b)):
                peer.post(self.db, room, "ok", mid, source=role)
        self.assertEqual(self.cli(*call, "outbox")["answered"], 3)
        read = (*call, "outbox", "--counts")
        counts = dict(
            queued=1,
            upload_unconfirmed=0,
            awaiting_receipt=0,
            acknowledged=0,
            answered=1,
            closed_unconfirmed=0,
        )
        expected = dict(id=first, total=2, counts=counts)
        self.assertEqual(self.cli(*read, "--key", "first"), expected)
        self.assertEqual(self.cli(*read, "--id", str(first)), expected)
        self.assertEqual(
            self.cli(*read, "--key", "second"),
            dict(id=second, total=2, counts=dict(counts, queued=0, answered=2)),
        )

    def test_outbox_counts_keep_closed_recipients_without_listing_roles(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        key = ("--key", "private")
        mid = self.cli(*call, "send", *key)["queued"]
        self.cli(*self.call, "send", *key)
        with peer.transaction(self.db):
            peer.post(self.db, room, "done", mid, source=a["role"])
            peer.disable(self.db, a)
            peer.disable(self.db, b)
        read = (*call, "outbox", *key, "--counts")
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        result = self.invoke(*read, text="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        counts = self.cli(*call, "outbox")
        self.assertEqual((counts["answered"], counts["closed_unconfirmed"]), (1, 1))
        self.assertEqual(
            json.loads(result.stdout), dict(id=mid, total=2, counts=counts)
        )
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_outbox_counts_require_one_send_in_this_call(self):
        mid = str(self.cli(*self.call, "send", "--key", "mine")["queued"])
        with peer.transaction(self.db):
            incoming = peer.post(self.db, self.room, "question", source="friend")
        read = ("outbox", "--counts")
        self.cli("--call", self.new_call(), *read, "--id", mid, reject=True)
        for args in (
            (),
            ("--reply-to", str(incoming)),
            ("--id", str(incoming)),
            ("--key", "missing"),
            ("--id", mid, "--key", "mine"),
        ):
            with self.subTest(args=args):
                self.cli(*self.call, *read, *args, reject=True)

    def test_outbox_batch_seats_match_original_and_reply_after_hangup(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [c, a, b])
        call = ("--call", room)
        first = self.cli(*call, "send", "--to-seat", "3", "2", "--key", "draft")[
            "queued"
        ]
        with peer.transaction(self.db):
            incoming = peer.post(self.db, room, "Which draft?", first, c["role"])
            reply = peer.post(self.db, room, "Second", incoming)
            for leg in (a, b, c):
                peer.disable(self.db, leg)
            self.db.execute("UPDATE messages SET body=CAST(X'ff' AS TEXT)")
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [p.read_bytes() for p in stores]
        read = (*call, "outbox", "--seats")
        rows = [self.cli(*read, "--id", str(i)) for i in (reply, first)]
        self.assertEqual(
            rows[0]["recipients"], [dict(seat=3, stage="closed_unconfirmed")]
        )
        self.assertEqual(
            rows[1]["recipients"],
            [dict(seat=2, stage="closed_unconfirmed"), dict(seat=3, stage="answered")],
        )
        self.assertEqual(
            self.cli(*read, "--ids", str(reply), str(first)), dict(statuses=rows)
        )
        self.assertEqual(self.cli(*read, "--ids", str(first)), dict(statuses=rows[1:]))
        self.assertEqual([p.read_bytes() for p in stores], before)

    def test_outbox_batch_seats_use_one_roster_for_one_hundred_sends(self):
        room = peer.add_call(self.db, [self.dialed_leg(1), self.dialed_leg(2)])
        with peer.transaction(self.db):
            ids = [peer.post(self.db, room, "Review?") for _ in range(101)]
        selected = ids[:100][::-1]
        with patch.object(
            peer, "conference_roster", wraps=peer.conference_roster
        ) as roster:
            result = peer.outbox(self.db, room, ids=selected, seats=True)
        roster.assert_called_once_with(self.db, room)
        self.assertEqual([row["id"] for row in result["statuses"]], selected)
        read = ("--call", room, "outbox", "--ids")
        self.assertEqual(self.cli(*read, *map(str, selected), "--seats"), result)
        self.cli(*read, *map(str, ids), "--seats", reject=True)

    def test_outbox_batch_seats_withhold_every_row_on_one_invalid_selection(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            first = peer.post(self.db, room, "Private")
            incoming = peer.post(self.db, room, "Question", source=a["role"])
            foreign = peer.post(self.db, self.room, "Other")
            broken = peer.post(self.db, room, "Another")
            self.db.execute(
                "INSERT INTO phone.wire VALUES(?,?,?,NULL,'in',1)",
                (b["pair"], peer.wire.new_id(), broken),
            )
        read = ("--call", room, "outbox", "--seats", "--ids", str(first))
        for invalid in (first, incoming, foreign, broken, 999):
            with self.subTest(invalid=invalid):
                error = self.cli(*read, str(invalid), reject=True)
                for value in ("Private", "statuses", a["number"], b["number"]):
                    self.assertNotIn(value, error)
        self.cli(*self.call, "outbox", "--seats", "--ids", str(foreign), reject=True)

    def test_outbox_batch_preserves_order_and_counts_local_replies(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            first = peer.post(self.db, room, "Private draft", key="peer:review")
            incoming = peer.post(self.db, room, "Which one?", first, a["role"])
            reply = peer.post(self.db, room, "Second", incoming)
            peer.disable(self.db, b)
        read = ("--call", room, "outbox")
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        expected = [
            self.cli(*read, "--id", str(mid), "--counts") for mid in (reply, first)
        ]
        self.assertEqual([row["total"] for row in expected], [1, 2])
        self.assertEqual(expected[0]["counts"]["queued"], 1)
        self.assertEqual(expected[1]["counts"]["answered"], 1)
        self.assertEqual(expected[1]["counts"]["closed_unconfirmed"], 1)
        result = self.invoke(*read, "--ids", str(reply), str(first), text="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), dict(statuses=expected))
        self.assertEqual(
            self.cli(*read, "--ids", str(first), "--counts"),
            dict(statuses=expected[1:]),
        )
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_outbox_batch_limits_distinct_sends_to_one_hundred(self):
        with peer.transaction(self.db):
            ids = [peer.post(self.db, self.room, "Question") for _ in range(101)]
        read = (*self.call, "outbox", "--counts", "--ids")
        selected = ids[:100][::-1]
        rows = self.cli(*read, *map(str, selected))["statuses"]
        self.assertEqual([row["id"] for row in rows], selected)
        self.assertTrue(all(row["counts"]["queued"] == 1 for row in rows))
        self.cli(*read, *map(str, ids), reject=True)

    def test_outbox_batch_rejects_invalid_or_mixed_selectors(self):
        other = self.new_call()
        with peer.transaction(self.db):
            mid = str(peer.post(self.db, self.room, "Private", key="peer:mine"))
            incoming = str(peer.post(self.db, self.room, "Question", source="friend"))
            outside = str(peer.post(self.db, other, "Private"))
        self.cli("outbox", "--ids", mid, reject=True)
        self.cli(
            *self.call, "outbox", "--ids", mid, "Private", text="Private", reject=True
        )
        for args in (
            (),
            (mid, mid),
            (mid, incoming),
            (mid, outside),
            (mid, "999"),
            (mid, "0"),
            (mid, "-1"),
            (mid, str(2**63)),
            (mid, "bad"),
            (mid, "--id", mid),
            (mid, "--ids", mid),
            (mid, "--key", "mine"),
            (mid, "--reply-to", incoming),
        ):
            with self.subTest(args=args):
                self.cli(*self.call, "outbox", "--ids", *args, reject=True)

    def test_outbox_batch_withholds_all_counts_when_one_stage_is_unknown(self):
        (leg,) = peer.legs(self.db, self.room)
        with peer.transaction(self.db):
            first = peer.post(self.db, self.room, "Private", key="peer:review")
            second = peer.post(self.db, self.room, "Private")
            self.db.execute(
                "INSERT INTO phone.wire VALUES(?,?,?,NULL,'in',1)",
                (leg["pair"], peer.wire.new_id(), second),
            )
        error = self.cli(
            *self.call, "outbox", "--ids", str(first), str(second), reject=True
        )
        self.assertIn("1-100 distinct local send IDs", error)
        for value in ("Private", "review", "friend", "statuses"):
            self.assertNotIn(value, error)

    def test_outbox_upload_seats_page_over_a_completed_cursor_and_keep_reply_ids(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [c, a, b])
        with peer.transaction(self.db):
            peer.disable(self.db, a)
            question = peer.post(self.db, room, "Draft")
            incoming = peer.post(self.db, room, "Which one?", question, c["role"])
            reply = peer.post(self.db, room, "Second", incoming)
        read = ("--call", room, "outbox", "--uploads", "--seats", "--limit", "1")
        first = dict(
            id=question,
            reply_to=None,
            recipients=[dict(seat=2, stage="queued"), dict(seat=3, stage="answered")],
        )
        self.assertEqual(self.cli(*read), dict(statuses=[first], next_after=question))
        peer.disable(self.db, b)
        last = dict(
            id=reply, reply_to=incoming, recipients=[dict(seat=3, stage="queued")]
        )
        self.assertEqual(
            self.cli(*read, "--after", str(question)), dict(statuses=[last])
        )
        self.assertEqual(
            self.cli(*read, "--pairing"),
            dict(statuses=[dict(last, waiting_for_pairing=0, waiting_seats=[])]),
        )

    def test_outbox_upload_seats_pairing_only_lists_outstanding_unpaired_copies(self):
        legs = [self.dialed_leg(i, ready=False) for i in range(1, 6)]
        legs[0].update(dial={"box": "private"})
        room = peer.add_call(self.db, legs[::-1])
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "Private", key="peer:check")
            for sent, leg in enumerate(legs[:2]):
                self.db.execute(
                    "INSERT INTO phone.wire VALUES(?,?,?,'private','out',?)",
                    (leg["pair"], peer.wire.new_id(), mid, sent),
                )
            peer.disable(self.db, legs[2])
            peer.save(self.db, dict(legs[3], ready=True))
            self.db.execute("UPDATE messages SET body=CAST(X'ff' AS TEXT)")
        reads = ("--call", room, "outbox", "--uploads", "--seats", "--pairing")
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [p.read_bytes() for p in stores]
        stages = [
            "upload_unconfirmed",
            "awaiting_receipt",
            "closed_unconfirmed",
            "queued",
            "queued",
        ]
        row = dict(
            id=mid,
            reply_to=None,
            waiting_for_pairing=2,
            waiting_seats=[1, 5],
            recipients=[dict(seat=i, stage=s) for i, s in enumerate(stages, 1)],
        )
        self.assertEqual(self.cli(*reads), dict(statuses=[row]))
        self.assertEqual([p.read_bytes() for p in stores], before)

    def test_outbox_upload_seats_use_one_committed_roster_for_the_page(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2, ready=False)
        room = peer.add_call(self.db, [a, b])
        read = ("--call", room, "outbox", "--uploads", "--seats", "--pairing")
        with peer.transaction(self.db):
            for _ in range(3):
                peer.post(self.db, room, "Review?")
        with peer.transaction(self.db):
            peer.save(self.db, dict(b, ready=True))
            page = self.cli(*read)
        self.assertEqual([r["waiting_seats"] for r in page["statuses"]], [[2]] * 3)
        with patch.object(
            peer, "conference_roster", wraps=peer.conference_roster
        ) as roster:
            current = peer.outbox(self.db, room, uploads=True, seats=True, pairing=True)
        roster.assert_called_once_with(self.db, room)
        self.assertEqual(
            [r["waiting_seats"] for r in current["statuses"]], [[], [], []]
        )

    def test_outbox_upload_seats_validate_host_even_without_pending_sends(self):
        self.cli(*self.call, "outbox", "--uploads", "--seats", reject=True)
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [a, b, c])
        read = ("--call", room, "outbox", "--uploads", "--seats")
        self.assertEqual(self.cli(*read), dict(statuses=[]))
        self.cli("--call", room, "send", "--to-seat", "3", "--key", "draft")
        self.db.execute("DELETE FROM phone.legs WHERE pair=?", (a["pair"],))
        for extra in ((), ("--pairing",)):
            error = self.cli(*read, *extra, reject=True)
            for value in (room, "draft", "statuses", c["number"]):
                self.assertNotIn(value, error)

    def test_outbox_pairing_separates_identical_queues_without_names_or_writes(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2, ready=False)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        ids = [
            self.cli(*call, "send", "--to", leg["role"], "--key", key)["queued"]
            for leg, key in ((b, "later"), (a, "now"))
        ]
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        read = (*call, "outbox", "--uploads")
        counts = dict(peer.empty_stage_counts(), queued=1)
        rows = [dict(id=i, reply_to=None, total=1, counts=counts) for i in ids]
        self.assertEqual(self.cli(*read), dict(statuses=rows))
        result = self.invoke(*read, "--pairing", text="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for row, waiting in zip(rows, (1, 0), strict=True):
            row["waiting_for_pairing"] = waiting
        self.assertEqual(json.loads(result.stdout), dict(statuses=rows))
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_outbox_pairing_counts_only_outstanding_open_copies_in_one_read(self):
        legs = [self.dialed_leg(i, ready=False) for i in range(1, 5)]
        room = peer.add_call(self.db, legs)
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "Private", key="peer:draft")
            for sent, leg in enumerate(legs[:2]):
                self.db.execute(
                    "INSERT INTO phone.wire VALUES(?,?,?,'private','out',?)",
                    (leg["pair"], peer.wire.new_id(), mid, sent),
                )
            peer.disable(self.db, legs[2])
        page = self.read_counts_without_message_text(
            lambda db: peer.outbox(db, room, uploads=True, pairing=True)
        )
        counts = dict(
            peer.empty_stage_counts(),
            queued=1,
            upload_unconfirmed=1,
            awaiting_receipt=1,
            closed_unconfirmed=1,
        )
        row = dict(id=mid, reply_to=None, total=4, counts=counts, waiting_for_pairing=2)
        self.assertEqual(page, dict(statuses=[row]))

    def test_outbox_pairing_waits_for_committed_acceptance_even_with_keys(self):
        leg = self.dialed_leg(1, side="guest")
        room = peer.add_call(self.db, [dict(leg, pending={"box": "private"})])
        with peer.transaction(self.db):
            peer.post(self.db, room, "Hello")
        read = ("--call", room, "outbox", "--uploads", "--pairing")
        with peer.transaction(self.db):
            peer.save(self.db, leg)
            self.assertEqual(self.cli(*read)["statuses"][0]["waiting_for_pairing"], 1)
        self.assertEqual(self.cli(*read)["statuses"][0]["waiting_for_pairing"], 0)

    def test_outbox_pairing_rejects_inconsistent_routes_without_partial_output(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        for leg in (a, b):
            self.cli(*call, "send", "--to", leg["role"], text="Private")
        read = (*call, "outbox", "--uploads", "--pairing")
        for bad in (dict(b, ready=1), dict(b, role=a["role"])):
            peer.save(self.db, dict(bad, token="private-token"))
            error = self.cli(*read, reject=True)
            for value in (
                "Private",
                "private-token",
                "statuses",
                b["number"],
                b["pair"],
            ):
                self.assertNotIn(value, error)
        peer.save(self.db, b)
        self.db.execute(
            "UPDATE rooms SET roles=? WHERE name=?",
            (json.dumps(["me", a["role"]]), room),
        )
        self.cli(*read, reject=True)

    def test_outbox_pairing_requires_uploads(self):
        self.cli(*self.call, "send", "--key", "review")
        for options in ((), ("--id", "1"), ("--key", "review")):
            self.cli(*self.call, "outbox", "--pairing", *options, reject=True)
        with self.assertRaises(ValueError):
            peer.outbox(self.db, self.room, pairing=True)

    def test_outbox_open_questions_keep_only_original_targets_after_hangup(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [a, b, c])
        call = ("--call", room)
        mid = self.cli(*call, "send", "--to-seat", "2", "3", "--key", "review")[
            "queued"
        ]
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Elsewhere")
            incoming = peer.post(self.db, room, "Which draft?", mid, b["role"])
            peer.post(self.db, room, "Second", incoming)
            for leg in (a, b, c):
                peer.disable(self.db, leg)
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        read = (*call, "outbox", "--open-questions")
        row = dict(
            id=mid,
            recipients=[
                dict(seat=2, stage="answered"),
                dict(seat=3, stage="closed_unconfirmed"),
            ],
            unanswered_seats=[3],
        )
        self.assertEqual(self.cli(*read, "--seats"), dict(statuses=[row]))
        expected = self.cli(*call, "outbox", "--ids", str(mid))
        self.assertEqual(self.cli(*read), expected)
        self.assertEqual(self.cli(*read, "--counts"), expected)
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_outbox_open_questions_page_after_an_answer_and_new_send(self):
        read = (*self.call, "outbox", "--open-questions")
        self.assertEqual(self.cli(*read), dict(statuses=[]))
        self.cli(*read, "--seats", reject=True)
        with peer.transaction(self.db):
            first, second, last = [
                peer.post(self.db, self.room, "Note") for _ in range(3)
            ]
        page = self.cli(*read, "--limit", "1")
        self.assertEqual(page["next_before"], last)
        self.assertEqual([r["id"] for r in page["statuses"]], [last])
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Ready", last, "friend")
            latest = peer.post(self.db, self.room, "New")
        self.assertEqual(
            self.cli(*read, "--before", str(last)),
            self.cli(*self.call, "outbox", "--ids", str(second), str(first)),
        )
        self.assertEqual(
            [r["id"] for r in self.cli(*read)["statuses"]], [latest, second, first]
        )
        self.assertEqual(self.cli(*read, "--before", str(first)), dict(statuses=[]))

    def test_outbox_open_questions_require_one_call_and_an_original_cursor(self):
        room = self.new_call()
        with peer.transaction(self.db):
            other = peer.post(self.db, room, "Private")
            incoming = peer.post(self.db, self.room, "Question", source="friend")
            reply = peer.post(self.db, self.room, "Answer", incoming)
            mid = str(peer.post(self.db, self.room, "Draft", key="peer:review"))
        read = (*self.call, "outbox")
        self.assertEqual(
            self.cli(*read, "--open-questions", "--before", mid), dict(statuses=[])
        )
        self.cli("outbox", "--open-questions", reject=True)
        self.cli(*read, "--before", mid, reject=True)
        self.cli(*read, "--uploads", "--before", mid, reject=True)
        for args in (
            ("--id", mid),
            ("--ids", mid),
            ("--key", "review"),
            ("--reply-to", str(incoming)),
            ("--uploads",),
            ("--pairing",),
            ("--after", "0"),
            ("--counts", "--seats"),
            ("--before", mid, "--before", mid),
            ("--limit", "0"),
            ("--limit", "101"),
            *(("--before", str(i)) for i in (other, incoming, reply, 0, 999, 2**63)),
        ):
            with self.subTest(args=args):
                self.cli(*read, "--open-questions", *args, reject=True)

    def test_outbox_open_questions_reject_inconsistent_replies_without_partial_rows(
        self,
    ):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            broken = peer.post(self.db, room, "Private")
            valid = peer.post(self.db, room, "Newer")
            self.db.execute(
                "UPDATE deliveries SET status='answered' WHERE message=? AND role=?",
                (broken, a["role"]),
            )
        read = ("--call", room, "outbox", "--open-questions")
        self.assertEqual(self.cli(*read, "--limit", "1")["next_before"], valid)
        for options in ((), ("--seats",)):
            error = self.cli(*read, *options, reject=True)
            for value in ("Private", "statuses", a["number"], b["number"]):
                self.assertNotIn(value, error)

    def test_outbox_open_questions_read_metadata_in_one_transaction(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "Private", key="peer:review")
            page = peer.outbox(self.db, self.room, open_questions=True)
            self.assertTrue(self.db.in_transaction)
        self.assertEqual(page["statuses"][0]["id"], mid)

        def metadata_only(action, table, column, *_):
            if action == sqlite3.SQLITE_READ:
                if column in ("body", "token", "box") or not self.db.in_transaction:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(metadata_only)
        try:
            self.assertEqual(peer.outbox(self.db, self.room, open_questions=True), page)
            self.assertFalse(self.db.in_transaction)
        finally:
            self.db.set_authorizer(None)

    def test_open_questions_connection_filters_before_page_and_lookahead(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])

        def ask(leg):
            return peer._post(
                self.db, room, "Review", None, "me", None, False, targets=[leg["role"]]
            )["id"]

        with peer.transaction(self.db):
            ask(a)
            older = ask(b)
            ask(a)
            newer = ask(b)
            for _ in range(101):
                ask(a)
            peer.disable(self.db, a)
        read = (
            "--call",
            room,
            "outbox",
            "--open-questions",
            "--connection",
            "open",
            "--seats",
            "--limit",
            "1",
        )
        row = dict(
            recipients=[dict(seat=2, stage="queued")],
            unanswered_seats=[2],
            matching_seats=[2],
        )
        self.assertEqual(
            self.cli(*read), dict(statuses=[dict(row, id=newer)], next_before=newer)
        )
        with peer.transaction(self.db):
            peer.post(self.db, room, "Ready", newer, b["role"])
            peer.post(self.db, room, "Later")
        self.assertEqual(
            self.cli(*read, "--before", str(newer)),
            dict(statuses=[dict(row, id=older)]),
        )

    def test_open_questions_connection_counts_only_unanswered_matching_targets(self):
        a, b, c, d = [self.dialed_leg(i, ready=i != 4) for i in range(1, 5)]
        room = peer.add_call(self.db, [a, b, c, d])
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "Review")
            peer.post(self.db, room, "Done", mid, b["role"])
            peer.disable(self.db, a)
        read = ("--call", room, "outbox", "--open-questions")
        [row] = self.cli(*read)["statuses"]
        self.assertEqual(row["total"], 4)
        for connection, seats in (("open", [3, 4]), ("closed", [1])):
            query = (*read, "--connection", connection)
            expected = dict(statuses=[dict(row, matching_unanswered=len(seats))])
            self.assertEqual(self.cli(*query), expected)
            self.assertEqual(self.cli(*query, "--counts"), expected)
            [detail] = self.cli(*query, "--seats")["statuses"]
            self.assertEqual(detail["matching_seats"], seats)
            self.assertEqual(detail["unanswered_seats"], [1, 3, 4])

    def test_open_questions_connection_reads_committed_routes_without_writes(self):
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Private")
        read = (*self.call, "outbox", "--open-questions", "--connection")
        with peer.transaction(self.db):
            peer.disable(self.db, peer.legs(self.db, self.room)[0])
            [row] = self.cli(*read, "open")["statuses"]
            self.assertEqual(row["counts"]["queued"], 1)
            self.assertEqual(self.cli(*read, "closed"), dict(statuses=[]))
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        self.assertEqual(self.cli(*read, "open"), dict(statuses=[]))
        [row] = self.cli(*read, "closed")["statuses"]
        self.assertEqual(row["counts"]["closed_unconfirmed"], 1)
        self.assertEqual(row["matching_unanswered"], 1)
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_open_questions_connection_checks_all_routes_and_selected_receipts(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "Private")
            peer.disable(self.db, a)
        read = ("--call", room, "outbox", "--open-questions", "--connection")
        self.assertEqual(self.cli(*read, "open")["statuses"][0]["id"], mid)
        self.db.execute(
            "UPDATE deliveries SET status='answered' WHERE message=? AND role=?",
            (mid, a["role"]),
        )
        self.cli(*read, "open", reject=True)
        self.db.execute("DELETE FROM phone.legs WHERE pair=?", (a["pair"],))
        self.cli(*read, "closed", reject=True)

    def test_open_questions_connection_requires_one_filter_and_valid_cursor(self):
        other = self.new_call()
        with peer.transaction(self.db):
            mid = str(peer.post(self.db, other, "Other"))
        read = (*self.call, "outbox")
        query = ("--open-questions", "--connection", "closed")
        self.assertEqual(self.cli(*read, *query), dict(statuses=[]))
        for args in (
            ("--connection", "open"),
            ("--uploads", "--connection", "closed"),
            ("--open-questions", "--connection", "online"),
            (*query, "--connection", "open"),
            (*query, "--before", mid),
            (*query, "--limit", "0"),
            (*query, "--seats"),
        ):
            with self.subTest(args=args):
                self.cli(*read, *args, reject=True)

    def test_open_questions_to_seat_filters_before_paging_and_lookahead(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [b, a])
        with peer.transaction(self.db):
            first = peer.post(self.db, room, "First")
            second = peer.post(self.db, room, "Second")
            for _ in range(21):
                other = peer.post(self.db, room, "Still waiting on seat one")
                peer.post(self.db, room, "Reviewed", other, b["role"])
        read = (
            "--call",
            room,
            "outbox",
            "--open-questions",
            "--to-seat",
            "2",
            "--limit",
            "1",
        )
        page = self.cli(*read)
        self.assertEqual(page["next_before"], second)
        [row] = page["statuses"]
        self.assertEqual(row["id"], second)
        self.assertEqual(row["matching_seats"], [2])
        self.assertEqual(row["unanswered_seats"], [1, 2])
        with peer.transaction(self.db):
            peer.post(self.db, room, "Done", second, b["role"])
            peer.post(self.db, room, "Later")
        self.assertEqual(
            self.cli(*read, "--before", str(second)),
            dict(statuses=[dict(row, id=first)]),
        )

    def test_open_questions_to_seat_intersects_connection_and_original_targets(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [c, b, a])
        call = ("--call", room)
        mid = self.cli(*call, "send", "--to-seat", "3", "1", "--key", "review")[
            "queued"
        ]
        peer.disable(self.db, a)
        read = (*call, "outbox", "--open-questions", "--to-seat")
        row = dict(
            id=mid,
            recipients=[
                dict(seat=1, stage="closed_unconfirmed"),
                dict(seat=3, stage="queued"),
            ],
            unanswered_seats=[1, 3],
        )
        for seat, mode, opposite in ((1, "closed", "open"), (3, "open", "closed")):
            expected = dict(statuses=[dict(row, matching_seats=[seat])])
            self.assertEqual(self.cli(*read, str(seat)), expected)
            self.assertEqual(
                self.cli(*read, str(seat), "--seats", "--connection", mode), expected
            )
            self.assertEqual(
                self.cli(*read, str(seat), "--connection", opposite), dict(statuses=[])
            )
        self.assertEqual(self.cli(*read, "2"), dict(statuses=[]))

    def test_open_questions_to_seat_checks_the_original_roster_even_without_matches(
        self,
    ):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        read = ("outbox", "--open-questions", "--connection", "closed", "--to-seat")
        self.assertEqual(self.cli("--call", room, *read, "2"), dict(statuses=[]))
        self.cli(*self.call, *read, "1", reject=True)
        self.cli("--call", room, *read, "3", reject=True)
        self.db.execute("DELETE FROM phone.legs WHERE pair=?", (a["pair"],))
        self.cli("--call", room, *read, "1", reject=True)

    def test_open_questions_to_seat_rejects_ambiguous_selectors(self):
        room = peer.add_call(self.db, [self.dialed_leg(1), self.dialed_leg(2)])
        read = ("--call", room, "outbox")
        query = ("--open-questions", "--to-seat", "1")
        self.assertEqual(self.cli(*read, *query), dict(statuses=[]))
        for args in (
            ("--to-seat", "1"),
            ("--uploads", "--to-seat", "1"),
            ("--open-questions", "--to-seat", "01"),
            (*query, "--to-seat", "2"),
            (*query, "2"),
            (*query, "--counts"),
            (*query, "--before", "1"),
        ):
            with self.subTest(args=args):
                self.cli(*read, *args, reject=True)

    def test_open_questions_to_seat_reads_only_metadata_in_one_snapshot(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "Private", key="peer:review")
            peer.post(self.db, room, "Done", mid, a["role"])

        def metadata_only(action, table, column, *_):
            if action == sqlite3.SQLITE_READ:
                if column in ("body", "token", "box") or not self.db.in_transaction:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(metadata_only)
        try:
            page = peer.outbox(self.db, room, open_questions=True, to_seat=2)
            self.assertFalse(self.db.in_transaction)
        finally:
            self.db.set_authorizer(None)
        [row] = page["statuses"]
        self.assertEqual(row["matching_seats"], [2])
        self.assertEqual(row["recipients"][0], dict(seat=1, stage="answered"))
        for value in ("Private", "review", a["number"], b["number"]):
            self.assertNotIn(value, json.dumps(page))

    def test_outbox_uploads_recovers_original_and_reply_without_text_or_writes(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Elsewhere")
            original = peer.post(self.db, room, "Private", key="peer:review")
            incoming = peer.post(self.db, room, "Which draft?", original, a["role"])
            reply = peer.post(self.db, room, "Second", incoming)
            self.db.execute(
                "INSERT INTO phone.wire VALUES(?,?,?,'private','out',0)",
                (b["pair"], peer.wire.new_id(), original),
            )
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        read = ("--call", room, "outbox")
        expected = [
            dict(self.cli(*read, "--id", str(mid), "--counts"), reply_to=parent)
            for mid, parent in ((original, None), (reply, incoming))
        ]
        self.assertEqual(expected[0]["counts"]["answered"], 1)
        self.assertEqual(expected[0]["counts"]["upload_unconfirmed"], 1)
        self.assertEqual(expected[1]["counts"]["queued"], 1)
        result = self.invoke(*read, "--uploads", "--counts", "--after", "0", text="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), dict(statuses=expected))
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_outbox_uploads_pages_by_message_without_reading_text_keys_or_boxes(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            first = peer.post(self.db, room, "Draft", key="peer:draft")
            peer.post(self.db, room, "Next")
        page = self.read_counts_without_message_text(
            lambda db: peer.outbox(db, room, uploads=True, limit=1)
        )
        counts = dict(peer.empty_stage_counts(), queued=2)
        self.assertEqual(
            page,
            dict(
                statuses=[dict(id=first, reply_to=None, total=2, counts=counts)],
                next_after=first,
            ),
        )

    def test_outbox_uploads_pages_by_send_after_the_cursor_is_uploaded(self):
        leg = self.dialed_leg(1)
        room = peer.add_call(self.db, [leg])
        with peer.transaction(self.db):
            ids = [peer.post(self.db, room, "Review?") for _ in range(102)]
        read = ("--call", room, "outbox", "--uploads")
        first = self.cli(*read)
        self.assertEqual([r["id"] for r in first["statuses"]], ids[:20])
        self.assertEqual(first["next_after"], ids[19])
        with peer.transaction(self.db):
            for mid in (ids[19], ids[20], ids[-1]):
                self.db.execute(
                    "INSERT INTO phone.wire VALUES(?,?,?,NULL,'out',1)",
                    (leg["pair"], peer.wire.new_id(), mid),
                )
        tail = self.cli(*read, "--after", str(first["next_after"]), "--limit", "100")
        self.assertEqual([r["id"] for r in tail["statuses"]], ids[21:-1])
        self.assertNotIn("next_after", tail)
        self.assertEqual(self.cli(*read, "--after", str(ids[-2])), dict(statuses=[]))

    def test_outbox_uploads_requires_a_scoped_cursor_and_exclusive_selector(self):
        leg = self.dialed_leg(1)
        room = peer.add_call(self.db, [leg])
        with peer.transaction(self.db):
            outside = peer.post(self.db, self.room, "Private")
            parent = peer.post(self.db, room, "Question", source=leg["role"])
            mid = str(peer.post(self.db, room, "Reply", parent, key="peer:answer"))
        read = ("--call", room, "outbox")
        self.cli("outbox", "--uploads", reject=True)
        self.cli(*read, "--after", mid, reject=True)
        self.cli(*read, "--limit", "1", reject=True)
        for args in (
            ("--id", mid),
            ("--ids", mid),
            ("--key", "answer"),
            ("--reply-to", str(parent)),
            ("--after", mid, "--after", "0"),
            ("--limit", "1", "--limit", "2"),
            ("--limit", "0"),
            ("--limit", "101"),
            *(("--after", str(i)) for i in (outside, parent, 999, -1, 2**63)),
        ):
            with self.subTest(args=args):
                self.cli(*read, "--uploads", *args, reject=True)

    def test_outbox_uploads_rejects_broken_routes_and_parents_without_partial_results(
        self,
    ):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            peer.post(self.db, room, "Private", key="peer:review")
            parent = peer.post(self.db, room, "Question", source=a["role"])
            wrong = peer.post(self.db, room, "Another", source=b["role"])
            reply = peer.post(self.db, room, "Answer", parent)
            self.db.execute(
                "INSERT INTO phone.wire VALUES(?,?,?,NULL,'in',1)",
                (a["pair"], peer.wire.new_id(), reply),
            )
        read = ("--call", room, "outbox", "--uploads")
        error = self.cli(*read, reject=True)
        for value in ("Private", "review", a["number"], "statuses"):
            self.assertNotIn(value, error)
        with peer.transaction(self.db):
            self.db.execute("DELETE FROM phone.wire WHERE mid=?", (reply,))
            self.db.execute("UPDATE messages SET reply_to=? WHERE id=?", (wrong, reply))
        self.cli(*read, reject=True)

    def test_reply_stages_batch_preserves_order_and_committed_answers(self):
        with peer.transaction(self.db):
            first = peer.post(self.db, self.room, "First?", source="friend")
            other = peer.post(self.db, self.room, "Other?", source="friend")
            rid = peer.post(self.db, self.room, "Yes", first)
            follow = peer.post(self.db, self.room, "When?", rid, "friend")
            later = peer.post(self.db, self.room, "Also", first)
        self.cli(*self.call, "ack", str(other))
        read = (*self.call, "outbox", "--reply-to")
        order = [str(follow), str(first), str(other)]
        before = [self.cli(*read, mid) for mid in order]
        self.assertEqual(
            before[1]["replies"],
            [dict(id=rid, stage="answered"), dict(id=later, stage="queued")],
        )
        with peer.transaction(self.db):
            answer = peer.post(self.db, self.room, "Today", follow)
            self.assertEqual(self.cli(*read, *order), dict(statuses=before))
        before[0] = dict(
            reply_to=follow,
            status="answered",
            replies=[dict(id=answer, stage="queued")],
        )
        self.assertEqual(self.cli(*read, *order), dict(statuses=before))
        self.db.execute(
            "UPDATE deliveries SET status='pending' WHERE message=?", (rid,)
        )
        self.cli(*read, *order[::-1], reject=True)

    def test_reply_stages_batch_checks_all_ids_without_fetching_messages(self):
        with peer.transaction(self.db):
            ids = [
                peer.post(self.db, self.room, "Private", source="friend")
                for _ in range(100)
            ]
            for mid in ids:
                peer.post(self.db, self.room, "Answer", mid)
        result = self.read_reply_stages_metadata_only(ids[::-1])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(
            result["statuses"],
            [
                dict(
                    reply_to=i,
                    status="answered",
                    replies=[dict(id=i + 100, stage="queued")],
                )
                for i in reversed(ids)
            ],
        )

    def test_reply_stages_batch_rejects_mixed_or_incomplete_selections(self):
        other = self.new_call()
        with peer.transaction(self.db):
            one = peer.post(self.db, self.room, "Private", source="friend")
            two = peer.post(self.db, self.room, "Private", source="friend")
            rid = peer.post(self.db, self.room, "Answer", two)
            outside = peer.post(self.db, other, "Other", source="friend")
            extra = [
                peer.post(self.db, self.room, "More", source="friend")
                for _ in range(99)
            ]
        read = (*self.call, "outbox", "--reply-to", str(one))
        self.assertEqual(len(self.cli(*read, str(two))["statuses"]), 2)
        for invalid in (one, outside, rid, 0, -1, 999, 2**63, "Private"):
            with self.subTest(invalid=invalid):
                self.cli(*read, str(invalid), text="Private", reject=True)
        self.cli(*read, str(two), *map(str, extra), reject=True)
        self.db.execute("INSERT INTO deliveries(message,role) VALUES(?,'me')", (rid,))
        self.cli(*read, str(two), text="Private", reject=True)
        self.db.execute("DELETE FROM deliveries WHERE message=?", (rid,))
        self.cli(*read, str(two), text="Private", reject=True)

    def test_reply_stages_after_another_agent_answered_a_nested_message(self):
        with peer.transaction(self.db):
            original = peer.post(self.db, self.room, "review?")
            mid = peer.post(self.db, self.room, "which draft?", original, "friend")
        read = (*self.call, "outbox", "--reply-to", str(mid))
        expected = dict(reply_to=mid, status="pending", replies=[])
        self.assertEqual(self.cli(*read), expected)
        with peer.transaction(self.db):
            peer.link.handle(
                self.db, Namespace(action="ack", id=mid, room=self.room, role="me")
            )
        self.assertEqual(self.cli(*read), dict(expected, status="acknowledged"))
        with peer.transaction(self.db):
            first = peer.post(self.db, self.room, "third", mid, key="auto-2")
            child = peer.post(self.db, self.room, "ready?", first, "friend")
            peer.post(self.db, self.room, "yes", child)
            second = peer.post(self.db, self.room, "correction", mid)
        error = self.cli(
            *self.call,
            "send",
            "--reply",
            str(mid),
            "--key",
            "new",
            "--if-unanswered",
            reject=True,
        )
        self.assertIn("outbox --reply-to", json.loads(error)["hint"])
        self.assertEqual(
            self.cli(*read),
            dict(
                reply_to=mid,
                status="answered",
                replies=[
                    dict(id=first, stage="answered"),
                    dict(id=second, stage="queued"),
                ],
            ),
        )
        self.db.execute(
            "UPDATE deliveries SET status='pending' WHERE message=?", (original,)
        )
        self.cli(*read, reject=True)

    def test_reply_stages_use_one_committed_snapshot_even_after_hangup(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "incoming", source="friend")
            rid = peer.post(self.db, self.room, "one", mid)
        read = (*self.call, "outbox", "--reply-to", str(mid))
        with peer.transaction(self.db):
            later = peer.post(self.db, self.room, "two", mid)
            peer.disable(self.db, peer.legs(self.db, self.room)[0])
            self.assertEqual(self.cli(*read)["replies"], [dict(id=rid, stage="queued")])
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        self.assertEqual(
            self.cli(*read)["replies"],
            [dict(id=i, stage="closed_unconfirmed") for i in (rid, later)],
        )
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_reply_stages_do_not_read_text_keys_or_run_one_query_per_reply(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "private", source="friend")
            ids = [peer.post(self.db, self.room, "answer", mid) for _ in range(105)]
        result = self.read_reply_stages_metadata_only(mid)
        self.assertEqual(result["replies"], [dict(id=i, stage="queued") for i in ids])

    def read_reply_stages_metadata_only(self, mid):
        queries = []

        def metadata_only(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and column in ("body", "token", "box"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(metadata_only)
        self.db.set_trace_callback(queries.append)
        try:
            result = peer.outbox(self.db, self.room, reply_to=mid)
        finally:
            self.db.set_trace_callback(None)
            self.db.set_authorizer(None)
        self.assertLess(len(queries), 10)
        return result

    def test_reply_stages_reject_wrong_recipient_extra_leg_and_invalid_receipt(self):
        room = peer.add_call(
            self.db, [dict(pair=peer.wire.new_id(), role=r) for r in ("left", "right")]
        )
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "question", source="left")
            rid = peer.post(self.db, room, "answer", mid)
        read = ("--call", room, "outbox", "--reply-to", str(mid))
        self.assertEqual(self.cli(*read)["replies"], [dict(id=rid, stage="queued")])
        self.db.execute(
            "INSERT INTO deliveries(message,role) VALUES(?,'right')", (rid,)
        )
        self.cli(*read, reject=True)
        self.db.execute(
            "DELETE FROM deliveries WHERE message=? AND role='left'", (rid,)
        )
        self.cli(*read, reject=True)
        self.db.execute("UPDATE deliveries SET role='left' WHERE message=?", (rid,))
        self.db.execute(
            "UPDATE deliveries SET status='pending' WHERE message=?", (mid,)
        )
        self.cli(*read, reject=True)
        with peer.transaction(self.db):
            new = peer.post(self.db, room, "new", source="left")
            self.db.execute(
                "DELETE FROM phone.legs WHERE room=? AND role='left'", (room,)
            )
        self.cli("--call", room, "outbox", "--reply-to", str(new), reject=True)

    def test_reply_stages_require_one_incoming_id_in_the_selected_call(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "incoming", source="friend")
            sent = peer.post(self.db, self.room, "outgoing")
        read = ("outbox", "--reply-to", str(mid))
        self.cli(*read, reject=True)
        self.cli("--call", self.new_call(), *read, reject=True)
        for args in (
            (*read, "--id", str(sent)),
            (*read, "--key", "draft"),
            (*read, "--reply-to", str(mid)),
            ("outbox", "--reply-to", str(sent)),
            ("outbox", "--reply-to", "0"),
            ("outbox", "--reply-to", "999"),
            ("outbox", "--reply-to", str(2**63)),
        ):
            with self.subTest(args=args):
                self.cli(*self.call, *args, reject=True)
        peer.disable(self.db, peer.legs(self.db, self.room)[0])
        self.assertEqual(self.cli(*self.call, *read)["replies"], [])

    def test_outbox_fails_closed_on_inconsistent_transport_metadata(self):
        mid = self.cli(*self.call, "send", "--key", "check")["queued"]
        (leg,) = peer.legs(self.db, self.room)
        self.db.execute(
            "INSERT INTO phone.wire VALUES(?,?,?,NULL,'in',1)",
            (leg["pair"], peer.wire.new_id(), mid),
        )
        self.cli(*self.call, "outbox", "--key", "check", reject=True)
        self.cli(*self.call, "outbox", "--key", "check", "--counts", reject=True)
        self.db.execute("DELETE FROM phone.legs WHERE room=?", (self.room,))
        self.cli(*self.call, "outbox", reject=True)

    def test_outbox_rejects_ambiguous_foreign_or_invalid_selectors(self):
        mid = str(self.cli(*self.call, "send", "--key", "mine")["queued"])
        self.cli("outbox", reject=True)
        self.cli("outbox", "--id", mid, reject=True)
        with peer.transaction(self.db):
            other = peer.post(
                self.db, self.room, "incoming", source="friend", key="peer:remote"
            )
        elsewhere = ("--call", self.new_call(), "outbox")
        self.cli(*elsewhere, "--id", mid, reject=True)
        self.cli(*elsewhere, "--key", "mine", reject=True)
        for args in (
            ("--id", str(other)),
            ("--key", "remote"),
            ("--id", "0"),
            ("--key", "bad key"),
            ("--id", mid, "--id", mid),
            ("--key", "mine", "--key", "mine"),
            ("--id", mid, "--key", "mine"),
        ):
            with self.subTest(args=args):
                self.cli(*self.call, "outbox", *args, reject=True)

    def test_reply_seats_keep_the_full_roster_after_hangup(self):
        later = self.dialed_leg(1, ready=False)
        a, b = self.dialed_leg(2), self.dialed_leg(3)
        room = peer.add_call(self.db, [b, later, a])
        call = ("--call", room)
        parent = self.cli(*call, "send", "--joined", "--key", "review")["queued"]
        with peer.transaction(self.db):
            first = peer.post(self.db, room, "同意", parent, b["role"])
            second = peer.post(self.db, room, "同意", parent, a["role"])
        expected = dict(
            room=room,
            messages=[
                dict(id=first, seat=3, text="同意", reply_to=parent),
                dict(id=second, seat=2, text="同意", reply_to=parent),
            ],
        )
        read = (*call, "replies", "--key", "review", "--seats")
        self.assertEqual(self.cli(*read), expected)
        for leg in (later, a, b):
            peer.disable(self.db, leg)
        self.assertEqual(self.cli(*read), expected)
        self.assertEqual(peer.link.recipients(self.db, first), {"me": "pending"})

    def test_reply_seats_filter_pending_before_paging(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [b, a])
        with peer.transaction(self.db):
            parent = peer.post(self.db, room, "Review?")
            handled = peer.post(self.db, room, "Old", parent, b["role"])
            first = peer.post(self.db, room, "Draft", parent, b["role"])
            peer.post(self.db, room, "Other", parent, a["role"])
            last = peer.post(self.db, room, "Final", parent, b["role"])
        self.cli("--call", room, "ack", str(handled))
        read = (
            "--call",
            room,
            "replies",
            "--parent",
            str(parent),
            "--pending",
            "--from-seat",
            "2",
            "--limit",
            "1",
        )
        row = dict(id=first, seat=2, text="Draft", reply_to=parent)
        self.assertEqual(
            self.cli(*read), dict(room=room, messages=[row], next_after=first)
        )
        self.assertEqual(
            self.cli(*read, "--seats", "--after", str(first)),
            dict(room=room, messages=[dict(row, id=last, text="Final")]),
        )

    def test_reply_seats_require_one_addressed_seat_when_filtering(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        call = ("--call", room)
        self.cli(*call, "send", "--to", a["role"], "--key", "review")
        read = (*call, "replies", "--key", "review")
        self.assertEqual(
            self.cli(*read, "--from-seat", "1"), dict(room=room, messages=[])
        )
        for flags in (
            ("--from-seat", "0"),
            ("--from-seat", "2"),
            ("--from-seat", "3"),
            ("--from-seat", "1", "--from-seat", "1"),
            ("--from", a["role"], "--seats"),
            ("--from", a["role"], "--from-seat", "1"),
        ):
            with self.subTest(flags=flags):
                self.cli(*read, *flags, reject=True)

    def test_reply_seats_require_both_stores_only_when_requested(self):
        room = peer.add_call(self.db, [self.dialed_leg(i) for i in (1, 2)])
        self.cli("--call", room, "send", "--key", "review")
        snapshot = self.home / "snapshot"
        snapshot.mkdir(mode=0o700)
        (snapshot / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        read = ("--call", room, "replies", "--key", "review")
        self.assertEqual(
            self.cli(*read, profile=snapshot), dict(room=room, messages=[])
        )
        self.cli(*read, "--seats", profile=snapshot, reject=True)
        self.cli(*read, "--from-seat", "1", profile=snapshot, reject=True)
        self.assertFalse((snapshot / "phone.db").exists())
        mid = self.cli(*self.call, "send")["queued"]
        self.cli(*self.call, "replies", "--parent", str(mid), "--seats", reject=True)

    def test_reply_seats_reject_a_missing_seat_without_exposing_replies(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [a, b, c])
        with peer.transaction(self.db):
            parent = peer.post(self.db, room, "Review?")
            peer.post(self.db, room, "Private", parent, b["role"])
            self.db.execute("DELETE FROM phone.legs WHERE pair=?", (a["pair"],))
        read = ("--call", room, "replies", "--parent", str(parent))
        for flags in (("--seats",), ("--from-seat", "1")):
            error = self.cli(*read, *flags, reject=True)
            for field in ("Private", b["number"], room):
                self.assertNotIn(field, error)

    def test_reply_seats_reject_a_mismatched_receipt_without_a_partial_page(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            parent = peer.post(self.db, room, "Review?")
            for leg in (a, b):
                peer.post(self.db, room, "Private answer", parent, leg["role"])
            self.db.execute(
                "UPDATE deliveries SET status='pending' WHERE message=? AND role=?",
                (parent, b["role"]),
            )
        read = ("--call", room, "replies", "--parent", str(parent))
        for flags in (("--seats",), ("--from-seat", b["number"])):
            error = self.cli(*read, *flags, reject=True)
            for field in ("Private answer", b["number"], room):
                self.assertNotIn(field, error)

    def test_replies_page_only_direct_answers_in_one_call_after_hangup(self):
        key = ("--key", "review")
        read = (*self.call, "replies", *key)
        parent = self.cli(*self.call, "send", *key)["queued"]
        self.assertEqual(self.cli(*read), dict(room=self.room, messages=[]))
        other = self.new_call()
        elsewhere = self.cli("--call", other, "send", *key)["queued"]
        with peer.transaction(self.db):
            first = peer.post(self.db, self.room, "draft", parent, "friend")
            followup = peer.post(self.db, self.room, "clarify", first)
            peer.post(self.db, self.room, "nested", followup, "friend")
            last = peer.post(self.db, self.room, "final", parent, "friend")
            peer.post(self.db, other, "other call", elsewhere, "friend")
        (leg,) = peer.legs(self.db, self.room)
        peer.disable(self.db, leg)

        def answer(mid, text):
            return dict(id=mid, source="friend", to=["me"], text=text, reply_to=parent)

        self.assertEqual(
            self.cli(*read, "--limit", "1"),
            dict(room=self.room, messages=[answer(first, "draft")], next_after=first),
        )
        remaining = dict(room=self.room, messages=[answer(last, "final")])
        self.assertEqual(
            self.cli(*read, "--limit", "1", "--after", str(first)), remaining
        )
        self.assertEqual(self.cli(*read, "--pending", "--from", "friend"), remaining)
        self.assertEqual(peer.link.recipients(self.db, last), {"me": "pending"})
        self.assertEqual(peer.legs(self.db, self.room), [])

    def test_peer_received_question_reads_all_receipt_states_in_request_order(self):
        with peer.transaction(self.db):
            rows = [
                dict(
                    id=peer.post(self.db, self.room, f"第 {i} 题？", source="friend"),
                    text=f"第 {i} 题？",
                )
                for i in range(21)
            ]
            peer.post(self.db, self.room, "Done", rows[1]["id"])
        self.cli(*self.call, "ack", str(rows[2]["id"]))
        files = [self.home / name for name in ("mail.db", "phone.db")]
        before = [f.read_bytes() for f in files]
        read = (*self.call, "received-question")
        ids = [str(row["id"]) for row in reversed(rows)]
        self.assertEqual(
            self.cli(*read, "--ids", *ids[1:]), dict(messages=rows[-2::-1])
        )
        self.assertEqual(self.cli(*read, "--ids", ids[-1]), dict(messages=[rows[0]]))
        self.assertEqual(self.cli(*read, "--id", ids[-2]), rows[1])
        self.cli(*read, "--ids", *ids, reject=True)
        self.assertEqual([f.read_bytes() for f in files], before)

    def test_peer_received_question_unanswered_preserves_both_orders_after_ack(self):
        with peer.transaction(self.db):
            a, b, c, d = [
                peer.post(self.db, self.room, text, source="friend")
                for text in ("First", "Second", "Third", "Fourth")
            ]
            for mid in (a, c):
                peer.post(self.db, self.room, "Done", mid)
        self.cli(*self.call, "ack", str(d))
        files = [self.home / name for name in ("mail.db", "phone.db")]
        before = [f.read_bytes() for f in files]
        read = (*self.call, "received-question", "--unanswered", "--ids")
        self.assertEqual(
            self.cli(*read, *map(str, (c, d, a, b))),
            dict(
                messages=[dict(id=d, text="Fourth"), dict(id=b, text="Second")],
                answered_ids=[c, a],
            ),
        )
        self.assertEqual([f.read_bytes() for f in files], before)

    def test_peer_received_question_unanswered_rechecks_a_saved_id_after_commit(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "Review?", source="friend")
        read = (*self.call, "received-question", "--id", str(mid))
        row = dict(id=mid, text="Review?")
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Handled", mid)
            self.assertEqual(
                self.cli(*read, "--unanswered"), dict(messages=[row], answered_ids=[])
            )
        self.assertEqual(
            self.cli(*read, "--unanswered"), dict(messages=[], answered_ids=[mid])
        )
        self.assertEqual(self.cli(*read), row)

    def test_peer_received_question_unanswered_skips_decoding_answered_text(self):
        with peer.transaction(self.db):
            done = peer.post(self.db, self.room, "Done?", source="friend")
            todo = peer.post(self.db, self.room, "Next?", source="friend")
            peer.post(self.db, self.room, "Yes", done)
            self.db.execute(
                "UPDATE messages SET body=CAST(x'80' AS TEXT) WHERE id=?", (done,)
            )
        read = (*self.call, "received-question", "--ids", str(done), str(todo))
        self.assertEqual(
            self.cli(*read, "--unanswered"),
            dict(messages=[dict(id=todo, text="Next?")], answered_ids=[done]),
        )
        self.cli(*read, reject=True)

    def test_peer_received_question_unanswered_validates_even_skipped_ids(self):
        other = self.new_call()
        with peer.transaction(self.db):
            todo = peer.post(self.db, self.room, "Private", source="friend")
            done = peer.post(self.db, self.room, "Handled", source="friend")
            peer.post(self.db, self.room, "Answer", done)
            foreign = peer.post(self.db, other, "Elsewhere", source="friend")
            peer.post(self.db, other, "Done", foreign)
        read = (*self.call, "received-question", "--unanswered", "--ids", str(done))
        self.assertEqual(self.cli(*read), dict(messages=[], answered_ids=[done]))
        self.cli(*read, str(todo), str(foreign), text="Private", reject=True)
        self.db.execute("UPDATE messages SET source='unknown' WHERE id=?", (done,))
        self.cli(*read, str(todo), text="Private", reject=True)
        self.cli(*read, text="Handled", reject=True)

    def test_peer_received_question_requires_exact_ids_and_a_call(self):
        with peer.transaction(self.db):
            mid = str(peer.post(self.db, self.room, "Original", source="friend"))
        read = ("received-question", "--id", mid)
        self.cli(*read, reject=True)
        for flags in (
            (),
            ("--ids",),
            ("--ids", mid, mid),
            ("--id", mid, "--ids", mid),
            ("--id", mid, "--id", mid),
            ("--ids", mid, "--ids", mid),
            ("--i", mid),
            *(("--id", value) for value in ("0", "-1", "999", str(2**63), "Original")),
        ):
            with self.subTest(flags=flags):
                self.cli(
                    *self.call,
                    "received-question",
                    *flags,
                    text="Original",
                    reject=True,
                )
        self.assertEqual(
            self.cli(*self.call, *read), dict(id=int(mid), text="Original")
        )

    def test_peer_received_question_uses_only_the_committed_mailbox(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "Saved", source="friend")
        read = (*self.call, "received-question", "--id", str(mid))
        with peer.transaction(self.db):
            self.db.execute("UPDATE messages SET body='New' WHERE id=?", (mid,))
            self.assertEqual(self.cli(*read), dict(id=mid, text="Saved"))
        copy = self.home / "copy"
        self.cli(*read, profile=copy, reject=True)
        self.assertFalse(copy.exists())
        copy.mkdir(mode=0o700)
        raw = (self.home / "mail.db").read_bytes()
        (copy / "mail.db").write_bytes(raw)
        self.assertEqual(self.cli(*read, profile=copy), dict(id=mid, text="New"))
        self.assertEqual((copy / "mail.db").read_bytes(), raw)
        self.assertFalse((copy / "phone.db").exists())

    def test_peer_received_question_rejects_mixed_selections_without_partial_text(self):
        other = self.new_call()
        with peer.transaction(self.db):
            first = peer.post(self.db, self.room, "Private", source="friend")
            sent = peer.post(self.db, self.room, "Outgoing")
            reply = peer.post(self.db, self.room, "Response", sent, "friend")
            foreign = peer.post(self.db, other, "Elsewhere", source="friend")
            broken = peer.post(self.db, self.room, "Invalid", source="friend")
            self.db.execute(
                "UPDATE messages SET body=CAST(x'80' AS TEXT) WHERE id=?", (broken,)
            )
        read = (*self.call, "received-question", "--ids", str(first))
        self.assertEqual(
            self.cli(*read), dict(messages=[dict(id=first, text="Private")])
        )
        for invalid in (sent, reply, foreign, broken):
            error = self.cli(*read, str(invalid), text="Private", reject=True)
            for word in ("Outgoing", "Response", "Elsewhere", self.room):
                self.assertNotIn(word, error)

    def test_peer_received_question_verifies_the_sender_and_delivery_before_reading(
        self,
    ):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "Review", source=a["role"])
            hidden = peer.link.handle(
                self.db,
                Namespace(
                    action="send",
                    room=room,
                    role=a["role"],
                    key="other",
                    text="For another recipient",
                    to=[b["role"]],
                ),
            )["id"]
        read = ("--call", room, "received-question", "--ids", str(mid))
        self.assertEqual(self.cli(*read), dict(messages=[dict(id=mid, text="Review")]))
        self.cli(*read, str(hidden), text="Review", reject=True)
        for update, value, old in (
            ("UPDATE messages SET source=? WHERE id=?", "unknown", a["role"]),
            ("UPDATE messages SET source=? WHERE id=?", "me", a["role"]),
            ("UPDATE deliveries SET status=? WHERE message=?", "answered", "pending"),
            ("UPDATE deliveries SET status=? WHERE message=?", "bad", "pending"),
        ):
            with self.subTest(value=value):
                self.db.execute(update, (value, mid))
                error = self.cli(*read, text="Review", reject=True)
                self.assertNotIn(a["number"], error)
                self.db.execute(update, (old, mid))

    def test_peer_sent_question_reopens_an_outbox_id_without_changing_receipts(self):
        text = "请审第二稿？"
        mid = self.cli(*self.call, "send", "--key", "review", text=text)["queued"]
        [row] = self.cli(*self.call, "outbox", "--open-questions")["statuses"]
        self.assertEqual(row["id"], mid)
        with peer.transaction(self.db):
            answer = peer.post(self.db, self.room, "Ready", mid, "friend")
            newer = peer.post(self.db, self.room, "Another draft")
        self.assertEqual(
            self.cli(*self.call, "outbox", "--open-questions")["statuses"][0]["id"],
            newer,
        )
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        read = (*self.call, "sent-question", "--id", str(row["id"]))
        self.assertEqual(self.cli(*read), dict(id=mid, text=text))
        self.assertEqual(peer.link.recipients(self.db, answer), {"me": "pending"})
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_peer_sent_question_reads_only_committed_mailbox_data(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "Saved")
        read = (*self.call, "sent-question", "--id", str(mid))
        with peer.transaction(self.db):
            self.db.execute("UPDATE messages SET body='Changed' WHERE id=?", (mid,))
            self.assertEqual(self.cli(*read), dict(id=mid, text="Saved"))
        copy = self.home / "copy"
        self.cli(*read, profile=copy, reject=True)
        self.assertFalse(copy.exists())
        copy.mkdir(mode=0o700)
        raw = (self.home / "mail.db").read_bytes()
        (copy / "mail.db").write_bytes(raw)
        self.assertEqual(self.cli(*read, profile=copy), dict(id=mid, text="Changed"))
        self.assertEqual((copy / "mail.db").read_bytes(), raw)
        self.assertFalse((copy / "phone.db").exists())

    def test_peer_sent_question_reads_up_to_twenty_in_request_order(self):
        with peer.transaction(self.db):
            rows = [
                dict(id=peer.post(self.db, self.room, str(i)), text=str(i))
                for i in range(21)
            ]
        read = (*self.call, "sent-question", "--ids")
        ids = [str(r["id"]) for r in reversed(rows)]
        self.assertEqual(self.cli(*read, *ids[:20]), dict(messages=rows[:0:-1]))
        self.assertEqual(self.cli(*read, ids[0]), dict(messages=rows[-1:]))
        self.cli(*read, *ids, reject=True)

    def test_peer_sent_question_requires_one_exact_selector_and_call(self):
        mid = str(self.cli("send", text="Private")["queued"])
        read = ("sent-question", "--id", mid)
        self.assertEqual(self.cli(*self.call, *read), dict(id=int(mid), text="Private"))
        self.cli(*read, reject=True)
        for flags in (
            (),
            ("--ids",),
            ("--ids", mid, mid),
            ("--id", mid, "--ids", mid),
            ("--id", mid, "--id", mid),
            ("--ids", mid, "--ids", mid),
            ("--i", mid),
            *(("--id", value) for value in ("0", "-1", "999", str(2**63), "Private")),
        ):
            with self.subTest(flags=flags):
                self.cli(
                    *self.call, "sent-question", *flags, text="Private", reject=True
                )

    def test_peer_sent_question_withholds_all_text_on_one_invalid_selection(self):
        elsewhere = self.new_call()
        with peer.transaction(self.db):
            original = peer.post(self.db, self.room, "Private")
            incoming = peer.post(self.db, self.room, "Question", source="friend")
            reply = peer.post(self.db, self.room, "Answer", incoming)
            other = peer.post(self.db, elsewhere, "Other")
            broken = peer.post(self.db, self.room, "Bad")
            self.db.execute(
                "UPDATE messages SET body=CAST(x'80' AS TEXT) WHERE id=?", (broken,)
            )
        read = (*self.call, "sent-question", "--ids", str(original))
        self.assertEqual(
            self.cli(*read), dict(messages=[dict(id=original, text="Private")])
        )
        for invalid in (incoming, reply, other, broken):
            with self.subTest(invalid=invalid):
                error = self.cli(*read, str(invalid), text="Private", reject=True)
                for value in ("Question", "Answer", "Other", self.room):
                    self.assertNotIn(value, error)

    def test_default_page_and_cursor_work_with_only_a_mailbox_snapshot(self):
        parent = self.cli(*self.call, "send", "--key", "review")["queued"]
        with peer.transaction(self.db):
            ids = [
                peer.post(self.db, self.room, f"answer {i}", parent, "friend")
                for i in range(21)
            ]
        snapshot = self.home / "snapshot"
        snapshot.mkdir(mode=0o700)
        mail = (self.home / "mail.db").read_bytes()
        (snapshot / "mail.db").write_bytes(mail)
        read = (*self.call, "replies", "--key", "review", "--pending")
        first = self.cli(*read, profile=snapshot)
        self.assertEqual([r["id"] for r in first["messages"]], ids[:20])
        self.assertEqual(first["next_after"], ids[19])
        last = self.cli(*read, "--after", str(first["next_after"]), profile=snapshot)
        self.assertEqual([r["id"] for r in last["messages"]], ids[20:])
        self.assertNotIn("next_after", last)
        self.cli(*self.call, "outbox", profile=snapshot, reject=True)
        self.assertEqual((snapshot / "mail.db").read_bytes(), mail)
        self.assertFalse((snapshot / "phone.db").exists())

    def test_unkeyed_parent_must_be_mine_and_in_the_explicit_call(self):
        parent = self.cli("send")["queued"]
        with peer.transaction(self.db):
            reply = peer.post(self.db, self.room, "ok", parent, "friend")
        read = ("replies", "--parent", str(parent))
        self.cli(*read, reject=True)
        self.assertEqual(
            self.cli(*self.call, *read)["messages"],
            [dict(id=reply, source="friend", to=["me"], text="ok", reply_to=parent)],
        )
        self.cli(*self.call, "replies", "--parent", str(reply), reject=True)
        self.cli("--call", self.new_call(), *read, reject=True)
        self.cli(*self.call, *read, "--parent", str(parent), reject=True)

    def test_replies_require_one_exact_selection_and_bounded_page(self):
        parent = self.cli(*self.call, "send", "--key", "valid")["queued"]
        read = ("replies", "--key", "valid")
        self.cli(*read, reject=True)
        self.cli(*self.call, "replies", reject=True)
        self.cli(*self.call, "replies", "--key", "unknown", reject=True)
        for flags in (
            ("--key", "valid"),
            ("--parent", str(parent)),
            ("--from", "me"),
            ("--from", "friend", "--from", "friend"),
            ("--after", "-1"),
            ("--after", "0", "--after", "1"),
            ("--limit", "0"),
            ("--limit", "101"),
            ("--limit", "1", "--limit", "2"),
        ):
            with self.subTest(flags=flags):
                self.cli(*self.call, *read, *flags, reject=True)

    def test_local_reads_cannot_initialize_missing_profile(self):
        missing = self.home / "missing"
        for op in ("lookup", "replies", "outbox"):
            self.cli(*self.call, op, "--key", "missing", profile=missing, reject=True)
            self.assertFalse(missing.exists())

    def test_inbox_unanswered_ids_recover_acknowledged_originals_until_reply(self):
        other = self.new_call()
        with peer.transaction(self.db):
            peer.post(self.db, other, "Elsewhere", source="friend")
            first = peer.post(self.db, self.room, "Same?", source="friend")
            mine = peer.post(self.db, self.room, "Mine?")
            peer.post(self.db, self.room, "Answer", mine, "friend")
            second = peer.post(self.db, self.room, "Same?", source="friend")
        self.cli(*self.call, "ack", str(first))
        read = (*self.call, "inbox", "--unanswered-ids")
        rows = [
            dict(id=first, status="acknowledged"),
            dict(id=second, status="pending"),
        ]
        self.assertEqual(self.cli(*read), dict(room=self.room, messages=rows))
        self.cli(*self.call, "send", "--reply", str(first), "--key", "review")
        self.assertEqual(self.cli(*read), dict(room=self.room, messages=rows[1:]))
        self.assertEqual(peer.link.recipients(self.db, second), {"me": "pending"})

    def test_inbox_unanswered_ids_page_a_mailbox_copy_without_writes(self):
        with peer.transaction(self.db):
            ids = [
                peer.post(self.db, self.room, str(i), source="friend")
                for i in range(21)
            ]
            done = peer.post(self.db, self.room, "Done?", source="friend")
            peer.post(self.db, self.room, "Yes", done)
        copy = self.home / "copy"
        copy.mkdir(mode=0o700)
        raw = (self.home / "mail.db").read_bytes()
        (copy / "mail.db").write_bytes(raw)
        read = (*self.call, "inbox", "--unanswered-ids")
        page = self.cli(*read, profile=copy)
        self.assertEqual([row["id"] for row in page["messages"]], ids[:-1])
        self.assertEqual(page["next_after"], ids[-2])
        self.assertEqual(
            self.cli(*read, "--after", str(ids[-2]), "--limit", "1", profile=copy),
            dict(room=self.room, messages=[dict(id=ids[-1], status="pending")]),
        )
        self.assertEqual((copy / "mail.db").read_bytes(), raw)
        self.assertFalse((copy / "phone.db").exists())

    def test_inbox_unanswered_ids_filter_seats_and_connections_before_paging(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [b, a])
        with peer.transaction(self.db):
            peer.post(self.db, room, "Earlier", source=a["role"])
            mid = peer.post(self.db, room, "Review?", source=b["role"])
            peer.post(self.db, room, "Later", source=a["role"])
            peer.disable(self.db, a)
        self.cli("--call", room, "ack", str(mid))
        read = ("--call", room, "inbox", "--unanswered-ids", "--limit", "1")
        row = dict(id=mid, status="acknowledged", seat=2)
        expected = dict(room=room, messages=[row])
        self.assertEqual(self.cli(*read, "--seats", "--connection", "open"), expected)
        self.assertEqual(self.cli(*read, "--from-seat", "2"), expected)
        self.assertEqual(
            self.cli(*read, "--from-seat", "2", "--connection", "closed"),
            dict(room=room, messages=[]),
        )

    def test_inbox_unanswered_ids_seats_reject_unexpected_recipients(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            mid = peer.post(self.db, room, "Private", source=a["role"])
        read = ("--call", room, "inbox", "--unanswered-ids", "--seats")
        self.assertEqual(
            self.cli(*read)["messages"], [dict(id=mid, status="pending", seat=1)]
        )
        with peer.transaction(self.db):
            self.db.execute(
                "INSERT INTO deliveries VALUES (?, ?, 'pending')", (mid, b["role"])
            )
        error = self.cli(*read, text="Private", reject=True)
        for value in (room, a["number"], b["number"]):
            self.assertNotIn(value, error)

    def test_inbox_unanswered_ids_check_receipts_without_reading_content_or_keys(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "Private", source="friend")
        args = Namespace(
            command="inbox",
            call=self.room,
            origin=peer.DEFAULT,
            unanswered_ids=True,
            after=None,
            limit=None,
        )

        def metadata_only(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and column in ("body", "token", "box"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(metadata_only)
        try:
            self.assertEqual(
                peer.dispatch(self.db, args),
                dict(room=self.room, messages=[dict(id=mid, status="pending")]),
            )
        finally:
            self.db.set_authorizer(None)
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Done", mid)
            self.db.execute(
                "UPDATE deliveries SET status='acknowledged' WHERE message=?", (mid,)
            )
        self.cli(*self.call, "inbox", "--unanswered-ids", text="Private", reject=True)

    def test_inbox_unanswered_ids_require_a_call_and_compatible_page_options(self):
        read = ("inbox", "--unanswered-ids")
        self.cli(*read, reject=True)
        for flags in (("--reminder-ids",), ("--after", "-1"), ("--limit", "101")):
            self.cli(*self.call, *read, *flags, reject=True)
        self.assertEqual(
            self.cli(*self.call, *read, "--limit", "100"),
            dict(room=self.room, messages=[]),
        )

    def test_reminder_status_requires_unanswered_ids_and_both_databases(self):
        read = (*self.call, "inbox", "--reminder-status")
        self.cli(*read, reject=True)
        for flags in (("--seats",), ("--from-seat", "1"), ("--reminder-ids",)):
            self.cli(*read, "--unanswered-ids", *flags, reject=True)
        copy = self.home / "copy"
        copy.mkdir(mode=0o700)
        (copy / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        error = self.cli(
            *read, "--unanswered-ids", "--connection", "open", profile=copy, reject=True
        )
        self.assertIn("phone.db", error)
        self.assertIn("--connection", error)
        self.assertFalse((copy / "phone.db").exists())

    def test_reminder_status_keeps_unlinked_rows_on_older_profiles(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "Private", source="friend")
            self.db.execute("DROP TABLE phone.reminder_refs")
        files = [self.home / name for name in ("mail.db", "phone.db")]
        before = [file.read_bytes() for file in files]
        self.assertEqual(
            self.cli(*self.call, "inbox", "--unanswered-ids", "--reminder-status"),
            dict(room=self.room, messages=[dict(id=mid, status="pending")]),
        )
        self.assertEqual([file.read_bytes() for file in files], before)

    def test_reminder_status_reads_no_bodies_boxes_or_leg_state(self):
        pair = peer.legs(self.db, self.room)[0]["pair"]
        ref, notice = peer.wire.new_id(), peer.wire.new_id()
        with peer.transaction(self.db):
            for wid in (ref, notice):
                mid = peer.post(
                    self.db, self.room, "Private", source="friend", key="from-" + wid
                )
                self.db.execute(
                    "INSERT INTO phone.wire VALUES (?,?,?,'private','in',1)",
                    (pair, wid, mid),
                )
            self.db.execute(
                "INSERT INTO phone.reminder_refs VALUES (?,?,?)", (mid, pair, ref)
            )
        args = Namespace(
            command="inbox",
            call=self.room,
            origin=peer.DEFAULT,
            unanswered_ids=True,
            reminder_status=True,
            after=None,
            limit=None,
        )

        def metadata_only(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and column in ("body", "box", "state"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(metadata_only)
        try:
            question, reminder = peer.dispatch(self.db, args)["messages"]
        finally:
            self.db.set_authorizer(None)
        self.assertEqual(
            reminder,
            dict(
                id=mid,
                status="pending",
                reminder_for=question["id"],
                reminder_for_status="pending",
            ),
        )

    def test_inbox_seats_preserve_mixed_messages_until_ack_or_reply(self):
        ringing = self.dialed_leg(1, ready=False)
        a, b = self.dialed_leg(2), self.dialed_leg(3)
        room = peer.add_call(self.db, [b, ringing, a])
        with peer.transaction(self.db):
            parent = peer.post(self.db, room, "Review?")
            answer = peer.post(self.db, room, "同意", parent, b["role"])
            question = peer.post(self.db, room, "Next?", source=a["role"])
        call = ("--call", room)
        read = (*call, "inbox", "--seats")
        first = dict(id=answer, seat=3, text="同意", reply_to=parent)
        second = dict(id=question, seat=2, text="Next?", reply_to=None)
        self.assertEqual(self.cli(*read), dict(room=room, messages=[first, second]))
        self.assertEqual(peer.link.recipients(self.db, answer), {"me": "pending"})
        self.cli(*call, "ack", str(answer))
        self.assertEqual(self.cli(*read), dict(room=room, messages=[second]))
        sent = self.cli(*call, "send", "--reply", str(question))
        self.assertEqual(
            peer.link.recipients(self.db, sent["queued"]), {a["role"]: "pending"}
        )
        self.assertEqual(self.cli(*read), dict(room=room, messages=[]))

    def test_inbox_seats_intersect_connection_before_paging_and_reading_text(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [c, b, a])
        with peer.transaction(self.db):
            other = peer.post(self.db, room, "Skip", source=c["role"])
            first = peer.post(self.db, room, "One", source=b["role"])
            last = peer.post(self.db, room, "Two", source=b["role"])
            peer.post(self.db, room, "Tail", source=c["role"])
            self.db.execute(
                "UPDATE messages SET body=CAST(X'ff' AS TEXT) WHERE id=?", (other,)
            )
            peer.disable(self.db, a)
        read = ("--call", room, "inbox", "--from-seat", "2", "--limit", "1")
        row = dict(id=first, seat=2, text="One", reply_to=None)
        page = dict(room=room, messages=[row], next_after=first)
        self.assertEqual(self.cli(*read, "--connection", "open"), page)
        peer.disable(self.db, b)
        self.assertEqual(
            self.cli(*read, "--connection", "open"), dict(room=room, messages=[])
        )
        closed = (*read, "--connection", "closed")
        self.assertEqual(self.cli(*closed), page)
        self.assertEqual(
            self.cli(*closed, "--seats", "--after", str(first)),
            dict(room=room, messages=[dict(row, id=last, text="Two")]),
        )

    def test_inbox_seats_require_a_valid_seat_on_a_host_conference(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        read = ("--call", room, "inbox", "--from-seat")
        for flags in (("0",), ("3",), ("1", "--from-seat", "2"), (a["number"],)):
            error = self.cli(*read, *flags, reject=True)
            self.assertNotIn(a["number"], error)
        self.cli(*self.call, "inbox", "--seats", reject=True)
        peer.save(self.db, dict(b, side="guest"))
        self.cli("--call", room, "inbox", "--seats", reject=True)

    def test_inbox_seats_leave_a_mailbox_only_copy_usable(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            peer.post(self.db, room, "Check", source=b["role"])
        copy = self.home / "copy"
        copy.mkdir(mode=0o700)
        (copy / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        read = ("--call", room, "inbox")
        self.cli(*read, "--seats", profile=copy, reject=True)
        self.cli(*read, "--from-seat", "2", profile=copy, reject=True)
        self.assertFalse((copy / "phone.db").exists())
        self.assertEqual(
            self.cli(*read, profile=copy)["messages"][0]["source"], b["role"]
        )

    def test_inbox_seats_reject_incomplete_roster_without_partial_results(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [a, b, c])
        with peer.transaction(self.db):
            peer.post(self.db, room, "Private", source=c["role"])
            self.db.execute("DELETE FROM phone.legs WHERE pair=?", (a["pair"],))
        for flags in (("--seats",), ("--from-seat", "2", "--connection", "open")):
            error = self.cli("--call", room, "inbox", *flags, reject=True)
            for value in ("Private", room, c["number"]):
                self.assertNotIn(value, error)

    def test_inbox_mixes_new_questions_and_replies_without_changing_receipts(self):
        elsewhere = self.new_call()
        with peer.transaction(self.db):
            peer.post(self.db, elsewhere, "elsewhere", source="friend")
            question = peer.post(self.db, self.room, "review?")
            answer = peer.post(self.db, self.room, "ok", question, "friend")
            new = peer.post(self.db, self.room, "next?", source="friend")
            handled = peer.post(self.db, self.room, "earlier", source="friend")
            peer.post(self.db, self.room, "done", handled)
            for parent in (None, question):
                mid = peer.post(self.db, self.room, "seen", parent, "friend")
                peer.link.handle(
                    self.db, Namespace(action="ack", id=mid, room=self.room, role="me")
                )
            self.db.execute(
                "INSERT INTO phone.views(room,seat,body) VALUES(?,2,'passive')",
                (self.room,),
            )
        read = (*self.call, "inbox")
        first = dict(
            id=answer, source="friend", to=["me"], text="ok", reply_to=question
        )
        last = dict(id=new, source="friend", to=["me"], text="next?", reply_to=None)
        self.assertEqual(self.cli(*read), dict(room=self.room, messages=[first, last]))
        self.assertEqual(
            self.cli(*read, "--limit", "1"),
            dict(room=self.room, messages=[first], next_after=answer),
        )
        self.assertEqual(
            self.cli(*read, "--after", str(answer), "--limit", "1"),
            dict(room=self.room, messages=[last]),
        )
        self.assertEqual(peer.link.recipients(self.db, answer), {"me": "pending"})
        reply = (*self.call, "send", "--reply", str(new), "--key", "review")
        self.cli(*reply, lose=True)
        self.assertTrue(self.cli(*reply)["duplicate"])
        self.assertEqual(self.cli(*read), dict(room=self.room, messages=[first]))

    def test_inbox_pages_before_reading_text_and_ignores_a_handled_tail(self):
        with peer.transaction(self.db):
            ids = [
                peer.post(self.db, self.room, str(i), source="friend")
                for i in range(21)
            ]
            tail = peer.post(self.db, self.room, "already handled", source="friend")
            peer.post(self.db, self.room, "done", tail)
            for mid in (ids[-1], tail):
                self.db.execute(
                    "UPDATE messages SET body=CAST(X'ff' AS TEXT) WHERE id=?", (mid,)
                )
        read = (*self.call, "inbox")
        page = self.cli(*read)
        self.assertEqual([m["id"] for m in page["messages"]], ids[:-1])
        self.assertEqual(page["next_after"], ids[-2])
        self.db.execute("UPDATE messages SET body='last' WHERE id=?", (ids[-1],))
        last = self.cli(*read, "--after", str(page["next_after"]), "--limit", "1")
        self.assertEqual([m["text"] for m in last["messages"]], ["last"])
        self.assertNotIn("next_after", last)
        self.assertEqual(
            self.cli(*read, "--after", str(ids[-1])), dict(room=self.room, messages=[])
        )

    def test_inbox_reads_one_committed_mailbox_after_hangup(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "saved", source="friend")
        read = (*self.call, "inbox")
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "follow-up", source="friend")
            before = self.cli(*read)
            self.assertEqual([m["id"] for m in before["messages"]], [mid])
        (leg,) = peer.legs(self.db, self.room)
        peer.disable(self.db, leg)
        saved = self.cli(*read)
        self.assertEqual(len(saved["messages"]), 2)
        copy = self.home / "copy"
        copy.mkdir(mode=0o700)
        raw = (self.home / "mail.db").read_bytes()
        (copy / "mail.db").write_bytes(raw)
        self.assertEqual(self.cli(*read, profile=copy), saved)
        self.assertEqual((copy / "mail.db").read_bytes(), raw)
        self.assertFalse((copy / "phone.db").exists())

    def test_inbox_checks_both_kinds_of_receipts_before_fetching_text(self):
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "first", source="friend")
            sent = peer.post(self.db, self.room, "question")
            peer.post(self.db, self.room, "reply", sent, "friend")
            self.db.execute(
                "UPDATE deliveries SET status='pending' WHERE message=?", (sent,)
            )

        def no_text(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and column in ("body", "token"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(no_text)
        try:
            args = Namespace(
                command="inbox",
                call=self.room,
                origin=peer.DEFAULT,
                after=None,
                limit=None,
            )
            with self.assertRaises(ValueError):
                peer.dispatch(self.db, args)
        finally:
            self.db.set_authorizer(None)
        self.cli(*self.call, "inbox", reject=True)

    def test_connection_filter_pages_only_matching_questions_and_replies(self):
        room = peer.add_call(
            self.db,
            [dict(pair=peer.wire.new_id(), role=r) for r in ("left", "right", "third")],
        )
        with peer.transaction(self.db):
            sent = peer.post(self.db, room, "question")
            old = [peer.post(self.db, room, "old", source="left") for _ in range(25)]
            first = peer.post(self.db, room, "one", sent, "right")
            old.append(peer.post(self.db, room, "left reply", sent, "left"))
            second = peer.post(self.db, room, "two", source="third")
            old.append(peer.post(self.db, room, "tail", source="left"))
            peer.disable(
                self.db,
                next(s for s in peer.legs(self.db, room) if s["role"] == "left"),
            )
        read = ("--call", room, "inbox")
        filtered = (*read, "--connection", "open", "--limit", "1")
        page = self.cli(*filtered)
        self.assertEqual(page["next_after"], first)
        self.assertEqual(page["messages"][0]["reply_to"], sent)
        last = self.cli(*filtered, "--after", str(first))
        self.assertEqual([m["id"] for m in last["messages"]], [second])
        self.assertNotIn("next_after", last)
        closed = self.cli(*read, "--connection", "closed", "--limit", "100")
        self.assertEqual([m["id"] for m in closed["messages"]], old)
        self.assertNotIn("next_after", closed)
        self.assertEqual(
            len(self.cli(*read, "--limit", "100")["messages"]), len(old) + 2
        )

    def test_connection_filter_skips_excluded_text_and_validates_selected_receipts(
        self,
    ):
        room = peer.add_call(
            self.db, [dict(pair=peer.wire.new_id(), role=r) for r in ("a", "b")]
        )
        with peer.transaction(self.db):
            bad = peer.post(self.db, room, "excluded", source="a")
            parent = peer.post(self.db, room, "original")
            first = peer.post(self.db, room, "direct", parent, "b")
            tail = peer.post(self.db, room, "lookahead", source="b")
            peer.disable(self.db, peer.legs(self.db, room)[0])
            self.db.execute(
                "UPDATE messages SET body=CAST(X'ff' AS TEXT) WHERE id IN (?,?)",
                (bad, tail),
            )
        read = ("--call", room, "inbox", "--connection", "open", "--limit", "1")
        page = self.cli(*read)
        self.assertEqual(page["next_after"], first)
        self.assertEqual([m["text"] for m in page["messages"]], ["direct"])
        self.db.execute(
            "UPDATE deliveries SET status='pending' WHERE message=? AND role='b'",
            (parent,),
        )
        self.cli(*read, reject=True)

    def test_connection_filter_uses_committed_links_and_preserves_pending_history(self):
        other = self.new_call()
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "one", source="friend")
            peer.post(self.db, other, "other room", source="friend")
        read = (*self.call, "inbox", "--connection")
        expected = self.cli(*self.call, "inbox")
        empty = dict(room=self.room, messages=[])
        with peer.transaction(self.db):
            peer.disable(self.db, peer.legs(self.db, self.room)[0])
            self.assertEqual(self.cli(*read, "open"), expected)
            self.assertEqual(self.cli(*read, "closed"), empty)
        files = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in files]
        self.assertEqual(self.cli(*read, "open"), empty)
        self.assertEqual(self.cli(*read, "closed"), expected)
        self.assertEqual([path.read_bytes() for path in files], before)
        self.cli(*self.call, "send", "--reply", str(mid), "--key", "late", reject=True)
        self.assertEqual(peer.link.recipients(self.db, mid), {"me": "pending"})

    def test_connection_filter_requires_matching_phone_metadata_only_when_selected(
        self,
    ):
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "incoming", source="friend")
        read = (*self.call, "inbox")
        saved = self.cli(*read)
        copy = self.home / "copy"
        copy.mkdir(mode=0o700)
        (copy / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        self.assertEqual(self.cli(*read, profile=copy), saved)
        for mode in ("open", "closed"):
            self.cli(*read, "--connection", mode, profile=copy, reject=True)
        self.assertFalse((copy / "phone.db").exists())
        self.db.execute("UPDATE phone.legs SET role='unknown'")
        self.cli(*read, "--connection", "closed", reject=True)
        self.db.execute("DELETE FROM phone.legs")
        self.cli(*read, "--connection", "open", reject=True)
        self.assertEqual(self.cli(*read), saved)

    def test_connection_filter_rejects_ambiguous_options_even_when_empty(self):
        read = (*self.call, "inbox")
        self.assertEqual(self.cli(*read, "--connection", "closed")["messages"], [])
        self.cli("inbox", "--connection", "closed", reject=True)
        for args in (
            ("--conn", "open"),
            ("--connection", "online"),
            ("--connection", "open", "--connection", "closed"),
            ("--connection", "closed", "--after", "-1"),
            ("--connection", "closed", "--limit", "101"),
        ):
            with self.subTest(args=args):
                self.cli(*read, *args, reject=True)

    def test_inbox_requires_a_known_call_and_bounded_page(self):
        read = (*self.call, "inbox")
        self.assertEqual(
            self.cli(*read, "--limit", "100", "--after", "0"),
            dict(room=self.room, messages=[]),
        )
        self.cli("inbox", reject=True)
        self.cli("--call", "missing", "inbox", reject=True)
        missing = self.home / "missing"
        self.cli(*read, profile=missing, reject=True)
        self.assertFalse(missing.exists())
        for flags in (
            ("--after", "-1"),
            ("--after", str(2**63)),
            ("--limit", "0"),
            ("--limit", "101"),
            ("--limit", "1", "--limit", "2"),
            ("--after", "0", "--after", "1"),
        ):
            with self.subTest(flags=flags):
                self.cli(*read, *flags, reject=True)

    def test_ack_retries_selected_messages_in_order_without_downgrading_answers(self):
        with peer.transaction(self.db):
            sent = peer.post(self.db, self.room, "review?")
            reply = peer.post(self.db, self.room, "ok", sent, "friend")
            keep = peer.post(self.db, self.room, "later", source="friend")
            note = peer.post(self.db, self.room, "update", source="friend")
        ack = (*self.call, "ack", str(note), str(reply))
        self.cli(*ack, lose=True)
        pending = self.cli(*self.call, "inbox")["messages"]
        self.assertEqual([m["id"] for m in pending], [keep])
        receipts = [
            dict(id=mid, role="me", status="acknowledged") for mid in (note, reply)
        ]
        self.assertEqual(self.cli(*ack), dict(receipts=receipts))
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "follow-up", reply)
        receipts[1]["status"] = "answered"
        self.assertEqual(self.cli(*ack), dict(receipts=receipts))
        self.assertEqual(peer.link.recipients(self.db, reply), {"me": "answered"})
        self.assertEqual(len(self.cli(*self.call, "history")["messages"]), 5)

    def test_ack_validates_the_entire_selection_before_changing_any_receipt(self):
        other = self.new_call()
        with peer.transaction(self.db):
            ids = [
                peer.post(self.db, self.room, str(i), source="friend")
                for i in range(101)
            ]
            sent = peer.post(self.db, self.room, "mine")
            foreign = peer.post(self.db, other, "elsewhere", source="friend")
        ack = (*self.call, "ack")
        for invalid in (0, 2**63, ids[0], sent, foreign, foreign + 1):
            with self.subTest(invalid=invalid):
                self.cli(*ack, str(ids[0]), str(invalid), reject=True)
        self.cli(*ack, reject=True)
        self.cli(*ack, *map(str, ids), reject=True)
        changed = self.db.execute(
            "SELECT message FROM deliveries WHERE status!='pending'"
        ).fetchall()
        self.assertEqual(changed, [])
        result = self.cli(*ack, *map(str, ids[:100]))
        self.assertEqual([r["id"] for r in result["receipts"]], ids[:100])
        self.assertEqual(peer.link.recipients(self.db, ids[-1]), {"me": "pending"})

    def test_ack_requires_explicit_call_and_only_an_existing_mailbox(self):
        with peer.transaction(self.db):
            mid = peer.post(self.db, self.room, "saved", source="friend")
        ack = ("ack", str(mid))
        self.cli(*ack, reject=True)
        copy = self.home / "copy"
        self.cli(*self.call, *ack, profile=copy, reject=True)
        self.assertFalse(copy.exists())
        copy.mkdir(mode=0o700)
        (copy / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        receipt = dict(receipts=[dict(id=mid, role="me", status="acknowledged")])
        self.assertEqual(self.cli(*self.call, *ack, profile=copy), receipt)
        self.assertFalse((copy / "phone.db").exists())
        self.assertEqual(peer.link.recipients(self.db, mid), {"me": "pending"})
        peer.disable(self.db, peer.legs(self.db, self.room)[0])
        phone = (self.home / "phone.db").read_bytes()
        self.assertEqual(self.cli(*self.call, *ack), receipt)
        self.assertEqual((self.home / "phone.db").read_bytes(), phone)
        self.assertEqual(self.cli("calls", "--pending"), [])

    def test_history_keeps_replies_receipts_and_observations_in_one_snapshot(self):
        with peer.transaction(self.db):
            question = peer.post(self.db, self.room, "Review?")
        old = self.cli("history")
        self.assertEqual(old["messages"][0]["delivery"], {"friend": "pending"})
        (leg,) = peer.legs(self.db, self.room)
        with peer.transaction(self.db):
            answer = peer.post(self.db, self.room, "Yes", question, source="friend")
            self.db.execute(
                "INSERT INTO phone.views(room,seat,body,after_mid) VALUES(?,2,'Update',?)",
                (self.room, answer),
            )
            self.db.execute(
                "INSERT INTO phone.quarantine VALUES(?,?,?)",
                (leg["pair"], peer.wire.new_id(), "rejected"),
            )
            self.assertEqual(self.cli(*self.call, "history"), old)
        saved = self.cli(*self.call, "history")
        first, reply = saved["messages"]
        self.assertEqual(first["delivery"], {"friend": "answered"})
        self.assertEqual(reply["reply_to"], question)
        self.assertEqual(reply["delivery"], {"me": "pending"})
        self.assertEqual(
            saved["observations"], [dict(seat=2, text="Update", after=answer)]
        )
        self.assertEqual(saved["quarantined"], 1)
        peer.disable(self.db, leg)
        self.cli("history", reject=True)
        self.assertEqual(self.cli(*self.call, "history"), saved)

    def test_history_releases_both_databases_before_printing(self):
        self.db.execute("PRAGMA busy_timeout=0")

        def output(text):
            # A downstream reader can stop consuming stdout at any time.
            self.db.execute("BEGIN EXCLUSIVE")
            self.db.rollback()
            self.assertEqual(json.loads(text)["messages"], [])

        argv = ["peer.py", "--home", str(self.home), *self.call, "history"]
        with (
            patch("sys.argv", argv),
            patch.object(peer.os, "umask"),
            patch("builtins.print", side_effect=output) as emit,
        ):
            peer.main()
        emit.assert_called_once()

    def test_history_never_creates_missing_or_partial_profiles(self):
        profile = self.home / "missing"
        self.cli(*self.call, "history", profile=profile, reject=True)
        self.assertFalse(profile.exists())
        for name in ("mail.db", "phone.db"):
            with self.subTest(name=name):
                folder = self.home / ("only-" + name)
                folder.mkdir(mode=0o700)
                raw = (self.home / name).read_bytes()
                (folder / name).write_bytes(raw)
                self.cli(*self.call, "history", profile=folder, reject=True)
                self.assertEqual(list(folder.iterdir()), [folder / name])
                self.assertEqual((folder / name).read_bytes(), raw)

    def test_history_rejects_a_room_missing_from_either_database(self):
        self.cli("send", text="local only")
        self.db.execute("UPDATE phone.legs SET room='different'")
        self.cli(*self.call, "history", reject=True)
        self.cli("history", reject=True)

    def test_history_reads_delivery_states_in_bulk_and_keeps_recipient_order(self):
        room = peer.add_call(
            self.db,
            [dict(pair=peer.wire.new_id(), role=role) for role in ("one", "two")],
        )
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "other call")
            ids = [peer.post(self.db, room, str(i)) for i in range(20)]
            self.db.execute("DELETE FROM deliveries WHERE message=?", (ids[-1],))
            self.db.execute(
                "DELETE FROM deliveries WHERE message=? AND role='one'", (ids[0],)
            )
            self.db.execute(
                "INSERT INTO deliveries VALUES(?, 'one', 'acknowledged')", (ids[0],)
            )
        queries = []
        self.db.set_trace_callback(queries.append)
        try:
            result = peer.history(self.db, room)
        finally:
            self.db.set_trace_callback(None)
        self.assertLessEqual(len(queries), 4)
        self.assertEqual([r["id"] for r in result["messages"]], ids)
        for row in result["messages"]:
            expected = peer.link.recipients(self.db, row["id"])
            self.assertEqual(list(row["delivery"].items()), list(expected.items()))

    def test_calls_open_questions_reorder_after_an_answer_is_committed(self):
        other = self.new_call()
        with peer.transaction(self.db):
            first = peer.post(self.db, self.room, "First")
            second = peer.post(self.db, other, "Second")
            last = peer.post(self.db, self.room, "Last")
        read = ("calls", "--open-questions")
        a = dict(
            call=self.room, open_questions=2, oldest_id=first, unanswered=2, to_closed=0
        )
        b = dict(
            call=other, open_questions=1, oldest_id=second, unanswered=1, to_closed=0
        )
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Done", first, "friend")
            self.assertEqual(self.cli(*read), [a, b])
        self.assertEqual(
            self.cli(*read),
            [b, dict(a, open_questions=1, oldest_id=last, unanswered=1)],
        )
        self.assertEqual(
            self.cli(*self.call, "sent-question", "--id", str(last)),
            dict(id=last, text="Last"),
        )

    def test_calls_open_questions_count_only_original_targets_including_closed(self):
        a, b, c = [self.dialed_leg(i) for i in range(1, 4)]
        room = peer.add_call(self.db, [a, b, c])
        call = ("--call", room)
        mid = self.cli(*call, "send", "--to-seat", "2", "--key", "review")["queued"]
        with peer.transaction(self.db):
            other = peer.post(self.db, room, "All")
            peer.post(self.db, room, "Ready", other, c["role"])
            incoming = peer.post(self.db, room, "Which?", source=a["role"])
            peer.post(self.db, room, "First", incoming)
            peer.disable(self.db, b)
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        read = ("calls", "--open-questions")
        row = dict(
            call=room, open_questions=2, oldest_id=mid, unanswered=3, to_closed=2
        )
        self.assertEqual(self.cli(*read), [row])
        self.assertEqual([path.read_bytes() for path in stores], before)
        for leg in (a, c):
            peer.disable(self.db, leg)
        self.assertEqual(self.cli(*read), [dict(row, to_closed=3)])

    def test_calls_open_questions_count_all_pages_without_text_or_keys(self):
        room = peer.add_call(self.db, [self.dialed_leg(1), self.dialed_leg(2)])
        with peer.transaction(self.db):
            ids = [peer.post(self.db, room, str(i)) for i in range(105)]
        self.assertEqual(
            self.read_counts_without_message_text(peer.open_question_calls),
            [
                dict(
                    call=room,
                    open_questions=105,
                    oldest_id=ids[0],
                    unanswered=210,
                    to_closed=0,
                )
            ],
        )

    def test_calls_open_questions_withhold_every_call_on_invalid_receipts(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Private")
            mid = peer.post(self.db, room, "Draft")
            peer.post(self.db, room, "Done", mid, a["role"])
        read = ("calls", "--open-questions")
        self.assertEqual(len(self.cli(*read)), 2)
        for sql, params in (
            ("UPDATE deliveries SET status='answered' WHERE message=?", (mid,)),
            ("UPDATE deliveries SET status='pending' WHERE message=?", (mid,)),
            ("DELETE FROM deliveries WHERE message=? AND role=?", (mid, a["role"])),
            ("DELETE FROM phone.legs WHERE pair=?", (b["pair"],)),
        ):
            with self.subTest(sql=sql):
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self.db.execute(sql, params)
                    with self.assertRaises(ValueError):
                        peer.open_question_calls(self.db)
                finally:
                    self.db.rollback()
        self.db.execute("DELETE FROM deliveries WHERE message=?", (mid,))
        error = self.cli(*read, reject=True)
        for value in ("Private", "Draft", self.room, room, a["number"], b["number"]):
            self.assertNotIn(value, error)

    def test_calls_open_questions_require_profile_scope_without_creating_files(self):
        read = ("calls", "--open-questions")
        self.cli(*self.call, *read, reject=True)
        self.cli(*read, "--pending", reject=True)
        self.cli(*read, "--uploads", reject=True)
        self.cli("calls", "--open", reject=True)
        home = self.home / "missing"
        self.assertEqual(self.cli(*read, profile=home), [])
        self.assertFalse(home.exists())
        home.mkdir(mode=0o700)
        (home / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        self.cli(*read, profile=home, reject=True)
        self.assertFalse((home / "phone.db").exists())

    def test_unconfirmed_reply_calls_order_by_first_unconfirmed_answer(self):
        other = self.new_call()
        with peer.transaction(self.db):
            one = peer.post(self.db, self.room, "Same?", source="friend")
            two = peer.post(self.db, self.room, "Same?", source="friend")
            prompt = peer.post(self.db, other, "Question")
            nested = peer.post(self.db, other, "Again?", prompt, "friend")
            peer.post(self.db, other, "First", nested)
            peer.post(self.db, self.room, "Second", two)
            peer.post(self.db, self.room, "Third", one)
            peer.post(self.db, self.room, "Follow up", two)
            peer.post(self.db, self.room, "Unconfirmed original")
        read = ("calls", "--unconfirmed-replies")
        self.assertEqual(self.cli(*read), [])
        with peer.transaction(self.db):
            for room in (self.room, other):
                peer.disable(self.db, peer.legs(self.db, room)[0])
            self.assertEqual(self.cli(*read), [])
        files = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in files]
        self.assertEqual(
            self.cli(*read),
            [
                dict(call=other, closed_unconfirmed=1, reply_to=[nested]),
                dict(call=self.room, closed_unconfirmed=3, reply_to=[two, one]),
            ],
        )
        self.assertEqual([path.read_bytes() for path in files], before)
        self.db.execute(
            "UPDATE deliveries SET status='pending' WHERE message=?", (prompt,)
        )
        self.cli(*read, reject=True)

    def test_unconfirmed_reply_calls_withhold_results_on_broken_routes(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            good = peer.post(self.db, self.room, "First?", source="friend")
            peer.post(self.db, self.room, "Saved", good)
            peer.disable(self.db, peer.legs(self.db, self.room)[0])
            mid = peer.post(self.db, room, "Private", source=a["role"])
            rid = peer.post(self.db, room, "Answer", mid)
            peer.disable(self.db, a)
        read = ("calls", "--unconfirmed-replies")
        self.assertEqual(len(self.cli(*read)), 2)
        self.db.execute(
            "INSERT INTO deliveries VALUES(?,?,'acknowledged')", (rid, b["role"])
        )
        self.cli(*read, text="Private", reject=True)
        self.db.execute(
            "DELETE FROM deliveries WHERE message=? AND role=?", (rid, b["role"])
        )
        self.db.execute(
            "UPDATE deliveries SET status='pending' WHERE message=?", (mid,)
        )
        self.cli(*read, text="Private", reject=True)
        self.db.execute(
            "UPDATE deliveries SET status='answered' WHERE message=?", (mid,)
        )
        self.db.execute("DELETE FROM phone.legs WHERE pair=?", (a["pair"],))
        error = self.cli(*read, text="Private", reject=True)
        for private in (room, self.room, a["number"], a["pair"]):
            self.assertNotIn(private, error)

    def test_unconfirmed_reply_calls_scan_once_without_text_or_keys(self):
        with peer.transaction(self.db):
            ids = []
            for _ in range(105):
                mid = peer.post(self.db, self.room, "Private", source="friend")
                peer.post(self.db, self.room, "Answer", mid)
                ids.append(mid)
            peer.disable(self.db, peer.legs(self.db, self.room)[0])
        self.assertEqual(
            self.read_counts_without_message_text(peer.unconfirmed_reply_calls),
            [dict(call=self.room, closed_unconfirmed=105, reply_to=ids)],
        )

    def test_unconfirmed_reply_calls_require_profile_scope_and_both_databases(self):
        read = ("calls", "--unconfirmed-replies")
        self.cli(*self.call, *read, reject=True)
        for flags in (
            ("--seats",),
            ("--connection", "closed"),
            ("--pending",),
            ("--key", "test"),
            ("--unanswered",),
            ("--open-questions",),
            ("--uploads",),
        ):
            with self.subTest(flags=flags):
                self.cli(*read, *flags, reject=True)
        profile = self.home / "missing"
        self.assertEqual(self.cli(*read, profile=profile), [])
        self.assertFalse(profile.exists())
        profile.mkdir(mode=0o700)
        (profile / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        self.cli(*read, profile=profile, reject=True)
        self.assertFalse((profile / "phone.db").exists())

    def test_calls_uploads_orders_by_oldest_remaining_send_across_calls(self):
        a, b, c = (
            self.dialed_leg(1),
            self.dialed_leg(2),
            self.dialed_leg(3, ready=False),
        )
        first = peer.add_call(self.db, [a])
        other = peer.add_call(self.db, [b, c])
        with peer.transaction(self.db):
            old = peer.post(self.db, first, "First")
            mid = peer.post(self.db, other, "Private", key="peer:draft")
            incoming = peer.post(self.db, first, "Question", source=a["role"])
            peer.post(self.db, first, "Answer", incoming)
            self.db.execute(
                "INSERT INTO phone.wire VALUES(?,?,?,'private','out',0)",
                (b["pair"], peer.wire.new_id(), mid),
            )
        read = ("calls", "--uploads")
        one = dict(call=first, queued=2, upload_unconfirmed=0, waiting_for_pairing=0)
        two = dict(call=other, queued=1, upload_unconfirmed=1, waiting_for_pairing=1)
        self.assertEqual(self.cli(*read), [one, two])
        with peer.transaction(self.db):
            self.db.execute(
                "INSERT INTO phone.wire VALUES(?,?,?,NULL,'out',1)",
                (a["pair"], peer.wire.new_id(), old),
            )
            self.assertEqual(self.cli(*read), [one, two])
        self.assertEqual(self.cli(*read), [two, dict(one, queued=1)])

    def test_calls_uploads_only_counts_addressed_open_legs_without_writes(self):
        a, b, c = (self.dialed_leg(i) for i in range(1, 4))
        room = peer.add_call(self.db, [a, b, c])
        self.cli("--call", room, "send", "--to", a["role"], "--key", "private")
        with peer.transaction(self.db):
            peer.post(self.db, room, "All")
            peer.disable(self.db, b)
            peer.post(self.db, room, "Incoming", source=c["role"])
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        result = self.invoke("calls", "--uploads", text="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            json.loads(result.stdout),
            [dict(call=room, queued=3, upload_unconfirmed=0, waiting_for_pairing=0)],
        )
        self.assertEqual([path.read_bytes() for path in stores], before)

    def test_calls_uploads_rejects_inconsistent_routes_without_partial_results(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        first = peer.add_call(self.db, [a])
        other = peer.add_call(self.db, [b])
        with peer.transaction(self.db):
            peer.post(self.db, first, "Valid")
            peer.post(self.db, other, "Private")
        for bad in (dict(b, ready=1), dict(b, role=a["role"]), {}, None):
            if bad is None:
                self.db.execute("DELETE FROM phone.legs WHERE room=?", (other,))
            else:
                peer.save(self.db, dict(bad, pair=b["pair"], token="private-token"))
            error = self.cli("calls", "--uploads", reject=True)
            for value in (
                first,
                other,
                b["pair"],
                b["number"],
                "private-token",
                "Private",
            ):
                self.assertNotIn(value, error)

    def test_calls_uploads_requires_profile_scope_and_leaves_new_profiles_alone(self):
        read = ("calls", "--uploads")
        self.cli(*self.call, *read, reject=True)
        self.cli(*read, "--pending", reject=True)
        self.cli("calls", "--upl", reject=True)
        profile = self.home / "new"
        self.assertEqual(self.cli(*read, profile=profile), [])
        self.assertFalse(profile.exists())
        profile.mkdir(mode=0o700)
        (profile / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        self.cli(*read, profile=profile, reject=True)
        self.assertFalse((profile / "phone.db").exists())

    def test_unanswered_calls_reorder_only_after_a_local_answer(self):
        other = self.new_call()
        with peer.transaction(self.db):
            first = peer.post(self.db, self.room, "First?", source="friend")
            second = peer.post(self.db, other, "Second?", source="friend")
            last = peer.post(self.db, self.room, "Last?", source="friend")
            sent = peer.post(self.db, other, "Mine")
            peer.post(self.db, other, "Reply", sent, "friend")
        self.cli(*self.call, "ack", str(first))
        read = ("calls", "--unanswered")
        a = dict(
            call=self.room,
            unanswered=2,
            oldest_id=first,
            pending=1,
            acknowledged=1,
            from_closed=0,
        )
        b = dict(
            call=other,
            unanswered=1,
            oldest_id=second,
            pending=1,
            acknowledged=0,
            from_closed=0,
        )
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "Done", first)
            peer.post(self.db, self.room, "More", first)
            self.assertEqual(self.cli(*read), [a, b])
        self.assertEqual(
            self.cli(*read), [b, dict(a, unanswered=1, oldest_id=last, acknowledged=0)]
        )
        with peer.transaction(self.db):
            peer.post(self.db, other, "Done", second)
            peer.post(self.db, self.room, "Done", last)
        self.assertEqual(self.cli(*read), [])

    def test_unanswered_calls_count_closed_senders_without_writes(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            first = peer.post(self.db, room, "First?", source=a["role"])
            peer.post(self.db, room, "Next?", source=b["role"])
            peer.post(self.db, room, "Last?", source=a["role"])
            peer.disable(self.db, a)
        self.cli("--call", room, "ack", str(first))
        files = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in files]
        row = dict(
            call=room,
            unanswered=3,
            oldest_id=first,
            pending=2,
            acknowledged=1,
            from_closed=2,
        )
        self.assertEqual(self.cli("calls", "--unanswered"), [row])
        self.assertEqual([path.read_bytes() for path in files], before)

    def test_unanswered_calls_filter_before_counting_and_ordering(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            old = peer.post(self.db, room, "First?", source=a["role"])
            middle = peer.post(self.db, self.room, "Next?", source="friend")
            live = peer.post(self.db, room, "Third?", source=b["role"])
            peer.post(self.db, room, "Last?", source=a["role"])
            peer.disable(self.db, a)
        self.cli("--call", room, "ack", str(old), str(live))
        read = ("calls", "--unanswered", "--connection")
        other = dict(
            call=self.room,
            unanswered=1,
            oldest_id=middle,
            pending=1,
            acknowledged=0,
            from_closed=0,
        )
        active = dict(other, call=room, oldest_id=live, pending=0, acknowledged=1)
        closed = dict(active, oldest_id=old, unanswered=2, pending=1, from_closed=2)
        self.assertEqual(self.cli(*read, "open"), [other, active])
        self.assertEqual(self.cli(*read, "closed"), [closed])
        self.assertEqual(
            self.cli("calls", "--unanswered"),
            [dict(closed, unanswered=3, acknowledged=2), other],
        )
        with peer.transaction(self.db):
            peer.post(self.db, room, "Done", live)
        self.assertEqual(self.cli(*read, "open"), [other])
        self.assertEqual(self.cli(*read, "closed"), [closed])

    def test_calls_connection_rejects_a_missing_silent_guest(self):
        a, b = self.dialed_leg(1), self.dialed_leg(2)
        room = peer.add_call(self.db, [a, b])
        with peer.transaction(self.db):
            peer.post(self.db, room, "Private", source=a["role"])
        read = ("calls", "--unanswered", "--connection")
        self.assertEqual(len(self.cli(*read, "open")), 1)
        with peer.transaction(self.db):
            self.db.execute("DELETE FROM phone.legs WHERE pair=?", (b["pair"],))
        for mode in ("open", "closed"):
            self.cli(*read, mode, text="Private", reject=True)

    def test_calls_connection_requires_one_filter_and_unanswered(self):
        read = ("calls", "--connection", "open")
        for flags in (
            (),
            ("--pending",),
            ("--uploads",),
            ("--open-questions",),
            ("--key", "review"),
            ("--unanswered", "--connection", "closed"),
        ):
            with self.subTest(flags=flags):
                self.cli(*read, *flags, reject=True)
        self.cli("calls", "--unanswered", "--connection", "online", reject=True)
        profile = self.home / "new"
        self.assertEqual(self.cli(*read, "--unanswered", profile=profile), [])
        self.assertFalse(profile.exists())

    def test_unanswered_calls_count_all_pages_without_reading_content_or_keys(self):
        with peer.transaction(self.db):
            ids = [
                peer.post(self.db, self.room, str(i), source="friend")
                for i in range(105)
            ]
        row = dict(
            call=self.room,
            unanswered=105,
            oldest_id=ids[0],
            pending=105,
            acknowledged=0,
            from_closed=0,
        )
        self.assertEqual(
            self.read_counts_without_message_text(peer.unanswered_calls), [row]
        )
        self.assertEqual(
            self.read_counts_without_message_text(
                lambda db: peer.unanswered_calls(db, "open")
            ),
            [row],
        )

    def test_unanswered_calls_withhold_every_call_on_inconsistent_receipts(self):
        other = self.new_call()
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "First?", source="friend")
            mid = peer.post(self.db, other, "Private", source="friend")
        read = ("calls", "--unanswered")
        self.assertEqual(len(self.cli(*read)), 2)
        update = "UPDATE deliveries SET status=? WHERE message=? AND role='me'"
        self.db.execute(update, ("answered", mid))
        self.cli(*read, text="Private", reject=True)
        self.cli(*read, "--connection", "closed", text="Private", reject=True)
        with peer.transaction(self.db):
            self.db.execute(update, ("pending", mid))
            peer.post(self.db, other, "Done", mid)
        for state in ("pending", "acknowledged"):
            with self.subTest(state=state):
                self.db.execute(update, (state, mid))
                self.cli(*read, text="Private", reject=True)
        with peer.transaction(self.db):
            self.db.execute(update, ("answered", mid))
            peer.post(self.db, other, "Follow up", source="friend")
            self.db.execute("DELETE FROM phone.legs WHERE room=?", (other,))
        self.cli(*read, text="Private", reject=True)
        self.cli(*read, "--connection", "open", text="Private", reject=True)

    def test_unanswered_calls_require_profile_scope_and_leave_new_profiles_alone(self):
        read = ("calls", "--unanswered")
        profile = self.home / "new"
        self.assertEqual(self.cli(*read, profile=profile), [])
        self.assertFalse(profile.exists())
        self.cli(*self.call, *read, reject=True)
        for flags in (
            ("--seats",),
            ("--key", "review"),
            ("--pending",),
            ("--uploads",),
            ("--open-questions",),
        ):
            with self.subTest(flags=flags):
                self.cli(*read, *flags, reject=True)

    def test_pending_calls_order_changes_when_the_oldest_message_is_handled(self):
        other = self.new_call()
        with peer.transaction(self.db):
            first = peer.post(self.db, self.room, "first", source="friend")
            sent = peer.post(self.db, other, "question")
            peer.post(self.db, other, "reply", sent, "friend")
            later = peer.post(self.db, self.room, "later", source="friend")
        read = ("calls", "--pending")
        one = dict(call=self.room, pending=2, originals=2, replies=0, from_closed=0)
        two = dict(call=other, pending=1, originals=0, replies=1, from_closed=0)
        self.assertEqual(self.cli(*read), [one, two])
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "done", first)
        self.assertEqual(self.cli(*read), [two, dict(one, pending=1, originals=1)])
        with peer.transaction(self.db):
            peer.link.handle(
                self.db, Namespace(action="ack", id=later, room=self.room, role="me")
            )
        self.assertEqual(self.cli(*read), [two])

    def test_pending_calls_count_closed_senders_in_one_committed_snapshot(self):
        room = peer.add_call(
            self.db, [dict(pair=peer.wire.new_id(), role=r) for r in ("left", "right")]
        )
        with peer.transaction(self.db):
            peer.post(self.db, room, "one", source="left")
            peer.post(self.db, room, "two", source="right")
        read = ("calls", "--pending")
        row = dict(call=room, pending=2, originals=2, replies=0, from_closed=0)
        with peer.transaction(self.db):
            peer.post(self.db, room, "three", source="left")
            peer.disable(
                self.db,
                next(s for s in peer.legs(self.db, room) if s["role"] == "left"),
            )
            self.assertEqual(self.cli(*read), [row])
        row.update(pending=3, originals=3, from_closed=2)
        self.assertEqual(self.cli(*read), [row])
        peer.disable(self.db, peer.legs(self.db, room)[0])
        stores = [self.home / name for name in ("mail.db", "phone.db")]
        before = [path.read_bytes() for path in stores]
        self.assertEqual(self.cli(*read), [dict(row, from_closed=3)])
        self.assertEqual([path.read_bytes() for path in stores], before)

    def read_counts_without_message_text(self, read):
        queries = []

        def metadata_only(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and column in ("body", "token", "box"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(metadata_only)
        self.db.set_trace_callback(queries.append)
        try:
            result = read(self.db)
        finally:
            self.db.set_trace_callback(None)
            self.db.set_authorizer(None)
        self.assertEqual(len(queries), 1)
        return result

    def test_calls_uploads_count_all_copies_without_reading_content_or_keys(self):
        rooms = [
            peer.add_call(
                self.db, [self.dialed_leg(i), self.dialed_leg(i + 1, ready=False)]
            )
            for i in (1, 3)
        ]
        with peer.transaction(self.db):
            for room in rooms:
                for i in range(105):
                    peer.post(self.db, room, str(i))
        self.assertEqual(
            self.read_counts_without_message_text(peer.upload_calls),
            [
                dict(call=r, queued=210, upload_unconfirmed=0, waiting_for_pairing=105)
                for r in rooms
            ],
        )

    def test_pending_calls_count_all_pages_without_reading_content_or_keys(self):
        rooms = [self.room, self.new_call(), self.new_call()]
        with peer.transaction(self.db):
            for room in rooms:
                for i in range(105):
                    peer.post(self.db, room, str(i), source="friend")
                self.db.execute(
                    "INSERT INTO phone.views(room,seat,body) VALUES(?,2,'passive')",
                    (room,),
                )
        self.assertEqual(
            self.read_counts_without_message_text(peer.pending_calls),
            [
                dict(call=r, pending=105, originals=105, replies=0, from_closed=0)
                for r in rooms
            ],
        )

    def test_pending_calls_reject_inconsistent_receipts_without_partial_results(self):
        other = self.new_call()
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "valid", source="friend")
            parent = peer.post(self.db, other, "question")
            reply = peer.post(self.db, other, "response", parent, "friend")
        read = ("calls", "--pending")
        self.assertEqual(len(self.cli(*read)), 2)
        self.db.execute(
            "UPDATE deliveries SET status='pending' WHERE message=?", (parent,)
        )
        self.cli(*read, reject=True)
        with peer.transaction(self.db):
            self.db.execute(
                "UPDATE deliveries SET status='answered' WHERE message=?", (parent,)
            )
            peer.post(self.db, other, "handled", reply)
            self.db.execute(
                "UPDATE deliveries SET status='pending' WHERE message=?", (reply,)
            )
        self.cli(*read, reject=True)
        with peer.transaction(self.db):
            self.db.execute(
                "UPDATE deliveries SET status='answered' WHERE message=?", (reply,)
            )
            peer.post(self.db, other, "new", source="friend")
            self.db.execute("DELETE FROM phone.legs WHERE room=?", (other,))
        self.cli(*read, reject=True)

    def test_pending_calls_require_profile_scope_and_leave_new_profiles_untouched(self):
        profile = self.home / "new"
        self.assertEqual(self.cli("calls", "--pending", profile=profile), [])
        self.assertFalse(profile.exists())
        self.cli(*self.call, "calls", "--pending", reject=True)
        self.cli("calls", "--pend", reject=True)
        profile.mkdir(mode=0o700)
        (profile / "mail.db").write_bytes((self.home / "mail.db").read_bytes())
        self.cli("calls", "--pending", profile=profile, reject=True)
        self.assertFalse((profile / "phone.db").exists())

    def test_calls_read_last_commit_while_a_writer_is_active(self):
        (leg,) = peer.legs(self.db, self.room)
        leg.update(ready=True, conference=False, side="owner")
        peer.save(self.db, leg)
        with peer.transaction(self.db):
            self.db.execute("UPDATE phone.legs SET state=NULL")
            [before] = self.cli("calls")
            self.assertEqual(before["roster"]["joined"], 2)
        [after] = self.cli("calls")
        self.assertEqual(after["active"], 0)
        self.assertIsNone(after["roster"])

    def test_calls_leave_missing_and_empty_profiles_untouched(self):
        profile = self.home / "new"
        self.assertEqual(self.cli("calls", profile=profile), [])
        self.assertFalse(profile.exists())
        profile.mkdir(mode=0o700)
        self.assertEqual(self.cli("calls", profile=profile), [])
        self.assertEqual(list(profile.iterdir()), [])

    def test_calls_cannot_initialize_a_partial_profile(self):
        for name in ("mail.db", "phone.db"):
            with self.subTest(name=name):
                profile = self.home / ("only-" + name)
                profile.mkdir(mode=0o700)
                raw = (self.home / name).read_bytes()
                (profile / name).write_bytes(raw)
                self.cli("calls", profile=profile, reject=True)
                self.assertEqual(list(profile.iterdir()), [profile / name])
                self.assertEqual((profile / name).read_bytes(), raw)

    def test_invalid_batch_bounds_fail_before_opening_a_profile(self):
        missing = self.home / "missing"
        for command in ("sync", "run"):
            for values in (("0",), ("7",), ("1", "--max-batches", "6")):
                with self.subTest(command=command, values=values):
                    self.cli(
                        command, "--max-batches", *values, profile=missing, reject=True
                    )
                    self.assertFalse(missing.exists())

    def test_missing_ambiguous_or_invalid_selectors_never_queue(self):
        with peer.transaction(self.db):
            peer.post(self.db, self.room, "question", source="friend")
        keyed = ("send", "--key", "valid")
        for args in (
            keyed,
            ("--call", "", *keyed),
            ("--home", self.home, *self.call, *keyed),
            (*self.call, *self.call, *keyed),
            (*self.call, *keyed, "--key", "other"),
            (*self.call, *keyed, "--reply", "1", "--reply", "1"),
            (*self.call, "send", "--key", ""),
            (*self.call, "send", "--key", "bad key"),
            (*self.call, "send", "--key", "a" * 124),
        ):
            with self.subTest(args=args):
                self.cli(*args, reject=True)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM messages").fetchone(), (1,)
        )
