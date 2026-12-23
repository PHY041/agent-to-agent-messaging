"""Exercise HTTPS settings and lifetimes with no real bind or HTTP request."""

import asyncio
from datetime import timedelta
from importlib.util import find_spec
from ipaddress import ip_address
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

if not all(find_spec(module) for module in ("cryptography", "httpx", "uvicorn")):
    raise unittest.SkipTest("Optional HTTPS dependencies missing")

from cryptography import x509
import httpx

from poppy_https import credentials, loopback


async def app(scope, receive, send):
    raise AssertionError("No real requests")


class HttpsTest(unittest.IsolatedAsyncioTestCase):
    def test_short_lived_ip_certificate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, key, context = credentials(Path(tmp))
            cert = x509.load_pem_x509_certificate(path.read_bytes())
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            self.assertEqual(
                san.value.get_values_for_type(x509.IPAddress), [ip_address("127.0.0.1")]
            )
            self.assertLess(
                cert.not_valid_after_utc - cert.not_valid_before_utc,
                timedelta(minutes=6),
            )
            self.assertEqual(Path(key).parent, Path(tmp))
            if os.name == "posix":
                self.assertEqual(Path(key).stat().st_mode & 0o077, 0)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.cert_store_stats()["x509"], 1)
        self.assertFalse(Path(key).exists())

    async def test_only_temporary_origin_and_no_redirects(self):
        listener = Mock(wait_closed=AsyncMock())
        build = Mock(return_value=app)
        redirect = httpx.Response(302, headers={"Location": "/next"})
        with (
            patch("poppy_https.socket") as factory,
            patch.object(
                asyncio.get_running_loop(), "create_server", return_value=listener
            ) as start,
            patch.object(
                httpx.AsyncHTTPTransport, "handle_async_request", return_value=redirect
            ) as transport,
        ):
            sock = factory.return_value.__enter__.return_value
            sock.getsockname.return_value = ("127.0.0.1", 50123)
            async with loopback(build) as (origin, client):
                build.assert_called_once_with("https://127.0.0.1:50123")
                sock.bind.assert_called_once_with(("127.0.0.1", 0))
                self.assertIs(start.call_args.kwargs["sock"], sock)
                self.assertIsInstance(start.call_args.kwargs["ssl"], ssl.SSLContext)
                self.assertFalse(client.trust_env)
                self.assertEqual((await client.get(origin)).status_code, 302)
                with self.assertRaises(ValueError):
                    await client.get(origin, headers={"Host": "example.invalid"})
                for url in (
                    "https://example.invalid",
                    "https://127.0.0.1:50124",
                    "http://127.0.0.1:50123",
                ):
                    with self.subTest(url=url), self.assertRaises(ValueError):
                        await client.get(url)
                transport.assert_awaited_once()
                with self.assertRaises(httpx.TooManyRedirects):
                    await client.get(origin, follow_redirects=True)
                self.assertEqual(transport.await_count, 2)
            self.assertTrue(client.is_closed)
            listener.close.assert_called_once()
            listener.wait_closed.assert_awaited_once()

    async def test_startup_failure_cleans_up(self):
        with (
            patch("poppy_https.socket") as factory,
            patch.object(
                asyncio.get_running_loop(), "create_server", side_effect=OSError
            ),
            patch("poppy_https.credentials", wraps=credentials) as make,
        ):
            factory.return_value.__enter__.return_value.getsockname.return_value = (
                "127.0.0.1",
                50123,
            )
            with self.assertRaises(OSError):
                async with loopback(lambda _: app):
                    self.fail("Startup failed")
            self.assertFalse(make.call_args.args[0].exists())
            factory.return_value.__exit__.assert_called_once()
