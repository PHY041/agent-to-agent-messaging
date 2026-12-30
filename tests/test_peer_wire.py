"""Two offline endpoints and an untrusted mailbox. No network or home state."""

from base64 import urlsafe_b64encode
from hashlib import sha256
from importlib.util import find_spec
import json
import unittest

if find_spec("cryptography") is None:
    raise unittest.SkipTest("Optional cryptography dependency missing")

import peer_wire as wire


ORIGIN = "https://relay.example:4443"


def changed(value):
    return ("a" if value[0] != "a" else "b") + value[1:]


def noncanonical(value):
    # A redundant low bit in the final character of a 16- or 32-byte field.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    return value[:-1] + alphabet[alphabet.index(value[-1]) + 1]


class PeerWireTests(unittest.TestCase):
    def setUp(self):
        self.pending, self.url, self.create = wire.make_invite(ORIGIN)
        self.guest, self.claim, self.accept = wire.accept_invite(self.url)
        self.status = dict(
            active=True,
            guest_key=self.accept["guest_key"],
            proof=self.accept["proof"],
            expires=2000000000,
            invite_expires=1999999999,
        )
        self.owner = wire.finish_pair(self.pending, self.status)
        self.mid = wire.new_id()

    def test_invite_and_relay_fields(self):
        path, fragment = self.url.split("#")
        self.assertEqual(path, ORIGIN + "/join")
        version, pair, key, secret = fragment.split(".")
        self.assertEqual(
            (version, pair, key, secret),
            (
                "pair1",
                self.pending["pair"],
                self.pending["owner_key"],
                self.pending["secret"],
            ),
        )
        self.assertEqual(
            self.create,
            dict(
                pair=pair,
                owner_hash=wire.digest(self.owner["token"]),
                claim_hash=wire.digest(self.claim),
            ),
        )
        self.assertEqual(
            self.accept,
            dict(
                pair=pair,
                guest_hash=wire.digest(self.guest["token"]),
                guest_key=self.guest["guest_key"],
                proof=self.guest["proof"],
            ),
        )
        self.assertRegex(pair, r"^[a-zA-Z0-9_-]{22}$")
        self.assertRegex(self.create["owner_hash"], r"^[0-9a-f]{64}$")
        relay = json.dumps([path, self.create, self.accept, self.status])
        values = {
            secret,
            self.claim,
            self.pending["private"],
            self.owner["token"],
            self.guest["token"],
            self.owner["tx"],
            self.owner["rx"],
        }
        self.assertEqual(len(values), 7)
        for value in values:
            self.assertRegex(value, r"^[a-zA-Z0-9_-]{43}$")
            self.assertNotIn(value, relay)

    def test_retries_and_pinning(self):
        pending = dict(self.status, active=False, guest_key=None, proof=None)
        self.assertEqual(wire.finish_pair(self.pending, pending), self.pending)
        self.assertFalse(self.pending["ready"])
        for state in (self.guest, self.owner):
            self.assertTrue(state["ready"])
            self.assertNotIn("private", state)
            self.assertNotIn("secret", state)
            self.assertEqual(
                wire.finish_pair(json.loads(json.dumps(state)), self.status), state
            )
            with self.assertRaises(ValueError):
                wire.finish_pair(state, pending)
            other, _, _ = wire.accept_invite(self.url)
            with self.assertRaises(ValueError):
                wire.finish_pair(
                    state,
                    dict(
                        self.status, guest_key=other["guest_key"], proof=other["proof"]
                    ),
                )
        self.assertEqual(self.owner["tx"], self.guest["rx"])
        self.assertEqual(self.owner["rx"], self.guest["tx"])

    def test_reject_untrusted_status_and_proof(self):
        for delta in (
            dict(active=False),
            dict(active=1),
            dict(expires=0),
            dict(extra=True),
            dict(guest_key=changed(self.status["guest_key"])),
            dict(proof=changed(self.status["proof"])),
            dict(proof=None),
            dict(proof=noncanonical(self.status["proof"])),
        ):
            for state in (self.pending, self.owner, self.guest):
                with self.assertRaisesRegex(ValueError, "^Invalid peer data$"):
                    wire.finish_pair(state, dict(self.status, **delta))
        for delta in (
            dict(secret=None),
            dict(secret=wire.new_token()),
            dict(pair=wire.new_id()),
            dict(origin="https://elsewhere.example"),
            dict(private=wire.new_token()),
        ):
            with self.assertRaises(ValueError):
                wire.finish_pair(dict(self.pending, **delta), self.status)

    def test_origins(self):
        for origin in ("https://relay.example", "http://127.0.0.1:31415"):
            _, url, _ = wire.make_invite(origin)
            self.assertEqual(wire.accept_invite(url)[0]["origin"], origin)
        for origin in (
            "https://relay/",
            "https://relay?x",
            "https://relay#x",
            "https://relay:0",
            "https://relay:65536",
            "https://user@relay",
            "https://.relay",
            "https://relay\n",
            "http://localhost:80",
            "http://127.0.0.1",
            "http://127.0.0.1.example:443",
            "http://relay.example:443",
        ):
            with self.assertRaises(ValueError):
                wire.make_invite(origin)
            with self.assertRaises(ValueError):
                wire.accept_invite(self.url.replace(ORIGIN, origin))

    def test_invite_validation(self):
        key = self.pending["owner_key"]
        for value in (
            self.url + "=",
            self.url + ".extra",
            self.url.rsplit(".", 1)[0],
            self.url.replace("pair1", "pair2"),
            noncanonical(self.url),
            self.url.replace(key, "A" * 43),
            self.url.replace(key, urlsafe_b64encode(b"\xff" * 32).decode().strip("=")),
        ):
            with self.assertRaisesRegex(ValueError, "^Invalid peer data$"):
                wire.accept_invite(value)

    def test_bidirectional_json_and_tampering(self):
        payload = dict(text="完成了 🎈", history=[{"id": self.mid, "replied": False}])
        for sender, receiver in ((self.owner, self.guest), (self.guest, self.owner)):
            box = wire.seal(sender, self.mid, payload)
            self.assertEqual(wire.unseal(receiver, self.mid, box), payload)
            self.assertNotEqual(box, wire.seal(sender, self.mid, payload))
            for target in (
                sender,
                self.pending,
                dict(receiver, pair=wire.new_id()),
                dict(receiver, origin="https://relay2.example"),
                dict(receiver, side=sender["side"]),
            ):
                with self.assertRaises(ValueError):
                    wire.unseal(target, self.mid, box)
            for mid in (noncanonical(self.mid), self.mid + "=", wire.new_id()):
                with self.assertRaises(ValueError):
                    wire.unseal(receiver, mid, box)
            for bad in (
                box + "=",
                box[:-1],
                changed(box),
                box[:-6] + changed(box[-6:]),
                "A" * 20001,
            ):
                with self.assertRaisesRegex(ValueError, "^Invalid peer data$"):
                    wire.unseal(receiver, self.mid, bad)

    def test_limits_and_invalid_payload(self):
        payload = {"x": "a" * (14972 - len('{"x":""}'))}
        box = wire.seal(self.owner, self.mid, payload)
        self.assertEqual(len(box), 20000)
        self.assertEqual(wire.unseal(self.guest, self.mid, box), payload)
        for data in (
            [],
            {"x": payload["x"] + "a"},
            {"n": float("nan")},
            {"x": b"raw"},
            {1: "a"},
            {"x": (1,)},
        ):
            with self.assertRaises(ValueError):
                wire.seal(self.owner, self.mid, data)
        with self.assertRaises(ValueError):
            wire.seal(self.pending, self.mid, {})


