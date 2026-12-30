"""Retry offline peer sends from a new CLI process after losing stdout."""

from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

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

    def cli(self, *args, text="draft two", reject=False, lose=False, profile=None):
        result = subprocess.run(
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
        if reject:
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn(text, result.stderr)
            return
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
        for op in ("lookup", "replies"):
            self.cli(*self.call, op, "--key", "missing", profile=missing, reject=True)
            self.assertFalse(missing.exists())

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
