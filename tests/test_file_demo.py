"""Exercise file recovery in a disposable room without an assistant or SDK."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import file_demo
import link
from mail_check import isolated_env, isolated_mailbox


class FileDemoTest(unittest.TestCase):
    def cli(self, *args):
        script = Path(__file__).resolve().parents[1] / "link.py"
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            marker = root / "demo.db"
            marker.write_bytes(b"untouched")
            result = subprocess.run(
                [sys.executable, "-B", "-S", "-X", "utf8", script, *args],
                cwd=root,
                env=isolated_env(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf8",
                timeout=25,
            )
            self.assertEqual(list(root.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched")
            self.assertNotIn(str(root), result.stdout + result.stderr)
            return result

    def test_disposable_round_trip_without_site_packages(self):
        result = self.cli("demo", "--file")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            dict(
                scope="temporary",
                message_id=1,
                file_key_reply_id=2,
                reply_to=1,
                retry="deduplicated",
                duplicate_replies=0,
            ),
        )

    def test_file_peer_matches_a_receipt_across_different_local_ids(self):
        expected = dict(
            scope="temporary",
            sender=dict(question=1, reply=2),
            reviewer=dict(question=2, reply=3),
            receipt="matched",
            retry="deduplicated",
            duplicate_replies=0,
        )
        for flag, extra in (
            ("--file-peer", {}),
            (
                "--shared-folder",
                dict(exchange="shared_folder", waits=["collect", "verify"]),
            ),
        ):
            with self.subTest(flag=flag):
                result = self.cli("demo", flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(result.stderr)
                self.assertEqual(json.loads(result.stdout), expected | extra)

    def test_explain_reports_ids_and_duplicate_count_in_both_languages(self):
        for flag, ids in (
            ("--file", ("#1", "#2")),
            ("--file-peer", ("#1", "#2", "#3")),
            ("--shared-folder", ("#1", "#2", "#3")),
        ):
            for args, word in (([], "duplicate"), (["zh"], "重复")):
                with self.subTest(flag=flag, args=args):
                    result = self.cli("demo", flag, "--explain", *args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse(result.stderr)
                    for marker in (*ids, "0", word):
                        self.assertIn(marker, result.stdout.lower())
                    if flag == "--shared-folder":
                        self.assertIn(
                            "目录" if args else "folder", result.stdout.lower()
                        )
                    self.assertNotRegex(result.stdout, r"pipyard-|file:|[a-f0-9]{24}")
                    self.assertNotIn("Can we publish the draft?", result.stdout)
                    self.assertNotIn("Please verify the totals.", result.stdout)

    def test_rejects_caller_mail_and_history(self):
        for args in (
            ("--db", "demo.db", "demo", "--file"),
            ("demo", "--file", "--history", "0"),
            ("demo", "--history", "1", "--file"),
            ("--db", "demo.db", "demo", "--file-peer"),
            ("demo", "--file-peer", "--history", "0"),
            ("demo", "--file", "--file-peer"),
            ("--db", "demo.db", "demo", "--shared-folder"),
            ("demo", "--shared-folder", "--history", "0"),
            ("demo", "--shared-folder", "--file"),
            ("demo", "--file-peer", "--shared-folder"),
            ("demo", "--shared-folder", "."),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)

    def assert_failed(self, stage, run=file_demo.run_file_demo):
        with self.assertRaises(file_demo.FileDemoFailed) as caught:
            run()
        report = caught.exception.report
        self.assertEqual(set(report), {"code", "stage", "error", "hint"})
        self.assertEqual(report["code"], "file_demo_failed")
        self.assertEqual(report["stage"], stage)
        self.assertNotIn("private-marker", json.dumps(report))

    def trace_adapters(self, events):
        popen = subprocess.Popen

        def start(cmd, *args, **kwargs):
            child = popen(cmd, *args, **kwargs)
            if "--db" in cmd:
                i = cmd.index("--db")
                if Path(cmd[i - 1]).name in ("file_drop.py", "file_peer.py"):
                    events.append((cmd[i + 2], "--wait" in cmd, child))
            return child

        return patch("subprocess.Popen", start)

    def test_shared_folder_starts_both_waiters_before_publication_without_copying(self):
        events = []
        with self.trace_adapters(events), patch("file_demo._transfer") as copy:
            file_demo.run_shared_demo()
        copy.assert_not_called()
        actions = [(action, waiting) for action, waiting, _ in events]
        self.assertNotIn(("stage-reply", False), actions)
        self.assertNotIn(("stage-receipt", False), actions)
        for read, publish in (("collect", "pack"), ("verify", "receipt")):
            self.assertLess(
                actions.index((read, True)), actions.index((publish, False))
            )
        self.assertTrue(all(child.returncode == 0 for _, _, child in events))

    def test_staging_retries_must_match_each_local_question(self):
        run = file_demo._run

        def changed(root, cmd, **kwargs):
            result = run(root, cmd, **kwargs)
            if action in cmd:
                attempts.append(result["status"])
                if len(attempts) == 2:
                    return dict(result, reply_to=wrong_parent)
            return result

        for action, wrong_parent in (("stage-reply", 2), ("stage-receipt", 1)):
            attempts = []
            with self.subTest(action=action), patch("file_demo._run", changed):
                self.assert_failed(action, file_demo.run_peer_demo)
                self.assertEqual(attempts, ["prepared", "already_prepared"])

    def test_shared_folder_stops_waiting_if_pack_fails(self):
        events = []
        peer = file_demo._peer

        def fail_pack(root, action, *args, **kwargs):
            if action == "pack":
                raise OSError("private-marker")
            return peer(root, action, *args, **kwargs)

        with self.trace_adapters(events), patch("file_demo._peer", fail_pack):
            self.assert_failed("pack", file_demo.run_shared_demo)
        waiters = [child for action, waiting, child in events if waiting]
        self.assertEqual(len(waiters), 1)
        self.assertIsNotNone(waiters[0].returncode)

    def test_peer_demo_checks_the_recovered_id_before_packing(self):
        peer = file_demo._peer
        actions = []

        def changed(root, action, folder, rid=None):
            actions.append(action)
            result = peer(root, action, folder, rid)
            if action == "pack-status":
                self.assertIsNone(rid)
                self.assertFalse((folder / "reply.json").exists())
                return dict(result, id=2)
            return result

        with patch("file_demo._peer", changed):
            self.assert_failed("pack-status", file_demo.run_peer_demo)
        self.assertNotIn("pack", actions)

    def test_shared_folder_does_not_report_success_with_an_extra_file(self):
        export = file_demo._export

        def unexpected(root, mid, *, parent):
            folder = export(root, mid, parent=parent)
            self.assertNotIn(root, folder.parents)
            (folder / "private-marker").write_bytes(b"extra")
            return folder

        with patch("file_demo._export", unexpected):
            self.assert_failed("exchange", file_demo.run_shared_demo)

    def test_file_peer_rejects_missing_verify_or_mismatched_local_id(self):
        peer = file_demo._peer

        def changed(root, action, folder, rid=None):
            if action == "verify" and missing:
                raise subprocess.CalledProcessError(
                    2, ["private-marker"], stderr=b"private-marker"
                )
            result = peer(root, action, folder, rid)
            if action == "verify":
                # The sender's reply ID is valid only in the other mailbox.
                return dict(result, id=2)
            return result

        for missing in (True, False):
            with self.subTest(missing=missing), patch("file_demo._peer", changed):
                self.assert_failed("verify", file_demo.run_peer_demo)

    def test_peer_demo_checks_recovery_in_a_new_process_without_an_id(self):
        peer = file_demo._peer

        def changed(root, action, folder, rid=None):
            result = peer(root, action, folder, rid)
            if action == "verify" and rid is None:
                return dict(result, reply_to=1)
            return result

        with patch("file_demo._peer", changed):
            self.assert_failed("recover", file_demo.run_peer_demo)

    def test_older_demo_module_cannot_fall_back_to_one_mailbox(self):
        old = SimpleNamespace(
            FileDemoFailed=file_demo.FileDemoFailed,
            run_file_demo=file_demo.run_file_demo,
            explain_file_demo=file_demo.explain_file_demo,
        )
        with (
            patch.dict(sys.modules, file_demo=old),
            self.assertRaises(link.CliError) as caught,
        ):
            link.main(["demo", "--file-peer"])
        report = caught.exception.report
        self.assertEqual(report["code"], "file_demo_failed")
        self.assertEqual(report["stage"], "setup")
        self.assertNotIn(str(Path(__file__).parent), json.dumps(report))

    def test_file_peer_checks_that_retry_recovered_the_imported_question(self):
        run = file_demo._run
        imports = []

        def changed(root, cmd, **kwargs):
            result = run(root, cmd, **kwargs)
            if "receive" in cmd:
                imports.append(cmd[cmd.index("--from-file") + 1])
                if result["duplicate"]:
                    return dict(result, id=1)
            return result

        with patch("file_demo._run", changed):
            self.assert_failed("receive", file_demo.run_peer_demo)
        self.assertEqual(len(imports), 2)
        self.assertEqual(imports[0], imports[1])

    def test_requires_matching_receipt_and_deduplicated_retry(self):
        adapter = file_demo._adapter

        def changed(root, action, mid, folder=None, *, discard=False):
            if stage == "collect" and action == "collect" and discard:
                raise subprocess.CalledProcessError(1, ["private-marker"])
            result = adapter(root, action, mid, folder, discard=discard)
            if stage == "status" and action == "status":
                return dict(result, file_key_reply_id=None)
            if stage == "retry" and action == "collect" and not discard:
                return dict(result, duplicate=False)
            return result

        for stage in ("collect", "status", "retry"):
            with self.subTest(stage=stage), patch("file_demo._adapter", changed):
                self.assert_failed(stage)

    def test_sender_must_receive_one_reply_to_the_original(self):
        def changed_inbox(root):
            local = isolated_mailbox(root)

            def mail(action, *args, **kwargs):
                if action == "inbox" and duplicate:
                    local(
                        "reply",
                        "demo",
                        "1",
                        "--as",
                        "reviewer",
                        "--key",
                        "another",
                        body="Please verify the totals.",
                    )
                result = local(action, *args, **kwargs)
                if action == "inbox" and not duplicate:
                    result["messages"][0]["reply_to"] = "private-marker"
                return result

            return mail

        for duplicate in (True, False):
            with (
                self.subTest(duplicate=duplicate),
                patch("file_demo.isolated_mailbox", changed_inbox),
            ):
                self.assert_failed("inbox")
