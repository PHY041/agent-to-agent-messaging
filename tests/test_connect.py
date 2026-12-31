"""The CLI can find markers, generate recipes and check a disposable mailbox."""

import asyncio
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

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
        self.reader = (*self.address, "connect", "试验", "--as", "reader")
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
            (*self.address, "check", "--write", "--batch"),
            ("create", "a", "b", "c"),
            ("check", "--w"),
            ("check", "--batch"),
            ("check", "--reply-only", "--batch"),
            ("check", "--write", "--batch", "--dsh"),
            ("check", "--write", "--batch", "--read-sent"),
            ("check", "--reply-only", "--file", "--read-sent"),
            ("check", "--dsh", "--read-sent"),
            ("check", "--reply-only", "--write"),
            ("check", "--dsh", "unknown"),
            ("check", "--dsh", "exchange"),
            ("check", "--dsh", "exchange", "--write"),
            (*self.address, "connect", "试验", "--as", "reader", "--w"),
            (*self.address, "connect", "试验", "--as", "reader", "--ver"),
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
                patch("mail_check.run_check", side_effect=AssertionError),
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

    def test_sent_question_access_is_explicit_and_survives_export(self):
        for flags in ([], ["--reply-only"], ["--write"]):
            plain = json.loads(self.connect(*flags))["mcpServers"]["agent_mail"]
            self.assertNotIn("--read-sent", plain["args"])
            config = json.loads(self.connect(*flags, "--read-sent"))
            args = config["mcpServers"]["agent_mail"]["args"]
            self.assertEqual(args, [*plain["args"], "--read-sent"])
        with patch("mail_check.find_spec", return_value=None):
            with self.assertRaises(link.CliError) as missing:
                run("check", "--read-sent")
            self.assertIn("--read-sent", missing.exception.report["mcp_check"])

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_sent_question_verified_config_does_not_touch_the_mailbox(self):
        before = self.db.read_bytes()
        flags = ("--read-sent", "--pin-file")
        self.assertEqual(self.connect("--verify", *flags), self.connect(*flags))
        self.assertEqual(self.db.read_bytes(), before)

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

    def test_pin_file_preserves_access_and_all_formats(self):
        before = self.db.read_bytes()
        expected = f"--expect-file={link.mailbox_file_id(self.db)}"
        for flags in ([], ["--reply-only"], ["--write"]):
            with self.subTest(flags=flags):
                plain = json.loads(self.connect(*flags))["mcpServers"]["agent_mail"]
                self.assertNotIn(expected, plain["args"])
                options = ["--pin-file", *flags]
                pinned = json.loads(self.connect(*options))["mcpServers"]["agent_mail"]
                self.assertEqual(pinned["args"].count(expected), 1)
                self.assertEqual(
                    [a for a in pinned["args"] if a != expected], plain["args"]
                )
                acp = json.loads(self.connect(*options, "--format", "acp"))
                self.assertEqual(
                    acp["mcpServers"], [dict(pinned, name="agent_mail", env=[])]
                )
                for fmt, prefix in (("dsh-patch", "args: "), ("codex", "args = ")):
                    rendered = self.connect(*options, "--format", fmt)
                    line = next(
                        s.strip()
                        for s in rendered.splitlines()
                        if s.strip().startswith(prefix)
                    )
                    self.assertEqual(
                        json.loads(line.removeprefix(prefix)), pinned["args"]
                    )
        self.assertEqual(self.db.read_bytes(), before)

    def test_pin_file_needs_a_file_number(self):
        info = SimpleNamespace(st_dev=1, st_ino=0, st_mode=self.db.stat().st_mode)
        with (
            patch.object(Path, "lstat", return_value=info),
            patch("sqlite3.connect", side_effect=AssertionError),
            self.assertRaisesRegex(ValueError, "file number"),
        ):
            self.connect("--pin-file")

    def test_pin_file_withholds_settings_on_change_during_export(self):
        original = self.db.read_bytes()
        parked = self.root / "original.db"

        def switch(*args):
            self.db.rename(parked)
            self.db.write_bytes(original)

        for step in ("link.check_address", "mail_check.verify_runtime"):
            with (
                self.subTest(step=step),
                patch("subprocess.Popen", side_effect=AssertionError),
                patch(step, side_effect=switch),
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(link.CliError) as error,
            ):
                link.main([*self.reader, "--pin-file", "--verify"])
            self.assertEqual(error.exception.report["code"], "mailbox_changed")
            self.assertEqual(output.getvalue(), "")
            parked.replace(self.db)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_pin_file_rejects_a_valid_replacement_before_startup(self):
        config = json.loads(self.connect("--pin-file", "--reply-only"))["mcpServers"][
            "agent_mail"
        ]
        original = self.db.read_bytes()
        old_id = link.mailbox_file_id(self.db)
        parked = self.db.rename(self.root / "original.db")
        self.db.write_bytes(original)
        for suffix in ([], [f"--expect-file={link.mailbox_file_id(self.db)}"]):
            failed = subprocess.run(
                [config["command"], *config["args"], *suffix],
                env=mail_check.isolated_env(self.root),
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
            )
            self.assertFalse(failed.stdout)
            self.assertEqual(failed.returncode, 2 if suffix else 1)
            if not suffix:
                self.assertEqual(json.loads(failed.stderr)["code"], "mailbox_changed")
            for marker in (
                old_id,
                link.mailbox_file_id(self.db),
                str(self.root),
                "试验",
                "reader",
                "Traceback",
            ):
                self.assertNotIn(marker.encode(), failed.stderr)
        self.assertEqual(parked.read_bytes(), original)
        self.assertEqual(self.db.read_bytes(), original)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_pin_file_rechecks_membership_without_a_traceback(self):
        config = json.loads(self.connect("--pin-file"))["mcpServers"]["agent_mail"]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE rooms SET roles=?", (json.dumps(["sender"]),))
        failed = subprocess.run(
            [config["command"], *config["args"]],
            env=mail_check.isolated_env(self.root),
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(failed.returncode, 1)
        self.assertFalse(failed.stdout)
        self.assertEqual(json.loads(failed.stderr)["code"], "mailbox_unavailable")
        self.assertNotIn(b"reader", failed.stderr)
        self.assertNotIn(str(self.root).encode(), failed.stderr)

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
            with patch("mail_check.verify_runtime") as verify:
                self.connect("--verify", "--reply-only")
                verify.assert_called_once_with(sys.executable, "reply-only")
            with patch("mail_check.verify_runtime") as verify:
                options = ("--pin-file", "--reply-only")
                self.assertEqual(
                    self.connect(*options, "--verify"), self.connect(*options)
                )
                verify.assert_called_once_with(sys.executable, "reply-only")
        self.assertTrue(statements)
        for sql in statements:
            self.assertRegex(sql, r"^SELECT (name FROM sqlite_master|roles FROM rooms)")

    def test_verify_rejects_bad_address_before_launch(self):
        with (
            patch("subprocess.Popen", side_effect=AssertionError),
            self.assertRaisesRegex(ValueError, "Unknown role"),
        ):
            self.connect("--verify", role="guest")

    def test_verify_with_missing_sdk_withholds_config_and_paths(self):
        env = mail_check.isolated_env(self.root)
        venv = self.root / "blank"
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(venv)],
            env=env,
            cwd=self.root,
            check=True,
            timeout=30,
        )
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        # A parent-only module must not satisfy the server's -E -s environment.
        (self.root / "mcp.py").write_text("raise AssertionError()\n", encoding="utf8")
        env["PYTHONPATH"] = str(self.root)
        command = [
            str(python),
            "-X",
            "utf8",
            str(Path(link.__file__).resolve()),
            *self.reader,
            "--reply-only",
        ]
        original = self.db.read_bytes()
        plain = subprocess.check_output(command, env=env, cwd=self.root, timeout=15)
        configured = Path(json.loads(plain)["mcpServers"]["agent_mail"]["command"])
        # macOS can expand /var to /private/var. Compare the venv directory
        # without following bin/python's symlink to the base interpreter.
        self.assertTrue(configured.is_absolute())
        self.assertEqual(configured.name, python.name)
        self.assertTrue(configured.parent.samefile(python.parent))
        failed = subprocess.run(
            [*command, "--verify"],
            env=env,
            cwd=self.root,
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(failed.stdout, b"")
        report = json.loads(failed.stderr)
        self.assertEqual(report["code"], "missing_mcp_sdk")
        self.assertEqual(report["check"], "not_run")
        self.assertIn("PYTHONPATH", report["hint"])
        self.assertTrue(report["mcp_check"].endswith("link.py check --reply-only"))
        self.assertNotIn(str(self.root), str(report))
        self.assertNotIn(str(self.root.resolve()), str(report))
        self.assertNotIn("试验", str(report))
        self.assertEqual(self.db.read_bytes(), original)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_verified_config_is_identical_even_if_parent_disables_site(self):
        original = self.db.read_bytes()
        options = ["--reply-only", "--format", "codex"]
        expected = self.connect(*options)
        result = subprocess.run(
            [
                sys.executable,
                "-S",
                "-X",
                "utf8",
                str(Path(link.__file__).resolve()),
                *self.reader,
                *options,
                "--verify",
            ],
            cwd=self.root,
            env=mail_check.isolated_env(self.root),
            capture_output=True,
            check=True,
            encoding="utf8",
            timeout=70,
        )
        self.assertEqual(result.stdout, expected)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.db.read_bytes(), original)

    def test_verify_stops_on_failed_incomplete_or_timed_out_checks(self):
        incomplete = dict(
            scope="temporary",
            access="write",
            independent_mcp=dict(inbox="verified", reply="verified", send="verified"),
        )
        old_check = dict(
            incomplete,
            independent_mcp=dict(
                incomplete["independent_mcp"],
                reconnect="verified",
                retry="deduplicated",
                if_unanswered="verified",
                own_replies="verified",
                reply_lookup="verified",
                replies_to="advertised",
                replies_to_key="advertised",
                reply_key_filter="verified",
            ),
        )
        for outcome in [
            subprocess.CompletedProcess([], 1, b"", b"private traceback"),
            subprocess.CompletedProcess([], 0, b"{}", b""),
            subprocess.CompletedProcess([], 0, json.dumps(incomplete).encode(), b""),
            subprocess.CompletedProcess([], 0, json.dumps(old_check).encode(), b""),
            subprocess.TimeoutExpired("private command", 60),
        ]:
            with (
                self.subTest(outcome=outcome),
                patch("mail_check.subprocess.run", side_effect=[outcome]) as child,
                redirect_stdout(io.StringIO()) as output,
                self.assertRaisesRegex(ValueError, "MCP verification failed") as caught,
            ):
                link.main([*self.reader, "--verify", "--write"])
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn("private", str(caught.exception))
            self.assertIn("link.py check --write", str(caught.exception))
            args = child.call_args.args[0]
            self.assertEqual(args[0], sys.executable)
            self.assertEqual(args[1:6], ["-E", "-s", "-B", "-X", "utf8"])
            self.assertEqual(args[7:], ["check", "--write"])
            self.assertNotIn(str(self.db), args)
            self.assertNotIn("试验", args)
            self.assertNotIn("reader", args)

    def test_verify_requires_evidence_of_the_reply_parameter_for_every_role(self):
        checks = dict(
            inbox="verified",
            unanswered="verified",
            pending_replies="verified",
            recipient_wait="verified",
            pending_recipient_wait="verified",
            reply="disabled",
            send="disabled",
            replies_to="advertised",
            replies_to_key="advertised",
            status_keys="advertised",
            own_replies="advertised",
        )
        for access, flags in mail_check.ACCESS_FLAGS.items():
            result = checks.copy()
            if access != "read":
                result.update(
                    reply="verified",
                    reconnect="verified",
                    retry="deduplicated",
                    if_unanswered="verified",
                    own_replies="verified",
                )
            if access == "write":
                result.update(
                    send="verified",
                    reply_lookup="verified",
                    reply_filter="verified",
                    reply_key_filter="verified",
                    status_keys="verified",
                )
            complete = dict(scope="temporary", access=access, independent_mcp=result)
            child = subprocess.CompletedProcess(
                [], 0, json.dumps(complete).encode(), b""
            )
            with patch("mail_check.subprocess.run", return_value=child):
                self.assertEqual(self.connect("--verify", *flags), self.connect(*flags))
            with patch("mail_check.subprocess.run", return_value=child) as launch:
                with self.assertRaisesRegex(ValueError, "MCP verification failed"):
                    self.connect("--verify", "--read-sent", *flags)
                self.assertIn("--read-sent", launch.call_args.args[0])
                verified = dict(
                    complete, independent_mcp=dict(result, sent_question="verified")
                )
                launch.return_value = subprocess.CompletedProcess(
                    [], 0, json.dumps(verified).encode(), b""
                )
                with self.assertRaisesRegex(ValueError, "MCP verification failed"):
                    self.connect("--verify", "--read-sent", *flags)
                verified["independent_mcp"]["sent_question_batch"] = "verified"
                launch.return_value = subprocess.CompletedProcess(
                    [], 0, json.dumps(verified).encode(), b""
                )
                self.assertEqual(
                    self.connect("--verify", "--read-sent", *flags),
                    self.connect("--read-sent", *flags),
                )
            for field in (
                "unanswered",
                "pending_replies",
                "recipient_wait",
                "pending_recipient_wait",
                "status_keys",
            ):
                if result[field] != "verified":
                    continue
                weak = dict(complete, independent_mcp={**result, field: "advertised"})
                child = subprocess.CompletedProcess(
                    [], 0, json.dumps(weak).encode(), b""
                )
                with (
                    self.subTest(access=access, advertised=field),
                    patch("mail_check.subprocess.run", return_value=child),
                    self.assertRaises(ValueError),
                ):
                    self.connect("--verify", *flags)
            for field in {
                "unanswered",
                "pending_replies",
                "recipient_wait",
                "pending_recipient_wait",
                "replies_to",
                "replies_to_key",
                "status_keys",
                "reply_key_filter",
                "if_unanswered",
                "own_replies",
            } & result.keys():
                partial = result.copy()
                del partial[field]
                old = dict(scope="temporary", access=access, independent_mcp=partial)
                child = subprocess.CompletedProcess(
                    [], 0, json.dumps(old).encode(), b""
                )
                with (
                    self.subTest(access=access, missing=field),
                    patch("mail_check.subprocess.run", return_value=child),
                    redirect_stdout(io.StringIO()) as output,
                    self.assertRaisesRegex(ValueError, "MCP verification failed"),
                ):
                    link.main([*self.reader, "--verify", *flags])
                self.assertEqual(output.getvalue(), "")

    def test_verify_rebuilds_only_known_errors_for_the_requested_access(self):
        def encoded(report):
            return json.dumps(report).encode("ascii")

        for stage, timed_out, options in (
            ("open_session", False, []),
            ("reply_schema", False, []),
            ("reply_schema", False, ["--reply-only"]),
            ("reply_schema", False, ["--write"]),
            ("key_schema", False, []),
            ("key_schema", True, ["--reply-only"]),
            ("key_schema", False, ["--write"]),
            ("key_scope", False, []),
            ("key_scope", True, ["--reply-only"]),
            ("key_scope", False, ["--write"]),
            ("unanswered_schema", False, []),
            ("unanswered", False, []),
            ("unanswered", True, ["--reply-only"]),
            ("unanswered", False, ["--write"]),
            ("pending_replies_schema", False, []),
            ("pending_replies", False, []),
            ("pending_replies", True, ["--reply-only"]),
            ("pending_replies", False, ["--write"]),
            ("recipient_wait_schema", False, []),
            ("recipient_wait", False, []),
            ("recipient_wait", True, ["--reply-only"]),
            ("recipient_wait", False, ["--write"]),
            ("pending_recipient_wait", False, []),
            ("pending_recipient_wait", True, ["--reply-only"]),
            ("pending_recipient_wait", False, ["--write"]),
            ("recover_by_keys", False, ["--write"]),
            ("own_replies", False, []),
            ("own_replies", True, ["--reply-only"]),
            ("own_replies", False, ["--write"]),
            ("if_unanswered", False, ["--reply-only"]),
            ("if_unanswered", True, ["--write"]),
            ("retry_reply", True, ["--reply-only"]),
            ("reply_key_filter", False, ["--write"]),
            ("verify_receipts", False, ["--write"]),
        ):
            report = mail_check.CheckFailed(stage, timed_out=timed_out).report
            child = subprocess.CompletedProcess([], 1, b"", encoded(report) + b"\r\n")
            with (
                self.subTest(stage=stage),
                patch("mail_check.subprocess.run", return_value=child),
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(link.CliError) as caught,
            ):
                link.main([*self.reader, "--verify", *options])
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(caught.exception.report, report)
            self.assertNotIn(str(self.root), str(caught.exception.report))

        good = mail_check.CheckFailed("open_session", timed_out=False).report
        private = "private child log"
        for code, stdout, stderr in (
            (1, b"", encoded(dict(good, hint=private))),
            (1, b"", encoded(dict(good, error=private))),
            (1, b"", encoded(dict(good, stage=[private]))),
            (1, b"", encoded(dict(good, extra=private))),
            (1, b"", b'{"hint": "private child log", ' + encoded(good)[1:]),
            (1, b"", encoded(good) + b"\nprivate child log"),
            (1, b"private child log", encoded(good)),
            (2, b"", encoded(good)),
            (
                1,
                b"",
                encoded(mail_check.CheckFailed("reply_filter", timed_out=False).report),
            ),
            (
                1,
                b"",
                encoded(mail_check.BatchCheckFailed("reply", timed_out=False).report),
            ),
            (1, b"", b'{"code":"missing_mcp_sdk","hint":"private child log"}'),
        ):
            child = subprocess.CompletedProcess([], code, stdout, stderr)
            with (
                self.subTest(child=child),
                patch("mail_check.subprocess.run", return_value=child),
                redirect_stdout(io.StringIO()) as output,
                self.assertRaisesRegex(ValueError, "MCP verification failed") as caught,
            ):
                link.main([*self.reader, "--verify"])
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn(private, str(caught.exception))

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
        for args in (("--dsh",), ("--write", "--batch")):
            with (
                self.subTest(args=args),
                patch("mail_check.find_spec", return_value=None),
                patch(
                    "mail_check.tempfile.TemporaryDirectory", side_effect=AssertionError
                ),
                patch("subprocess.Popen", side_effect=AssertionError),
                self.assertRaisesRegex(ValueError, "optional MCP SDK"),
            ):
                run("check", *args)

    def test_missing_sdk_cli_gives_manual_steps_for_the_requested_access(self):
        repo = Path(__file__).resolve().parents[1]
        windows = os.name == "nt"
        python = "./.venv/Scripts/python.exe" if windows else "./.venv/bin/python"
        self.assertTrue((repo / "requirements-mcp.txt").is_file())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for access, dsh in [
                ([], []),
                (["--reply-only"], ["--dsh", "exchange"]),
                (["--write"], ["--dsh", "patch"]),
                (["--write", "--batch"], []),
                (["--read-sent"], []),
            ]:
                with self.subTest(access=access):
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-E",
                            "-B",
                            "-S",
                            str(repo / "link.py"),
                            "check",
                            *access,
                            *dsh,
                        ],
                        env=mail_check.isolated_env(root),
                        cwd=root,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=15,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, b"")
                    self.assertEqual(len(result.stderr.splitlines()), 1)
                    report = json.loads(result.stderr)
                    self.assertIn("optional MCP SDK", report["error"])
                    self.assertEqual(report["code"], "missing_mcp_sdk")
                    self.assertEqual(report["check"], "not_run")
                    self.assertTrue(report["mailbox_demo"].endswith(" link.py demo"))
                    self.assertEqual(
                        report["setup"],
                        [
                            ("py -3.11" if windows else "python3.11")
                            + " -m venv .venv",
                            f"{python} -m pip install -r requirements-mcp.txt",
                        ],
                    )
                    self.assertEqual(
                        report["mcp_check"].split(),
                        [python, "link.py", "check", *access],
                    )
                    self.assertNotIn("--dsh", str(report))
                    self.assertNotIn(str(repo), str(report))
                    self.assertNotIn(str(root), str(report))
            self.assertEqual(list(root.iterdir()), [])

    def test_broken_sdk_is_not_reported_as_absent(self):
        with (
            patch("mail_check.find_spec", return_value=object()),
            patch("mail_check.round_trip", side_effect=ImportError("private path")),
            self.assertRaisesRegex(ValueError, "^Temporary MCP check failed") as caught,
        ):
            run("check")
        self.assertNotIn("private path", str(caught.exception))

    def test_check_broken_import_has_a_safe_cli_diagnostic(self):
        for options in ([], ["--reply-only"], ["--write"], ["--write", "--batch"]):
            with self.subTest(options=options):
                self.assert_broken_import(options)

    def assert_broken_import(self, options):
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            broken = root / "mcp.py"
            broken.write_text("raise ImportError('private debug data ' + __file__)")
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-S",
                    str(repo / "link.py"),
                    "check",
                    *options,
                ],
                env=dict(mail_check.isolated_env(root), PYTHONPATH=str(root)),
                cwd=root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(len(result.stderr.splitlines()), 1)
            report = json.loads(result.stderr)
            self.assertEqual(set(report), {"error", "code", "check", "stage", "hint"})
            expected = (
                "batch_check_failed" if "--batch" in options else "mcp_check_failed"
            )
            self.assertEqual(report["code"], expected)
            self.assertEqual(report["check"], "failed")
            self.assertEqual(report["stage"], "open_session")
            self.assertIn("requirements-mcp.txt", report["hint"])
            for sensitive in ("private debug data", str(root), str(repo), "Traceback"):
                self.assertNotIn(sensitive, " ".join(report.values()))
            self.assertEqual(list(root.iterdir()), [broken])

    def test_inbox_requires_an_optional_integer_parent_before_reading(self):
        parent = dict(replies_to=dict(type="integer"))
        valid = dict(properties=dict(parent, replies_to_key=dict(type="string")))
        for schema in (
            {},
            dict(properties=None),
            dict(properties={"only": {}}),
            dict(properties={"replies_to": "private data"}),
            dict(properties={"replies_to": {"type": "string"}}),
            dict(properties=parent),
            dict(properties=dict(parent, replies_to_key=dict(type="integer"))),
            dict(valid, required=["replies_to_key"]),
            dict(valid, required=["replies_to"]),
            dict(valid, required=[["replies_to"]]),
            dict(valid, required="private data"),
        ):
            tools = [
                SimpleNamespace(
                    name=name, inputSchema=valid if name != "inbox" else schema
                )
                for name in ("inbox", "resume", "status")
            ]
            listing = AsyncMock(return_value=SimpleNamespace(tools=tools))
            reader = SimpleNamespace(list_tools=listing)
            with (
                self.subTest(schema=schema),
                patch("mail_check.find_spec", return_value=object()),
                patch("mail_check.isolated_mailbox"),
                patch("mail_check.client", return_value=nullcontext(reader)),
                patch("mail_check.call", side_effect=AssertionError) as call,
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(link.CliError) as caught,
            ):
                link.main(["check"])
            listing.assert_awaited_once_with()
            call.assert_not_called()
            self.assertEqual(output.getvalue(), "")
            report = caught.exception.report
            self.assertEqual(report["stage"], "reply_schema")
            self.assertIn("replies_to", report["hint"])
            self.assertNotIn("private data", str(report))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_sent_questions_check_rejects_reordered_originals(self):
        call = mail_check.call
        batches = []

        async def sorted_questions(session, operation, **arguments):
            data = await call(session, operation, **arguments)
            if operation == "sent_question" and "message_ids" in arguments:
                batches.append(arguments["message_ids"])
                data["messages"].sort(key=lambda row: row["id"])
            return data

        with (
            patch("mail_check.call", new=sorted_questions),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(link.CliError) as caught,
        ):
            link.main(["check", "--read-sent"])
        self.assertEqual(len(batches), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(caught.exception.report["stage"], "sent_question")
        self.assertNotIn("Next review?", str(caught.exception.report))

    def test_reader_rejects_bad_optional_schemas_before_tool_calls(self):
        items = dict(type="string", minLength=1, maxLength=128)
        keys = dict(
            type="array", items=items, minItems=1, maxItems=100, uniqueItems=True
        )
        flag = dict(type="boolean", default=False)
        author = dict(type="string", minLength=1, maxLength=64)
        wait = dict(type="integer", minimum=1, maximum=240)
        for field, bad in (
            ("keys", None),
            ("keys", "private schema"),
            ("keys", dict(keys, type="string")),
            ("keys", dict(keys, items=dict(items, type="integer"))),
            ("keys", dict(keys, items=dict(items, maxLength=1))),
            ("keys", dict(keys, maxItems=1)),
            ("keys", dict(keys, minItems=True)),
            ("keys", dict(keys, uniqueItems=1)),
            ("keys", "required"),
            *(
                (field, bad)
                for field in ("unanswered", "pending_replies")
                for bad in (
                    None,
                    "private schema",
                    dict(flag, type="string"),
                    dict(type="boolean"),
                    dict(flag, default=True),
                    dict(flag, default=0),
                    "required",
                )
            ),
            ("replies_from", None),
            ("replies_from", "required"),
            ("replies_from", dict(author, type="integer")),
            ("replies_from", dict(author, minLength=True)),
            ("replies_from", dict(author, maxLength=64.0)),
            ("replies_from", dict(author, maxLength=63)),
            ("wait", None),
            ("wait", "required"),
            ("wait", dict(wait, type="number")),
            ("wait", dict(wait, minimum=True)),
            ("wait", dict(wait, maximum=240.0)),
            ("wait", dict(wait, maximum=241)),
        ):
            schemas = dict(
                inbox=dict(
                    properties=dict(
                        replies_to=dict(type="integer"),
                        replies_to_key=dict(type="string"),
                        unanswered=flag,
                        pending_replies=flag,
                        replies_from=author,
                        wait=wait,
                    )
                ),
                resume={},
                status=dict(properties=dict(own_replies=flag, keys=keys)),
            )
            schema = schemas["status" if field == "keys" else "inbox"]
            if bad is None:
                del schema["properties"][field]
            elif bad == "required":
                schema["required"] = [field]
            else:
                schema["properties"][field] = bad
            tools = [SimpleNamespace(name=n, inputSchema=s) for n, s in schemas.items()]
            reader = SimpleNamespace(
                list_tools=AsyncMock(return_value=SimpleNamespace(tools=tools))
            )
            with (
                self.subTest(field=field, bad=bad),
                patch("mail_check.find_spec", return_value=object()),
                patch("mail_check.isolated_mailbox"),
                patch("mail_check.client", return_value=nullcontext(reader)),
                patch("mail_check.call", side_effect=AssertionError) as call,
                self.assertRaises(link.CliError) as caught,
            ):
                run("check")
            call.assert_not_called()
            report = caught.exception.report
            stage = {
                "keys": "key_schema",
                "unanswered": "unanswered_schema",
                "pending_replies": "pending_replies_schema",
            }.get(field, "recipient_wait_schema")
            self.assertEqual(report["stage"], stage)
            self.assertIn(field, report["hint"])
            self.assertNotIn("private schema", str(report))

    def test_unanswered_requires_the_pending_body_and_only_the_answered_id(self):
        pending = dict(
            id=3, source="sender", to=["reader"], reply_to=None, text="Test question"
        )
        page = dict(
            room="demo",
            role="reader",
            access="read",
            messages=[pending],
            answered_ids=[1],
        )
        for wrong in (
            dict(answered_ids=[]),
            dict(answered_ids=[True]),
            dict(answered_ids=[3]),
            dict(messages=[]),
            dict(messages=[pending, dict(pending, id=1)]),
            dict(messages=[dict(pending, text="wrong")]),
            dict(messages=[dict(pending, id=3.0)]),
            dict(role="sender"),
            dict(next_after=3),
        ):
            with (
                self.subTest(wrong=wrong),
                patch("mail_check.call", return_value=dict(page, **wrong)) as call,
                self.assertRaises(ValueError),
            ):
                asyncio.run(mail_check._check_unanswered(None, "read", 3, 1))
            call.assert_awaited_once_with(None, "inbox", only=[3, 1], unanswered=True)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_read_check_rejects_a_server_ignoring_unanswered(self):
        call = mail_check.call
        observed = []

        async def ignore_filter(session, operation, **args):
            if operation == "inbox" and args.pop("unanswered", False):
                page = await call(session, operation, **args)
                observed.extend(page["messages"])
                return page
            return await call(session, operation, **args)

        with (
            patch("mail_check.call", new=ignore_filter),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(link.CliError) as caught,
        ):
            link.main(["check"])
        self.assertEqual(output.getvalue(), "")
        self.assertEqual([row["id"] for row in observed], [3, 1])
        report = caught.exception.report
        self.assertEqual(report["stage"], "unanswered")
        self.assertIn("unanswered", report["hint"])
        for row in observed:
            self.assertNotIn(row["text"], str(report))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_unanswered_check_detects_a_silent_acknowledgment(self):
        factory = mail_check.isolated_mailbox
        observed = []

        def change_receipt(root):
            local = factory(root)

            def invoke(*args, **kwargs):
                if args[0] == "statuses" and "sender" in args:
                    observed.append(local("ack", "demo", args[2], "--as", "reader"))
                return local(*args, **kwargs)

            return invoke

        with (
            patch("mail_check.isolated_mailbox", new=change_receipt),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check")
        self.assertEqual([item["status"] for item in observed], ["acknowledged"])
        self.assertEqual(caught.exception.report["stage"], "unanswered")
        self.assertNotIn("Test question", str(caught.exception.report))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_read_check_rejects_history_in_place_of_pending_replies(self):
        call = mail_check.call
        history = []

        async def ignore_filter(session, operation, **args):
            ignored = args.pop("pending_replies", False)
            page = await call(session, operation, **args)
            if ignored:
                history.extend(page["messages"])
            return page

        with (
            patch("mail_check.call", new=ignore_filter),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(link.CliError) as caught,
        ):
            link.main(["check"])
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(len(history), 3)
        report = caught.exception.report
        self.assertEqual(report["stage"], "pending_replies")
        self.assertIn("handled_ids", report["hint"])
        for row in history:
            self.assertNotIn(row["text"], str(report))

    def test_pending_reply_check_requires_one_filtered_page_by_id_and_key(self):
        pending = dict(id=6, source="docs", to=["reader"], reply_to=4, text="Ready")
        page = dict(room="demo", role="reader", access="read", messages=[pending])
        exact = dict(page, handled_ids=[7, 5])
        for wrong in (
            dict(page, messages=[dict(pending, id=5)]),
            dict(page, next_after=6),
            exact,
        ):
            for position in (1, 2):
                results = [exact, page, page]
                results[position] = wrong
                local = Mock(side_effect=[dict(id=7), {}, dict(id=8)])
                with (
                    self.subTest(wrong=wrong, position=position),
                    patch("mail_check.call", side_effect=results) as read,
                    self.assertRaisesRegex(ValueError, "Unexpected pending reply page"),
                ):
                    asyncio.run(
                        mail_check._check_pending_replies(
                            None, "read", local, 5, pending
                        )
                    )
                selector = (
                    dict(replies_to=4)
                    if position == 1
                    else dict(replies_to_key="review")
                )
                read.assert_awaited_with(
                    None, "inbox", **selector, pending_replies=True, limit=1
                )

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_pending_reply_check_detects_a_silent_acknowledgment(self):
        call = mail_check.call
        observed = {}

        async def acknowledge_after_read(session, operation, **args):
            page = await call(session, operation, **args)
            if args.get("pending_replies") and "only" in args:
                states = await call(
                    session, "status", message_ids=args["only"], own_replies=True
                )
                observed.update(page=page, states=states["statuses"])
            if args.get("pending_replies") and "replies_to_key" in args:
                [reply] = page["messages"]
                ack = await call(session, "acknowledge", message_id=reply["id"])
                observed["ack"] = ack["status"]
            return page

        with (
            patch("mail_check.call", new=acknowledge_after_read),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check", "--reply-only")
        self.assertEqual(observed["ack"], "acknowledged")
        states = {r["id"]: r["recipients"]["reader"] for r in observed["states"]}
        self.assertCountEqual(states.values(), ["pending", "answered", "acknowledged"])
        page = observed["page"]
        self.assertEqual(states[page["messages"][0]["id"]], "pending")
        self.assertEqual(
            page["handled_ids"], [mid for mid in states if states[mid] != "pending"]
        )
        self.assertEqual(caught.exception.report["stage"], "pending_replies")
        self.assertNotIn(page["messages"][0]["text"], str(caught.exception.report))

    def test_acknowledgment_must_match_the_exact_question_and_role(self):
        question = dict(
            id=1, recipients={"reader": "pending"}, reply_ids={"reader": []}
        )
        expected = dict(id=1, role="reader", status="acknowledged")
        for wrong in (
            dict(id=2),
            dict(id=True),
            dict(id=1.0),
            dict(role="other"),
            dict(status="pending"),
        ):
            local = Mock()
            with (
                self.subTest(wrong=wrong),
                patch("mail_check.call", return_value=expected | wrong) as ack,
                self.assertRaisesRegex(ValueError, "Unexpected acknowledgment"),
            ):
                asyncio.run(mail_check._check_acknowledgment(None, local, question, []))
            ack.assert_awaited_once_with(None, "acknowledge", message_id=1)
            local.assert_not_called()

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_acknowledgment_must_change_only_the_question_before_reply(self):
        call = mail_check.call
        for mode, extra in (("--reply-only", False), ("--write", True)):
            attempts = []
            pending = []
            written = []

            async def misdirect(session, operation, **args):
                if operation == "reply":
                    attempts.append("reply")
                if operation == "acknowledge":
                    attempts.append("ack")
                    mid = args["message_id"]
                    if not extra:
                        # A subsequent reply could hide this missing write.
                        return dict(id=mid, role="reader", status="acknowledged")
                    result = await call(
                        session, operation, message_ids=[mid, pending[-1]]
                    )
                    target, other = result["receipts"]
                    written.append(other)
                    return target
                result = await call(session, operation, **args)
                if (
                    operation == "inbox"
                    and args.get("pending_replies")
                    and args.get("wait")
                ):
                    pending.append(result["messages"][0]["id"])
                return result

            with (
                self.subTest(mode=mode),
                patch("mail_check.call", new=misdirect),
                redirect_stdout(io.StringIO()) as output,
            ):
                with self.assertRaises(link.CliError) as caught:
                    link.main(["check", mode])
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(attempts, ["ack"])
                self.assertTrue(pending)
                if extra:
                    self.assertEqual(
                        written,
                        [dict(id=pending[-1], role="reader", status="acknowledged")],
                    )
                report = caught.exception.report
                self.assertEqual(report["stage"], "acknowledge")
                self.assertEqual(report["code"], "mcp_check_failed")
                self.assertNotIn("Test question", str(report))

    def test_recipient_wait_checks_timeout_both_selectors_and_receipts(self):
        answer = dict(id=6, reply_to=4, source="docs", to=["reader"], text="Docs ready")
        data = dict(room="demo", role="reader", access="read", messages=[answer])

        def error(report):
            return SimpleNamespace(isError=True, structuredContent=report)

        def page(**changes):
            return SimpleNamespace(
                isError=False, structuredContent=dict(data, **changes)
            )

        def probe(first=None, by_id=None, by_key=None, acknowledged=None, elapsed=1):
            results = [
                first or error(link.REPLY_TIMEOUT),
                by_id or page(),
                by_key or page(),
            ]
            session = SimpleNamespace(call_tool=AsyncMock(side_effect=results))
            rows = [dict(id=i) for i in (4, 5, 6)]
            for mid in (5, 6):
                state = "acknowledged" if acknowledged == mid else "pending"
                rows.append(dict(id=mid, recipients={"reader": state}))
            local = Mock(side_effect=rows)
            with patch("mail_check.monotonic", side_effect=[0, elapsed]):
                asyncio.run(mail_check._check_recipient_wait(session, "read", local))
            return session.call_tool.await_args_list

        selection = dict(replies_from="docs", limit=1)
        self.assertEqual(
            probe(),
            [
                call("inbox", dict(selection, replies_to=4, wait=1)),
                call("inbox", dict(selection, replies_to=4, wait=2)),
                call("inbox", dict(selection, replies_to_key="review", wait=2)),
            ],
        )
        for wrong in (
            dict(elapsed=0.999),
            dict(first=page(messages=[])),
            dict(first=error(link.LOOKUP_UNAVAILABLE)),
            dict(by_id=page(messages=[dict(answer, source="dev")])),
            dict(by_key=page(next_after=6)),
            dict(by_key=page(messages=[dict(answer, reply_to=4.0)])),
            dict(acknowledged=5),
            dict(acknowledged=6),
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                probe(**wrong)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_read_check_rejects_an_ignored_recipient_without_disclosing_mail(self):
        from mcp import ClientSession

        original = ClientSession.call_tool
        early = []

        async def ignore_recipient(session, operation, arguments):
            arguments = arguments.copy()
            ignored = arguments.pop("replies_from", None)
            result = await original(session, operation, arguments)
            if ignored:
                early.extend(result.structuredContent["messages"])
            return result

        with (
            patch.object(ClientSession, "call_tool", new=ignore_recipient),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(link.CliError) as failure,
        ):
            link.main(["check"])
        self.assertEqual(output.getvalue(), "")
        self.assertEqual([row["source"] for row in early], ["dev"])
        report = failure.exception.report
        self.assertEqual(report["stage"], "recipient_wait")
        self.assertNotIn(early[0]["text"], str(report))

    def test_pending_recipient_wait_checks_timeout_both_selectors_and_receipts(self):
        answer = dict(
            id=9, reply_to=4, source="dev", to=["reader"], text="Final review ready"
        )
        data = dict(room="demo", role="reader", access="read", messages=[answer])
        fresh = SimpleNamespace(isError=False, structuredContent=data)
        timeout = SimpleNamespace(isError=True, structuredContent=link.REPLY_TIMEOUT)
        old = dict(
            id=5, recipients={"reader": "acknowledged"}, reply_ids={"reader": []}
        )
        new = dict(id=9, recipients={"reader": "pending"}, reply_ids={"reader": []})

        def probe(first=timeout, by_id=fresh, by_key=fresh, latest=new, elapsed=1):
            session = SimpleNamespace(
                call_tool=AsyncMock(side_effect=[first, by_id, by_key])
            )
            local = Mock(side_effect=[dict(id=9), dict(statuses=[old, latest])])
            with patch("mail_check.monotonic", side_effect=[0, elapsed]):
                snapshot = asyncio.run(
                    mail_check._check_pending_recipient_wait(
                        session, "read", local, 4, [old]
                    )
                )
            self.assertEqual(snapshot, [old, new])
            local.assert_called_with(
                "statuses", "demo", "5", "9", "--as", "reader", "--own-replies"
            )
            return session.call_tool.await_args_list

        selection = dict(replies_from="dev", pending_replies=True, limit=1)
        self.assertEqual(
            probe(),
            [
                call("inbox", dict(selection, replies_to_key="review", wait=1)),
                call("inbox", dict(selection, replies_to=4, wait=2)),
                call("inbox", dict(selection, replies_to_key="review", wait=2)),
            ],
        )
        for wrong in (
            dict(elapsed=0),
            dict(first=fresh),
            dict(by_id=timeout),
            dict(
                by_key=SimpleNamespace(
                    isError=False, structuredContent=dict(data, next_after=9)
                )
            ),
            dict(latest=dict(new, recipients={"reader": "acknowledged"})),
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                probe(**wrong)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_recipient_wait_rejects_handled_replies_by_id_and_key(self):
        from mcp import ClientSession

        original = ClientSession.call_tool

        async def ignore_pending(session, operation, arguments):
            combined = (
                operation == "inbox"
                and arguments.get("pending_replies")
                and arguments.get("wait")
                and arguments.get("replies_from") == "dev"
                and selector in arguments
            )
            if combined:
                arguments = arguments.copy()
                del arguments["pending_replies"]
            result = await original(session, operation, arguments)
            if combined:
                stale.extend(result.structuredContent["messages"])
            elif "only" in arguments and arguments.get("pending_replies"):
                handled.extend(result.structuredContent["handled_ids"])
            return result

        for selector in ("replies_to", "replies_to_key"):
            with self.subTest(selector=selector):
                handled, stale = [], []
                with (
                    patch.object(ClientSession, "call_tool", new=ignore_pending),
                    redirect_stdout(io.StringIO()) as output,
                    self.assertRaises(link.CliError) as failure,
                ):
                    link.main(["check"])
                self.assertEqual(output.getvalue(), "")
                self.assertEqual([row["source"] for row in stale], ["dev"])
                self.assertIn(stale[0]["id"], handled)
                report = failure.exception.report
                self.assertEqual(report["stage"], "pending_recipient_wait")
                self.assertNotIn(stale[0]["text"], str(report))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_read_check_requires_a_working_sender_scoped_key_lookup(self):
        original = mail_check.call
        probes = []

        async def foreign_receipt(session, operation, **args):
            data = await original(session, operation, **args)
            if "keys" in args:
                probes.append((operation, args, data["statuses"][0].copy()))
                data["statuses"][0] = {"index": 0, "id": 1, "text": "private receipt"}
            return data

        with (
            patch("mail_check.call", new=foreign_receipt),
            self.assertRaises(link.CliError) as failure,
        ):
            run("check")
        self.assertEqual(
            probes,
            [
                (
                    "status",
                    dict(keys=["question", "unused"], details=True),
                    dict(index=0, code="lookup_not_found"),
                )
            ],
        )
        self.assertEqual(failure.exception.report["stage"], "key_scope")
        self.assertNotIn("private receipt", str(failure.exception.report))

    def test_key_recovery_rejects_wrong_receipts_before_reading_messages(self):
        first = dict(id=3, source="reviewer", to=["lead"], text="Two", reply_to=2)
        last = dict(first, id=5, text="One", reply_to=1)
        pairs = [("second", first), ("first", last)]
        newer = dict(
            index=0,
            id=2,
            reply_to=None,
            recipients={"reviewer": "answered"},
            reply_ids={"reviewer": [3]},
        )
        missing = dict(index=1, code="lookup_not_found")
        older = dict(newer, index=2, id=1, reply_ids={"reviewer": [5]})
        for rows in (
            [newer, older],
            [older, missing, newer],
            [newer, dict(missing, index=True), older],
            [newer, dict(missing, code="lookup_unavailable"), older],
            [newer, missing, dict(older, id=True)],
            [newer, missing, dict(older, reply_ids={"reviewer": [3]})],
            [newer, missing, dict(older, reply_ids={"reviewer": [5.0]})],
            [newer, missing, dict(older, key="private key")],
        ):
            with (
                self.subTest(rows=rows),
                patch("mail_check.call", return_value=dict(statuses=rows)) as call,
                self.assertRaisesRegex(ValueError, "receipts by key"),
            ):
                asyncio.run(mail_check._check_key_recovery(None, "read", pairs))
            call.assert_awaited_once_with(
                None, "status", keys=["second", "note", "first"], details=True
            )

        status = dict(statuses=[newer, missing, older])
        for messages in (
            [last, first],
            [first, last, first],
            [first, dict(last, reply_to=True)],
            [first, dict(last, text="wrong")],
        ):
            page = dict(room="demo", role="lead", access="read", messages=messages)
            with (
                self.subTest(messages=messages),
                patch("mail_check.call", side_effect=[status, page]) as call,
                self.assertRaisesRegex(ValueError, "answers by key"),
            ):
                asyncio.run(mail_check._check_key_recovery(None, "read", pairs))
            call.assert_awaited_with(None, "inbox", only=[3, 5])

    def test_conditional_reply_requires_an_optional_boolean_off_by_default(self):
        inbox = dict(
            properties=dict(
                replies_to=dict(type="integer"), replies_to_key=dict(type="string")
            )
        )
        valid = dict(type="boolean", default=False)
        for spec, required in (
            (None, []),
            ("private", []),
            (dict(valid, type="string"), []),
            (dict(type="boolean"), []),
            (dict(valid, default=0), []),
            (dict(valid, default=True), []),
            (valid, ["if_unanswered"]),
        ):
            reply = dict(
                properties={} if spec is None else dict(if_unanswered=spec),
                required=required,
            )
            tools = [
                SimpleNamespace(
                    name=name, inputSchema=reply if name == "reply" else inbox
                )
                for name in ("inbox", "resume", "status", "reply", "acknowledge")
            ]
            reader = SimpleNamespace(
                list_tools=AsyncMock(return_value=SimpleNamespace(tools=tools))
            )
            with (
                self.subTest(spec=spec, required=required),
                patch("mail_check.find_spec", return_value=object()),
                patch("mail_check.isolated_mailbox"),
                patch("mail_check.client", return_value=nullcontext(reader)),
                patch("mail_check.call", side_effect=AssertionError) as call,
                self.assertRaises(link.CliError) as caught,
            ):
                run("check", "--reply-only")
            call.assert_not_called()
            self.assertEqual(caught.exception.report["stage"], "if_unanswered")
            self.assertNotIn("private", str(caught.exception.report))

    def test_write_timeout_keeps_the_active_retry_stage(self):
        wait_for = asyncio.wait_for
        attempts = []

        async def stall_on_retry(session, operation, **args):
            attempts.append(operation)
            if len(attempts) == 1:
                return dict(id=1, duplicate=False)
            await asyncio.Future()

        with (
            patch("mail_check.find_spec", return_value=object()),
            patch("mail_check.isolated_mailbox"),
            patch("mail_check.client", return_value=nullcontext(None)),
            patch("mail_check.call", new=stall_on_retry),
            patch(
                "mail_check.asyncio.wait_for", new=lambda task, _: wait_for(task, 0.1)
            ),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check", "--write")
        self.assertEqual(attempts, ["send", "send"])
        report = caught.exception.report
        self.assertEqual(report["code"], "mcp_check_timeout")
        self.assertEqual(report["stage"], "retry_send")
        self.assertNotIn("Test question", str(report))

    def test_batch_timeout_keeps_the_stage_of_the_cancelled_task(self):
        wait_for = asyncio.wait_for

        async def stall(*args, **kwargs):
            await asyncio.Future()

        with (
            patch("mail_check.find_spec", return_value=object()),
            patch("mail_check.isolated_mailbox"),
            patch("mail_check.client", return_value=nullcontext(None)),
            patch("mail_check.call", new=stall),
            patch(
                "mail_check.asyncio.wait_for", new=lambda task, _: wait_for(task, 0.1)
            ),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check", "--write", "--batch")
        report = caught.exception.report
        self.assertEqual(report["code"], "batch_check_timeout")
        self.assertEqual(report["stage"], "send_questions")
        self.assertIn("check --write", report["hint"])

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_batch_diagnostic_distinguishes_recovery_from_receipt_failure(self):
        call = mail_check.call
        for stage, expected_acks in (
            ("own_replies", 0),
            ("recover_replies", 0),
            ("acknowledge", 1),
            ("recover_after_ack", 1),
            ("recover_by_keys", 1),
            ("retry_ack", 2),
        ):
            acknowledgments = []

            async def corrupt(session, operation, **arguments):
                if operation == "acknowledge":
                    acknowledgments.append(arguments)
                    if stage == "acknowledge":
                        # No initial write. A retry could otherwise hide this.
                        return None
                data = await call(session, operation, **arguments)
                if stage == "own_replies" and arguments.get("own_replies"):
                    data["statuses"].reverse()
                if stage == "recover_by_keys" and "keys" in arguments:
                    data["statuses"][1] = dict(index=1, id=4, text="private receipt")
                recovery = "recover_after_ack" if acknowledgments else "recover_replies"
                if (
                    operation == "inbox"
                    and data["role"] == "lead"
                    and stage == recovery
                ):
                    data["messages"][0]["reply_to"] = data["messages"][1]["reply_to"]
                if operation == "acknowledge" and len(acknowledgments) == 2:
                    data["receipts"][0]["status"] = "private receipt"
                return data

            with self.subTest(stage=stage), patch("mail_check.call", new=corrupt):
                with self.assertRaises(link.CliError) as caught:
                    run("check", "--write", "--batch")
                report = caught.exception.report
                self.assertEqual(report["stage"], stage)
                self.assertEqual(report["code"], "batch_check_failed")
                self.assertEqual(len(acknowledgments), expected_acks)
                self.assertNotIn("private receipt", str(report))
                self.assertNotIn("Tests passed.", str(report))
                self.assertNotIn("batch_mcp", report)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_batch_check_rejects_equal_numbers_of_the_wrong_type_on_retry(self):
        call = mail_check.call
        for field, stage, expected_acks in (
            ("reply_id", "retry_reply", 0),
            ("duplicate", "retry_reply", 0),
            ("receipt_id", "retry_ack", 2),
        ):
            acks = changes = 0

            async def substitute(session, operation, **arguments):
                nonlocal acks, changes
                data = await call(session, operation, **arguments)
                if operation == "reply" and data["duplicate"] is True:
                    if field == "reply_id":
                        data["id"] = float(data["id"])
                        changes += 1
                    if field == "duplicate":
                        data["duplicate"] = 1
                        changes += 1
                if operation == "acknowledge":
                    acks += 1
                    if field == "receipt_id" and acks == 2:
                        row = data["receipts"][-1]
                        row["id"] = float(row["id"])
                        changes += 1
                return data

            with self.subTest(field=field), patch("mail_check.call", new=substitute):
                with self.assertRaises(link.CliError) as caught:
                    run("check", "--write", "--batch")
                self.assertEqual((changes, acks), (1, expected_acks))
                report = caught.exception.report
                self.assertEqual(report["code"], "batch_check_failed")
                self.assertEqual(report["stage"], stage)
                self.assertNotIn("batch_mcp", report)

    def test_new_batch_messages_need_integer_ids_and_a_boolean_flag(self):
        new = dict(id=1, duplicate=False)
        self.assertEqual(mail_check._new_review_id(new), 1)
        for wrong in (
            dict(id=True),
            dict(id=1.0),
            dict(id=0),
            dict(id=2**63),
            dict(duplicate=0),
            dict(duplicate=True),
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                mail_check._new_review_id(new | wrong)

    def test_batch_check_rejects_ambiguous_ids_and_incorrect_answers(self):
        reviews = {1: ("First?", "One"), 2: ("Second?", "Two")}

        def statuses(group):
            return [
                dict(
                    id=mid,
                    recipients={"reviewer": "answered"},
                    reply_ids={"reviewer": ids},
                )
                for mid, ids in ((1, group), (2, [3]))
            ]

        for group in ([], [5, 6], [3], [5.0], [True], [1], [2**63]):
            with (
                self.subTest(ids=group),
                patch(
                    "mail_check.call", return_value=dict(statuses=statuses(group))
                ) as call,
                self.assertRaises(ValueError),
            ):
                asyncio.run(mail_check._recover_replies(None, reviews))
            call.assert_awaited_once_with(
                None, "status", message_ids=[1, 2], details=True
            )

        first = dict(id=5, source="reviewer", to=["lead"], text="One", reply_to=1)
        second = dict(first, id=3, text="Two", reply_to=2)
        for wrong in (
            dict(reply_to=2),
            dict(reply_to=True),
            dict(id=5.0),
            dict(text="Two"),
            dict(source="other"),
        ):
            pages = [
                dict(statuses=statuses([5])),
                dict(messages=[dict(first, **wrong), second]),
            ]
            with (
                self.subTest(wrong=wrong),
                patch("mail_check.call", side_effect=pages),
                self.assertRaisesRegex(ValueError, "wrong answers"),
            ):
                asyncio.run(mail_check._recover_replies(None, reviews))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_batch_check_does_not_let_a_retry_hide_a_missing_reply(self):
        call = mail_check.call
        attempts = []

        async def skip_first(session, operation, **arguments):
            if operation == "reply":
                attempts.append(arguments)
                if len(attempts) == 1:
                    return None
            return await call(session, operation, **arguments)

        with (
            patch("mail_check.call", new=skip_first),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check", "--write", "--batch")
        self.assertEqual(caught.exception.report["stage"], "reply")
        self.assertEqual(len(attempts), 2)
        self.assertNotEqual(attempts[0]["message_id"], attempts[1]["message_id"])

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_batch_check_recovers_and_acknowledges_only_selected_replies(self):
        call = mail_check.call
        requests = {"reply": [], "acknowledge": [], "status": []}
        reviewer_checks = []
        keys = []
        reads = []
        sent = {}

        async def discard_results(session, operation, **arguments):
            data = await call(session, operation, **arguments)
            if operation == "send" and arguments["to"] == ["reviewer"]:
                sent[data["id"]] = arguments["key"]
            if operation == "inbox" and keys:
                reads.append((session, arguments))
            if operation == "status" and arguments.get("own_replies"):
                reviewer_checks.append((session, arguments, len(requests["reply"])))
            elif operation == "status" and "keys" in arguments:
                keys.append((session, arguments, len(requests["acknowledge"])))
            elif operation in requests:
                requests[operation].append((session, arguments))
                if operation != "status" and len(requests[operation]) == 1:
                    return None
            return data

        with (
            patch("dsh_probe.probe", side_effect=AssertionError),
            patch("mail_check.call", new=discard_results),
        ):
            report = json.loads(run("check", "--write", "--batch"))
        for operation, count in (("reply", 3), ("acknowledge", 2), ("status", 2)):
            actions = requests[operation]
            self.assertEqual(len(actions), count)
            self.assertIsNot(actions[0][0], actions[-1][0])
            self.assertEqual(actions[0][1], actions[-1][1])
        retry_session = requests["reply"][-1][0]
        ids = [arguments["message_id"] for _, arguments in requests["reply"][:2]]
        returning, ack = requests["acknowledge"][-1]
        self.assertEqual(
            keys,
            [
                (
                    returning,
                    dict(keys=[sent[ids[0]], "note", sent[ids[1]]], details=True),
                    1,
                )
            ],
        )
        self.assertEqual(reads, [(returning, dict(only=ack["message_ids"][::-1]))])
        self.assertEqual(
            reviewer_checks,
            [(retry_session, dict(message_ids=ids, own_replies=True), 2)],
        )
        self.assertEqual(report["scope"], "temporary")
        self.assertEqual(report["access"], "write")
        self.assertNotIn("dsh", report)
        repo = Path(__file__).resolve().parents[1]
        for path in (Path.cwd(), repo, tempfile.gettempdir(), sys.executable):
            self.assertNotIn(repr(str(path))[1:-1], str(report))
        expected = dict(
            questions=2,
            recovered=2,
            duplicate_replies=0,
            own_replies="verified",
            status_keys="verified",
            acknowledged=2,
            unselected="pending",
            reply_retry="deduplicated",
            ack_retry="verified",
            discarded_results=["reply", "acknowledge"],
        )
        self.assertEqual({k: report["batch_mcp"][k] for k in expected}, expected)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_write_check_verifies_sender_lookup_after_restart(self):
        call = mail_check.call
        queries = []
        lookups = []

        async def capture(session, operation, **arguments):
            result = await call(session, operation, **arguments)
            if operation == "status" and "note" in arguments.get("keys", []):
                lookups.append((session, arguments))
            if operation == "inbox" and result["role"] == "sender":
                queries.append((session, arguments, result))
            return result

        with patch("mail_check.call", new=capture):
            report = json.loads(run("check", "--write"))
        self.assertNotIn("dsh", report)
        checks = report["independent_mcp"]
        self.assertEqual(checks["send"], "verified")
        self.assertEqual(checks["unanswered"], "verified")
        self.assertEqual(checks["pending_replies"], "verified")
        self.assertEqual(checks["recipient_wait"], "verified")
        self.assertEqual(checks["pending_recipient_wait"], "verified")
        self.assertEqual(checks["retry"], "deduplicated")
        self.assertEqual(checks["if_unanswered"], "verified")
        self.assertEqual(checks["own_replies"], "verified")
        self.assertEqual(checks["replies_to"], "advertised")
        self.assertEqual(checks["replies_to_key"], "advertised")
        self.assertEqual(checks["reply_lookup"], "verified")
        self.assertEqual(checks["reply_filter"], "verified")
        self.assertEqual(checks["reply_key_filter"], "verified")
        self.assertEqual(checks["status_keys"], "verified")
        self.assertEqual(len(queries), 6)
        (sender, exact, original), first, second, by_key, other_key, batch = queries
        self.assertEqual(
            lookups, [(sender, dict(keys=["other", "note", "question"], details=True))]
        )
        self.assertIs(batch[0], sender)
        self.assertEqual(
            batch[2]["messages"], second[2]["messages"] + first[2]["messages"]
        )
        self.assertEqual(batch[1], dict(only=[m["id"] for m in batch[2]["messages"]]))
        self.assertEqual(
            by_key, (sender, dict(replies_to_key="question", limit=1), first[2])
        )
        self.assertEqual(
            other_key, (sender, dict(replies_to_key="other", limit=1), second[2])
        )
        self.assertEqual(exact, {"only": original["messages"][0]["id"]})
        self.assertEqual(first[2], original)
        self.assertNotEqual(first[1]["replies_to"], second[1]["replies_to"])
        for session, args, result in (first, second):
            self.assertIs(session, sender)
            self.assertEqual(result["access"], "read")
            [answer] = result["messages"]
            self.assertEqual(args, dict(replies_to=answer["reply_to"], limit=1))
            self.assertNotIn("next_after", result)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_write_check_does_not_trust_advertised_keys_without_recovery(self):
        call = mail_check.call

        async def wrong_key_order(session, operation, **arguments):
            data = await call(session, operation, **arguments)
            if operation == "status" and "note" in arguments.get("keys", []):
                data["statuses"].reverse()
            return data

        with (
            patch("mail_check.call", new=wrong_key_order),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(link.CliError) as caught,
        ):
            link.main(["check", "--write"])
        self.assertEqual(output.getvalue(), "")
        report = caught.exception.report
        self.assertEqual(report["stage"], "recover_by_keys")
        self.assertNotIn("Another answer", str(report))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_reply_check_rejects_a_server_ignoring_own_replies(self):
        call = mail_check.call
        ignored = []

        async def ignore_selector(session, operation, **arguments):
            if operation == "status" and arguments.pop("own_replies", False):
                ignored.append(arguments)
            return await call(session, operation, **arguments)

        with (
            patch("mail_check.call", new=ignore_selector),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check", "--reply-only")
        self.assertEqual(ignored, [dict(message_id=3)])
        self.assertEqual(caught.exception.report["stage"], "own_replies")

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_reply_check_rejects_a_server_ignoring_if_unanswered(self):
        from mcp import ClientSession

        original = ClientSession.call_tool
        attempted = []

        async def ignore_guard(session, name, arguments, **kwargs):
            if name == "reply":
                arguments = arguments.copy()
                attempted.append(arguments.pop("if_unanswered", None))
            return await original(session, name, arguments, **kwargs)

        with (
            patch.object(ClientSession, "call_tool", new=ignore_guard),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check", "--reply-only")
        self.assertEqual(attempted, [True, True, True])
        self.assertEqual(caught.exception.report["stage"], "if_unanswered")
        self.assertNotIn("Test answer", str(caught.exception.report))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_write_check_rejects_a_server_ignoring_the_parent(self):
        call = mail_check.call
        seen = []

        async def ignore_parent(session, operation, **arguments):
            # Target the sender's historical read after reconnect, leaving
            # the earlier pending-only and recipient checks intact.
            if (
                operation == "inbox"
                and "replies_to" in arguments
                and "replies_from" not in arguments
                and "pending_replies" not in arguments
            ):
                arguments.pop("replies_to")
                result = await call(session, operation, **arguments)
                seen.append(result)
                return result
            return await call(session, operation, **arguments)

        with (
            patch("mail_check.call", new=ignore_parent),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(link.CliError) as caught,
        ):
            link.main(["check", "--write"])
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(caught.exception.report["stage"], "reply_filter")
        self.assertEqual(caught.exception.report["code"], "mcp_check_failed")
        self.assertIn("replies_to", caught.exception.report["hint"])
        self.assertEqual(len(seen), 1)
        self.assertIn("next_after", seen[0])
        self.assertNotIn(seen[0]["messages"][0]["text"], str(caught.exception.report))

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_write_check_rechecks_schema_on_read_only_reconnect(self):
        from mcp import ClientSession

        original = ClientSession.list_tools
        changed = []

        async def older_reader(session, *args, **kwargs):
            listing = await original(session, *args, **kwargs)
            if {tool.name for tool in listing.tools} == {"inbox", "status", "resume"}:
                inbox = next(tool for tool in listing.tools if tool.name == "inbox")
                changed.append(inbox.inputSchema["properties"].pop("replies_to"))
            return listing

        with (
            patch.object(ClientSession, "list_tools", new=older_reader),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check", "--write")
        self.assertTrue(changed)
        self.assertEqual(caught.exception.report["stage"], "reply_schema")

    def test_reply_filter_check_rejects_missing_extra_or_wrong_mail(self):
        answer = dict(id=2, source="reader", to=["sender"], text="Answer", reply_to=1)
        other = dict(answer, id=3, reply_to=None, text="Unrelated note")
        page = dict(room="demo", role="sender", access="read", messages=[answer])
        for wrong in (
            dict(messages=[]),
            dict(messages=[answer, other]),
            dict(messages=[other]),
            dict(messages=[dict(answer, reply_to=4)]),
            dict(messages=[dict(answer, source="other")]),
            dict(messages=[dict(answer, to=["other"])]),
            dict(messages=[dict(answer, text="Wrong")]),
            dict(messages=[dict(answer, id=5)]),
            dict(messages=[dict(answer, id=2.0)]),
            dict(messages=[dict(answer, reply_to=True)]),
            dict(next_after=2),
            dict(room="another"),
            dict(role="reader"),
            dict(access="write"),
            dict(peers=["reader"]),
        ):
            with (
                self.subTest(wrong=wrong),
                patch("mail_check.call", return_value=dict(page, **wrong)) as call,
                self.assertRaisesRegex(ValueError, "reply filter"),
            ):
                asyncio.run(mail_check._check_reply_filter(None, answer))
            call.assert_awaited_once_with(None, "inbox", replies_to=1, limit=1)

    @unittest.skipUnless(find_spec("mcp"), "Optional MCP SDK required")
    def test_write_check_distinguishes_a_changed_receipt_from_a_wrong_answer(self):
        factory = mail_check.isolated_mailbox
        observed = []

        def change_receipt(root):
            local = factory(root)

            def invoke(*args, **kwargs):
                if args[0] == "statuses" and args[-1] == "reader":
                    # The second answer should still be pending after the read.
                    observed.append(local("ack", "demo", args[4], "--as", "sender"))
                return local(*args, **kwargs)

            return invoke

        with (
            patch("mail_check.isolated_mailbox", new=change_receipt),
            self.assertRaises(link.CliError) as caught,
        ):
            run("check", "--write")
        self.assertEqual([item["status"] for item in observed], ["acknowledged"])
        self.assertEqual(caught.exception.report["stage"], "verify_receipts")
        self.assertNotIn("Another answer", str(caught.exception.report))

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
                unanswered="verified",
                pending_replies="verified",
                recipient_wait="verified",
                pending_recipient_wait="verified",
                replies_to="advertised",
                replies_to_key="advertised",
                status_keys="advertised",
                reply="verified",
                send="disabled",
                if_unanswered="verified",
                own_replies="verified",
                reconnect="verified",
                retry="deduplicated",
            ),
        )
