"""The CLI can find markers, generate recipes and check a disposable mailbox."""

from contextlib import closing, redirect_stderr, redirect_stdout
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import link
import mail_check


def run(*args):
    with redirect_stdout(io.StringIO()) as output:
        link.main(args)
    return output.getvalue()


class ConnectTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "notes #1 试验.db"
        self.address = ("--db", str(self.db))
        run(*self.address, "create", "试验", "sender", "reader")

    def connect(self, *args, role="reader"):
        return run(*self.address, "connect", "试验", "--as", role, *args)

    def test_discovery_does_not_use_a_mailbox_or_run_a_command(self):
        with (
            patch("discovery.discover", return_value=[{"installed": True}]),
            patch("sqlite3.connect", side_effect=AssertionError),
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            report = json.loads(run("discover"))
        self.assertEqual(report["scope"], "installation_markers")
        self.assertEqual(report["inbox"], "unverified")
        self.assertEqual(report["reply"], "unverified")

    def test_commands_reject_wrong_db_and_permissions(self):
        for args in [
            (*self.address, "discover"),
            (*self.address, "check"),
            ("create", "a", "b", "c"),
            ("check", "--w"),
            ("check", "--reply-only", "--write"),
            ("check", "--dsh", "unknown"),
            ("check", "--dsh", "exchange"),
            ("check", "--dsh", "exchange", "--write"),
            (*self.address, "connect", "试验", "--as", "reader", "--w"),
            (
                *self.address,
                "connect",
                "试验",
                "--as",
                "reader",
                "--write",
                "--reply-only",
            ),
        ]:
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                run(*args)

    def test_read_only_config_and_explicit_flags(self):
        with patch("subprocess.Popen", side_effect=AssertionError):
            original = self.db.read_bytes()
            config = json.loads(self.connect())["mcpServers"]["agent_mail"]
            self.assertEqual(config["command"], sys.executable)
            args = config["args"]
            self.assertEqual(
                args[-6:], ["--db", str(self.db), "--room", "试验", "--as", "reader"]
            )
            self.assertNotIn("--write", args)
            self.assertNotIn("--reply-only", args)
            for flag in ("--reply-only", "--write"):
                acp = json.loads(self.connect("--format", "acp", flag))
                self.assertEqual(
                    acp,
                    {
                        "mcpServers": [
                            dict(config, name="agent_mail", env=[], args=[*args, flag])
                        ]
                    },
                )
            self.assertEqual(self.db.read_bytes(), original)

    def test_formats_preserve_arguments(self):
        settings = json.loads(self.connect("--reply-only"))["mcpServers"]["agent_mail"]
        overlay = self.connect("--format", "dsh-patch", "--reply-only")
        self.assertTrue(overlay.startswith("- insert:\n"))
        self.assertIn("'@deepseek-ai/dsh-mcp-client'", overlay)
        for key, value in settings.items():
            raw = next(
                line
                for line in overlay.splitlines()
                if line.strip().startswith(key + ":")
            )
            self.assertEqual(json.loads(raw.split(": ", 1)[1]), value)
        toml = self.connect("--format", "codex", "--reply-only")
        self.assertIn("[mcp_servers.agent_mail]", toml)
        if sys.version_info >= (3, 11):
            import tomllib

            self.assertEqual(tomllib.loads(toml)["mcp_servers"]["agent_mail"], settings)

    def test_connect_only_queries_membership_and_schema(self):
        statements = []
        connect = sqlite3.connect

        def trace(path, **kwargs):
            self.assertTrue(path.endswith("?mode=ro") and kwargs["uri"])
            db = connect(path, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        with patch("sqlite3.connect", side_effect=trace):
            self.connect()
        self.assertTrue(statements)
        for sql in statements:
            self.assertRegex(sql, r"^SELECT (name FROM sqlite_master|roles FROM rooms)")

    def test_invalid_addresses_do_not_create_or_modify_a_database(self):
        with self.assertRaisesRegex(ValueError, "Unknown role"):
            self.connect(role="guest")
        other = self.root / "other.db"
        with self.assertRaises(ValueError):
            link.check_address(other, "试验", "reader")
        self.assertFalse(other.exists())
        with closing(sqlite3.connect(other)) as db, db:
            db.execute(link.SCHEMA[0])
            db.execute(
                "INSERT INTO rooms VALUES (?, ?)", ("试验", '["reader", "sender"]')
            )
        with self.assertRaisesRegex(ValueError, "mailbox database"):
            link.check_address(other, "试验", "reader")


class CheckTest(unittest.TestCase):
    def test_helper_environment_replaces_parent(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, TEST_SECRET="private", DSH_HOME="old"),
            patch("file_drop.subprocess.run") as command,
        ):
            command.return_value.returncode = 0
            command.return_value.stdout = "{}"
            root = Path(folder)
            mail_check.isolated_mailbox(root)("create", "demo", "a", "b")
            options = command.call_args.kwargs
            env = options["env"]
            self.assertEqual(options["cwd"], root)
            self.assertNotIn("TEST_SECRET", env)
            for key in ("HOME", "USERPROFILE", "TMPDIR", "DSH_HOME", "XDG_CONFIG_HOME"):
                self.assertTrue(Path(env[key]).is_relative_to(root))
            self.assertEqual(env["DSH_TELEMETRY_MODE"], "DISABLED")

    def test_missing_sdk_stops_before_launch(self):
        with (
            patch("mail_check.find_spec", return_value=None),
            patch("subprocess.Popen", side_effect=AssertionError),
            self.assertRaisesRegex(ValueError, "optional MCP SDK"),
        ):
            run("check", "--dsh")

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_independent_client_has_no_dsh_claims(self):
        with patch("dsh_probe.probe", side_effect=AssertionError):
            report = json.loads(run("check", "--reply-only"))
        self.assertEqual(report["scope"], "temporary")
        self.assertNotIn("dsh", report)
        self.assertNotIn(str(Path.cwd()), str(report))
        self.assertEqual(
            report["independent_mcp"],
            dict(
                tools=["acknowledge", "inbox", "reply", "resume", "status"],
                inbox="verified",
                reply="verified",
                send="disabled",
                reconnect="verified",
                retry="deduplicated",
            ),
        )