class ContactTests(unittest.TestCase):
    def setUp(self):
        self.a = wire.make_line(ORIGIN)
        self.b = wire.make_line(ORIGIN)
        self.pending, self.url, _ = wire.make_invite(ORIGIN)
        self.ring = dict(
            pair=self.pending["pair"],
            number=self.a["number"],
            key=self.a["key"],
            box=wire.wrap_call(self.a, self.b["number"], self.b["key"], self.url),
        )

    def test_contact_number_and_direct_call(self):
        for line in (self.a, self.b):
            self.assertEqual(set(line), {"origin", "number", "private", "key", "token"})
            self.assertRegex(line["number"], r"^[0-9]{24}$")
            value = int.from_bytes(sha256(line["key"].encode("ascii")).digest(), "big")
            self.assertEqual(line["number"], f"{value:078d}"[:24])
            self.assertEqual(wire.number_for(line["key"]), line["number"])
        self.assertEqual(wire.open_call(self.b, self.ring), (self.url, False))
        for value in (
            self.url,
            self.pending["secret"],
            self.a["private"],
            self.b["token"],
        ):
            self.assertNotIn(value, json.dumps(self.ring))

    def test_conference_and_pair_handshake(self):
        box = wire.wrap_call(
            self.a, self.b["number"], self.b["key"], self.url, conference=True
        )
        url, conference = wire.open_call(self.b, dict(self.ring, box=box))
        self.assertIs(conference, True)
        guest, _, body = wire.accept_invite(url)
        owner = wire.finish_pair(
            self.pending,
            dict(
                active=True,
                guest_key=body["guest_key"],
                proof=body["proof"],
                invite_expires=100,
                expires=200,
            ),
        )
        self.assertEqual(owner["rx"], guest["tx"])

    def test_ring_rejects_substitution_reflection_and_retargeting(self):
        c = wire.make_line(ORIGIN)
        for delta in (
            dict(number=c["number"]),
            dict(key=c["key"]),
            dict(number=c["number"], key=c["key"]),
            dict(pair=wire.new_id()),
            dict(box=changed(self.ring["box"])),
            dict(conference=True),
        ):
            with self.assertRaises(ValueError):
                wire.open_call(self.b, dict(self.ring, **delta))
        for receiver in (
            self.a,
            c,
            dict(self.b, origin="https://elsewhere.example"),
            dict(self.b, private=c["private"]),
            dict(self.b, number=c["number"]),
        ):
            with self.assertRaises(ValueError):
                wire.open_call(receiver, self.ring)
        reflected = dict(self.ring, key=self.b["key"], number=self.b["number"])
        with self.assertRaises(ValueError):
            wire.open_call(self.a, reflected)

    def test_reject_invalid_calls_before_submission(self):
        number, key = self.b["number"], self.b["key"]
        for args in (
            (self.a, self.a["number"], self.a["key"], self.url),
            (self.a, self.a["number"], key, self.url),
            (self.a, number, key, self.url, 1),
            (self.a, number, key, self.url.replace(ORIGIN, "https://other.example")),
            (self.a, number, key, self.url[:-1]),
            (dict(self.a, private=self.b["private"]), number, key, self.url),
        ):
            with self.assertRaisesRegex(ValueError, "^Invalid peer data$"):
                wire.wrap_call(*args)
