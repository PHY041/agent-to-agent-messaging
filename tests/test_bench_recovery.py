"""Exercise the published recovery challenge with real CLI processes."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bench_recovery
from bench_recovery import _score
from mail_check import isolated_env


class RecoveryBenchmarkTest(unittest.TestCase):
    def check_failure(self, run, stage, reason, policy="fresh_key"):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(bench_recovery, "POLICIES", (policy,)),
            patch("subprocess.run", side_effect=run),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(bench_recovery.main(), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(
            json.loads(err.getvalue()),
            dict(code="benchmark_failed", policy=policy, stage=stage, reason=reason),
        )

    def test_only_recognize_complete_cli_errors_without_partial_results(self):
        unknown = '{"error": "Unknown role"}\n'
        database = (
            '{"error": "Check the database path, format, access and message ID"}\n'
        )
        for rc, out, err, reason in (
            (1, "", unknown, "unknown_role"),
            (1, "", database, "database_or_io"),
            (2, "", database, "command_failed"),
            (1, "private output", unknown, "command_failed"),
            (1, "", unknown + "private text", "command_failed"),
            (0, "private invalid JSON", "", "invalid_result"),
        ):
            with self.subTest(reason=reason, rc=rc):
                result = subprocess.CompletedProcess(["private path"], rc, out, err)
                self.check_failure([result], "setup", reason)
        self.check_failure(
            [subprocess.TimeoutExpired(["private path"], 20, stderr=b"private")],
            "setup",
            "timeout",
        )

    def test_initial_reply_rejection_from_the_real_cli(self):
        real_run = subprocess.run

        def injected(cmd, **kwargs):
            if "reply" in cmd and "reviewer-0" in cmd:
                cmd = list(cmd)
                cmd[cmd.index("--as") + 1] = "absent-reviewer"
            return real_run(cmd, **kwargs)

        self.check_failure(injected, "initial_reply", "unknown_role")

    def test_discarded_failure_stops_before_retry_and_hides_the_command(self):
        real_run = subprocess.run
        attempts = []

        def injected(cmd, **kwargs):
            if "replacement" in cmd:
                attempts.append("retry")
            if "reply" in cmd and "reviewer-1" in cmd:
                attempts.append(kwargs.get("stdout"))
                raise subprocess.CalledProcessError(
                    1, ["private path"], stderr=b"private"
                )
            return real_run(cmd, **kwargs)

        self.check_failure(injected, "discarded_reply", "command_failed")
        self.assertEqual(attempts, [subprocess.DEVNULL])

    def test_failed_guarded_receipt_read_is_not_a_retry_failure(self):
        real_run = subprocess.run

        def injected(cmd, **kwargs):
            if "status" in cmd and "reviewer-1" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 1, "", '{"error": "Unknown role"}\n'
                )
            return real_run(cmd, **kwargs)

        self.check_failure(
            injected, "recover_status", "unknown_role", "fresh_key_guarded"
        )

    def test_eight_reviewers_recover_three_lost_results_without_extra_replies(self):
        script = Path(__file__).resolve().parents[1] / "bench_recovery.py"
        with TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            marker = home / "demo.db"
            marker.write_bytes(b"untouched")
            child = subprocess.run(
                [sys.executable, "-B", "-S", script],
                cwd=home,
                env=isolated_env(home),
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=90,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(child.stderr, b"")
            self.assertEqual(marker.read_bytes(), b"untouched")
            self.assertEqual(list(home.iterdir()), [marker])
            report = json.loads(child.stdout)
        self.assertEqual((report["questions"], report["lost_results"]), (8, 3))
        self.assertEqual(report["scope"], "local_cli")
        expected = {
            "fresh_key": (3, 0),
            "same_key": (0, 3),
            "fresh_key_guarded": (0, 3),
        }
        self.assertEqual(report["policies"].keys(), expected.keys())
        for name, (extra, recovered) in expected.items():
            result = report["policies"][name]
            self.assertGreaterEqual(result["retry_ms"], 0)
            self.assertEqual(result["answered"], 8)
            self.assertEqual(result["extra_replies"], extra)
            self.assertEqual(result["recovered_ids"], recovered)

    def test_duplicate_cannot_hide_a_missing_or_misdirected_answer(self):
        parents = {"one": 1, "two": 2}
        answer = dict(source="one", reply_to=1, to=["lead"], text="Checked by one")
        self.assertEqual(_score([answer, answer], parents), (1, 1))
        for change in (
            dict(reply_to=2),
            dict(to=["two"]),
            dict(source="two"),
            dict(text="other"),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                _score([answer | change], parents)
