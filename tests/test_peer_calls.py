"""Exercise independent mailboxes against the real Node relay without sockets."""

from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

if find_spec("cryptography") is None:
    raise unittest.SkipTest("Optional cryptography dependency missing")

import link
import peer
import peer_wire as wire


NODE = shutil.which("node")
SHIM = Path(__file__).resolve().parents[1] / "relay" / "stdio.mjs"
ORIGIN = "https://relay.invalid"


def post(db, room, text, parent=None):
    with peer.transaction(db):
        return peer.post(db, room, text, parent)


def messages(db, room):
    return db.execute(
        "SELECT id,body,reply_to FROM messages WHERE room=? ORDER BY id", (room,)
    ).fetchall()


class CallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if NODE:
            version = subprocess.check_output(
                [NODE, "--version"], text=True, timeout=10, env={}
            )
            if tuple(map(int, version.lstrip("v").split(".")[:2])) >= (22, 16):
                return
        raise unittest.SkipTest("Optional relay integration needs Node >= 22.16")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.issuer = wire.new_token()
        self.relay = subprocess.Popen(
            [
                NODE,
                "--no-warnings",
                SHIM,
                self.root / "relay.db",
                wire.digest(self.issuer),
            ],
            cwd=self.root,
            env={},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.addCleanup(self.stop_relay)
        self.drop = None
        transport = patch.object(peer, "request", self.request)
        transport.start()
        self.addCleanup(transport.stop)
        self.a, self.b, self.c = (self.phone(name) for name in ("a", "b", "c"))
        self.path = self.root / "invite"

    def stop_relay(self):
        try:
            self.relay.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.relay.kill()
            self.relay.communicate()
        self.assertEqual(self.relay.returncode, 0)

    def request(self, origin, op, token, data):
        self.assertEqual(origin, ORIGIN)
        if self.drop == (op, "before"):
            self.drop = None
            raise TimeoutError("Request lost")
        line = json.dumps(dict(op=op, token=token, data=data))
        self.relay.stdin.write(line + "\n")
        self.relay.stdin.flush()
        response = json.loads(self.relay.stdout.readline())
        if response["status"] != 200:
            raise peer.Refused(response["status"])
        if self.drop == (op, "after"):
            self.drop = None
            raise TimeoutError("Response lost")
        return response["body"]

    def phone(self, name):
        db = peer.store(self.root / name)
        self.addCleanup(db.close)
        return db

    def connect(self):
        room = peer.invite(self.a, ORIGIN, self.issuer, self.path)
        guest = peer.accept(self.b, ORIGIN, self.path.read_text().strip())
        self.assertEqual(peer.sync(self.a, room)["connected"], 1)
        return room, guest

    def test_same_key_retries_across_both_sides_of_sync(self):
        room, guest = self.connect()
        question = post(self.a, room, "Review?")
        peer.sync(self.a, room)
        peer.sync(self.b, guest)
        [(local, _, _)] = messages(self.b, guest)
        args = Namespace(
            command="send", origin=ORIGIN, call=guest, reply=local, key="job-7"
        )
        with patch.object(link, "read_note", return_value="Approved"):
            first = peer.dispatch(self.b, args)
            self.assertFalse(first["duplicate"])
            retry = dict(queued=first["queued"], duplicate=True)
            self.assertEqual(peer.dispatch(self.b, args), retry)
            peer.sync(self.b, guest)
            peer.sync(self.a, room)
            peer.sync(self.b, guest)
            self.assertEqual(peer.dispatch(self.b, args), retry)
        self.assertEqual(peer.sync(self.b, guest)["sent"], 0)
        self.assertEqual(peer.sync(self.a, room)["received"], 0)
        self.assertEqual([m[2] for m in messages(self.a, room)], [None, question])
        args.command = "lookup"
        self.assertEqual(
            peer.dispatch(self.b, args)["recipients"], {"friend": "acknowledged"}
        )

    def test_departed_guest_cannot_receive_a_new_reply_or_change_a_broadcast(self):
        room = peer.add_call(
            self.a,
            [
                dict(pair=wire.new_id(), role=name, side="owner", ready=True)
                for name in ("left", "right")
            ],
        )
        args = Namespace(
            command="send", origin=ORIGIN, call=room, reply=None, key="update"
        )
        with patch.object(link, "read_note", return_value="Update"):
            peer.dispatch(self.a, args)
            with peer.transaction(self.a):
                mid = peer.post(self.a, room, "Question", source="left")
                peer.disable(self.a, peer.legs(self.a, room)[0])
            with self.assertRaises(ValueError):
                peer.dispatch(self.a, args)
            args.key, args.reply = "new", mid
            with self.assertRaises(ValueError):
                peer.dispatch(self.a, args)
        self.assertEqual(link.recipients(self.a, mid), {"me": "pending"})
        with patch.object(peer, "respond") as responder:
            self.assertEqual(peer.automate(self.a, room, agent="test"), 0)
            responder.assert_not_called()
        args.command, args.key = "lookup", "update"
        self.assertEqual(
            set(peer.dispatch(self.a, args)["recipients"]), {"left", "right"}
        )
        self.assertEqual(len(messages(self.a, room)), 2)

    def test_guarded_reply_recovers_saved_id_after_guest_hangup(self):
        host, _, _, left, right = self.conference()
        post(self.b, left, "Ready?")
        peer.sync(self.b, left)
        peer.sync(self.a, host)
        [(mid, _, _)] = messages(self.a, host)

        def send():
            argv = ["peer.py", "--call", host, "send", "--reply", str(mid)]
            argv.extend(["--if-unanswered", "--key", "review"])
            with (
                patch("sys.argv", argv),
                patch.object(link, "read_note", return_value="Approved"),
                patch.object(peer, "request", side_effect=AssertionError),
            ):
                return peer.dispatch(self.a, peer.options())

        first = send()
        self.assertFalse(first["duplicate"])
        peer.hangup(self.b, left)
        self.assertEqual(peer.sync(self.a, host)["closed"], 1)
        before = peer.outbox(self.a, host, reply_to=mid)
        self.assertEqual(
            before["replies"], [dict(id=first["queued"], stage="closed_unconfirmed")]
        )
        changes = self.a.total_changes
        self.assertEqual(send(), dict(queued=first["queued"], duplicate=True))
        self.assertEqual(self.a.total_changes, changes)
        self.assertEqual(peer.outbox(self.a, host, reply_to=mid), before)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 0)
        peer.sync(self.c, right)
        self.assertEqual(messages(self.c, right), [])
        [view] = peer.history(self.c, right)["observations"]
        self.assertEqual(view["text"], "Ready?")

    def test_guest_hangs_up_during_automatic_reply(self):
        room = peer.add_call(
            self.a,
            [
                dict(pair=wire.new_id(), role=name, side="owner", ready=True)
                for name in ("left", "right")
            ],
        )
        with peer.transaction(self.a):
            left = peer.post(self.a, room, "First", source="left")
            right = peer.post(self.a, room, "Second", source="right")

        def respond(_, messages):
            if messages[-1]["text"] == "First":
                peer.disable(self.a, peer.legs(self.a, room)[0])
            return "Done"

        with patch.object(peer, "respond", side_effect=respond):
            self.assertEqual(peer.automate(self.a, room, agent="test"), 1)
        self.assertEqual(link.recipients(self.a, left), {"me": "pending"})
        self.assertEqual(link.recipients(self.a, right), {"me": "answered"})
        self.assertEqual(messages(self.a, room)[-1][2], right)

    def test_ack_during_automatic_reply_leaves_a_manual_reply_possible(self):
        room, guest = self.connect()
        original = post(self.a, room, "Review?")
        peer.sync(self.a, room)
        peer.sync(self.b, guest)
        [(mid, _, _)] = messages(self.b, guest)
        # Drain the automatic transport receipt before testing local review.
        self.assertEqual(peer.sync(self.a, room)["received"], 1)
        self.assertEqual(link.recipients(self.b, mid), {"me": "pending"})

        def acknowledge(_, turns):
            self.assertEqual(turns[-1]["text"], "Review?")
            argv = ["peer.py", "--home", str(self.root / "b"), "--call", guest]
            with (
                patch("sys.argv", [*argv, "ack", str(mid)]),
                redirect_stdout(io.StringIO()) as output,
            ):
                peer.main()
            self.assertEqual(
                json.loads(output.getvalue()),
                dict(receipts=[dict(id=mid, role="me", status="acknowledged")]),
            )
            return "Automatic"

        with patch.object(peer, "respond", side_effect=acknowledge) as responder:
            self.assertEqual(peer.automate(self.b, guest, agent="test"), 0)
            self.assertEqual(peer.automate(self.b, guest, agent="test"), 0)
            responder.assert_called_once()
        self.assertEqual(peer.sync(self.b, guest)["sent"], 0)
        self.assertEqual(peer.sync(self.a, room)["received"], 0)
        post(self.b, guest, "Manual", mid)
        peer.sync(self.b, guest)
        peer.sync(self.a, room)
        [_, (_, text, parent)] = messages(self.a, room)
        self.assertEqual((text, parent), ("Manual", original))

    def test_offline_delivery_and_reply_mapping_across_local_ids(self):
        # Advance only A's local sequence. An ID copied across the relay would
        # now attach the first reply to an unrelated room.
        other = peer.invite(self.a, ORIGIN, self.issuer, self.root / "other")
        post(self.a, other, "Never forward this")
        room, guest = self.connect()
        self.b.close()
        original = post(self.a, room, "进度如何？")
        self.assertEqual(peer.sync(self.a, room)["sent"], 1)
        self.assertEqual(link.recipients(self.a, original), {"friend": "pending"})

        self.b = self.phone("b")
        self.assertEqual(peer.sync(self.b, guest)["received"], 1)
        [(local, text, parent)] = messages(self.b, guest)
        self.assertNotEqual(local, original)
        self.assertEqual((text, parent), ("进度如何？", None))
        peer.sync(self.a, room)
        self.assertEqual(link.recipients(self.a, original), {"friend": "acknowledged"})

        reply = post(self.b, guest, "已完成", local)
        peer.sync(self.b, guest)
        peer.sync(self.a, room)
        _, (answer, text, parent) = messages(self.a, room)
        self.assertEqual((text, parent), ("已完成", original))
        status = link.handle(
            self.a,
            Namespace(action="status", role="me", room=room, id=original, details=True),
        )
        self.assertEqual(status["recipients"], {"friend": "answered"})
        self.assertEqual(status["reply_ids"], {"friend": [answer]})
        post(self.a, room, "收到", answer)
        peer.sync(self.a, room)
        peer.sync(self.b, guest)
        self.assertEqual(messages(self.b, guest)[-1][1:], ("收到", reply))

    def test_invite_is_single_use_and_unauthorized_requests_are_denied(self):
        room = peer.invite(self.a, ORIGIN, self.issuer, self.path)
        url = self.path.read_text().strip()
        self.assertEqual(peer.sync(self.a, room)["waiting"], 1)
        with self.assertRaisesRegex(ValueError, "Unexpected relay"):
            peer.accept(self.b, "https://other.invalid", url)
        guest = peer.accept(self.b, ORIGIN, url)
        with self.assertRaisesRegex(peer.Refused, "409"):
            peer.accept(self.c, ORIGIN, url)
        [state] = peer.legs(self.a, room)
        for op in ("status", "pull", "revoke"):
            with self.assertRaisesRegex(peer.Refused, "403"):
                peer.api(dict(state, token=wire.new_token()), op)
        with self.assertRaisesRegex(peer.Refused, "403"):
            peer.register(self.c, ORIGIN, wire.new_token())
        self.assertEqual(peer.sync(self.b, guest)["connected"], 1)

    def calls(self, db):
        # Reading local counts must not refresh or retry a call.
        with patch.object(peer, "request", side_effect=AssertionError("relay access")):
            return peer.dispatch(db, Namespace(command="calls", origin=ORIGIN))

    def test_calls_distinguish_unconfirmed_invite_and_accept_from_waiting(self):
        retry = dict(seats=2, joined=1, waiting=0, unconfirmed=1, closed=0)
        self.drop = ("create", "after")
        with self.assertRaises(TimeoutError):
            peer.invite(self.a, ORIGIN, self.issuer, self.path)
        [owner] = self.calls(self.a)
        self.assertTrue(owner["unsent_invite"])
        self.assertEqual(owner["roster"], retry)
        peer.publish(self.a, owner["call"], self.issuer, self.path)
        [published] = self.calls(self.a)
        self.assertEqual(published["roster"], dict(retry, waiting=1, unconfirmed=0))
        self.drop = ("accept", "after")
        with self.assertRaises(TimeoutError):
            peer.accept(self.b, ORIGIN, self.path.read_text().strip())
        [guest] = self.calls(self.b)
        self.assertEqual(guest["roster"], retry)
        self.assertEqual(guest["connected"], 0)
        for db, call in ((self.b, guest), (self.a, owner)):
            peer.sync(db, call["call"])
            [connected] = self.calls(db)
            self.assertEqual(connected["roster"], dict(retry, joined=2, unconfirmed=0))

    def test_retry_after_lost_create_and_accept_reuses_the_same_invite(self):
        self.drop = ("create", "after")
        with self.assertRaises(TimeoutError):
            peer.invite(self.a, ORIGIN, self.issuer, self.path)
        self.assertFalse(self.path.exists())
        self.a.close()
        self.a = self.phone("a")
        [(room,)] = self.a.execute("SELECT room FROM phone.legs").fetchall()
        peer.publish(self.a, room, self.issuer, self.path)
        url = self.path.read_text().strip()
        self.drop = ("accept", "after")
        with self.assertRaises(TimeoutError):
            peer.accept(self.b, ORIGIN, url)
        self.b.close()
        self.b = self.phone("b")
        [(guest,)] = self.b.execute("SELECT room FROM phone.legs").fetchall()
        self.assertEqual(peer.accept(self.b, ORIGIN, url), guest)
        self.assertEqual(peer.sync(self.b, guest)["connected"], 1)
        self.assertFalse("pending" in peer.legs(self.b, guest)[0])
        self.assertEqual(peer.sync(self.a, room)["connected"], 1)

    def test_lost_send_and_ack_replay_without_duplicate_mail_or_receipts(self):
        room, guest = self.connect()
        original = post(self.a, room, "Only once")
        self.drop = ("send", "after")
        with self.assertRaises(TimeoutError):
            peer.sync(self.a, room)
        self.a.close()
        # Lose the first ACK before the relay commits and the second response
        # after it commits. Each restart must preserve the same local delivery.
        for stage in ("before", "after"):
            self.drop = ("ack", stage)
            with self.assertRaises(TimeoutError):
                peer.sync(self.b, guest)
            self.b.close()
            self.b = self.phone("b")
            self.assertEqual(len(messages(self.b, guest)), 1)
        self.assertEqual(peer.sync(self.b, guest)["sent"], 1)
        self.a = self.phone("a")
        retried = peer.sync(self.a, room)
        self.assertEqual((retried["received"], retried["sent"]), (1, 1))
        self.assertEqual(link.recipients(self.a, original), {"friend": "acknowledged"})
        self.assertEqual(peer.sync(self.b, guest)["received"], 0)
        self.assertEqual(peer.sync(self.a, room)["sent"], 0)
        self.assertEqual(len(messages(self.b, guest)), 1)

    def test_outbox_distinguishes_31st_local_message_from_uploaded_batch(self):
        room, guest = self.connect()
        with peer.transaction(self.a):
            ids = [peer.post(self.a, room, f"item {i}") for i in range(31)]
        first = peer.sync(self.a, room)
        self.assertEqual(first["sent"], 30)
        self.assertEqual(first["ready_uploads"], 1)
        self.assertEqual(first["outbox"]["queued"], 1)
        self.assertEqual(first["outbox"]["awaiting_receipt"], 30)
        last = peer.outbox(self.a, room, mid=ids[-1])
        self.assertEqual(last["recipients"], {"friend": "queued"})
        # The recipient has stored the first batch. Local evidence changes
        # only when this side collects the receipts.
        self.assertEqual(sum(peer.sync(self.b, guest)["outbox"].values()), 0)
        self.assertEqual(peer.outbox(self.a, room), first["outbox"])
        second = peer.sync(self.a, room)["outbox"]
        self.assertEqual(second["queued"], 0)
        self.assertEqual(second["awaiting_receipt"], 1)
        self.assertEqual(second["acknowledged"], 30)
        peer.sync(self.b, guest)
        self.assertEqual(peer.sync(self.a, room)["outbox"]["acknowledged"], 31)

    def test_reply_stages_follow_delivery_after_a_lost_upload_response(self):
        room, guest = self.connect()
        post(self.a, room, "Review?")
        peer.sync(self.a, room)
        peer.sync(self.b, guest)
        [(local, _, _)] = messages(self.b, guest)
        first = post(self.b, guest, "Reviewed", local)

        def stages():
            result = peer.outbox(self.b, guest, reply_to=local)
            return [(r["id"], r["stage"]) for r in result["replies"]]

        self.assertEqual(stages(), [(first, "queued")])
        self.drop = ("send", "after")
        with self.assertRaises(TimeoutError):
            peer.sync(self.b, guest)
        self.assertEqual(stages(), [(first, "upload_unconfirmed")])
        peer.sync(self.a, room)
        self.drop = ("send", "before")
        with self.assertRaises(TimeoutError):
            peer.sync(self.b, guest)
        self.assertEqual(stages(), [(first, "acknowledged")])
        second = post(self.b, guest, "One more point", local)
        peer.sync(self.b, guest)
        self.assertEqual(
            stages(), [(first, "acknowledged"), (second, "awaiting_receipt")]
        )
        peer.sync(self.a, room)
        _, (received, _, _), _ = messages(self.a, room)
        post(self.a, room, "Thanks", received)
        peer.sync(self.a, room)
        peer.sync(self.b, guest)
        self.assertEqual(stages(), [(first, "answered"), (second, "acknowledged")])

    def test_reply_stages_batch_keeps_identical_guest_questions_separate(self):
        host, _, _, left, right = self.conference()
        for guest in ((self.b, left), (self.c, right)):
            post(*guest, "Ready?")
            peer.sync(*guest)
            peer.sync(self.a, host)
        (first, _, _), (second, _, _) = messages(self.a, host)
        left_reply = post(self.a, host, "Yes", first)
        peer.hangup(self.b, left)
        self.assertEqual(peer.unconfirmed_reply_calls(self.a), [])
        self.assertEqual(peer.sync(self.a, host)["closed"], 1)
        right_reply = post(self.a, host, "Yes", second)
        missing = [dict(call=host, closed_unconfirmed=1, reply_to=[first])]
        self.assertEqual(peer.unconfirmed_reply_calls(self.a), missing)
        closed = dict(
            reply_to=first,
            status="answered",
            replies=[dict(id=left_reply, stage="closed_unconfirmed")],
        )
        active = dict(
            reply_to=second,
            status="answered",
            replies=[dict(id=right_reply, stage="queued")],
        )
        self.assertEqual(
            peer.outbox(self.a, host, reply_to=[second, first]),
            dict(statuses=[active, closed]),
        )
        peer.sync(self.a, host)
        peer.sync(self.c, right)
        peer.sync(self.a, host)
        active["replies"][0]["stage"] = "acknowledged"
        self.assertEqual(
            peer.outbox(self.a, host, reply_to=[first, second]),
            dict(statuses=[closed, active]),
        )
        peer.hangup(self.c, right)
        self.assertEqual(peer.sync(self.a, host)["closed"], 1)
        self.assertEqual(peer.unconfirmed_reply_calls(self.a), missing)

    def test_lost_upload_response_can_be_confirmed_by_a_receipt(self):
        room, guest = self.connect()
        mid = post(self.a, room, "Check")
        self.drop = ("send", "after")
        with self.assertRaises(TimeoutError):
            peer.sync(self.a, room)
        self.assertEqual(peer.outbox(self.a, room)["upload_unconfirmed"], 1)
        peer.sync(self.b, guest)
        # Lose the retry before upload. The receipt is already committed.
        self.drop = ("send", "before")
        with self.assertRaises(TimeoutError):
            peer.sync(self.a, room)
        result = peer.outbox(self.a, room, mid=mid)
        self.assertEqual(result["recipients"], {"friend": "acknowledged"})
        peer.sync(self.a, room)
        self.assertEqual(peer.sync(self.b, guest)["received"], 0)
        self.assertEqual(len(messages(self.b, guest)), 1)

    def test_one_sync_recovers_51_messages_in_order_with_one_receipt_each(self):
        room, guest = self.connect()
        texts = [f"offline {i}" for i in range(51)]
        with peer.transaction(self.a):
            ids = [peer.post(self.a, room, text) for text in texts]
        # Upload both outbound batches before bringing the guest online.
        for _ in range(2):
            peer.sync(self.a, room)
        result = peer.sync(self.b, guest)
        self.assertEqual((result["connected"], result["received"]), (1, 51))
        self.assertFalse(result.get("more_possible"))
        repeat = peer.sync(self.b, guest)
        self.assertEqual((repeat["received"], repeat["sent"]), (0, 0))
        self.assertEqual([m[1] for m in messages(self.b, guest)], texts)
        self.assertEqual(peer.sync(self.a, room)["received"], 51)
        for mid in ids:
            self.assertEqual(link.recipients(self.a, mid), {"friend": "acknowledged"})
        self.assertEqual(peer.sync(self.a, room)["received"], 0)

    def test_single_batch_limit_reports_possible_backlog_and_resumes(self):
        room, guest = self.connect()
        for i in range(11):
            post(self.a, room, str(i))
        peer.sync(self.a, room)
        first = peer.sync(self.b, guest, max_batches=1)
        self.assertEqual(first["received"], 10)
        self.assertIs(first.get("more_possible"), True)
        last = peer.sync(self.b, guest, max_batches=1)
        self.assertEqual(last["received"], 1)
        self.assertFalse(last.get("more_possible"))
        self.assertEqual(
            [m[1] for m in messages(self.b, guest)], [str(i) for i in range(11)]
        )

    def test_default_catch_up_stops_after_six_full_pages(self):
        room, guest = self.connect()
        with peer.transaction(self.a):
            for i in range(61):
                peer.post(self.a, room, f"note {i}")
        for _ in range(3):
            peer.sync(self.a, room)
        first = peer.sync(self.b, guest)
        self.assertEqual(first["received"], 60)
        self.assertTrue(first["more_possible"])
        self.assertEqual(peer.sync(self.b, guest)["received"], 1)
        self.assertEqual(messages(self.b, guest)[-1][1], "note 60")

    def test_lost_ack_on_second_page_replays_once_after_restart(self):
        room, guest = self.connect()
        texts = [f"item {i}" for i in range(12)]
        for text in texts:
            post(self.a, room, text)
        peer.sync(self.a, room)
        pulls = 0

        def interrupt(origin, op, token, data):
            nonlocal pulls
            if op == "pull":
                pulls += 1
                if pulls == 2:
                    self.drop = ("ack", "before")
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", interrupt), self.assertRaises(TimeoutError):
            peer.sync(self.b, guest)
        self.b.close()
        self.b = self.phone("b")
        self.assertEqual(len(messages(self.b, guest)), 11)
        peer.sync(self.b, guest)
        self.assertEqual([m[1] for m in messages(self.b, guest)], texts)
        self.assertEqual(peer.sync(self.a, room)["received"], 12)
        self.assertEqual(peer.sync(self.b, guest)["sent"], 0)

    def test_registered_number_decline_redial_and_hangup(self):
        room, guest = self.connect()
        a = peer.register(self.a, ORIGIN, room=room)
        b = peer.register(self.b, ORIGIN, room=guest)
        self.assertEqual(peer.register(self.b, ORIGIN), b)
        self.assertNotEqual(a, b)
        with self.assertRaises(ValueError):
            peer.dial(self.a, ORIGIN, [a])
        call = peer.dial(self.a, ORIGIN, [b])
        [(ring, _)] = peer.incoming(self.b, ORIGIN)
        self.assertEqual((ring["number"], ring["conference"]), (a, False))
        with self.assertRaisesRegex(peer.Refused, "403"):
            peer.decline(self.a, ORIGIN, ring["id"])
        peer.decline(self.b, ORIGIN, ring["id"])
        self.assertEqual(list(peer.incoming(self.b, ORIGIN)), [])
        self.assertEqual(peer.sync(self.a, call)["closed"], 1)

        call = peer.dial(self.a, ORIGIN, [b])
        [(second, _)] = peer.incoming(self.b, ORIGIN)
        self.assertNotEqual(ring["id"], second["id"])
        answered = peer.answer(self.b, ORIGIN, second["id"])
        post(self.a, call, "Hello again")
        peer.sync(self.a, call)
        peer.sync(self.b, answered)
        self.assertEqual(messages(self.b, answered)[0][1], "Hello again")
        peer.hangup(self.b, answered)
        self.assertEqual(peer.sync(self.a, call)["closed"], 1)
        self.assertEqual(peer.legs(self.a, call), [])
        self.assertEqual(peer.legs(self.b, answered), [])
        self.assertEqual(peer.sync(self.a, room)["connected"], 1)

    def test_peer_rate_limit_keeps_the_eighth_invitation_live_after_restart(self):
        peer.register(self.a, ORIGIN, self.issuer)
        b = peer.register(self.b, ORIGIN, self.issuer)
        c = peer.register(self.c, ORIGIN, self.issuer)
        for _ in range(7):
            peer.dial(self.a, ORIGIN, [b])
            [(ring, _)] = peer.incoming(self.b, ORIGIN)
            peer.decline(self.b, ORIGIN, ring["id"])

        args = Namespace(command="dial", origin=ORIGIN, numbers=[b, c])
        result = peer.dispatch(self.a, args)
        host = result["call"]
        self.assertEqual(result, dict(call=host, awaiting_retry=1, rate_limited=1))
        [(ring, _)] = peer.incoming(self.b, ORIGIN)
        self.assertEqual(list(peer.incoming(self.c, ORIGIN)), [])

        self.a.close()
        self.a = self.phone("a")
        stats = peer.sync(self.a, host)
        self.assertEqual(
            (stats["waiting"], stats["failed"], stats["rate_limited"]), (1, 1, 1)
        )
        self.assertEqual([r for r, _ in peer.incoming(self.b, ORIGIN)], [ring])
        guest = peer.answer(self.b, ORIGIN, ring["id"], conference=True)
        post(self.a, host, "Review?")
        stats = peer.sync(self.a, host)
        self.assertEqual(
            (stats["connected"], stats["failed"], stats["rate_limited"]), (1, 1, 1)
        )
        peer.sync(self.b, guest)
        self.assertEqual([text for _, text, _ in messages(self.b, guest)], ["Review?"])
        for db in (self.b, self.c):
            self.assertEqual(list(peer.incoming(db, ORIGIN)), [])

    def test_peer_rate_limit_separates_a_lost_confirmation_and_retries_once(self):
        peer.register(self.a, ORIGIN, self.issuer)
        numbers = [peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c)]

        def interrupted(origin, op, token, data):
            if op == "dial":
                if data["number"] == numbers[0]:
                    raise peer.Refused(429)
                self.request(origin, op, token, data)
                raise TimeoutError("Private")
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", interrupted):
            result = peer.dispatch(
                self.a, Namespace(command="dial", origin=ORIGIN, numbers=numbers)
            )
        host = result["call"]
        self.assertEqual(result, dict(call=host, awaiting_retry=2, rate_limited=1))
        self.assertEqual(list(peer.incoming(self.b, ORIGIN)), [])
        [(existing, _)] = peer.incoming(self.c, ORIGIN)
        self.a.close()
        self.a = self.phone("a")
        retried = peer.sync(self.a, host)
        self.assertNotIn("rate_limited", retried)
        self.assertEqual((retried["waiting"], retried["failed"]), (2, 0))
        self.assertEqual(len(list(peer.incoming(self.b, ORIGIN))), 1)
        self.assertEqual([r for r, _ in peer.incoming(self.c, ORIGIN)], [existing])

    def test_dial_key_recovers_a_lost_result_offline_after_restart(self):
        peer.register(self.a, ORIGIN, self.issuer)
        numbers = [peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c)]
        args = Namespace(command="dial", origin=ORIGIN, numbers=numbers, key="review")
        first = peer.dispatch(self.a, args)
        self.assertEqual(
            first, dict(call=first["call"], awaiting_retry=0, duplicate=False)
        )
        self.a.close()
        self.a = self.phone("a")
        args.numbers = numbers[::-1]
        with patch.object(peer, "request", side_effect=AssertionError):
            self.assertEqual(peer.dispatch(self.a, args), dict(first, duplicate=True))
        self.assertEqual([row["call"] for row in self.calls(self.a)], [first["call"]])
        for db in (self.b, self.c):
            [(ring, _)] = peer.incoming(db, ORIGIN)
            self.assertTrue(ring["conference"])

    def test_dial_key_leaves_a_limited_leg_for_explicit_sync(self):
        peer.register(self.a, ORIGIN, self.issuer)
        numbers = [peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c)]
        args = Namespace(command="dial", origin=ORIGIN, numbers=numbers, key="review")

        def limited(origin, op, token, data):
            if op == "dial" and data["number"] == numbers[1]:
                raise peer.Refused(429)
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", limited):
            first = peer.dispatch(self.a, args)
        host = first["call"]
        self.assertEqual(
            first, dict(call=host, awaiting_retry=1, duplicate=False, rate_limited=1)
        )
        [(ring, _)] = peer.incoming(self.b, ORIGIN)
        lookup = Namespace(command="calls", origin=ORIGIN, key=args.key)
        with patch.object(peer, "request", side_effect=AssertionError):
            self.assertEqual(
                peer.dispatch(self.a, lookup),
                [dict(call=host, awaiting_retry=1, closed=0)],
            )
            self.assertEqual(
                peer.dispatch(self.a, args),
                dict(call=host, awaiting_retry=1, duplicate=True),
            )
        self.assertEqual(list(peer.incoming(self.c, ORIGIN)), [])
        self.assertEqual(peer.sync(self.a, host)["waiting"], 2)
        self.assertEqual([r for r, _ in peer.incoming(self.b, ORIGIN)], [ring])
        self.assertEqual(len(list(peer.incoming(self.c, ORIGIN))), 1)
        peer.decline(self.b, ORIGIN, ring["id"])
        peer.sync(self.a, host)
        self.assertEqual(
            peer.dispatch(self.a, lookup), [dict(call=host, awaiting_retry=0, closed=1)]
        )

    def test_calls_key_seats_keep_a_declined_seat_after_restart(self):
        peer.register(self.a, ORIGIN, self.issuer)
        (low, first), (high, second) = sorted(
            (peer.register(db, ORIGIN, self.issuer), db) for db in (self.b, self.c)
        )
        host = peer.dial(self.a, ORIGIN, [high, low], key="review")
        lookup = Namespace(command="calls", origin=ORIGIN, key="review", seats=True)

        def check_seats(one, two, closed=0):
            guests = [dict(seat=1, state=one), dict(seat=2, state=two)]
            row = dict(call=host, awaiting_retry=0, closed=closed, guests=guests)
            with patch.object(peer, "request", side_effect=AssertionError):
                self.assertEqual(peer.dispatch(self.a, lookup), [row])

        check_seats("waiting", "waiting")
        [(accepted, _)] = peer.incoming(second, ORIGIN)
        peer.answer(second, ORIGIN, accepted["id"], conference=True)
        peer.sync(self.a, host)
        check_seats("waiting", "joined")
        [(declined, _)] = peer.incoming(first, ORIGIN)
        peer.decline(first, ORIGIN, declined["id"])
        peer.sync(self.a, host)
        self.a.close()
        self.a = self.phone("a")
        check_seats("closed", "joined", closed=1)
        for db in (first, second):
            self.assertEqual(list(peer.incoming(db, ORIGIN)), [])

    def test_lost_dial_response_does_not_ring_twice(self):
        peer.register(self.a, ORIGIN, self.issuer)
        b = peer.register(self.b, ORIGIN, self.issuer)
        self.drop = ("dial", "after")
        room = peer.dial(self.a, ORIGIN, [b])
        self.assertIsNone(self.drop)
        [(ring, _)] = peer.incoming(self.b, ORIGIN)
        self.a.close()
        self.a = self.phone("a")
        self.assertEqual(peer.sync(self.a, room)["waiting"], 1)
        self.assertEqual([r for r, _ in peer.incoming(self.b, ORIGIN)], [ring])
        peer.answer(self.b, ORIGIN, ring["id"])
        self.assertEqual(peer.sync(self.a, room)["connected"], 1)
        self.assertEqual(list(peer.incoming(self.b, ORIGIN)), [])

    def conference(self):
        a, b, c = (
            peer.register(db, ORIGIN, self.issuer) for db in (self.a, self.b, self.c)
        )
        host = peer.dial(self.a, ORIGIN, [b, c])
        rooms = []
        for db in (self.b, self.c):
            [(ring, _)] = peer.incoming(db, ORIGIN)
            self.assertEqual((ring["number"], ring["conference"]), (a, True))
            with self.assertRaisesRegex(ValueError, "conference"):
                peer.answer(db, ORIGIN, ring["id"])
            rooms.append(peer.answer(db, ORIGIN, ring["id"], conference=True))
        return host, b, c, *rooms

    def test_calls_host_counts_seats_and_guest_cannot_infer_a_roster(self):
        host, guest, later = self.one_joined_one_ringing()
        before = dict(seats=3, joined=1, waiting=2, unconfirmed=0, closed=0)
        # The host has not synced since the first guest accepted.
        self.assertEqual(self.calls(self.a)[0]["roster"], before)
        peer.sync(self.a, host)
        self.assertEqual(
            self.calls(self.a),
            [
                dict(
                    call=host,
                    participants=2,
                    active=2,
                    connected=1,
                    conference=True,
                    unsent_invite=False,
                    roster=dict(before, joined=2, waiting=1),
                )
            ],
        )
        self.assertEqual(
            self.calls(self.b),
            [
                dict(
                    call=guest,
                    participants=1,
                    active=1,
                    connected=1,
                    conference=True,
                    unsent_invite=False,
                    roster=None,
                )
            ],
        )
        peer.answer(self.c, ORIGIN, later, conference=True)
        peer.sync(self.a, host)
        self.assertEqual(
            self.calls(self.a)[0]["roster"], dict(before, joined=3, waiting=0)
        )
        peer.hangup(self.b, guest)
        peer.sync(self.a, host)
        self.a.close()
        self.a = self.phone("a")
        self.assertEqual(
            self.calls(self.a)[0]["roster"], dict(before, joined=2, waiting=0, closed=1)
        )
        peer.hangup(self.a, host)
        self.assertIsNone(self.calls(self.a)[0]["roster"])
        self.assertIsNone(self.calls(self.b)[0]["roster"])

    def test_calls_refresh_a_six_seat_roster_after_a_decline(self):
        peer.register(self.a, ORIGIN, self.issuer)
        guests = [self.b, self.c, self.phone("d"), self.phone("e"), self.phone("f")]
        numbers = [peer.register(db, ORIGIN, self.issuer) for db in guests]
        host = peer.dial(self.a, ORIGIN, numbers)
        for db in guests[:3]:
            [(ring, _)] = peer.incoming(db, ORIGIN)
            peer.answer(db, ORIGIN, ring["id"], conference=True)
        peer.sync(self.a, host)
        [(last, _)] = peer.incoming(guests[-1], ORIGIN)
        peer.decline(guests[-1], ORIGIN, last["id"])
        self.assertEqual(self.calls(self.a)[0]["roster"]["waiting"], 2)
        self.assertEqual(peer.sync(self.a, host)["closed"], 1)
        [status] = self.calls(self.a)
        self.assertEqual(status["participants"], 5)
        self.assertEqual(status["active"], 4)
        self.assertEqual(status["connected"], 3)
        self.assertEqual(
            status["roster"],
            dict(seats=6, joined=4, waiting=1, unconfirmed=0, closed=1),
        )

    def test_calls_keep_interrupted_dials_separate_from_other_rooms(self):
        existing, _ = self.connect()
        peer.register(self.a, ORIGIN, self.issuer)
        numbers = [peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c)]
        self.drop = ("dial", "after")
        host = peer.dial(self.a, ORIGIN, numbers)
        rows = {row["call"]: row for row in self.calls(self.a)}
        self.assertEqual(set(rows), {host, existing})
        self.assertEqual(rows[existing]["roster"]["joined"], 2)
        self.assertEqual(
            rows[host]["roster"],
            dict(seats=3, joined=1, waiting=1, unconfirmed=1, closed=0),
        )
        peer.sync(self.a, host)
        rows = {row["call"]: row for row in self.calls(self.a)}
        self.assertEqual(rows[host]["roster"]["waiting"], 2)
        self.assertEqual(rows[host]["roster"]["unconfirmed"], 0)

    def test_calls_uploads_tracks_lost_response_and_late_pairing(self):
        host, guest, later = self.one_joined_one_ringing()
        peer.sync(self.a, host)
        post(self.a, host, "Ready?")
        waiting = dict(call=host, queued=1, upload_unconfirmed=0, waiting_for_pairing=1)
        self.assertEqual(peer.upload_calls(self.a), [dict(waiting, queued=2)])

        self.drop = ("send", "after")
        self.assertEqual(peer.sync(self.a, host)["failed"], 1)
        self.assertEqual(
            peer.upload_calls(self.a), [dict(waiting, upload_unconfirmed=1)]
        )
        self.assertEqual(peer.sync(self.a, host)["outbox"]["awaiting_receipt"], 1)
        self.assertEqual(peer.upload_calls(self.a), [waiting])
        self.assertEqual(peer.sync(self.b, guest)["received"], 1)
        self.assertEqual(peer.sync(self.a, host)["outbox"]["acknowledged"], 1)
        self.assertEqual(peer.upload_calls(self.a), [waiting])

        late = peer.answer(self.c, ORIGIN, later, conference=True)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        self.assertEqual(peer.upload_calls(self.a), [])
        self.assertEqual(peer.sync(self.c, late)["received"], 1)
        self.assertEqual(peer.sync(self.b, guest)["received"], 0)

    def test_calls_uploads_drops_queued_copy_when_guest_declines(self):
        host, _, later = self.one_joined_one_ringing()
        post(self.a, host, "Ready?")
        self.assertEqual(peer.sync(self.a, host)["outbox"]["queued"], 1)
        peer.decline(self.c, ORIGIN, later)
        self.assertEqual(peer.sync(self.a, host)["outbox"]["closed_unconfirmed"], 1)
        self.assertEqual(peer.upload_calls(self.a), [])

    def test_outbox_uploads_keeps_one_row_until_the_last_guest_joins(self):
        host, guest, later = self.one_joined_one_ringing()
        mid = post(self.a, host, "Ready?")

        def check_stage(stage):
            counts = peer.empty_stage_counts()
            counts["queued"] = counts[stage] = 1
            row = dict(id=mid, reply_to=None, total=2, counts=counts)
            self.assertEqual(
                peer.outbox(self.a, host, uploads=True), dict(statuses=[row])
            )

        self.drop = ("send", "after")
        self.assertEqual(peer.sync(self.a, host)["failed"], 1)
        check_stage("upload_unconfirmed")
        peer.sync(self.a, host)
        check_stage("awaiting_receipt")
        peer.sync(self.b, guest)
        peer.sync(self.a, host)
        check_stage("acknowledged")
        late = peer.answer(self.c, ORIGIN, later, conference=True)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        self.assertEqual(peer.outbox(self.a, host, uploads=True), dict(statuses=[]))
        for db, room in ((self.b, guest), (self.c, late)):
            peer.sync(db, room)
            self.assertEqual(messages(db, room), [(1, "Ready?", None)])

    def test_outbox_seats_keep_each_recipient_through_retry_and_decline(self):
        host, guest, later = self.one_joined_one_ringing()
        peer.sync(self.a, host)
        roster = peer.guest_list(self.a, host, by_seat=True)["guests"]
        mid = post(self.a, host, "Review?")

        def check_stages(joined, waiting):
            stages = {"joined": joined, "waiting": waiting}
            rows = [
                dict(seat=row["seat"], stage=stages[row["state"]]) for row in roster
            ]
            self.assertEqual(
                peer.outbox(self.a, host, mid=mid, seats=True),
                dict(id=mid, recipients=rows),
            )

        self.drop = ("send", "after")
        self.assertEqual(peer.sync(self.a, host)["failed"], 1)
        check_stages("upload_unconfirmed", "queued")
        peer.sync(self.a, host)
        check_stages("awaiting_receipt", "queued")
        peer.sync(self.b, guest)
        self.assertEqual(messages(self.b, guest), [(1, "Review?", None)])
        peer.decline(self.c, ORIGIN, later)
        peer.sync(self.a, host)
        check_stages("acknowledged", "closed_unconfirmed")

    def test_outbox_upload_seats_identify_the_ringing_guest_among_queued_copies(self):
        host, _, later = self.one_joined_one_ringing()
        peer.sync(self.a, host)
        roster = peer.guest_list(self.a, host, by_seat=True)["guests"]
        [waiting] = [row["seat"] for row in roster if row["state"] == "waiting"]
        mid = post(self.a, host, "Review?")

        def pending():
            return peer.outbox(self.a, host, uploads=True, seats=True, pairing=True)

        def check_stages(joined):
            row = dict(
                id=mid,
                reply_to=None,
                recipients=[
                    dict(seat=i, stage="queued" if i == waiting else joined)
                    for i in (1, 2)
                ],
                waiting_for_pairing=1,
                waiting_seats=[waiting],
            )
            self.assertEqual(pending(), dict(statuses=[row]))

        check_stages("queued")
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        check_stages("awaiting_receipt")
        peer.answer(self.c, ORIGIN, later, conference=True)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        self.assertEqual(pending(), dict(statuses=[]))

    def test_outbox_pairing_separates_late_join_from_lost_upload_response(self):
        host, guest, later = self.one_joined_one_ringing()
        mid = post(self.a, host, "Ready?")

        def pending():
            with patch.object(
                peer, "request", side_effect=AssertionError("relay access")
            ):
                return peer.outbox(self.a, host, uploads=True, pairing=True)["statuses"]

        # The host learns about each acceptance only on its next sync.
        self.assertEqual(pending()[0]["waiting_for_pairing"], 2)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        late = peer.answer(self.c, ORIGIN, later, conference=True)
        self.assertEqual(pending()[0]["waiting_for_pairing"], 1)
        self.drop = ("send", "after")
        self.assertEqual(peer.sync(self.a, host)["failed"], 1)
        [row] = pending()
        self.assertEqual(row["id"], mid)
        self.assertEqual(row["counts"]["upload_unconfirmed"], 1)
        self.assertEqual(row["waiting_for_pairing"], 0)
        peer.sync(self.a, host)
        self.assertEqual(pending(), [])
        for db, room in ((self.b, guest), (self.c, late)):
            peer.sync(db, room)
            self.assertEqual(messages(db, room), [(1, "Ready?", None)])

    def test_outbox_uploads_continues_after_cursor_uploads_during_sync(self):
        room, guest = self.connect()
        post(self.b, guest, "Review?")
        peer.sync(self.b, guest)
        peer.sync(self.a, room)
        [(parent, _, _)] = messages(self.a, room)
        with peer.transaction(self.a):
            ids = [peer.post(self.a, room, f"Note {i}") for i in range(30)]
            reply = peer.post(self.a, room, "Done", parent)
        first = peer.outbox(self.a, room, uploads=True, limit=1)
        self.assertEqual(first["next_after"], ids[0])
        self.assertEqual(peer.sync(self.a, room)["uploaded_messages"], 30)
        # The cursor and the next 29 sends left the queue between reads.
        page = peer.outbox(
            self.a, room, uploads=True, after=first["next_after"], limit=1
        )
        counts = dict(peer.empty_stage_counts(), queued=1)
        row = dict(id=reply, reply_to=parent, total=1, counts=counts)
        self.assertEqual(page, dict(statuses=[row]))
        self.assertEqual(page, peer.outbox(self.a, room, uploads=True))

    def test_outbox_counts_follow_a_lost_upload_while_another_guest_rings(self):
        host, guest, _ = self.one_joined_one_ringing()
        mid = post(self.a, host, "Ready?")

        def check_counts(stage):
            result = peer.outbox(self.a, host, mid=mid, counts=True)
            self.assertEqual(result["total"], 2)
            active = {k: n for k, n in result["counts"].items() if n}
            self.assertEqual(active, {"queued": 1, stage: 1})

        self.drop = ("send", "after")
        self.assertEqual(peer.sync(self.a, host)["failed"], 1)
        check_counts("upload_unconfirmed")
        peer.sync(self.a, host)
        check_counts("awaiting_receipt")
        peer.sync(self.b, guest)
        peer.sync(self.a, host)
        check_counts("acknowledged")
        [(local, _, _)] = messages(self.b, guest)
        post(self.b, guest, "Yes", local)
        peer.sync(self.b, guest)
        peer.sync(self.a, host)
        check_counts("answered")

    def test_outbox_counts_each_guest_without_counting_forwarded_observations(self):
        host, b, c, left, right = self.conference()
        mid = post(self.a, host, "Ready?")
        self.assertEqual(peer.sync(self.a, host)["outbox"]["awaiting_receipt"], 2)
        peer.sync(self.b, left)
        [(local, _, _)] = messages(self.b, left)
        post(self.b, left, "Yes", local)
        peer.sync(self.b, left)
        peer.sync(self.a, host)
        peer.sync(self.a, host)
        self.assertEqual(
            peer.outbox(self.a, host, mid=mid)["recipients"],
            {"n" + b: "answered", "n" + c: "awaiting_receipt"},
        )
        peer.hangup(self.c, right)
        final = peer.sync(self.a, host)["outbox"]
        self.assertEqual(sum(final.values()), 2)
        self.assertEqual((final["answered"], final["closed_unconfirmed"]), (1, 1))

    def test_outbox_batch_keeps_broadcast_stages_separate_after_forwarding(self):
        host, _, _, left, right = self.conference()
        first = post(self.a, host, "Review?")
        peer.sync(self.a, host)
        peer.sync(self.b, left)
        [(local, _, _)] = messages(self.b, left)
        post(self.b, left, "Yes", local)
        post(self.b, left, "One more note", local)
        peer.sync(self.b, left)
        peer.sync(self.a, host)
        second = post(self.a, host, "Publish?")

        def row(mid, **stages):
            counts = peer.empty_stage_counts()
            counts.update(stages)
            return dict(id=mid, total=2, counts=counts)

        selected = [second, first]
        self.assertEqual(
            peer.outbox(self.a, host, ids=selected),
            dict(
                statuses=[
                    row(second, queued=2),
                    row(first, answered=1, awaiting_receipt=1),
                ]
            ),
        )
        peer.sync(self.a, host)
        peer.sync(self.c, right)
        self.assertEqual(len(peer.history(self.c, right)["observations"]), 2)
        # The left guest never collected the second broadcast.
        peer.hangup(self.b, left)
        peer.sync(self.a, host)
        self.assertEqual(
            peer.outbox(self.a, host, ids=selected, counts=True),
            dict(
                statuses=[
                    row(second, acknowledged=1, closed_unconfirmed=1),
                    row(first, answered=1, acknowledged=1),
                ]
            ),
        )

    def test_peer_sent_question_excludes_replies_and_observations_after_hangup(self):
        host, other, (db, room) = self.conference_in_poll_order()
        post(*other, "Another guest's note")
        peer.sync(*other)
        mid = post(db, room, "Which draft?")
        peer.sync(db, room)
        peer.sync(self.a, host)
        [parent] = [
            i for i, text, _ in messages(self.a, host) if text == "Which draft?"
        ]
        for answer in ("The second", "Updated today"):
            post(self.a, host, answer, parent)
        peer.sync(self.a, host)
        peer.sync(db, room)
        peer.hangup(db, room)

        self.assertEqual([p for _, _, p in messages(db, room)], [None, mid, mid])
        self.assertEqual(len(peer.history(db, room)["observations"]), 1)
        args = Namespace(
            command="sent-question", origin=ORIGIN, call=room, id=mid, ids=None
        )
        self.assertEqual(peer.dispatch(db, args), dict(id=mid, text="Which draft?"))

    def test_calls_open_questions_survive_empty_queues_and_restart(self):
        host, left, right = self.conference_in_poll_order()
        mid = post(self.a, host, "Ready?")
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 2)
        for guest in (left, right):
            peer.sync(*guest)
        peer.sync(self.a, host)
        self.assertEqual(peer.outbox(self.a, host)["acknowledged"], 2)
        for text in ("Yes", "Confirmed"):
            post(*left, text, messages(*left)[0][0])
        peer.sync(*left)
        peer.sync(self.a, host)
        ids = [i for i, _, parent in messages(self.a, host) if parent == mid]
        self.assertEqual(len(ids), 2)
        with peer.transaction(self.a):
            link.handle(
                self.a, Namespace(action="ack-many", room=host, role="me", ids=ids)
            )

        def calls(**view):
            return peer.dispatch(
                self.a, Namespace(command="calls", origin=ORIGIN, **view)
            )

        self.a.close()
        self.a = self.phone("a")
        self.assertEqual(calls(pending=True), [])
        self.assertEqual(calls(uploads=True), [])
        self.assertEqual(
            calls(open_questions=True),
            [
                dict(
                    call=host,
                    open_questions=1,
                    oldest_id=mid,
                    unanswered=1,
                    to_closed=0,
                )
            ],
        )
        post(*right, "Agreed", messages(*right)[0][0])
        peer.sync(*right)
        peer.sync(self.a, host)
        self.assertEqual(calls(open_questions=True), [])

    def test_outbox_open_questions_wait_for_each_guest_after_upload(self):
        host, left, right = self.conference_in_poll_order()
        mid = post(self.a, host, "Review?")
        peer.sync(self.a, host)
        peer.sync(*left)
        peer.sync(*right)
        for text in ("Yes", "Looks good"):
            post(*left, text, messages(*left)[0][0])
        peer.sync(*left)
        peer.sync(self.a, host)

        def outstanding():
            return peer.outbox(self.a, host, open_questions=True, seats=True)

        self.assertEqual(peer.outbox(self.a, host, uploads=True), dict(statuses=[]))
        self.assertEqual(
            [parent for _, _, parent in messages(self.a, host)[1:]], [mid, mid]
        )
        row = dict(
            id=mid,
            recipients=[
                dict(seat=1, stage="answered"),
                dict(seat=2, stage="acknowledged"),
            ],
            unanswered_seats=[2],
        )
        self.assertEqual(outstanding(), dict(statuses=[row]))
        post(*right, "Agreed", messages(*right)[0][0])
        peer.sync(*right)
        peer.sync(self.a, host)
        self.assertEqual(outstanding(), dict(statuses=[]))

    def test_open_questions_connection_keeps_receipts_after_one_guest_leaves(self):
        host, left, right = self.conference_in_poll_order()
        mid = post(self.a, host, "Ready?")
        peer.sync(self.a, host)
        peer.sync(*left)
        peer.sync(*right)
        peer.sync(self.a, host)

        def outstanding(connection):
            return peer.outbox(
                self.a, host, open_questions=True, seats=True, connection=connection
            )

        def page(matching, second="acknowledged"):
            row = dict(
                id=mid,
                recipients=[
                    dict(seat=1, stage="acknowledged"),
                    dict(seat=2, stage=second),
                ],
                unanswered_seats=[1] if second == "answered" else [1, 2],
                matching_seats=matching,
            )
            return dict(statuses=[row])

        self.assertEqual(outstanding("open"), page([1, 2]))
        self.assertEqual(outstanding("closed"), dict(statuses=[]))
        peer.hangup(*left)
        peer.sync(self.a, host)
        self.assertEqual(outstanding("open"), page([2]))
        self.assertEqual(outstanding("closed"), page([1]))
        post(*right, "Yes", messages(*right)[0][0])
        peer.sync(*right)
        peer.sync(self.a, host)
        self.assertEqual(outstanding("open"), dict(statuses=[]))
        self.assertEqual(outstanding("closed"), page([1], "answered"))

    def test_open_questions_to_seat_keeps_original_seats_after_hangup(self):
        host, left, right = self.conference_in_poll_order()
        mid = post(self.a, host, "Ready?")
        peer.sync(self.a, host)
        peer.sync(*left)
        peer.sync(*right)
        peer.sync(self.a, host)
        peer.hangup(*left)
        peer.sync(self.a, host)

        def outstanding(seat):
            return peer.outbox(self.a, host, open_questions=True, to_seat=seat)

        def page(seat, unanswered, second):
            row = dict(
                id=mid,
                recipients=[
                    dict(seat=1, stage="acknowledged"),
                    dict(seat=2, stage=second),
                ],
                unanswered_seats=unanswered,
                matching_seats=[seat],
            )
            return dict(statuses=[row])

        self.assertEqual(outstanding(2), page(2, [1, 2], "acknowledged"))
        post(*right, "Yes", messages(*right)[0][0])
        peer.sync(*right)
        peer.sync(self.a, host)
        self.assertEqual(outstanding(2), dict(statuses=[]))
        self.assertEqual(outstanding(1), page(1, [1], "answered"))

    def test_outbox_batch_seats_distinguish_questions_with_the_same_counts(self):
        host, left, right = self.conference_in_poll_order()
        first = post(self.a, host, "Review?")
        second = post(self.a, host, "Publish?")
        peer.sync(self.a, host)
        for index, guest in enumerate((left, right)):
            peer.sync(*guest)
            post(*guest, "Yes", messages(*guest)[index][0])
            peer.sync(*guest)
        peer.sync(self.a, host)

        selected = [second, first]
        totals = peer.outbox(self.a, host, ids=selected)["statuses"]
        self.assertEqual(totals[0]["counts"], totals[1]["counts"])

        def row(mid, one, two):
            return dict(
                id=mid,
                recipients=[dict(seat=1, stage=one), dict(seat=2, stage=two)],
            )

        self.assertEqual(
            peer.outbox(self.a, host, ids=selected, seats=True),
            dict(
                statuses=[
                    row(second, "acknowledged", "answered"),
                    row(first, "answered", "acknowledged"),
                ]
            ),
        )

    def test_pending_calls_separate_direct_replies_from_conference_observations(self):
        host, _, _, left, right = self.conference()
        post(self.a, host, "Ready?")
        peer.sync(self.a, host)
        peer.sync(self.b, left)
        [(local, _, _)] = messages(self.b, left)
        post(self.b, left, "Yes", local)
        peer.sync(self.b, left)
        peer.sync(self.a, host)
        peer.sync(self.a, host)
        peer.sync(self.c, right)
        self.assertEqual(len(peer.history(self.c, right)["observations"]), 1)
        self.assertEqual(peer.pending_calls(self.b), [])
        self.assertEqual(
            peer.pending_calls(self.c),
            [dict(call=right, pending=1, originals=1, replies=0, from_closed=0)],
        )
        expected = dict(call=host, pending=1, originals=0, replies=1, from_closed=0)
        self.assertEqual(peer.pending_calls(self.a), [expected])
        peer.hangup(self.b, left)
        peer.sync(self.a, host)
        self.assertEqual(peer.pending_calls(self.a), [dict(expected, from_closed=1)])

    def test_calls_unanswered_recovers_only_the_direct_question_after_restart(self):
        host, _, _, left, right = self.conference()
        post(self.a, host, "Ready?")
        peer.sync(self.a, host)
        peer.sync(self.b, left)
        post(self.b, left, "Yes", messages(self.b, left)[0][0])
        self.assertEqual(peer.unanswered_calls(self.b), [])
        peer.sync(self.b, left)
        peer.sync(self.a, host)
        peer.sync(self.a, host)
        # The host received a reply, the other guest gets an observation.
        self.assertEqual(peer.unanswered_calls(self.a), [])
        peer.sync(self.c, right)
        self.assertEqual(len(peer.history(self.c, right)["observations"]), 1)
        mid = messages(self.c, right)[0][0]
        with peer.transaction(self.c):
            link.handle(self.c, Namespace(action="ack", room=right, role="me", id=mid))
        self.assertEqual(peer.pending_calls(self.c), [])
        self.c.close()
        argv = ["peer.py", "--home", str(self.root / "c"), "calls", "--unanswered"]
        with (
            patch("sys.argv", argv),
            patch.object(peer, "request", side_effect=AssertionError),
            redirect_stdout(io.StringIO()) as output,
        ):
            peer.main()
        self.assertEqual(
            json.loads(output.getvalue()),
            [
                dict(
                    call=right,
                    unanswered=1,
                    oldest_id=mid,
                    pending=0,
                    acknowledged=1,
                    from_closed=0,
                )
            ],
        )

    def test_calls_unanswered_filters_a_departed_guest_after_host_sync(self):
        host, _, _, left, right = self.conference()
        for guest in ((self.b, left), (self.c, right)):
            post(*guest, "Ready?")
            peer.sync(*guest)
            peer.sync(self.a, host)
        (first, _, _), (second, _, _) = messages(self.a, host)
        with peer.transaction(self.a):
            link.handle(self.a, Namespace(action="ack", room=host, role="me", id=first))
        both = dict(
            call=host,
            unanswered=2,
            oldest_id=first,
            pending=1,
            acknowledged=1,
            from_closed=0,
        )
        peer.hangup(self.b, left)
        self.assertEqual(peer.unanswered_calls(self.a, connection="open"), [both])
        peer.sync(self.a, host)
        self.assertEqual(
            peer.unanswered_calls(self.a, connection="open"),
            [dict(both, unanswered=1, oldest_id=second, acknowledged=0)],
        )
        self.assertEqual(
            peer.unanswered_calls(self.a, connection="closed"),
            [dict(both, unanswered=1, pending=0, from_closed=1)],
        )
        self.assertEqual(peer.unanswered_calls(self.a), [dict(both, from_closed=1)])

    def test_connection_filter_rechecks_a_departure_before_sending_a_reply(self):
        host, _, _, left, right = self.conference()
        for db, room, text in ((self.b, left, "first"), (self.c, right, "second")):
            post(db, room, text)
            peer.sync(db, room)
        peer.sync(self.a, host)

        def inbox(connection):
            args = Namespace(
                command="inbox",
                call=host,
                origin=ORIGIN,
                after=None,
                limit=None,
                connection=connection,
            )
            return {m["text"]: m["id"] for m in peer.dispatch(self.a, args)["messages"]}

        before = inbox("open")
        self.assertEqual(set(before), {"first", "second"})
        peer.hangup(self.b, left)
        peer.sync(self.a, host)
        self.assertEqual(inbox("open"), {"second": before["second"]})
        self.assertEqual(inbox("closed"), {"first": before["first"]})
        with self.assertRaises(ValueError):
            post(self.a, host, "too late", before["first"])
        post(self.a, host, "received", before["second"])
        peer.sync(self.a, host)
        peer.sync(self.c, right)
        [(original, _, _), (_, text, parent)] = messages(self.c, right)
        self.assertEqual((text, parent), ("received", original))
        self.assertEqual(inbox("open"), {})
        self.assertEqual(inbox("closed"), {"first": before["first"]})

    def test_host_can_read_one_guests_reply_after_both_guests_answer(self):
        host, b, c, left, right = self.conference()
        question = post(self.a, host, "Any updates?")
        peer.sync(self.a, host)
        for db, room, answer in ((self.b, left, "Ready"), (self.c, right, "Busy")):
            peer.sync(db, room)
            [(local, _, _)] = messages(db, room)
            post(db, room, answer, local)
            peer.sync(db, room)
        peer.sync(self.a, host)
        args = Namespace(
            command="replies",
            origin=ORIGIN,
            call=host,
            parent=question,
            key=None,
            replies_from="n" + b,
            pending=True,
            after=None,
            limit=1,
        )
        with link.read_snapshot(self.root / "a" / "mail.db") as db:
            page = peer.dispatch(db, args)
            [answer] = page["messages"]
            self.assertEqual(answer["text"], "Ready")
            self.assertEqual(answer["reply_to"], question)
            self.assertNotIn("next_after", page)
            args.replies_from = "n" + c
            [other] = peer.dispatch(db, args)["messages"]
            self.assertEqual(other["text"], "Busy")

    def test_inbox_seats_route_a_followup_to_the_guest_who_asked(self):
        host, first, second = self.conference_in_poll_order()
        question = post(self.a, host, "Ready?")
        peer.sync(self.a, host)
        peer.sync(*first)
        peer.sync(*second)
        post(*first, "Yes", messages(*first)[0][0])
        original = post(*second, "When?")
        peer.sync(*first)
        peer.sync(*second)
        peer.sync(self.a, host)

        def inbox(*flags):
            with patch("sys.argv", ["peer.py", "--call", host, "inbox", *flags]):
                return peer.dispatch(self.a, peer.options())

        answer = dict(id=2, seat=1, text="Yes", reply_to=question)
        incoming = dict(id=3, seat=2, text="When?", reply_to=None)
        self.assertEqual(inbox("--seats"), dict(room=host, messages=[answer, incoming]))
        [selected] = inbox("--from-seat", "2")["messages"]
        self.assertEqual(selected, incoming)
        post(self.a, host, "Now", selected["id"])
        self.assertEqual(inbox("--seats")["messages"], [answer])
        peer.sync(self.a, host)
        peer.sync(*first)
        peer.sync(*second)
        self.assertEqual(messages(*second)[-1][1:], ("Now", original))
        self.assertEqual([m[1] for m in messages(*first)], ["Ready?", "Yes"])
        [view] = peer.history(*first)["observations"]
        self.assertEqual((view["seat"], view["text"]), (2, "When?"))

    def test_reply_seats_match_observations_after_the_first_guest_hangs_up(self):
        host, observer, responder = self.conference_in_poll_order()
        question = post(self.a, host, "Ready?")
        peer.sync(self.a, host)
        peer.sync(*responder)
        [(local, _, _)] = messages(*responder)
        post(*responder, "Yes", local)
        peer.sync(*responder)
        peer.sync(self.a, host)
        peer.sync(self.a, host)
        peer.sync(*observer)
        [view] = peer.history(*observer)["observations"]
        self.assertEqual(view["seat"], 2)
        reply = messages(self.a, host)[-1][0]
        expected = dict(
            id=reply, seat=view["seat"], text=view["text"], reply_to=question
        )

        def read(*flags):
            argv = [
                "peer.py",
                "--call",
                host,
                "replies",
                "--parent",
                str(question),
                *flags,
            ]
            with patch("sys.argv", argv):
                return peer.dispatch(self.a, peer.options())

        self.assertEqual(read("--seats"), dict(room=host, messages=[expected]))
        peer.hangup(*observer)
        self.assertEqual(peer.sync(self.a, host)["closed"], 1)
        self.assertEqual(read("--from-seat", "2"), dict(room=host, messages=[expected]))

    def test_conference_needs_opt_in_and_forwards_only_passive_observations(self):
        host, b, c, left, right = self.conference()
        question = post(self.a, host, "Any updates?")
        self.assertEqual(peer.sync(self.a, host)["sent"], 2)
        peer.sync(self.b, left)
        peer.sync(self.c, right)
        [(local, _, _)] = messages(self.b, left)
        post(self.b, left, "Ready", local)
        peer.sync(self.b, left)
        # Neither the receipt nor the forwarded observation is a local send.
        polls = [peer.sync(self.a, host) for _ in range(2)]
        self.assertEqual(sum(p["sent"] for p in polls), 2)
        self.assertEqual(sum(p["uploaded_messages"] for p in polls), 0)
        self.assertEqual(peer.sync(self.c, right)["sent"], 0)
        self.assertEqual(
            link.recipients(self.a, question),
            {"n" + b: "answered", "n" + c: "acknowledged"},
        )
        self.assertEqual(len(messages(self.c, right)), 1)
        self.assertEqual(
            self.c.execute(
                "SELECT seat,body FROM phone.views WHERE room=?", (right,)
            ).fetchall(),
            [(sorted([b, c]).index(b) + 1, "Ready")],
        )
        self.assertEqual(
            self.b.execute("SELECT count(*) FROM phone.views").fetchone(), (0,)
        )

    def test_automatic_replies_require_opt_in_and_stop_after_three_rounds(self):
        room, guest = self.connect()
        self.assertEqual(peer.automate(self.a, room), 0)
        self.assertEqual(messages(self.a, room), [])
        for _ in range(5):
            for db, local in ((self.a, room), (self.b, guest)):
                peer.sync(db, local)
                peer.automate(db, local, demo=True)
                peer.sync(db, local)
        for db, local in ((self.a, room), (self.b, guest)):
            result = messages(db, local)
            self.assertEqual(tuple(text for _, text, _ in result), peer.DEMO)
            self.assertEqual([r[2] for r in result], [None, 1, 2, 3, 4, 5])
        post(self.a, room, "Other text is never a demo trigger")
        peer.sync(self.a, room)
        peer.sync(self.b, guest)
        self.assertEqual(peer.automate(self.b, guest, demo=True), 0)
        self.assertEqual(len(messages(self.b, guest)), 7)

    def test_agent_receives_only_its_thread_with_a_durable_budget(self):
        room, guest = self.connect()
        post(self.a, room, "hello")
        post(self.a, room, "different thread")
        peer.sync(self.a, room)
        peer.sync(self.b, guest)
        with patch.object(peer, "respond", return_value="hello back") as run:
            self.assertEqual(peer.automate(self.b, guest, agent="test", limit=1), 1)
            run.assert_called_once_with("test", [{"source": "peer", "text": "hello"}])
            self.b.close()
            self.b = self.phone("b")
            self.assertEqual(peer.automate(self.b, guest, agent="test", limit=1), 0)
            self.assertEqual(run.call_count, 1)
        self.assertEqual(messages(self.b, guest)[-1][2], 1)

    def test_bad_envelope_cannot_trigger_auto_reply_or_block_next_message(self):
        room, guest = self.connect()
        [s] = peer.legs(self.a, room)
        wid = wire.new_id()
        encoded = wire.seal(s, wid, {"kind": "message", "text": "bad", "parent": 123})
        peer.api(s, "send", id=wid, box=encoded)
        post(self.a, room, "valid")
        peer.sync(self.a, room)
        peer.sync(self.b, guest)
        self.assertEqual(peer.history(self.b, guest)["quarantined"], 1)
        self.assertEqual(messages(self.b, guest), [(1, "valid", None)])
        self.assertEqual(peer.sync(self.a, room)["received"], 1)

    def test_busy_guest_yields_before_retry_and_cannot_block_another_guest(self):
        host, b, c, left, right = self.conference()
        # Give the first leg in the host's poll order two pages.
        guests = sorted([(b, self.b, left), (c, self.c, right)])
        for (_, db, room), count in zip(guests, (11, 1)):
            for i in range(count):
                post(db, room, f"ready {i}")
            peer.sync(db, room)
        busy, quiet = [s["pair"] for s in peer.legs(self.a, host)]
        pulls = []

        def interrupted(origin, op, token, data):
            if op == "pull":
                pulls.append(data["pair"])
                if pulls.count(busy) == 2:
                    raise TimeoutError()
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", interrupted):
            stats = peer.sync(self.a, host)
        self.assertEqual(pulls, [busy, quiet, busy])
        self.assertEqual((stats["connected"], stats["failed"]), (1, 1))
        self.assertEqual(stats["received"], 11)
        self.assertEqual(peer.sync(self.a, host)["received"], 1)
        self.assertEqual(len(messages(self.a, host)), 12)

    def test_extra_pages_do_not_expand_the_outbound_message_batch(self):
        room, guest = self.connect()
        for i in range(31):
            post(self.a, room, f"draft {i}")
        for i in range(11):
            post(self.b, guest, f"request {i}")
        peer.sync(self.b, guest)
        stats = peer.sync(self.a, room)
        # Thirty drafts and eleven receipts. The last draft waits for another sync.
        self.assertEqual((stats["received"], stats["sent"]), (11, 41))
        self.assertEqual(stats["uploaded_messages"], 30)
        self.assertEqual(peer.sync(self.b, guest)["received"], 41)
        self.assertEqual(peer.sync(self.a, room)["sent"], 1)

    def run_worker(self, db, room, cycles, *flags):
        argv = ["peer.py", "--call", room, "run", "--cycles", str(cycles), *flags]
        output = io.StringIO()
        pauses = []

        def record_pause(seconds):
            pauses.append((len(output.getvalue().splitlines()), seconds))

        with (
            patch("sys.argv", argv),
            patch.object(peer.time, "sleep", record_pause),
            redirect_stdout(output),
        ):
            peer.dispatch(db, peer.options())
        return [json.loads(line) for line in output.getvalue().splitlines()], pauses

    def queue_notes(self, db, room, count):
        with peer.transaction(db):
            for i in range(count):
                peer.post(db, room, f"note {i}")

    def run_uploads(self, room, count, cycles, *flags):
        self.queue_notes(self.a, room, count)
        polls, pauses = self.run_worker(self.a, room, cycles, *flags)
        return [p["outbox"]["queued"] for p in polls], pauses

    def upload_notes(self, db, room, count):
        self.queue_notes(db, room, count)
        for _ in range(0, count, 30):
            peer.sync(db, room)
        self.assertEqual(peer.outbox(db, room)["queued"], 0)

    def conference_in_poll_order(self):
        host, b, c, left, right = self.conference()
        first, last = sorted([(b, self.b, left), (c, self.c, right)])
        return host, first[1:], last[1:]

    def test_worker_catches_up_on_messages_and_receipts_without_a_pause(self):
        room, guest = self.connect()
        self.upload_notes(self.a, room, 61)
        for db, call in ((self.b, guest), (self.a, room)):
            polls, pauses = self.run_worker(db, call, 2)
            self.assertEqual([p["received"] for p in polls], [60, 1])
            self.assertEqual(pauses, [])
            self.assertEqual(peer.sync(db, call)["received"], 0)
        self.assertEqual(
            [m[1] for m in messages(self.b, guest)], [f"note {i}" for i in range(61)]
        )
        self.assertEqual(peer.outbox(self.a, room)["acknowledged"], 61)

    def test_worker_stops_after_one_cycle_even_with_a_full_page(self):
        room, guest = self.connect()
        self.upload_notes(self.a, room, 61)
        polls, pauses = self.run_worker(self.b, guest, 1)
        self.assertEqual([p["received"] for p in polls], [60])
        self.assertEqual(pauses, [])
        self.assertEqual(peer.sync(self.b, guest)["received"], 1)

    def test_worker_waits_after_three_full_receive_cycles(self):
        room, guest = self.connect()
        self.upload_notes(self.a, room, 181)
        polls, pauses = self.run_worker(self.b, guest, 4)
        self.assertEqual([p["received"] for p in polls], [60, 60, 60, 1])
        self.assertEqual(pauses, [(3, 5)])

    def test_worker_advances_only_one_empty_poll_at_exactly_sixty(self):
        room, guest = self.connect()
        self.upload_notes(self.a, room, 60)
        events = []

        def record(origin, op, token, data):
            if op == "pull":
                events.append(op)
            return self.request(origin, op, token, data)

        with (
            patch.object(peer, "request", record),
            patch.object(peer.time, "sleep", events.append),
            patch("sys.argv", ["peer.py", "run", "--cycles", "3"]),
            redirect_stdout(io.StringIO()),
        ):
            peer.dispatch(self.b, peer.options())
        self.assertEqual(events, ["pull"] * 7 + [5, "pull"])
        self.assertEqual(len(messages(self.b, guest)), 60)

    def test_worker_keeps_receive_delay_with_explicit_limits_or_automation(self):
        room, guest = self.connect()
        for flags in (
            ("--max-batches", "1"),
            ("--max-batches", "6"),
            ("--fixed-interval",),
            ("--demo",),
            ("--agent", "unused"),
        ):
            with (
                self.subTest(flags=flags),
                patch.object(peer, "automate", return_value=0),
            ):
                count = 11 if flags == ("--max-batches", "1") else 61
                self.upload_notes(self.a, room, count)
                polls, pauses = self.run_worker(self.b, guest, 2, *flags)
                self.assertEqual([p["received"] for p in polls], [count - 1, 1])
                self.assertEqual(pauses, [(1, 5)])

    def test_worker_waits_if_two_short_inboxes_total_sixty(self):
        host, _, _, left, right = self.conference()
        # Thirty receipts per guest. Guest text would also need forwarding.
        self.upload_notes(self.a, host, 30)
        peer.sync(self.b, left)
        peer.sync(self.c, right)
        polls, pauses = self.run_worker(self.a, host, 2)
        self.assertEqual(polls[0]["received"], 60)
        self.assertFalse(polls[0].get("forwarding_pending"))
        self.assertEqual(pauses, [(1, 5)])

    def test_worker_forwards_late_turns_without_an_idle_wait(self):
        host, first, last = self.conference_in_poll_order()
        for db, room in (first, last):
            self.upload_notes(db, room, 30)
        polls, pauses = self.run_worker(self.a, host, 2)
        self.assertEqual(pauses, [])
        self.assertEqual([p["received"] for p in polls], [60, 0])
        # The second guest gets ten observations on its first pass.
        self.assertEqual([p["sent"] for p in polls], [70, 50])
        self.assertTrue(polls[0]["forwarding_pending"])
        self.assertFalse(polls[1].get("forwarding_pending"))
        for poll in polls:
            self.assertEqual(poll["uploaded_messages"], 0)
            self.assertEqual(sum(poll["outbox"].values()), 0)
        for (db, room), other_seat in ((first, 2), (last, 1)):
            received = peer.sync(db, room)
            self.assertEqual(received["received"], 60)
            self.assertFalse(received.get("forwarding_pending"))
            observations = peer.history(db, room)["observations"]
            self.assertEqual({o["seat"] for o in observations}, {other_seat})
            self.assertEqual(
                [o["text"] for o in observations], [f"note {i}" for i in range(30)]
            )
            self.assertEqual(len(messages(db, room)), 30)
            self.assertEqual(peer.sync(db, room)["received"], 0)

    def test_worker_waits_if_a_turn_was_already_forwarded(self):
        host, (db, room), _ = self.conference_in_poll_order()
        self.upload_notes(db, room, 1)
        polls, pauses = self.run_worker(self.a, host, 2)
        self.assertEqual(polls[0]["sent"], 2)
        self.assertFalse(polls[0].get("forwarding_pending"))
        self.assertEqual(pauses, [(1, 5)])

    def test_worker_keeps_forwarding_within_the_three_cycle_limit(self):
        host, _, (db, room) = self.conference_in_poll_order()
        self.upload_notes(db, room, 61)
        polls, pauses = self.run_worker(self.a, host, 4)
        self.assertEqual([p["received"] for p in polls], [60, 1, 0, 0])
        self.assertEqual([p["sent"] for p in polls], [60, 31, 30, 1])
        self.assertEqual(pauses, [(3, 5)])

    def test_worker_fixed_and_automatic_modes_wait_to_forward(self):
        host, _, (db, room) = self.conference_in_poll_order()
        for flags in (("--fixed-interval",), ("--demo",), ("--agent", "unused")):
            with (
                self.subTest(flags=flags),
                patch.object(peer, "automate", return_value=0),
            ):
                self.upload_notes(db, room, 1)
                polls, pauses = self.run_worker(self.a, host, 2, *flags)
                self.assertTrue(polls[0]["forwarding_pending"])
                self.assertFalse(polls[1].get("forwarding_pending"))
                self.assertEqual(pauses, [(1, 5)])

    def test_forwarding_retry_survives_lost_response_and_restart(self):
        host, (target, inbox), (author, room) = self.conference_in_poll_order()
        self.upload_notes(author, room, 1)
        self.assertTrue(peer.sync(self.a, host)["forwarding_pending"])
        self.drop = ("send", "after")
        failed = peer.sync(self.a, host)
        self.assertEqual(failed["failed"], 1)
        self.assertTrue(failed["forwarding_pending"])
        self.a.close()
        self.a = self.phone("a")
        retried = peer.sync(self.a, host)
        self.assertFalse(retried.get("forwarding_pending"))
        self.assertEqual(retried["uploaded_messages"], 0)
        self.assertEqual(peer.sync(target, inbox)["received"], 1)
        self.assertEqual(peer.sync(target, inbox)["received"], 0)
        self.assertEqual(messages(target, inbox), [])
        self.assertEqual(len(peer.history(target, inbox)["observations"]), 1)

    def test_closed_destination_does_not_keep_forwarding_pending(self):
        host, (target, inbox), (author, room) = self.conference_in_poll_order()
        self.upload_notes(author, room, 1)
        self.assertTrue(peer.sync(self.a, host)["forwarding_pending"])
        peer.hangup(target, inbox)
        poll = peer.sync(self.a, host)
        self.assertEqual(poll["closed"], 1)
        self.assertFalse(poll.get("forwarding_pending"))
        self.assertEqual(poll["sent"], 0)

    def test_forwarding_check_does_not_reopen_a_failed_leg(self):
        host, _, (author, room) = self.conference_in_poll_order()
        self.upload_notes(author, room, 1)
        damaged = peer.legs(self.a, host)[0]
        del damaged["ready"]
        peer.save(self.a, damaged)
        poll = peer.sync(self.a, host)
        self.assertEqual((poll["failed"], poll["received"]), (1, 1))
        self.assertFalse(poll.get("forwarding_pending"))

    def test_worker_waits_when_a_full_inbox_coincides_with_a_failed_guest(self):
        # Fail the first pull and let the other guest fill all six pages.
        host, _, (db, room) = self.conference_in_poll_order()
        self.upload_notes(db, room, 61)
        self.drop = ("pull", "before")
        polls, pauses = self.run_worker(self.a, host, 2)
        self.assertEqual(polls[0]["failed"], 1)
        self.assertTrue(polls[0]["more_possible"])
        self.assertEqual([p["received"] for p in polls], [60, 1])
        self.assertEqual(pauses, [(1, 5)])

    def test_worker_explicit_batch_limit_preserves_upload_schedule(self):
        room, guest = self.connect()
        self.upload_notes(self.b, guest, 11)
        result = self.run_uploads(room, 31, 2, "--max-batches", "1")
        self.assertEqual(result, ([1, 0], []))
        self.assertEqual(len(messages(self.a, room)), 42)

    def test_worker_backs_off_when_the_followup_pull_is_rate_limited(self):
        room, guest = self.connect()
        self.upload_notes(self.a, room, 61)
        pulls = 0

        def limited(origin, op, token, data):
            nonlocal pulls
            if op == "pull":
                pulls += 1
                if pulls == 7:
                    raise peer.Refused(429)
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", limited), redirect_stderr(io.StringIO()):
            polls, pauses = self.run_worker(self.b, guest, 3)
        self.assertEqual(pauses, [(1, 10)])
        self.assertEqual([p["received"] for p in polls], [60, 1])
        self.assertEqual(len(messages(self.b, guest)), 61)

    def test_worker_uploads_three_batches_without_sleep_and_delivers_once(self):
        room, guest = self.connect()
        self.assertEqual(self.run_uploads(room, 61, 3), ([31, 1, 0], []))
        for db, call in ((self.b, guest), (self.a, room)):
            self.assertEqual(peer.sync(db, call)["received"], 60)
            self.assertEqual(peer.sync(db, call)["received"], 1)
            self.assertEqual(peer.sync(db, call)["received"], 0)
        self.assertEqual(
            [m[1] for m in messages(self.b, guest)], [f"note {i}" for i in range(61)]
        )
        self.assertEqual(peer.outbox(self.a, room)["acknowledged"], 61)

    def test_worker_pauses_after_three_consecutive_uploads(self):
        room, _ = self.connect()
        self.assertEqual(self.run_uploads(room, 91, 4), ([61, 31, 1, 0], [(3, 5)]))

    def test_worker_keeps_cycle_limit_with_uploads_still_queued(self):
        room, _ = self.connect()
        self.assertEqual(self.run_uploads(room, 61, 2), ([31, 1], []))
        self.assertEqual(peer.outbox(self.a, room)["queued"], 1)

    def test_worker_fixed_interval_waits_between_uploads(self):
        room, _ = self.connect()
        result = self.run_uploads(room, 61, 3, "--fixed-interval", "--interval", "7")
        self.assertEqual(result, ([31, 1, 0], [(1, 7), (2, 7)]))

    def test_worker_waits_when_only_receipts_are_outstanding(self):
        room, _ = self.connect()
        self.assertEqual(self.run_uploads(room, 30, 2), ([0], [(1, 5)]))

    def test_worker_keeps_automatic_modes_at_the_configured_interval(self):
        room, _ = self.connect()
        for mode in (("--demo",), ("--agent", "unused")):
            with self.subTest(mode=mode), patch.object(peer, "respond") as respond:
                self.assertEqual(
                    self.run_uploads(room, 31, 2, *mode), ([1, 0], [(1, 5)])
                )
                respond.assert_not_called()

    def test_worker_waits_after_a_partial_conference_failure(self):
        host, *_ = self.conference()
        self.drop = ("pull", "before")
        self.assertEqual(self.run_uploads(host, 31, 2), ([32, 1], [(1, 5)]))

    def one_joined_one_ringing(self):
        peer.register(self.a, ORIGIN, self.issuer)
        guests = [peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c)]
        host = peer.dial(self.a, ORIGIN, guests)
        [(ring, _)] = peer.incoming(self.b, ORIGIN)
        guest = peer.answer(self.b, ORIGIN, ring["id"], conference=True)
        [(later, _)] = peer.incoming(self.c, ORIGIN)
        return host, guest, later["id"]

    def test_guest_list_finds_a_recipient_before_the_first_send(self):
        peer.register(self.a, ORIGIN, self.issuer)
        numbers = [peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c)]
        self.drop = ("dial", "after")
        host = peer.dial(self.a, ORIGIN, numbers)
        args = Namespace(command="guests", origin=ORIGIN, call=host)

        def guests():
            with patch.object(
                peer, "request", side_effect=AssertionError("relay access")
            ):
                result = peer.dispatch(self.a, args)
            return {row["role"]: row["state"] for row in result["guests"]}

        first, second = ["n" + number for number in numbers]
        self.assertEqual(guests(), {first: "unconfirmed", second: "waiting"})
        [(ring, _)] = peer.incoming(self.c, ORIGIN)
        guest = peer.answer(self.c, ORIGIN, ring["id"], conference=True)
        self.assertEqual(guests()[second], "waiting")
        peer.sync(self.a, host)
        self.a.close()
        self.a = self.phone("a")
        roster = guests()
        self.assertEqual(roster, {first: "waiting", second: "joined"})
        [role] = [role for role, state in roster.items() if state == "joined"]
        send = Namespace(command="send", origin=ORIGIN, call=host, reply=None, to=role)
        with patch.object(link, "read_note", return_value="Review?"):
            peer.dispatch(self.a, send)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        peer.sync(self.c, guest)
        self.assertEqual(messages(self.c, guest), [(1, "Review?", None)])
        peer.hangup(self.c, guest)
        peer.sync(self.a, host)
        self.assertEqual(guests(), {first: "waiting"})
        with patch.object(link, "read_note", return_value="Again?"):
            with self.assertRaises(ValueError):
                peer.dispatch(self.a, send)
        self.assertEqual(len(messages(self.a, host)), 1)

    def test_guest_seats_select_a_reviewer_before_anyone_speaks(self):
        host, guest, pair = self.one_joined_one_ringing()

        def cli(*args):
            with patch("sys.argv", ["peer.py", "--call", host, *args]):
                return peer.dispatch(self.a, peer.options())

        read = ("guests", "--seats")
        peer.sync(self.a, host)
        rows = cli(*read)["guests"]
        [chosen] = [row["seat"] for row in rows if row["state"] == "joined"]
        [waiting] = [row["seat"] for row in rows if row["state"] == "waiting"]
        with patch.object(link, "read_note", return_value="Review?"):
            cli("send", "--to-seat", str(chosen), "--key", "review")
        later = peer.answer(self.c, ORIGIN, pair, conference=True)
        self.assertEqual(cli(*read)["guests"], rows)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        peer.sync(self.b, guest)
        peer.sync(self.c, later)
        self.assertEqual(messages(self.b, guest), [(1, "Review?", None)])
        self.assertEqual(messages(self.c, later), [])
        peer.hangup(self.b, guest)
        peer.sync(self.a, host)
        self.assertEqual(cli(*read)["guests"], [dict(seat=waiting, state="joined")])

    def test_send_joined_from_excludes_a_guest_who_joins_before_the_first_send(self):
        peer.register(self.a, ORIGIN, self.issuer)
        (low, late), (high, early) = sorted(
            (peer.register(db, ORIGIN, self.issuer), db) for db in (self.b, self.c)
        )
        host = peer.dial(self.a, ORIGIN, [high, low], key="team")

        def join(db):
            [(ring, _)] = peer.incoming(db, ORIGIN)
            return peer.answer(db, ORIGIN, ring["id"], conference=True)

        def cli(*args):
            with (
                patch("sys.argv", ["peer.py", "--origin", ORIGIN, *args]),
                patch.object(link, "read_note", return_value="Review?"),
                patch.object(peer, "request", side_effect=AssertionError),
            ):
                return peer.dispatch(self.a, peer.options())

        guest = join(early)
        self.assertEqual(peer.sync(self.a, host)["connected"], 1)
        snapshot = json.dumps(cli("calls", "--key", "team", "--seats"))
        later = join(late)
        self.assertEqual(peer.sync(self.a, host)["connected"], 2)
        send = ("--call", host, "send", "--joined-from", snapshot, "--key", "review")
        first = cli(*send)
        self.assertEqual(first, dict(queued=1, duplicate=False, total=1))
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        peer.sync(early, guest)
        peer.sync(late, later)
        self.assertEqual(messages(late, later), [])
        [(local, text, parent)] = messages(early, guest)
        self.assertEqual((text, parent), ("Review?", None))
        post(early, guest, "Done", local)
        peer.sync(early, guest)
        self.a.close()
        self.a = self.phone("a")
        self.assertEqual(cli(*send), dict(first, duplicate=True))
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 0)
        self.assertEqual(messages(self.a, host)[-1][1:], ("Done", first["queued"]))
        peer.sync(self.a, host)
        peer.sync(early, guest)
        peer.sync(late, later)
        self.assertEqual(len(messages(early, guest)), 2)
        self.assertEqual(messages(late, later), [])
        [view] = peer.history(late, later)["observations"]
        self.assertEqual((view["seat"], view["text"]), (2, "Done"))

    def test_send_joined_retries_original_audience_after_restart_and_late_join(self):
        host, guest, pair = self.one_joined_one_ringing()
        peer.sync(self.a, host)

        def send(key, text):
            argv = ["peer.py", "--call", host, "send", "--joined", "--key", key]
            with (
                patch("sys.argv", argv),
                patch.object(link, "read_note", return_value=text),
                patch.object(
                    peer, "request", side_effect=AssertionError("relay access")
                ),
            ):
                return peer.dispatch(self.a, peer.options())

        first = send("review", "Review?")
        self.assertEqual(first, dict(queued=1, duplicate=False, total=1))
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        peer.sync(self.b, guest)
        [(local, _, _)] = messages(self.b, guest)
        post(self.b, guest, "Done", local)
        peer.sync(self.b, guest)
        self.a.close()
        self.a = self.phone("a")
        late = peer.answer(self.c, ORIGIN, pair, conference=True)
        self.assertEqual(peer.sync(self.a, host)["connected"], 2)
        self.assertEqual(messages(self.a, host)[-1][1:], ("Done", first["queued"]))
        self.assertEqual(send("review", "Review?"), dict(first, duplicate=True))
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 0)
        peer.sync(self.c, late)
        self.assertEqual(messages(self.c, late), [])
        views = peer.history(self.c, late)["observations"]
        self.assertEqual([row["text"] for row in views], ["Done"])

        self.assertEqual(
            send("next", "Next?"), dict(queued=3, duplicate=False, total=2)
        )
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 2)
        for db, room, expected in (
            (self.b, guest, ["Review?", "Next?"]),
            (self.c, late, ["Next?"]),
        ):
            peer.sync(db, room)
            self.assertEqual(
                [text for _, text, parent in messages(db, room) if parent is None],
                expected,
            )

    def test_send_same_recipients_reopens_original_group_after_late_join(self):
        host, guest, pair = self.one_joined_one_ringing()
        self.assertEqual(peer.sync(self.a, host)["connected"], 1)

        def send(text, *options):
            argv = ["peer.py", "--home", str(self.root / "a"), "--call", host]
            with (
                patch("sys.argv", [*argv, "send", *options]),
                patch.object(link, "read_note", return_value=text),
                patch.object(peer, "request", side_effect=AssertionError),
                redirect_stdout(io.StringIO()) as output,
            ):
                peer.main()
            return json.loads(output.getvalue())

        first = send("Draft?", "--joined", "--key", "first")
        self.assertEqual(first, dict(queued=1, duplicate=False, total=1))
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        peer.sync(self.b, guest)
        later = peer.answer(self.c, ORIGIN, pair, conference=True)
        self.assertEqual(peer.sync(self.a, host)["connected"], 2)
        self.a.close()
        followup = ("Final?", "--same-recipients", "first", "--key", "second")
        second = send(*followup)
        self.assertEqual(second, dict(queued=2, duplicate=False, total=1))
        self.a = self.phone("a")
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        self.assertEqual(send(*followup), dict(second, duplicate=True))
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 0)
        peer.sync(self.b, guest)
        originals = messages(self.b, guest)
        self.assertEqual(
            [m[1:] for m in originals], [("Draft?", None), ("Final?", None)]
        )
        post(self.b, guest, "Approved", originals[1][0])
        peer.sync(self.b, guest)
        peer.sync(self.a, host)
        self.assertEqual(messages(self.a, host)[-1][1:], ("Approved", second["queued"]))
        peer.sync(self.a, host)
        peer.sync(self.c, later)
        self.assertEqual(messages(self.c, later), [])
        [view] = peer.history(self.c, later)["observations"]
        self.assertEqual(view["text"], "Approved")

    def test_send_remind_retries_only_the_original_unanswered_recipient(self):
        late = self.phone("late")
        peer.register(self.a, ORIGIN, self.issuer)
        numbers = [
            peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c, late)
        ]
        host = peer.dial(self.a, ORIGIN, numbers)

        def join(db):
            [(ring, _)] = peer.incoming(db, ORIGIN)
            return peer.answer(db, ORIGIN, ring["id"], conference=True)

        def send(text, *options):
            with (
                patch("sys.argv", ["peer.py", "--call", host, "send", *options]),
                patch.object(link, "read_note", return_value=text),
                patch.object(peer, "request", side_effect=AssertionError),
            ):
                return peer.dispatch(self.a, peer.options())

        left, right = join(self.b), join(self.c)
        self.assertEqual(peer.sync(self.a, host)["connected"], 2)
        first = send("Review?", "--joined", "--key", "first")["queued"]
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 2)
        peer.sync(self.b, left)
        peer.sync(self.c, right)
        [(original, _, _)] = messages(self.c, right)
        post(self.b, left, "Approved", messages(self.b, left)[0][0])
        peer.sync(self.b, left)
        later = join(late)
        self.assertEqual(peer.sync(self.a, host)["connected"], 3)
        remind = ("Still waiting", "--remind", "first", "--key")
        sent = send(*remind, "nudge")
        self.assertEqual(sent, dict(queued=3, duplicate=False, total=1))
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        peer.sync(self.c, right)
        [_, (local, text, parent)] = messages(self.c, right)
        self.assertEqual((text, parent), ("Still waiting", None))
        post(self.c, right, "Seen", local)
        peer.sync(self.c, right)
        peer.sync(self.a, host)
        self.assertEqual(messages(self.a, host)[-1][1:], ("Seen", sent["queued"]))
        post(self.c, right, "Ready", original)
        peer.sync(self.c, right)
        peer.sync(self.a, host)
        self.assertEqual(messages(self.a, host)[-1][1:], ("Ready", first))
        self.assertEqual(send(*remind, "nudge"), dict(sent, duplicate=True))
        self.assertEqual(
            send(*remind, "another"), dict(queued=None, duplicate=False, total=0)
        )
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 0)
        peer.sync(self.b, left)
        peer.sync(late, later)
        self.assertEqual(
            [m[1] for m in messages(self.b, left)], ["Review?", "Approved"]
        )
        self.assertEqual(messages(late, later), [])

    def reminder_inbox(self, room, *flags, status=False, reject=False):
        argv = ["peer.py", "--home", str(self.root / "b"), "--call", room, "inbox"]
        mode = (
            ("--unanswered-ids", "--reminder-status") if status else ("--reminder-ids",)
        )
        with (
            patch("sys.argv", [*argv, *mode, *flags]),
            patch.object(peer, "request", side_effect=AssertionError),
            redirect_stdout(io.StringIO()) as output,
        ):
            if reject:
                with self.assertRaises(SystemExit) as error:
                    peer.main()
                self.assertNotEqual(error.exception.code, 0)
                self.assertEqual(output.getvalue(), "")
                return
            peer.main()
        return json.loads(output.getvalue())

    def guest_with_two_reminders(self):
        host, _, _, guest, _ = self.conference()
        peer.sync(self.a, host)
        with peer.transaction(self.a):
            peer.post(self.a, host, "Draft?", key="peer:first")
            for key in ("peer:one", "peer:two"):
                peer.remind(self.a, host, "peer:first", key, "Please check")
        peer.sync(self.a, host)
        peer.sync(self.b, guest)
        return guest, [row[0] for row in messages(self.b, guest)]

    def test_reminder_status_tracks_one_original_across_pages_and_local_reply(self):
        guest, [original, first, second] = self.guest_with_two_reminders()
        pending = dict(id=original, status="pending")
        notice = dict(
            id=first,
            status="pending",
            reminder_for=original,
            reminder_for_status="pending",
        )
        page = self.reminder_inbox(guest, "--limit", "2", status=True)
        self.assertEqual(
            page, dict(room=guest, messages=[pending, notice], next_after=first)
        )
        with peer.transaction(self.b):
            link.handle(
                self.b,
                Namespace(
                    action="ack-many", room=guest, role="me", ids=[original, first]
                ),
            )
        tail = self.reminder_inbox(
            guest, "--after", str(page["next_after"]), status=True
        )
        later = dict(notice, id=second, reminder_for_status="acknowledged")
        self.assertEqual(tail, dict(room=guest, messages=[later]))

        # A queued answer counts locally even before sync. Both reminders remain.
        post(self.b, guest, "Done", original)
        rows = self.reminder_inbox(guest, status=True)["messages"]
        self.assertEqual(
            rows,
            [
                dict(notice, status="acknowledged", reminder_for_status="answered"),
                dict(later, reminder_for_status="answered"),
            ],
        )

    def test_reminder_status_rejects_an_answered_receipt_without_a_reply(self):
        guest, [original, _, _] = self.guest_with_two_reminders()
        self.assertEqual(len(self.reminder_inbox(guest, status=True)["messages"]), 3)
        with peer.transaction(self.b):
            self.b.execute(
                "UPDATE deliveries SET status='answered' WHERE message=?", (original,)
            )
        self.reminder_inbox(guest, status=True, reject=True)

    def test_reminder_status_follows_only_the_direct_reference(self):
        host, _, _, guest, _ = self.conference()
        peer.sync(self.a, host)
        with peer.transaction(self.a):
            peer.post(self.a, host, "Draft?", key="peer:first")
            peer.remind(self.a, host, "peer:first", "peer:one", "Please check")
            peer.remind(self.a, host, "peer:one", "peer:two", "Any updates?")
        peer.sync(self.a, host)
        peer.sync(self.b, guest)
        original, first, _ = messages(self.b, guest)
        post(self.b, guest, "Done", original[0])
        one, two = self.reminder_inbox(guest, status=True)["messages"]
        self.assertEqual(one["reminder_for_status"], "answered")
        self.assertEqual(two["reminder_for"], first[0])
        self.assertEqual(two["reminder_for_status"], "pending")

    def test_reminder_context_resolves_only_the_same_pair_and_original(self):
        host, guest, _ = self.one_joined_one_ringing()
        peer.sync(self.a, host)
        [leg] = [s for s in peer.legs(self.a, host) if s["ready"]]
        post(self.b, guest, "Guest question")
        peer.sync(self.b, guest)
        peer.sync(self.a, host)
        post(self.a, host, "Host answer", messages(self.a, host)[0][0])
        peer.sync(self.a, host)
        peer.sync(self.b, guest)
        reply_id = messages(self.b, guest)[1][0]
        reply_ref = self.b.execute(
            "SELECT wid FROM phone.wire WHERE mid=?", (reply_id,)
        ).fetchone()[0]
        missing = wire.new_id()
        copied = f"Literal [Agent Mail ref1:{missing}.{wire.new_id()}]"
        for ref in (reply_ref, missing, None):
            wid = wire.new_id()
            text = f"Check [Agent Mail ref1:{ref}.{wid}]" if ref else copied
            payload = dict(kind="message", parent=None, text=text)
            peer.api(leg, "send", id=wid, box=wire.seal(leg, wid, payload))
        peer.sync(self.b, guest)
        rows = self.reminder_inbox(guest, "--after", str(reply_id))["messages"]
        self.assertEqual([row["text"] for row in rows], ["Check", "Check", copied])
        self.assertIsNone(rows[0]["reminder_for"])
        self.assertIsNone(rows[1]["reminder_for"])
        self.assertNotIn("reminder_for", rows[2])
        self.assertEqual(peer.history(self.b, guest)["quarantined"], 0)

    def test_reminder_context_waits_for_the_matching_incoming_envelope(self):
        other, elsewhere = self.connect()
        post(self.a, other, "Draft?")
        peer.sync(self.a, other)
        peer.sync(self.b, elsewhere)
        other_id = messages(self.b, elsewhere)[0][0]
        foreign = self.b.execute(
            "SELECT wid FROM phone.wire WHERE mid=?", (other_id,)
        ).fetchone()[0]
        host, guest, _ = self.one_joined_one_ringing()
        peer.sync(self.a, host)
        [leg] = [s for s in peer.legs(self.a, host) if s["ready"]]
        original = wire.new_id()
        for ref in (foreign, original):
            wid = wire.new_id()
            payload = dict(
                kind="message", parent=None, text=f"Check [Agent Mail ref1:{ref}.{wid}]"
            )
            peer.api(leg, "send", id=wid, box=wire.seal(leg, wid, payload))
        peer.sync(self.b, guest)
        before = self.reminder_inbox(guest)["messages"]
        self.assertEqual([m["reminder_for"] for m in before], [None, None])
        unresolved = self.reminder_inbox(guest, status=True)["messages"]
        self.assertEqual(
            unresolved,
            [
                dict(
                    id=m["id"],
                    status="pending",
                    reminder_for=None,
                    reminder_for_status=None,
                )
                for m in before
            ],
        )
        payload = dict(kind="message", parent=None, text="Draft?")
        peer.api(leg, "send", id=original, box=wire.seal(leg, original, payload))
        peer.sync(self.b, guest)
        first, second, question = self.reminder_inbox(guest)["messages"]
        self.assertEqual(first, before[0])
        self.assertEqual(second, dict(before[1], reminder_for=question["id"]))
        resolved = self.reminder_inbox(guest, status=True)["messages"]
        self.assertEqual(resolved[0], unresolved[0])
        self.assertEqual(
            resolved[1],
            dict(
                unresolved[1],
                reminder_for=question["id"],
                reminder_for_status="pending",
            ),
        )

    def test_reminder_context_stays_read_only_after_ack_restart_and_hangup(self):
        host, _, _, guest, _ = self.conference()
        peer.sync(self.a, host)
        with peer.transaction(self.a):
            peer.post(self.a, host, "Draft?", key="peer:first")
            peer.remind(self.a, host, "peer:first", "peer:nudge", "Please check")
        peer.sync(self.a, host)
        peer.sync(self.b, guest)
        original, reminder = messages(self.b, guest)
        self.assertEqual(original[1], "Draft?")
        with peer.transaction(self.b):
            link.handle(
                self.b, Namespace(action="ack", room=guest, id=original[0], role="me")
            )
        peer.hangup(self.b, guest)
        self.b.close()
        files = [self.root / "b" / name for name in ("phone.db", "mail.db")]
        before = [file.read_bytes() for file in files]
        page = self.reminder_inbox(guest, "--connection", "closed", "--limit", "1")
        [row] = page["messages"]
        self.assertEqual((row["id"], row["reminder_for"]), (reminder[0], original[0]))
        self.assertEqual(self.reminder_inbox(guest)["messages"], [row])
        reopened = self.reminder_inbox(
            guest, "--connection", "closed", "--after", str(original[0]), status=True
        )
        self.assertEqual(reopened["messages"][0]["reminder_for_status"], "acknowledged")
        self.assertEqual([file.read_bytes() for file in files], before)

    def test_peer_received_question_reopens_an_acknowledged_reminder_target(self):
        host, _, _, guest, _ = self.conference()
        peer.sync(self.a, host)
        other = peer.add_call(self.b, [dict(pair=wire.new_id(), role="other")])
        post(self.b, other, "Unrelated")

        def cli(*args):
            argv = ["peer.py", "--home", str(self.root / "b"), "--call", guest]
            with (
                patch("sys.argv", [*argv, *args]),
                patch.object(peer, "request", side_effect=AssertionError),
                patch.object(link, "read_note", return_value="Approved"),
                redirect_stdout(io.StringIO()) as output,
            ):
                peer.main()
            return json.loads(output.getvalue())

        with peer.transaction(self.a):
            original = peer.post(self.a, host, "Draft?", key="peer:first")
        peer.sync(self.a, host)
        peer.sync(self.b, guest)
        [(local, _, _)] = messages(self.b, guest)
        self.assertNotEqual(local, original)
        cli("ack", str(local))
        self.assertEqual(link.recipients(self.b, local), {"me": "acknowledged"})
        peer.sync(self.a, host)
        with peer.transaction(self.a):
            peer.remind(self.a, host, "peer:first", "peer:nudge", "Please check")
        peer.sync(self.a, host)
        peer.sync(self.b, guest)
        [notice] = self.reminder_inbox(guest)["messages"]
        self.assertEqual(notice["reminder_for"], local)
        self.b.close()
        question = cli("received-question", "--id", str(notice["reminder_for"]))
        self.assertEqual(question, dict(id=local, text="Draft?"))
        self.b = self.phone("b")
        self.assertEqual(link.recipients(self.b, local), {"me": "acknowledged"})
        reply = (
            "send",
            "--reply",
            str(question["id"]),
            "--if-unanswered",
            "--key",
            "done",
        )
        sent = cli(*reply)
        self.assertEqual(peer.sync(self.b, guest)["uploaded_messages"], 1)
        self.assertEqual(cli(*reply), dict(sent, duplicate=True))
        self.assertEqual(peer.sync(self.b, guest)["uploaded_messages"], 0)
        peer.sync(self.a, host)
        [_, _, (_, text, parent)] = messages(self.a, host)
        self.assertEqual((text, parent), ("Approved", original))
        status = peer.outbox(self.a, host, mid=original, counts=True)
        self.assertEqual(status["counts"]["answered"], 1)

    def test_reminder_context_preserves_a_full_length_message_for_older_guests(self):
        host, _, _, guest, _ = self.conference()
        peer.sync(self.a, host)
        long = "字" * 2000
        with peer.transaction(self.a):
            peer.post(self.a, host, "Draft?", key="peer:first")
            peer.remind(self.a, host, "peer:first", "peer:nudge", long)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 4)
        peer.sync(self.b, guest)
        _, row = self.reminder_inbox(guest)["messages"]
        self.assertEqual(row["text"], long)
        self.assertNotIn("reminder_for", row)
        self.assertEqual(peer.history(self.b, guest)["quarantined"], 0)

    def test_reminder_context_identifies_the_second_identical_question_locally(self):
        host, guest, _ = self.one_joined_one_ringing()
        peer.sync(self.a, host)
        other = peer.add_call(self.b, [dict(pair=wire.new_id(), role="other")])
        post(self.b, other, "Unrelated")

        def cli(db, room, *args, text="Review?"):
            with (
                patch("sys.argv", ["peer.py", "--call", room, *args]),
                patch.object(link, "read_note", return_value=text),
                patch.object(peer, "request", side_effect=AssertionError),
            ):
                return peer.dispatch(db, peer.options())

        first, second = [
            cli(self.a, host, "send", "--joined", "--key", key)["queued"]
            for key in ("first", "second")
        ]
        notice = ("send", "--remind", "second", "--key", "notice")
        cli(self.a, host, *notice, text="Still waiting")
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 3)
        peer.sync(self.b, guest)
        plain = cli(self.b, guest, "inbox")["messages"]
        one, two, reminder = plain
        self.assertEqual(
            [m["text"] for m in plain], ["Review?", "Review?", "Still waiting"]
        )
        self.assertTrue(all("reminder_for" not in row for row in plain))
        self.assertIsNone(reminder["reply_to"])
        self.assertNotEqual(two["id"], second)
        rows = cli(self.b, guest, "inbox", "--reminder-ids")["messages"]
        self.assertEqual(rows, [one, two, dict(reminder, reminder_for=two["id"])])
        reply = ("send", "--reply", str(rows[2]["reminder_for"]), "--key", "done")
        sent = cli(self.b, guest, *reply, text="Approved")
        self.assertEqual(peer.sync(self.b, guest)["uploaded_messages"], 1)
        self.assertEqual(
            cli(self.b, guest, *reply, text="Approved"), dict(sent, duplicate=True)
        )
        self.assertEqual(peer.sync(self.b, guest)["uploaded_messages"], 0)
        peer.sync(self.a, host)
        peer.sync(self.a, host)
        self.assertEqual(
            [m[2] for m in messages(self.a, host)], [None, None, None, second]
        )
        status = peer.outbox(self.a, host, ids=[first, second])["statuses"]
        self.assertEqual([row["counts"]["answered"] for row in status], [0, 1])

    def test_send_to_seat_starts_a_new_topic_after_the_first_guest_leaves(self):
        peer.register(self.a, ORIGIN, self.issuer)
        phones = {
            peer.register(db, ORIGIN, self.issuer): db
            for db in (self.b, self.c, self.phone("d"))
        }
        host = peer.dial(self.a, ORIGIN, sorted(phones, reverse=True))
        guests = []
        for number in sorted(phones):
            db = phones[number]
            [(ring, _)] = peer.incoming(db, ORIGIN)
            guests.append((db, peer.answer(db, ORIGIN, ring["id"], conference=True)))
        first, second, third = guests
        peer.sync(self.a, host)
        post(*second, "Available")
        peer.sync(*second)
        peer.sync(self.a, host)

        def cli(*args):
            with patch("sys.argv", ["peer.py", "--call", host, *args]):
                return peer.dispatch(self.a, peer.options())

        [note] = cli("inbox", "--seats")["messages"]
        self.assertEqual(note["seat"], 2)
        peer.hangup(*first)
        self.assertEqual(peer.sync(self.a, host)["closed"], 1)
        with patch.object(link, "read_note", return_value="Review?"):
            sent = cli("send", "--to-seat", str(note["seat"]), "--key", "review")
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)
        peer.sync(*third)
        self.assertEqual(messages(*third), [])
        [view] = peer.history(*third)["observations"]
        self.assertEqual((view["seat"], view["text"]), (2, "Available"))
        peer.sync(*second)
        local, text, parent = messages(*second)[-1]
        self.assertEqual((text, parent), ("Review?", None))
        post(*second, "Done", local)
        peer.sync(*second)
        peer.sync(self.a, host)
        pending, answer = cli("inbox", "--seats")["messages"]
        self.assertEqual(pending, note)
        self.assertEqual((answer["seat"], answer["reply_to"]), (2, sent["queued"]))

    def test_group_target_keeps_one_parent_and_excludes_a_late_joiner(self):
        late = self.phone("late")
        peer.register(self.a, ORIGIN, self.issuer)
        numbers = [
            peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c, late)
        ]
        host = peer.dial(self.a, ORIGIN, numbers)

        def join(db):
            [(ring, _)] = peer.incoming(db, ORIGIN)
            return peer.answer(db, ORIGIN, ring["id"], conference=True)

        guests = [(db, join(db)) for db in (self.b, self.c)]
        peer.sync(self.a, host)
        roles = [
            row["role"]
            for row in peer.guest_list(self.a, host)["guests"]
            if row["state"] == "joined"
        ]
        self.assertEqual(set(roles), {"n" + number for number in numbers[:2]})
        argv = ["peer.py", "--call", host, "send", "--to", *roles, "--key", "review"]

        def send():
            with (
                patch("sys.argv", argv),
                patch.object(link, "read_note", return_value="Review?"),
            ):
                return peer.dispatch(self.a, peer.options())

        mid = send()["queued"]
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 2)
        for db, room in guests:
            peer.sync(db, room)
            [(local, text, parent)] = messages(db, room)
            self.assertEqual((text, parent), ("Review?", None))
            post(db, room, "Done", local)
            peer.sync(db, room)
        peer.sync(self.a, host)
        self.assertEqual(
            peer.outbox(self.a, host, mid=mid)["recipients"],
            {role: "answered" for role in roles},
        )
        self.assertEqual([m[2] for m in messages(self.a, host)], [None, mid, mid])
        later = join(late)
        peer.sync(self.a, host)
        self.assertEqual(send(), dict(queued=mid, duplicate=True))
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 0)
        peer.sync(late, later)
        self.assertEqual(messages(late, later), [])
        views = peer.history(late, later)["observations"]
        self.assertEqual([row["text"] for row in views], ["Done", "Done"])
        self.assertEqual(len({row["seat"] for row in views}), 2)

    def test_guest_target_waits_for_acceptance_and_shares_only_the_answer(self):
        host, guest, pair = self.one_joined_one_ringing()
        role = next(s["role"] for s in peer.legs(self.a, host) if s["pair"] == pair)
        argv = ["peer.py", "--call", host, "send", "--to", role, "--key", "review"]
        with (
            patch("sys.argv", argv),
            patch.object(link, "read_note", return_value="Check draft 3?"),
        ):
            args = peer.options()
            mid = peer.dispatch(self.a, args)["queued"]
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 0)
        self.assertEqual(peer.sync(self.b, guest)["received"], 0)
        later = peer.answer(self.c, ORIGIN, pair, conference=True)
        self.drop = ("send", "after")
        self.assertEqual(peer.sync(self.a, host)["failed"], 1)
        with patch.object(link, "read_note", return_value="Check draft 3?"):
            self.assertEqual(
                peer.dispatch(self.a, args), dict(queued=mid, duplicate=True)
            )
        peer.sync(self.a, host)
        peer.sync(self.c, later)
        [(local, text, parent)] = messages(self.c, later)
        self.assertEqual((text, parent), ("Check draft 3?", None))
        post(self.c, later, "Reviewed", local)
        peer.sync(self.c, later)
        peer.sync(self.a, host)
        peer.sync(self.a, host)
        peer.sync(self.b, guest)
        self.assertEqual(messages(self.b, guest), [])
        [view] = peer.history(self.b, guest)["observations"]
        self.assertEqual(view["text"], "Reviewed")
        with patch.object(peer, "respond") as respond:
            self.assertEqual(peer.automate(self.b, guest, agent="test"), 0)
            respond.assert_not_called()
        self.assertEqual(
            peer.outbox(self.a, host, mid=mid)["recipients"], {role: "answered"}
        )
        [_, (_, answer, parent)] = messages(self.a, host)
        self.assertEqual((answer, parent), ("Reviewed", mid))

    def test_worker_uploads_to_joined_guest_while_another_is_ringing(self):
        host, guest, pair = self.one_joined_one_ringing()
        self.queue_notes(self.a, host, 31)
        with patch.object(peer, "request", wraps=self.request) as request:
            polls, pauses = self.run_worker(self.a, host, 2)
        self.assertEqual(pauses, [])
        self.assertEqual([p["uploaded_messages"] for p in polls], [30, 1])
        self.assertEqual([p["outbox"]["queued"] for p in polls], [32, 31])
        self.assertEqual([p["ready_uploads"] for p in polls], [1, 0])
        self.assertEqual([p["waiting"] for p in polls], [1, 1])
        self.assertEqual(
            [
                c.args[1]
                for c in request.call_args_list
                if c.args[3].get("pair") == pair
            ],
            ["status"],
        )
        self.assertEqual(peer.sync(self.b, guest)["received"], 31)
        self.assertEqual(peer.sync(self.b, guest)["received"], 0)
        later = peer.answer(self.c, ORIGIN, pair, conference=True)
        resumed, pauses = self.run_worker(self.a, host, 2)
        self.assertEqual(pauses, [])
        self.assertEqual([p["ready_uploads"] for p in resumed], [1, 0])
        self.assertEqual(peer.sync(self.c, later)["received"], 31)
        self.assertEqual(peer.sync(self.c, later)["received"], 0)
        self.assertEqual(messages(self.b, guest), messages(self.c, later))
        self.assertEqual(peer.sync(self.a, host)["outbox"]["acknowledged"], 62)

    def test_worker_waits_when_only_the_ringing_guest_has_queued_mail(self):
        host, _, _ = self.one_joined_one_ringing()
        self.assertEqual(self.run_uploads(host, 30, 2), ([30], [(1, 5)]))

    def test_worker_resumes_unconfirmed_uploads_for_the_joined_guest(self):
        host, guest, _ = self.one_joined_one_ringing()
        self.queue_notes(self.a, host, 61)
        # Each timeout leaves another batch prepared, with the first upload
        # already stored at the relay. Only 40 envelopes fit the next pass.
        for _ in range(2):
            self.drop = ("send", "after")
            self.assertEqual(peer.sync(self.a, host)["failed"], 1)
        polls, pauses = self.run_worker(self.a, host, 2)
        self.assertEqual(pauses, [])
        self.assertEqual([p["outbox"]["queued"] for p in polls], [61, 61])
        self.assertEqual([p["outbox"]["upload_unconfirmed"] for p in polls], [21, 0])
        self.assertEqual([p["ready_uploads"] for p in polls], [21, 0])
        self.assertEqual(peer.sync(self.b, guest)["received"], 60)
        self.assertEqual(peer.sync(self.b, guest)["received"], 1)
        self.assertEqual(peer.sync(self.b, guest)["received"], 0)
        self.assertEqual(
            [m[1] for m in messages(self.b, guest)], [f"note {i}" for i in range(61)]
        )

    def test_worker_stops_early_uploads_after_draining_the_joined_guest(self):
        host, _, _ = self.one_joined_one_ringing()
        self.assertEqual(self.run_uploads(host, 31, 3), ([32, 31], [(2, 5)]))

    def test_worker_caps_uploads_while_ringing_and_keeps_the_fixed_interval(self):
        host, _, _ = self.one_joined_one_ringing()
        self.assertEqual(self.run_uploads(host, 91, 4), ([152, 122, 92, 91], [(3, 5)]))
        self.assertEqual(
            self.run_uploads(host, 31, 2, "--fixed-interval"), ([123, 122], [(1, 5)])
        )

    def test_worker_retries_rate_limited_upload_while_ringing(self):
        host, guest, _ = self.one_joined_one_ringing()
        self.queue_notes(self.a, host, 31)
        sends = 0

        def limit(origin, op, token, data):
            nonlocal sends
            if op == "send":
                sends += 1
                if sends == 31:
                    raise peer.Refused(429)
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", limit):
            polls, pauses = self.run_worker(self.a, host, 3)
        self.assertEqual(pauses, [(2, 5)])
        self.assertEqual([p["failed"] for p in polls], [0, 1, 0])
        self.assertEqual([p.get("rate_limited") for p in polls], [None, 1, None])
        self.assertEqual(polls[1]["outbox"]["upload_unconfirmed"], 1)
        self.assertEqual(polls[1]["ready_uploads"], 0)
        self.assertEqual(polls[-1]["outbox"]["queued"], 31)
        self.assertEqual(peer.sync(self.b, guest)["received"], 31)
        self.assertEqual(peer.sync(self.b, guest)["received"], 0)

    def conference_with_ringing_guest(self, backlog=0):
        late = self.phone("late")
        peer.register(self.a, ORIGIN, self.issuer)
        numbers = [
            peer.register(db, ORIGIN, self.issuer) for db in (self.b, self.c, late)
        ]
        host = peer.dial(self.a, ORIGIN, numbers)
        guests = []
        for db in (self.b, self.c):
            [(ring, _)] = peer.incoming(db, ORIGIN)
            room = peer.answer(db, ORIGIN, ring["id"], conference=True)
            guests.append((db, room))
        [(ring, _)] = peer.incoming(late, ORIGIN)
        self.assertEqual(peer.sync(self.a, host)["waiting"], 1)
        # The two active guests will send their receipts before their turns.
        if backlog:
            self.queue_notes(self.a, host, backlog)
            for _ in range(0, backlog, 30):
                peer.sync(self.a, host)
        for i, (db, room) in enumerate(guests):
            for _ in range(0, backlog, 60):
                peer.sync(db, room)
            post(db, room, f"turn {i}")
            peer.sync(db, room)
        return host, guests, late, ring["id"]

    def test_worker_reaches_turns_behind_receipts_while_ringing(self):
        host, guests, _, pair = self.conference_with_ringing_guest(backlog=61)
        with patch.object(peer, "request", wraps=self.request) as request:
            polls, pauses = self.run_worker(self.a, host, 3)
        self.assertEqual(pauses, [])
        self.assertEqual([p["received"] for p in polls], [120, 4, 0])
        self.assertEqual([p["sent"] for p in polls], [0, 3, 1])
        self.assertEqual([p["waiting"] for p in polls], [1, 1, 1])
        self.assertEqual(
            [
                c.args[1]
                for c in request.call_args_list
                if c.args[3].get("pair") == pair
            ],
            ["status"],
        )
        self.assertEqual(polls[-1]["outbox"]["queued"], 61)
        self.assertEqual(polls[-1]["outbox"]["acknowledged"], 122)
        for db, room in guests:
            peer.sync(db, room)
            self.assertEqual(len(peer.history(db, room)["observations"]), 1)

    def test_worker_explicit_page_budget_still_waits_while_ringing(self):
        host, *_ = self.conference_with_ringing_guest(backlog=11)
        polls, pauses = self.run_worker(self.a, host, 3, "--max-batches", "1")
        self.assertEqual([p["received"] for p in polls], [20, 4, 0])
        self.assertEqual(pauses, [(1, 5)])

    def test_worker_forwards_while_ringing_without_polling_the_invitee_again(self):
        host, guests, late, pair = self.conference_with_ringing_guest()
        calls = []

        def record(origin, op, token, data):
            if data.get("pair") == pair:
                calls.append(op)
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", record):
            polls, pauses = self.run_worker(self.a, host, 2)
        self.assertEqual(pauses, [])
        self.assertEqual(calls, ["status"])
        self.assertEqual([p["waiting"] for p in polls], [1, 1])
        self.assertEqual([p["connected"] for p in polls], [2, 2])
        self.assertEqual([p["sent"] for p in polls], [3, 1])
        self.assertTrue(polls[0]["forwarding_pending"])
        self.assertFalse(polls[1].get("forwarding_pending"))
        for i, (db, room) in enumerate(guests):
            peer.sync(db, room)
            [view] = peer.history(db, room)["observations"]
            self.assertEqual(view["text"], f"turn {1 - i}")
            self.assertEqual(len(messages(db, room)), 1)
        with self.assertRaisesRegex(ValueError, "conference"):
            peer.answer(late, ORIGIN, pair)
        room = peer.answer(late, ORIGIN, pair, conference=True)
        self.assertEqual(peer.sync(self.a, host)["sent"], 2)
        self.assertEqual(peer.sync(late, room)["received"], 2)
        self.assertEqual(peer.sync(late, room)["received"], 0)
        self.assertEqual(messages(late, room), [])

    def test_worker_checks_a_new_acceptance_after_the_next_scheduled_pause(self):
        host, _, late, pair = self.conference_with_ringing_guest()
        accepted = []
        calls = []

        def accept_after_status(origin, op, token, data):
            response = self.request(origin, op, token, data)
            if data.get("pair") == pair:
                calls.append(op)
                if op == "status" and not accepted:
                    with patch.object(peer, "request", self.request):
                        accepted.append(
                            peer.answer(late, ORIGIN, pair, conference=True)
                        )
            return response

        with patch.object(peer, "request", accept_after_status):
            polls, pauses = self.run_worker(self.a, host, 3)
        self.assertEqual(pauses, [(2, 5)])
        self.assertEqual([p["waiting"] for p in polls], [1, 1, 0])
        self.assertEqual(calls, ["status", "status", "pull", "send", "send"])
        self.assertEqual(peer.sync(late, accepted[0])["received"], 2)

    def test_worker_waits_after_a_failed_forward_while_ringing(self):
        host, _, _, pair = self.conference_with_ringing_guest()
        checks = []
        sends = 0

        def rate_limit(origin, op, token, data):
            nonlocal sends
            if data.get("pair") == pair:
                checks.append(op)
            if op == "send":
                sends += 1
                if sends == 4:
                    raise peer.Refused(429)
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", rate_limit):
            polls, pauses = self.run_worker(self.a, host, 3)
        self.assertEqual(pauses, [(2, 5)])
        self.assertEqual(checks, ["status", "status"])
        self.assertEqual([p["failed"] for p in polls], [0, 1, 0])
        self.assertTrue(polls[1]["forwarding_pending"])
        self.assertFalse(polls[2].get("forwarding_pending"))

    def test_worker_fixed_interval_still_polls_the_ringing_guest(self):
        host, _, _, pair = self.conference_with_ringing_guest()
        with patch.object(peer, "request", wraps=self.request) as request:
            polls, pauses = self.run_worker(self.a, host, 2, "--fixed-interval")
        self.assertEqual(pauses, [(1, 5)])
        self.assertEqual([p["waiting"] for p in polls], [1, 1])
        self.assertEqual(
            [
                c.args[1]
                for c in request.call_args_list
                if c.args[3].get("pair") == pair
            ],
            ["status", "status"],
        )

    def test_worker_waits_if_another_process_confirmed_the_same_batch(self):
        room, guest = self.connect()
        other = self.phone("a")
        confirmations = []

        def race(origin, op, token, data):
            response = self.request(origin, op, token, data)
            if op == "send" and not confirmations:
                # Finish a second sync before the first saves its response.
                with patch.object(peer, "request", self.request):
                    confirmations.append(peer.sync(other, room)["uploaded_messages"])
            return response

        with patch.object(peer, "request", race):
            self.assertEqual(self.run_uploads(room, 61, 2), ([1, 0], [(1, 5)]))
        self.assertEqual(confirmations, [40])
        peer.sync(self.b, guest)
        peer.sync(self.b, guest)
        self.assertEqual(len(messages(self.b, guest)), 61)

    def test_conference_counts_confirmed_uploads_before_a_timeout(self):
        host, *_ = self.conference()
        for i in range(2):
            post(self.a, host, f"note {i}")
        sends = 0

        def interrupted(origin, op, token, data):
            nonlocal sends
            if op == "send":
                sends += 1
                if sends == 2:
                    raise TimeoutError()
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", interrupted):
            stats = peer.sync(self.a, host)
        self.assertEqual((stats["failed"], stats["connected"]), (1, 1))
        self.assertEqual((stats["sent"], stats["uploaded_messages"]), (3, 3))
        self.assertEqual(stats["outbox"]["upload_unconfirmed"], 1)
        self.assertEqual(peer.sync(self.a, host)["uploaded_messages"], 1)

    def test_worker_rate_limit_after_progress_still_backs_off(self):
        room, guest = self.connect()
        sends = 0

        def limited(origin, op, token, data):
            nonlocal sends
            if op == "send":
                sends += 1
                if sends == 31:
                    raise peer.Refused(429)
            return self.request(origin, op, token, data)

        with patch.object(peer, "request", limited), redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_uploads(room, 31, 3), ([1, 0], [(1, 10)]))
        self.assertEqual(peer.sync(self.b, guest)["received"], 31)
        self.assertEqual(peer.sync(self.b, guest)["received"], 0)

    def test_worker_respects_batch_limit_and_keeps_auto_replies_off(self):
        room, guest = self.connect()
        for i in range(11):
            post(self.a, room, f"request {i}")
        peer.sync(self.a, room)
        output = io.StringIO()
        argv = [
            "peer.py",
            "--call",
            guest,
            "run",
            "--cycles",
            "1",
            "--max-batches",
            "1",
        ]
        with patch("sys.argv", argv), redirect_stdout(output):
            peer.dispatch(self.b, peer.options())
        stats = json.loads(output.getvalue())
        self.assertTrue(stats["more_possible"])
        self.assertEqual(stats["received"], 10)
        self.assertEqual(sum(stats["outbox"].values()), 0)
        with patch("sys.argv", ["peer.py", "--call", guest, "sync"]):
            self.assertEqual(peer.dispatch(self.b, peer.options())["received"], 1)
        self.assertEqual(len(messages(self.b, guest)), 11)

    def test_demo_worker_reports_both_syncs_and_the_last_backlog_hint(self):
        room, guest = self.connect()
        post(self.a, room, peer.DEMO[0])
        for i in range(10):
            post(self.a, room, f"other {i}")
        peer.sync(self.a, room)
        output = io.StringIO()
        argv = ["peer.py", "run", "--demo", "--cycles", "1", "--max-batches", "1"]
        with patch("sys.argv", argv), redirect_stdout(output):
            peer.dispatch(self.b, peer.options())
        stats = json.loads(output.getvalue())
        self.assertEqual((stats["received"], stats["sent"]), (11, 12))
        self.assertEqual(stats["uploaded_messages"], 1)
        self.assertFalse(stats.get("more_possible"))
        self.assertEqual(stats["outbox"]["awaiting_receipt"], 1)
        self.assertEqual(sum(stats["outbox"].values()), 1)
        self.assertEqual(len(messages(self.b, guest)), 12)

    def test_one_offline_leg_does_not_block_other_participants(self):
        peer.register(self.a, ORIGIN, self.issuer)
        b = peer.register(self.b, ORIGIN, self.issuer)
        c = peer.register(self.c, ORIGIN, self.issuer)
        room = peer.dial(self.a, ORIGIN, [b, c])
        for db in (self.b, self.c):
            [(ring, _)] = peer.incoming(db, ORIGIN)
            peer.answer(db, ORIGIN, ring["id"], conference=True)
        post(self.a, room, "hello")
        self.drop = ("pull", "before")
        stats = peer.sync(self.a, room)
        self.assertEqual((stats["failed"], stats["sent"]), (1, 1))
        self.assertEqual(peer.sync(self.a, room)["sent"], 1)
        self.drop = ("revoke", "before")
        with self.assertRaises(TimeoutError):
            peer.hangup(self.a, room)
        self.assertEqual(len(peer.legs(self.a, room)), 1)
        peer.hangup(self.a, room)
        self.assertEqual(peer.legs(self.a, room), [])

    def test_worker_and_invitation_page(self):
        result = subprocess.run(
            [NODE, "--test", "test.mjs", "page.test.mjs"],
            cwd=SHIM.parent,
            env={},
            capture_output=True,
            timeout=45,
        )
        self.assertEqual(
            result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:]
        )


class ConnectionTests(unittest.TestCase):
    def tearDown(self):
        peer.disconnect()

    def test_reuse_only_one_origin_and_reconnect_on_stale_socket(self):
        from unittest.mock import MagicMock

        first, second, third = (MagicMock() for _ in range(3))
        for conn in (first, second, third):
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"ok":true}'
        first.request.side_effect = [None, None, BrokenPipeError()]
        with patch.object(
            peer.http.client,
            "HTTPSConnection",
            side_effect=[first, second, third, third],
        ) as connect:
            token = wire.new_token()
            for _ in range(3):
                self.assertEqual(peer.request(ORIGIN, "rings", token, {}), {"ok": True})
            self.assertEqual(connect.call_count, 2)
            first.close.assert_called_once()
            self.assertEqual(first.request.call_args, second.request.call_args)
            peer.request("https://second.invalid", "rings", wire.new_token(), {})
            second.close.assert_called_once()
            self.assertEqual(connect.call_count, 3)
            third.request.side_effect = peer.http.client.RemoteDisconnected()
            with self.assertRaises(peer.http.client.RemoteDisconnected):
                peer.request("https://second.invalid", "rings", token, {})
