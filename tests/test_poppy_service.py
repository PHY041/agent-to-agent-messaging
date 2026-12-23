"""Synthetic Poppy requests go straight to ASGI. No sockets or credentials."""

from importlib.util import find_spec
import unittest
from unittest.mock import Mock

if not all(find_spec(module) for module in ("starlette", "httpx")):
    raise unittest.SkipTest("Install the optional Poppy dependencies")

import httpx

from poppy_discovery import document
from poppy_service import LIMIT, service


ORIGIN = "https://127.0.0.1:50123"
ROOT = "/poppy/conversations"
HEADERS = {"Poppy-Version": "1.0", "Poppy-Session": "synthetic"}
EVENTS = ROOT + "/cnv_1/events"


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.verifier = Mock()
        self.store = Mock()
        self.store.dispatch.return_value = (200, {"events": []})
        app = service(ORIGIN, self.verifier, self.store)
        self.client = httpx.AsyncClient(
            base_url=ORIGIN, transport=httpx.ASGITransport(app), trust_env=False
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_unsigned_discovery_only(self):
        path = "/.well-known/poppy.json"
        self.assertEqual((await self.client.get(path)).json(), document(ORIGIN))
        oauth = await self.client.get("/.well-known/oauth-protected-resource")
        self.assertEqual(oauth.status_code, 404)
        rejected = await self.client.get(path, headers=HEADERS)
        self.assertEqual(rejected.status_code, 400)
        self.verifier.verify.assert_not_called()
        self.store.dispatch.assert_not_called()

    async def test_write_routes_and_error_passthrough(self):
        data = {"id": "req_A", "message": {"text": "合成消息"}}
        for action, cid, status in (
            ("create", None, 201),
            ("messages", "cnv_1", 202),
            ("close", "cnv_1", 202),
        ):
            path = ROOT if not cid else f"{ROOT}/{cid}/{action}"
            result = {"conversation_id": "cnv_1"}
            self.store.dispatch.return_value = (status, result)
            response = await self.client.post(
                path + "?cursor=e_1&wait=0", headers=HEADERS, json=data
            )
            self.assertEqual((response.status_code, response.json()), (status, result))
            self.verifier.verify.assert_called_with("synthetic", "POST", ORIGIN + path)
            self.store.dispatch.assert_called_with(action, cid, data, "e_1", True)
        conflict = {"error": "request_id_conflict"}
        self.store.dispatch.return_value = (409, conflict)
        response = await self.client.post(ROOT, headers=HEADERS, json=data)
        self.assertEqual((response.status_code, response.json()), (409, conflict))
        self.store.dispatch.assert_called_with("create", None, data, None, False)

    async def test_events_header_wins_and_wait_is_capped(self):
        headers = {**HEADERS, "Last-Event-ID": "evt_2"}
        response = await self.client.get(
            EVENTS + "?cursor=evt_1&wait=" + "9" * 5000, headers=headers
        )
        self.assertEqual(response.status_code, 200)
        self.verifier.verify.assert_called_once_with(
            "synthetic", "GET", ORIGIN + EVENTS
        )
        self.store.dispatch.assert_called_once_with(
            "events", "cnv_1", None, "evt_2", True
        )
        await self.client.get(EVENTS, headers=HEADERS)
        self.store.dispatch.assert_called_with("events", "cnv_1", None, None, False)

    async def test_version_and_session_are_distinct(self):
        for headers, expected in (
            ({"Poppy-Session": "synthetic"}, "version_unsupported"),
            ({**HEADERS, "Poppy-Version": "2.0"}, "version_unsupported"),
            ({"Poppy-Version": "1.0"}, "invalid_session"),
        ):
            response = await self.client.get(EVENTS, headers=headers)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), {"error": expected})
        self.verifier.verify.assert_not_called()
        self.verifier.verify.side_effect = ValueError("private detail")
        response = await self.client.get(EVENTS, headers=HEADERS)
        self.assertEqual(response.json(), {"error": "invalid_session"})
        self.store.dispatch.assert_not_called()

    async def test_reject_ambiguous_headers_and_targets(self):
        for name in ("Poppy-Session", "Poppy-Version", "Host", "Last-Event-ID"):
            headers = [*HEADERS.items(), (name, "extra")]
            if name not in HEADERS:
                headers.append((name.lower(), "other"))
            response = await self.client.get(EVENTS, headers=headers)
            self.assertEqual(response.status_code, 400)
        for url, extra in (
            (EVENTS, {"Host": "other.invalid"}),
            (EVENTS, {"Authorization": "Bearer example"}),
            ("http://127.0.0.1:50123" + EVENTS, {}),
            (ROOT + "/cnv_%31/events", {}),
            (EVENTS + "/", {}),
            (ROOT + "/invalid.id/events", {}),
            (ROOT, {}),
        ):
            with self.subTest(url=url, extra=extra):
                response = await self.client.get(url, headers={**HEADERS, **extra})
                self.assertIn(response.status_code, (400, 404, 405))
                self.assertIn("error", response.json())
        self.verifier.verify.assert_not_called()
        self.store.dispatch.assert_not_called()

    async def test_query_validation(self):
        for query in (
            "wait=-1",
            "wait=1.2",
            "wait=",
            "wait=0&wait=1",
            "cursor=a&cursor=b",
        ):
            response = await self.client.get(EVENTS + "?" + query, headers=HEADERS)
            self.assertEqual(response.json(), {"error": "invalid_request"})
        self.store.dispatch.assert_not_called()

    async def test_strict_json_and_streamed_limit(self):
        async def oversized():
            yield b'{"text":"'
            yield b"x" * LIMIT
            yield b'"}'

        headers = {**HEADERS, "Content-Type": "application/json"}
        for raw in (
            b"[]",
            b"{",
            b'{"message":{"x":1,"x":2}}',
            b'{"text":"\xff"}',
            b'{"x":NaN}',
            b'{"text":"\\ud800"}',
            oversized(),
        ):
            response = await self.client.post(ROOT, headers=headers, content=raw)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json(), {"error": "invalid_request"})
        response = await self.client.post(ROOT, headers=HEADERS, content=b"{}")
        self.assertEqual(response.status_code, 400)
        self.store.dispatch.assert_not_called()
