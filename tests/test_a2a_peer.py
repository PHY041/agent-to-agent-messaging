"""Exercise the SDK against a synthetic transport. No listening sockets."""

from importlib.util import find_spec
import json
import unittest
from uuid import UUID

if find_spec("a2a") is None:
    raise unittest.SkipTest("Install the optional A2A SDK to check the peer client")

import httpx
from a2a import types as t

from a2a_peer import peer_client, send
from a2a_wire import to_request


BASE = "http://127.0.0.1:50123"
CARD = BASE + "/.well-known/agent-card.json"
RPC = BASE + "/rpc"
TOKEN = "synthetic-token"


class PeerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.req = to_request(
            dict(id=1, source="writer", to=["reader"], text="Ready?"),
            peer="reader",
            scope=UUID(int=1),
        )
        self.interface = dict(url=RPC, protocolBinding="JSONRPC", protocolVersion="1.0")
        self.card = dict(
            name="Example",
            version="1",
            description="Synthetic card",
            supportedInterfaces=[self.interface],
            defaultInputModes=["text/plain"],
            defaultOutputModes=["text/plain"],
            skills=[
                dict(id="answer", name="Respond", description="Text", tags=["text"])
            ],
        )
        self.reply = dict(
            messageId="answer",
            role="ROLE_AGENT",
            contextId=self.req.message.context_id,
            parts=[dict(text="收到")],
        )
        self.calls = []
        self.override = {}

    def respond(self, request):
        self.calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=self.card)
        result = dict(
            jsonrpc="2.0",
            id=json.loads(request.content)["id"],
            result={"message": self.reply},
        )
        return httpx.Response(200, json={**result, **self.override})

    def peer(self, handler=None):
        transport = httpx.MockTransport(handler or self.respond)
        return peer_client(50123, TOKEN, transport=transport)

    async def test_public_card_and_authenticated_send(self):
        async with self.peer() as (card, client):
            self.assertEqual(card.skills[0].id, "answer")
            answer = await send(client, self.req)
        self.assertIsInstance(answer, t.Message)
        self.assertEqual(answer.parts[0].text, "收到")
        get, post = self.calls
        self.assertEqual((get.method, str(get.url)), ("GET", CARD))
        self.assertNotIn("authorization", get.headers)
        self.assertEqual((post.method, str(post.url)), ("POST", RPC))
        self.assertEqual(post.headers["authorization"], "Bearer " + TOKEN)
        self.assertEqual(post.headers["A2A-Version"], "1.0")
        self.assertEqual(json.loads(post.content)["method"], "SendMessage")
        self.assertNotIn(TOKEN.encode(), post.content)

    async def test_other_rpc_methods_are_not_authorized(self):
        async with self.peer() as (_, client):
            with self.assertRaises(ValueError):
                await client.get_task(t.GetTaskRequest(id="unrelated"))
        self.assertEqual([call.method for call in self.calls], ["GET"])

    async def test_reject_invalid_card_before_any_post(self):
        original = self.card
        for changes in (
            dict(url="http://127.0.0.1:50124/rpc"),
            dict(url="https://example.invalid/rpc"),
            dict(url=RPC + "?next=elsewhere"),
            dict(tenant="other"),
            dict(protocolVersion="0.3"),
            dict(protocolBinding="HTTP+JSON"),
        ):
            with self.subTest(changes=changes):
                self.card = dict(
                    original, supportedInterfaces=[{**self.interface, **changes}]
                )
                await self.reject_card()
        for changes in (
            dict(supportedInterfaces=[self.interface, self.interface]),
            dict(skills=[]),
            dict(skills=original["skills"] * 2),
            dict(skills=[dict(id=" ", name="Empty")]),
            dict(skills=[dict(id="x", name="Other", inputModes=["image/png"])]),
            dict(defaultInputModes=["image/png"]),
            dict(defaultOutputModes=[]),
        ):
            with self.subTest(changes=changes):
                self.card = {**original, **changes}
                await self.reject_card()
        self.assertTrue(all(call.method == "GET" for call in self.calls))

    async def reject_card(self):
        with self.assertRaises(ValueError):
            async with self.peer():
                self.fail("Accepted an unexpected card")

    async def test_redirects_not_followed(self):
        for method in ("GET", "POST"):

            def redirect(request):
                if request.method == method:
                    self.calls.append(request)
                    return httpx.Response(
                        307, headers={"location": "https://example.invalid/"}
                    )
                return self.respond(request)

            self.calls.clear()
            with self.subTest(method=method), self.assertRaises(ValueError):
                async with self.peer(redirect) as (_, client):
                    await send(client, self.req)
            expected = [CARD] if method == "GET" else [CARD, RPC]
            self.assertEqual([str(c.url) for c in self.calls], expected)

    async def test_reject_mismatched_envelopes_and_task_results(self):
        async with self.peer() as (_, client):
            for override in (
                dict(jsonrpc="1.0"),
                dict(id="unrelated"),
                dict(id=None),
                dict(error={"code": -1}),
                dict(result={"task": {"id": "pending"}}),
            ):
                self.override = override
                with self.subTest(override=override), self.assertRaises(ValueError):
                    await send(client, self.req)

    async def test_require_one_text_reply_in_context(self):
        original = self.reply
        async with self.peer() as (_, client):
            for changes in (
                dict(role="ROLE_USER"),
                dict(messageId=""),
                dict(contextId="other"),
                dict(taskId="task"),
                dict(parts=[dict(text="a"), dict(text="b")]),
                dict(parts=[dict(url="https://example.invalid/")]),
                dict(parts=[dict(text=" ")]),
            ):
                self.reply = {**original, **changes}
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    await send(client, self.req)

    async def test_invalid_parameters_fail_before_discovery(self):
        transport = httpx.MockTransport(self.respond)
        for port, token in ((True, TOKEN), (0, TOKEN), (65536, TOKEN), (1, "x\ny")):
            with self.subTest(port=port), self.assertRaises(ValueError):
                async with peer_client(port, token, transport=transport):
                    self.fail("Accepted invalid parameters")
        self.assertEqual(self.calls, [])
