"""Optional demo startup works even when no SDK is installed."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import a2a_local
import adapter_check
from mail_check import isolated_env
import poppy_local


class AdapterCheckTests(unittest.TestCase):
    def bare_python(self, *args):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            result = subprocess.run(
                [sys.executable, "-B", "-S", *args],
                env=isolated_env(root),
                cwd=Path(__file__).resolve().parents[1],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(list(root.iterdir()), [])
            self.assertNotIn(str(root), result.stderr)
            return result

    def test_missing_dependencies_give_only_the_selected_setup_and_retry(self):
        python = (
            "./.venv/Scripts/python.exe" if os.name == "nt" else "./.venv/bin/python"
        )
        for command, requirements, modules in (
            ("a2a_local.py", ["a2a"], ["a2a", "uvicorn"]),
            ("poppy_local.py", ["poppy"], ["jwt", "cryptography"]),
            ("poppy_local.py --a2a", ["poppy", "a2a"], ["jwt", "a2a"]),
            ("poppy_local.py --in-memory", ["poppy"], ["jwt", "cryptography"]),
            ("poppy_local.py --a2a --in-memory", ["poppy", "a2a"], ["jwt", "a2a"]),
            ("bench_a2a_replay.py", ["a2a"], ["a2a"]),
        ):
            with self.subTest(command=command):
                result = self.bare_python(*command.split())
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                data = json.loads(result.stderr)
                self.assertEqual(data["code"], "missing_adapter_dependencies")
                self.assertEqual(data["check"], "not_run")
                self.assertLessEqual(set(modules), set(data["missing_modules"]))
                install = " ".join(f"-r requirements-{r}.txt" for r in requirements)
                self.assertEqual(data["setup"][1], f"{python} -m pip install {install}")
                self.assertEqual(data["retry"], f"{python} {command}")

    def test_help_and_import_only_retry_need_no_listener(self):
        for args in (["a2a_local.py"], ["poppy_local.py", "--a2a"]):
            with self.subTest(args=args):
                help_text = self.bare_python(*args, "--help")
                self.assertEqual(help_text.returncode, 0)
                self.assertIn("--check-deps", help_text.stdout)
                self.assertFalse(help_text.stderr)
                check = self.bare_python(*args, "--check-deps")
                self.assertEqual(check.returncode, 1)
                retry = json.loads(check.stderr)["retry"]
                self.assertTrue(retry.endswith(" ".join([*args, "--check-deps"])))

    def test_in_memory_is_a_synthetic_run_only(self):
        help_text = self.bare_python("poppy_local.py", "--help")
        self.assertIn("--in-memory", help_text.stdout)
        for extra in (
            ["--watch", "private-folder"],
            ["--exchange", "private-folder"],
            ["--check-deps"],
        ):
            result = self.bare_python("poppy_local.py", "--a2a", "--in-memory", *extra)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("private-folder", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_worker_reports_missing_imports_before_reading_pairing(self):
        result = self.bare_python("a2a_local.py", "--worker")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {"missing_modules": list(adapter_check.A2A.modules)},
        )

    def failed_worker_start(self, line):
        # Use the real launcher, pipes simulated at the process boundary. One
        # interpreter is ready, but neither may receive a pairing on failure.
        def worker(pid, frame):
            return SimpleNamespace(
                pid=pid,
                stdin=Mock(),
                stdout=SimpleNamespace(
                    readline=AsyncMock(side_effect=frame)
                    if isinstance(frame, Exception)
                    else AsyncMock(return_value=frame)
                ),
                returncode=None,
                wait=AsyncMock(return_value=0),
            )

        workers = [worker(1, b'{"imports": "ok"}\n'), worker(2, line)]
        with (
            patch.object(adapter_check.Demo, "check_imports"),
            patch.dict(sys.modules, {"a2a_wire": SimpleNamespace(peer_context=Mock())}),
            patch("asyncio.create_subprocess_exec", side_effect=workers) as spawn,
            redirect_stdout(StringIO()) as output,
            self.assertRaises(SystemExit) as error,
        ):
            a2a_local.main([])
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(spawn.await_count, 2)
        for proc, call in zip(workers, spawn.await_args_list):
            self.assertEqual(call.args[1:3], ("-E", "-s"))
            self.assertNotIn("PYTHONPATH", call.kwargs["env"])
            self.assertFalse(call.kwargs["cwd"].exists())
            proc.stdout.readline.assert_awaited_once()
            proc.stdin.write.assert_not_called()
            proc.stdin.close.assert_called_once()
            proc.wait.assert_awaited_once()
        self.assertNotIn("private-detail", str(error.exception))
        return json.loads(error.exception.code)

    def test_worker_setup_failure_stops_both_agents_before_pairing(self):
        for missing, code in (
            (["a2a", "uvicorn"], "missing_adapter_dependencies"),
            ([], "adapter_import_failed"),
        ):
            with self.subTest(code=code):
                frame = json.dumps({"missing_modules": missing}).encode() + b"\n"
                data = self.failed_worker_start(frame)
                self.assertEqual(data["code"], code)
                self.assertEqual(data["missing_modules"], missing)
                self.assertEqual(data["stage"], "worker_imports")
                self.assertEqual(data["check"], "not_run")
                self.assertEqual(
                    data["verify"], "python -E -s a2a_local.py --check-deps"
                )
                self.assertIn("-r requirements-a2a.txt", data["setup"][1])
                self.assertTrue(data["retry"].endswith(" a2a_local.py"))

    def test_invalid_worker_response_is_not_evidence_of_missing_packages(self):
        for line in (
            b"",
            b'{"imports": "ok"}',
            b'{"imports":"private-detail","imports":"ok"}\n',
            b'{"imports":"ok","extra":"private-detail"}\n',
            b'{"missing_modules":["private-detail"]}\n',
            b'{"missing_modules":["a2a","a2a"]}\n',
            b'{"missing_modules":null}\n',
            b"private-detail\n",
            b" " * 512 + b'{"imports":"ok"}\n',
            TimeoutError("private-detail"),
        ):
            with self.subTest(line=line):
                data = self.failed_worker_start(line)
                self.assertEqual(data["code"], "adapter_run_failed")
                self.assertNotIn("setup", data)

    def worker_exchange_error(self, frame):
        def worker(pid, result):
            lines = [
                b'{"imports":"ok"}\n',
                json.dumps({"port": 5000 + pid, "token": "private-detail"}).encode()
                + b"\n",
                result,
            ]
            return SimpleNamespace(
                pid=pid,
                returncode=None,
                wait=AsyncMock(return_value=0),
                stdin=Mock(drain=AsyncMock()),
                stdout=SimpleNamespace(readline=AsyncMock(side_effect=lines)),
            )

        workers = [worker(1, b'{"sender":"Counter"}\n'), worker(2, frame)]
        with (
            patch.object(adapter_check.Demo, "check_imports"),
            patch.dict(sys.modules, {"a2a_wire": SimpleNamespace(peer_context=Mock())}),
            patch("asyncio.create_subprocess_exec", side_effect=workers),
            redirect_stdout(StringIO()) as output,
            self.assertRaises(SystemExit) as error,
        ):
            a2a_local.main([])
        self.assertEqual(output.getvalue(), "")
        self.assertNotIn("private-detail", error.exception.code)
        for proc in workers:
            proc.stdin.close.assert_called_once()
            proc.wait.assert_awaited_once()
        report = json.loads(error.exception.code)
        self.assertEqual(report["code"], "adapter_run_failed")
        return report

    def test_launcher_associates_the_exchange_step_with_its_own_worker(self):
        frame = b'{"error":"exchange_failed","stage":"a2a_retry"}\n'
        report = self.worker_exchange_error(frame)
        self.assertEqual(report["sender"], "Sorter")
        self.assertEqual(report["stage"], "a2a_retry")
        self.assertIn("replay", report["hint"])
        self.assertNotIn("in-memory", report["hint"])

    def test_invalid_or_unrelated_exchange_frames_keep_the_generic_failure(self):
        for line in (
            b'{"error":"exchange_failed","stage":"private-detail"}\n',
            b'{"error":"exchange_failed","stage":"poppy_reply"}\n',
            b'{"error":"exchange_failed","stage":"a2a_retry","sender":"Counter"}\n',
            b'{"error":"exchange_failed","stage":"private-detail","stage":"a2a_rpc"}\n',
            b'{"error":"exchange_failed","stage":"a2a_card"}',
            b'{"error":"private-detail","stage":"a2a_rpc"}\n',
            b'{"stage":"a2a_accept"}\n',
        ):
            with self.subTest(line=line):
                report = self.worker_exchange_error(line)
                self.assertNotIn("stage", report)
                self.assertNotIn("sender", report)

    def test_missing_relay_stops_before_touching_private_inputs(self):
        for flag in ("--exchange", "--watch"):
            with (
                self.subTest(flag=flag),
                patch(
                    "adapter_check.find_spec", lambda n: None if n == "a2a" else True
                ),
                patch("adapter_check.import_module") as load,
                patch("poppy_local.run") as run,
                self.assertRaises(SystemExit) as error,
            ):
                poppy_local.main(["--a2a", flag, "private-example"])
            load.assert_not_called()
            run.assert_not_called()
            self.assertNotIn("private-example", str(error.exception))
            data = json.loads(error.exception.code)
            self.assertEqual(data["missing_modules"], ["a2a"])
            self.assertTrue(data["retry"].endswith(" poppy_local.py --a2a"))
            self.assertNotIn(flag, data["retry"])

    def test_only_selected_adapters_are_checked_without_running_the_demo(self):
        for module, args, required, excluded in (
            (a2a_local, [], "a2a_service", "poppy_session"),
            (poppy_local, [], "poppy_https", "a2a_service"),
            (poppy_local, ["--a2a"], "poppy_a2a", None),
        ):
            with (
                self.subTest(module=module, args=args),
                patch("adapter_check.find_spec", return_value=True),
                patch("adapter_check.import_module") as load,
                patch("poppy_local.run") as run,
                patch("a2a_local.check") as check,
                redirect_stdout(StringIO()) as output,
            ):
                module.main([*args, "--check-deps"])
            run.assert_not_called()
            check.assert_not_called()
            imports = [call.args[0] for call in load.call_args_list]
            self.assertIn(required, imports)
            self.assertNotIn(excluded, imports)
            self.assertEqual(
                json.loads(output.getvalue()), dict(check="imports_ok", demo="not_run")
            )

    @unittest.skipUnless(
        all(adapter_check.find_spec(name) for name in adapter_check.RELAY.modules),
        "Install both optional adapters to verify their real imports",
    )
    def test_installed_adapters_pass_the_cli_check_with_no_mailbox(self):
        for script in ("a2a_local.py", "poppy_local.py", "poppy_local.py --a2a"):
            with self.subTest(script=script), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                result = subprocess.run(
                    [sys.executable, "-B", *script.split(), "--check-deps"],
                    env=isolated_env(root),
                    cwd=Path(__file__).resolve().parents[1],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    json.loads(result.stdout), dict(check="imports_ok", demo="not_run")
                )
                self.assertEqual(list(root.iterdir()), [])

    def test_broken_import_is_distinct_from_missing_module_and_run_failure(self):
        for failure in (ModuleNotFoundError, ImportError, OSError, AttributeError):
            with (
                self.subTest(failure=failure),
                patch("adapter_check.find_spec", return_value=True),
                patch(
                    "adapter_check.import_module", side_effect=failure("private-detail")
                ),
                patch("a2a_local.check") as check,
                self.assertRaises(SystemExit) as error,
            ):
                a2a_local.main([])
            check.assert_not_called()
            self.assertNotIn("private-detail", str(error.exception))
            data = json.loads(error.exception.code)
            self.assertEqual(data["code"], "adapter_import_failed")
            self.assertEqual(data["check"], "not_run")
            self.assertEqual(data["missing_modules"], [])

    def test_runtime_errors_after_preflight_never_suggest_a_missing_sdk(self):
        for module, function in ((a2a_local, "check"), (poppy_local, "run")):
            with (
                self.subTest(module=module),
                patch.object(adapter_check.Demo, "check_imports"),
                patch.object(module, function, side_effect=OSError("private-detail")),
                self.assertRaises(SystemExit) as error,
            ):
                module.main([])
            self.assertNotIn("private-detail", str(error.exception))
            data = json.loads(error.exception.code)
            self.assertEqual(data["code"], "adapter_run_failed")
            self.assertEqual(data["check"], "failed")
            self.assertNotIn("setup", data)

    def test_private_runs_and_unknown_stages_keep_generic_diagnostics(self):
        for options in (
            {"stage": "a2a_rpc", "files": True},
            {"stage": "watch_receipt", "files": True},
            {"stage": "private-detail", "in_memory": True},
        ):
            with self.subTest(options=options):
                report = json.loads(adapter_check.RELAY.run_error(**options))
                self.assertNotIn("stage", report)
                self.assertNotIn("private-detail", str(report))
                self.assertNotIn("retry", report)
                if options.get("files"):
                    self.assertIn("private folder", report["hint"])

    def test_watch_diagnostics_only_show_known_stages_and_counts(self):
        def report(stage, count):
            return json.loads(
                adapter_check.RELAY.run_error(
                    files=True, stage=stage, published_replies=count
                )
            )

        known = report("a2a_rpc", 1)
        self.assertEqual(known["stage"], "a2a_rpc")
        self.assertEqual(known["published_replies"], 1)
        self.assertIn("event files", known["hint"])
        for stage in ("private-detail", ["private-detail"], None):
            unknown = report(stage, 2)
            self.assertNotIn("stage", unknown)
            self.assertNotIn("private-detail", str(unknown))
        for count in (True, -1, 3, 1.0, "private-detail"):
            invalid = report("watch_receipt", count)
            self.assertNotIn("published_replies", invalid)
            self.assertNotIn("private-detail", str(invalid))

    def test_replay_benchmark_does_not_require_http_components(self):
        with (
            patch("adapter_check.find_spec", lambda n: True if n == "a2a" else None),
            patch("adapter_check.import_module") as load,
        ):
            adapter_check.REPLAY.check_imports()
        load.assert_called_once_with("a2a_mail")
