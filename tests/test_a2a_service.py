"""An in-memory HTTP exchange with the real A2A SDK. No listeners or agents."""

from contextlib import AsyncExitStack
from importlib.util import find_spec
import json
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

if any(
    find_spec(package) is None
    for package in ("a2a", "starlette", "sse_starlette", "httpx")
):
    raise unittest.SkipTest("Install the optional A2A HTTP server dependencies")

from a2a import types as sdk
from google.protobuf.json_format import MessageToDict, ParseDict
import httpx

from a2a_service import service
from a2a_wire import to_request


URL = "http://127.0.0.1:12345"
TOKEN = "demo-bearer-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "A2A-Version": "1.0"}


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.request = to_request(
            dict(id=8, source="lead", to=["reader"], text="请确认收到。"),
            peer="reader",
            scope=uuid4(),
        )
        self.answer = sdk.Message(
            context_id=self.request.message.context_id,
            message_id=str(uuid4()),
            role=sdk.Role.ROLE_AGENT,
            parts=[sdk.Part(text="收到。")],
        )
        self.respond = AsyncMock(return_value=self.answer)
        stack = AsyncExitStack()
        self.addAsyncCleanup(stack.aclose)
        app = await stack.enter_async_context(
            service(12345, TOKEN, "Reader", "receipt", "Confirm delivery", self.respond)
        )
        self.http = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=URL, trust_env=False
            )
        )

    def frame(self):
        return dict(
            jsonrpc="2.0",
            method="SendMessage",
            id="test-1",
            params=MessageToDict(self.request),
        )

    async def test_card_requires_revalidation_even_on_conditional_hits(self):
        path = "/.well-known/agent-card.json"
        first = await self.http.get(path)
        tag = first.headers["etag"]
        self.assertTrue(tag)
        unchanged = await self.http.get(path, headers={"If-None-Match": tag})
        changed = await self.http.get(path, headers={"If-None-Match": '"other"'})
        head = await self.http.head(path)
        for result, code in (
            (first, 200),
            (head, 200),
            (unchanged, 304),
            (changed, 200),
        ):
            self.assertEqual(result.status_code, code)
            self.assertEqual(result.headers["etag"], tag)
            self.assertEqual(
                result.headers["cache-control"], "private, max-age=0, must-revalidate"
            )
        self.assertEqual(unchanged.content, b"")
        self.assertEqual(head.content, b"")
        self.assertTrue(first.content)
        self.assertEqual(changed.content, first.content)
        self.respond.assert_not_awaited()

    async def test_public_card_and_authenticated_direct_reply(self):
        response = await self.http.get("/.well-known/agent-card.json")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(TOKEN, response.text)
        card = ParseDict(response.json(), sdk.AgentCard())
        self.assertEqual(card.name, "Reader")
        self.assertEqual([s.id for s in card.skills], ["receipt"])
        self.assertEqual(card.skills[0].description, "Confirm delivery")
        self.assertEqual(
            list(card.supported_interfaces),
            [
                sdk.AgentInterface(
                    url=URL + "/rpc", protocol_binding="JSONRPC", protocol_version="1.0"
                )
            ],
        )
        self.assertFalse(card.capabilities.streaming)
        self.assertFalse(card.capabilities.push_notifications)
        self.assertEqual(
            card.security_schemes["bearer"].http_auth_security_scheme.scheme, "bearer"
        )
        self.assertIn("bearer", card.security_requirements[0].schemes)
        result = await self.http.post("/rpc", json=self.frame(), headers=HEADERS)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("cache-control", result.headers)
        self.assertEqual(
            result.json(),
            dict(
                jsonrpc="2.0",
                id="test-1",
                result={"message": MessageToDict(self.answer)},
            ),
        )
        self.respond.assert_awaited_once_with(self.request.message)

    async def test_bad_or_ambiguous_auth_and_version(self):
        for headers, code in (
            ({}, 401),
            ({**HEADERS, "Authorization": "Bearer other"}, 401),
            ([*HEADERS.items(), ("Authorization", HEADERS["Authorization"])], 401),
            ({"Authorization": HEADERS["Authorization"]}, 400),
            ({**HEADERS, "A2A-Version": "1.1"}, 400),
            ({**HEADERS, "Content-Type": "text/plain"}, 415),
        ):
            with self.subTest(code=code):
                result = await self.http.post(
                    "/rpc", json=self.frame(), headers=headers
                )
                self.assertEqual(result.status_code, code)
        self.respond.assert_not_awaited()

    async def test_only_one_direct_user_text(self):
        for path, patch in (
            ((), {"method": "SendStreamingMessage"}),
            ((), {"method": "ListTasks"}),
            ((), {"id": None}),
            (("params",), {"metadata": {}}),
            (
                ("params", "configuration"),
                {"taskPushNotificationConfig": {"url": "https://invalid.invalid"}},
            ),
            (("params", "configuration"), {"returnImmediately": True}),
            (("params", "configuration"), {"acceptedOutputModes": ["image/png"]}),
            (("params", "message"), {"taskId": "ignored"}),
            (("params", "message"), {"contextId": ""}),
            (("params", "message"), {"role": "ROLE_AGENT"}),
            (("params", "message"), {"parts": [{"text": "one"}, {"text": "two"}]}),
            (("params", "message"), {"parts": [{"text": "one", "filename": "note"}]}),
            (("params", "message"), {"parts": [{"raw": "QQ=="}]}),
        ):
            frame = self.frame()
            target = frame
            for key in path:
                target = target[key]
            target.update(patch)
            with self.subTest(patch=patch):
                result = await self.http.post("/rpc", json=frame, headers=HEADERS)
                self.assertEqual(result.status_code, 400)
        self.respond.assert_not_awaited()

    async def test_duplicate_json_fields_and_oversized_body(self):
        raw = json.dumps(self.frame())
        headers = {**HEADERS, "Content-Type": "application/json"}
        for content, status in (
            ('{"id":"duplicate",' + raw[1:], 400),
            ("[" + raw + "]", 400),
            (raw.ljust(32769), 413),
        ):
            result = await self.http.post("/rpc", content=content, headers=headers)
            self.assertEqual(result.status_code, status)
        self.respond.assert_not_awaited()

    async def test_callback_errors_do_not_disclose_private_details(self):
        with self.assertLogs("a2a", level="WARNING"):
            for error in (ValueError, RuntimeError):
                self.respond.side_effect = error("private details")
                result = await self.http.post(
                    "/rpc", json=self.frame(), headers=HEADERS
                )
                self.assertIn("error", result.json())
                self.assertNotIn("private details", result.text)

    async def test_no_task_or_unrelated_reply(self):
        self.answer.context_id = str(uuid4())
        with self.assertLogs("a2a", level="WARNING"):
            for invalid in (sdk.Task(), self.answer):
                self.respond.return_value = invalid
                result = await self.http.post(
                    "/rpc", json=self.frame(), headers=HEADERS
                )
                self.assertIn("error", result.json())
