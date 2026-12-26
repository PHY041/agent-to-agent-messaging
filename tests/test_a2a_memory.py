"""Exercise the standalone A2A demo without any loopback listeners."""

from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import a2a_local
from adapter_check import A2A


class InMemoryOptionsTests(unittest.TestCase):
    def test_loopback_failure_suggests_a_separate_run_without_switching_modes(self):
        with (
            patch("adapter_check.Demo.check_imports"),
            patch("a2a_local.check", side_effect=OSError) as check,
            self.assertRaises(SystemExit) as error,
        ):
            a2a_local.main([])
        check.assert_called_once_with(in_memory=False)
        self.assertIn(
            "python a2a_local.py --in-memory", json.loads(error.exception.code)["hint"]
        )

    def test_setup_retry_keeps_the_listener_free_mode(self):
        with (
            patch("adapter_check.find_spec", return_value=None),
            self.assertRaises(SystemExit) as error,
        ):
            a2a_local.main(["--in-memory"])
        report = json.loads(error.exception.code)
        self.assertEqual(report["code"], "missing_adapter_dependencies")
        self.assertTrue(report["retry"].endswith(" a2a_local.py --in-memory"))

    def test_run_and_check_deps_are_mutually_exclusive(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
            a2a_local.main(["--in-memory", "--check-deps"])
        self.assertEqual(error.exception.code, 2)


@unittest.skipUnless(
    all(find_spec(name) for name in A2A.modules),
    "Install the optional A2A dependencies",
)
class InMemoryDemoTests(unittest.TestCase):
    def run_demo(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("tempfile.tempdir", temp),
            patch("socket.socket.bind", side_effect=AssertionError) as bind,
            patch("socket.socket.connect", side_effect=AssertionError) as connect,
            patch(
                "asyncio.create_subprocess_exec", side_effect=AssertionError
            ) as spawn,
            redirect_stdout(StringIO()) as output,
        ):
            try:
                a2a_local.main(["--in-memory"])
            except SystemExit:
                self.assertEqual(output.getvalue(), "")
                raise
            finally:
                bind.assert_not_called()
                connect.assert_not_called()
                spawn.assert_not_called()
                self.assertEqual(list(Path(temp).iterdir()), [])
        return json.loads(output.getvalue())

    def test_discover_send_and_replay_in_both_directions(self):
        import httpx

        requests = {}
        handle = httpx.ASGITransport.handle_async_request

        async def observe(transport, request):
            requests.setdefault(request.url.port, []).append(request.method)
            return await handle(transport, request)

        skills = {
            name: (skill, description, Mock(wraps=action))
            for name, (skill, description, action) in a2a_local.SKILLS.items()
        }
        with (
            patch.dict(a2a_local.SKILLS, skills),
            patch.object(httpx.ASGITransport, "handle_async_request", observe),
        ):
            report = self.run_demo()
        for _, _, action in skills.values():
            action.assert_called_once()
        self.assertEqual(list(requests.values()), [["GET", "POST", "POST"]] * 2)
        self.assertEqual(report["protocol"], "A2A 1.0")
        self.assertEqual(report["transport"], "JSONRPC")
        self.assertEqual(report["http_transport"], "asgi")
        self.assertEqual(report["processes"], 1)
        self.assertFalse(report["listeners_opened"])
        self.assertNotIn("host", report)
        self.assertNotIn("listeners_closed", report)
        self.assertEqual(report["mailbox_rows"], [4, 4])
        self.assertCountEqual(
            [(x["sender"], x["discovered"], x["answer"]) for x in report["exchanges"]],
            [("Sorter", "Counter", "4"), ("Counter", "Sorter", "apple lime pear")],
        )
        for exchange in report["exchanges"]:
            self.assertEqual(exchange["local_id"], exchange["reply_to"])
            self.assertEqual(exchange["status"], "answered")
            self.assertEqual(exchange["retry"], "deduplicated")

    def failed_direction(self, sender, failure):
        exchange = a2a_local.exchange
        completed = []

        async def fail_one_way(pair, port, token, *, transport):
            if pair.role != sender:
                report = await exchange(pair, port, token, transport=transport)
                completed.append(report["sender"])
                return report

            handle = transport.handle_async_request
            steps = iter(("card", "send", "replay"))

            async def unavailable(request):
                if next(steps) == failure:
                    raise OSError("private-detail")
                return await handle(request)

            if failure in ("prepare", "accept"):
                fault = patch.object(
                    pair, failure, side_effect=OSError("private-detail")
                )
            else:
                fault = patch.object(transport, "handle_async_request", unavailable)
            with fault:
                return await exchange(pair, port, token, transport=transport)

        with (
            patch.object(a2a_local, "exchange", fail_one_way),
            redirect_stderr(StringIO()) as errors,
            self.assertRaises(SystemExit) as error,
        ):
            self.run_demo()
        self.assertCountEqual([*completed, sender], ["Counter", "Sorter"])
        self.assertNotIn("private-detail", errors.getvalue() + error.exception.code)
        report = json.loads(error.exception.code)
        self.assertEqual(
            set(report), {"code", "check", "error", "hint", "sender", "stage"}
        )
        self.assertEqual(report["code"], "adapter_run_failed")
        self.assertEqual(report["sender"], sender)
        self.assertIn("in-memory", report["hint"])
        return report

    def test_failed_direction_keeps_its_own_stage_when_peer_succeeds(self):
        for sender, failure, stage, hint in (
            ("Sorter", "card", "a2a_card", "Agent Card"),
            ("Counter", "prepare", "a2a_prepare", "question"),
            ("Sorter", "send", "a2a_rpc", "SendMessage"),
            ("Counter", "replay", "a2a_retry", "replay"),
            ("Sorter", "accept", "a2a_accept", "status"),
        ):
            with self.subTest(stage=stage):
                report = self.failed_direction(sender, failure)
                self.assertEqual(report["stage"], stage)
                self.assertIn(hint, report["hint"])
