"""Static discovery fixtures only. No HTTPS server or installed app needed."""

import json
import unittest

from poppy_discovery import discover, document


ORIGIN = "https://127.0.0.1:3443"
ENDPOINT = ORIGIN + "/poppy/conversations"


class DiscoveryTests(unittest.TestCase):
    def test_signed_out_document_round_trip(self):
        for port in (3443, 65535):
            authority = f"127.0.0.1:{port}"
            origin = "https://" + authority
            data = json.loads(json.dumps(document(origin)))
            self.assertEqual(data["protocol_version"], "1.0")
            self.assertEqual(data["organization"]["domain"], authority)
            self.assertNotIn("auth", data)
            self.assertEqual(discover(origin, data), origin + "/poppy/conversations")

    def test_only_explicit_nonstandard_https_loopback_origins(self):
        for origin in (
            None,
            "http://127.0.0.1:3443",
            "https://localhost:3443",
            "https://127.0.0.1",
            "https://127.0.0.1:443",
            "https://127.0.0.1:0",
            "https://127.0.0.1:03443",
            "https://127.0.0.1:65536",
            ORIGIN + "@example.invalid",
            ORIGIN + "/",
            ORIGIN + "\n",
        ):
            with self.subTest(origin=origin):
                with self.assertRaises(ValueError):
                    document(origin)
                with self.assertRaises(ValueError):
                    discover(origin, document(ORIGIN))

    def test_reject_incompatible_or_ambiguous_document(self):
        data = document(ORIGIN)
        protocols = data["agent"]["protocols"]
        for bad in (
            None,
            {},
            document("https://127.0.0.1:3444"),
            dict(data, protocol_version="0.4"),
            dict(data, auth={"issuer": "https://example.invalid"}),
            dict(data, organization={"domain": "127.0.0.1:3443", "name": ""}),
            dict(data, agent=None),
            dict(data, agent={"protocols": []}),
            dict(data, agent={"protocols": protocols * 2}),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                discover(ORIGIN, bad)

    def test_only_the_exact_local_session_route(self):
        data = document(ORIGIN)
        route = data["agent"]["protocols"][0]
        route["access"] = "session"
        self.assertEqual(discover(ORIGIN, data), ENDPOINT)
        for change in (
            dict(type="other"),
            dict(access="signed_in"),
            dict(description=" "),
            dict(endpoint="https://example.invalid/poppy/conversations"),
            dict(endpoint="https://127.0.0.1:3444/poppy/conversations"),
            dict(endpoint=ORIGIN + "/other"),
            dict(endpoint=ENDPOINT + "?next=other"),
            dict(endpoint=ENDPOINT + "#fragment"),
        ):
            data["agent"]["protocols"] = [{**route, **change}]
            with self.subTest(change=change), self.assertRaises(ValueError):
                discover(ORIGIN, data)
