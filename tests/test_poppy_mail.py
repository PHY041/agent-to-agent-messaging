"""Exercise the adapter through normal CLI processes. No ports or optional SDKs."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from poppy_mail import PoppyMailbox


def request(rid, text="A test question", **fields):
    return {"id": rid, "message": dict(author={"type": "agent"}, text=text, **fields)}


class MailTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "exchange.db"
        self.box = PoppyMailbox(self.db, "visitor", "desk")
        self.dispatch = self.box.dispatch

    def start(self, rid="A"):
        status, response = self.dispatch("create", None, request(rid))
        self.assertEqual(status, 201)
        self.assertEqual(set(response), {"conversation_id"})
        cid = response["conversation_id"]
        return cid, self.box.threads[cid].room

    def inbox(self, room):
        return self.box.local("inbox", room, "--as", "desk")["messages"]

    def reply(self, room, mid, text):
        return self.box.local(
            "reply", room, str(mid), "--as", "desk", "--key", f"reply-{mid}", body=text
        )

    def read(self, cid, cursor=None):
        status, data = self.dispatch("events", cid, None, cursor)
        self.assertEqual(status, 200)
        return data

    def test_retry_and_exact_local_reply(self):
        cid, room = self.start()
        receipt = self.read(cid)
        self.assertTrue(receipt["working"])
        self.assertEqual(
            receipt["events"][0]["message"],
            dict(request("A")["message"], id="A", role="user"),
        )
        self.assertEqual(
            self.dispatch("create", None, request("A"), wait=True), (201, receipt)
        )
        self.assertEqual(
            self.dispatch("create", None, request("A", "Changed")),
            (409, {"error": "request_id_conflict"}),
        )
        self.assertEqual(self.dispatch("messages", cid, request("A"))[0], 409)
        [incoming] = self.inbox(room)
        self.assertEqual(incoming["source"], "visitor")
        self.assertEqual(incoming["to"], ["desk"])
        self.box.local(
            "send",
            room,
            "--from",
            "desk",
            "--to",
            "visitor",
            "--key",
            "extra",
            body="Local only",
        )
        self.assertEqual(self.read(cid), receipt)
        self.reply(room, incoming["id"], "A reply")
        self.assertTrue(self.reply(room, incoming["id"], "A reply")["duplicate"])
        answer = self.read(cid, receipt["cursor"])
        self.assertFalse(answer["working"])
        [event] = answer["events"]
        self.assertEqual(event["message"]["as_of_request"], "A")
        self.assertEqual(event["message"]["text"], "A reply")
        self.assertEqual(self.read(cid, receipt["cursor"]), answer)
        self.assertEqual(self.read(cid, answer["cursor"])["events"], [])
        answer["events"].clear()
        self.assertEqual(len(self.read(cid)["events"]), 2)

    def test_multiple_conversations_and_untrusted_cursor(self):
        first, one = self.start()
        second, two = self.start("B")
        self.assertNotEqual(one, two)
        cursor = self.read(first)["cursor"]
        self.assertEqual(
            self.dispatch("messages", second, request("C"), cursor),
            (400, {"error": "invalid_cursor"}),
        )
        self.assertEqual(self.dispatch("events", "missing", None)[0], 404)
        self.assertEqual(len(self.inbox(two)), 1)
        body = request(
            "C", as_of_cursor=cursor, id="wrong", role="company", to="someone"
        )
        status, result = self.dispatch("messages", first, body, cursor, True)
        self.assertEqual(status, 202)
        self.assertEqual(
            result["events"][0]["message"],
            dict(request("C", as_of_cursor=cursor)["message"], id="C", role="user"),
        )
        a, c = self.inbox(one)
        self.assertIsNone(c["reply_to"])
        self.reply(one, c["id"], "second first")
        state = self.read(first)
        self.assertTrue(state["working"])
        self.assertNotIn("as_of_request", state["events"][-1]["message"])
        self.reply(one, a["id"], "done")
        self.assertFalse(self.read(first)["working"])
        self.assertTrue(self.read(second)["working"])

    def test_close_and_late_reply(self):
        cid, room = self.start()
        receipt = self.read(cid)
        for rid in ("done", "done", "again"):
            self.assertEqual(
                self.dispatch("close", cid, {"id": rid}),
                (202, {"conversation_id": cid}),
            )
        self.assertEqual(
            self.dispatch("messages", cid, request("new")),
            (409, {"error": "conversation_closed"}),
        )
        self.assertEqual(
            self.dispatch("create", None, request("A")), (201, {"conversation_id": cid})
        )
        self.reply(room, self.inbox(room)[0]["id"], "late")
        final = self.read(cid, receipt["cursor"])
        self.assertTrue(final["closed"])
        self.assertFalse(final["working"])
        self.assertEqual([e["type"] for e in final["events"]], ["state"])

    def test_rejected_messages_have_no_side_effect(self):
        for body in (
            None,
            {},
            request(""),
            request("a/b"),
            request("a" * 257),
            request("ok", "x\ny"),
            request("ok", " "),
            request("ok", "x" * 2001),
            request("ok", data={}),
            {"id": "a", "message": {"text": "x", "author": {"type": "human"}}},
            dict(request("ok"), parent_conversation_id="x"),
        ):
            self.assertEqual(
                self.dispatch("create", None, body), (400, {"error": "invalid_request"})
            )
        self.assertFalse(self.db.exists())

    def test_simultaneous_retry(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(
                pool.map(
                    lambda _: self.dispatch("create", None, request("x" * 256)),
                    range(3),
                )
            )
        self.assertEqual(results, [results[0]] * 3)
        [thread] = self.box.threads.values()
        self.assertEqual(len(self.inbox(thread.room)), 1)
