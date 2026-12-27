"""The file and MCP routes must each refuse a late answer by the same role."""

from contextlib import nullcontext, redirect_stderr, redirect_stdout
from importlib.util import find_spec
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import file_demo
import link
from file_drop import CollectionError
from mail_check import isolated_env


CHECK = ("check", "--reply-only", "--file")


class FileMcpCheckTest(unittest.TestCase):
    def cli(self, *flags):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            result = subprocess.run(
                [sys.executable, "-B", *flags, Path(link.__file__).resolve(), *CHECK],
                cwd=root,
                env=isolated_env(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(list(root.iterdir()), [])
            return result

    def test_requires_reply_only_in_a_disposable_room(self):
        for args in (
            ("check", "--file"),
            ("check", "--write", "--file"),
            (*CHECK, "--batch"),
            (*CHECK, "--dsh"),
            ("--db", "caller.db", *CHECK),
        ):
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                patch("mail_check.run_check", side_effect=AssertionError),
                self.assertRaises(SystemExit) as caught,
            ):
                link.main(args)
            self.assertEqual(caught.exception.code, 2)

    def test_missing_sdk_preserves_file_scenario_for_both_commands(self):
        result = self.cli("-S")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        report = json.loads(result.stderr)
        self.assertEqual(report["code"], "missing_mcp_sdk")
        self.assertEqual(report["check"], "not_run")
        self.assertTrue(
            report["mcp_check"].endswith(" link.py check --reply-only --file")
        )
        self.assertTrue(report["mailbox_demo"].endswith(" link.py demo --file"))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_stdio_and_file_in_both_orders(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            dict(
                scope="temporary",
                access="reply-only",
                file_mcp=dict(
                    questions=2,
                    file_first="verified",
                    mcp_first="verified",
                    recovered=2,
                    duplicate_replies=0,
                ),
            ),
        )

    def assert_check_failed(self, stage, code="file_check_failed"):
        with (
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(link.CliError) as caught,
        ):
            link.main(CHECK)
        self.assertFalse(output.getvalue())
        report = caught.exception.report
        self.assertEqual(report["code"], code)
        self.assertEqual(report["stage"], stage)
        self.assertNotIn("private-marker", json.dumps(report))

    def test_late_mcp_success_is_not_a_refusal(self):
        result = SimpleNamespace(
            isError=False,
            structuredContent={"id": 99, "duplicate": False, "text": "private-marker"},
        )
        reader = SimpleNamespace(call_tool=AsyncMock(return_value=result))
        with (
            patch("mail_check.find_spec", return_value=object()),
            patch("mail_check.client", return_value=nullcontext(reader)),
        ):
            self.assert_check_failed("mcp_guard")
        reader.call_tool.assert_awaited_once()

    def test_only_an_explicit_file_refusal_can_pass(self):
        report = CollectionError("reply_already_recorded").report
        diagnostic = json.dumps(report).encode() + b"\n"
        for code, output, error in (
            (1, b"partial", diagnostic),
            (2, b"", diagnostic),
            (1, b"", diagnostic + b"extra"),
            (1, b"", b'{"code": "reply_already_recorded"}'),
        ):
            failure = subprocess.CalledProcessError(code, [], output, error)
            with (
                self.subTest(code=code, output=output, error=error),
                patch("file_demo._adapter", side_effect=failure),
                self.assertRaises(ValueError),
            ):
                file_demo._expect_file_refusal(None, 1, None)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_stdio_task_group_preserves_file_timeout(self):
        failure = subprocess.TimeoutExpired("private-marker", 20)
        with patch("file_demo._adapter", side_effect=failure):
            self.assert_check_failed("prepare_file", "file_check_timeout")

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_late_file_success_is_not_a_refusal(self):
        adapter = file_demo._adapter
        blocked = []

        def ignore_guard(root, action, *args, **kwargs):
            try:
                return adapter(root, action, *args, **kwargs)
            except subprocess.CalledProcessError as exc:
                blocked.append((action, json.loads(exc.stderr)["code"]))
                return dict(id=99, duplicate=False, text="private-marker")

        with patch("file_demo._adapter", ignore_guard):
            self.assert_check_failed("file_guard")
        self.assertEqual(blocked, [("collect", "reply_already_recorded")])
