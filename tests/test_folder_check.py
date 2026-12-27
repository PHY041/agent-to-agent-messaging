"""Check publication in a selected private folder without opening a mailbox."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from folder_check import FolderCheckFailed, check_folder
from mail_check import isolated_env


class FolderCheckTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.folder = self.home / "private-marker 交接"
        self.folder.mkdir()

    def cli(self, *args):
        script = Path(__file__).resolve().parents[1] / "link.py"
        result = subprocess.run(
            [sys.executable, "-B", "-S", "-X", "utf8", script, *args],
            cwd=self.home,
            env=isolated_env(self.home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf8",
            timeout=20,
        )
        for private in (str(self.home), "private-marker", "Traceback"):
            self.assertNotIn(private, result.stdout + result.stderr)
        if result.returncode:
            self.assertFalse(result.stdout)
        else:
            self.assertFalse(result.stderr)
        return result

    def assert_report(self, report, stage):
        self.assertEqual(set(report), {"code", "stage", "error", "hint"})
        self.assertEqual(report["code"], "folder_check_failed")
        self.assertEqual(report["stage"], stage)
        self.assertNotIn("private-marker", json.dumps(report))

    def test_cli_keeps_existing_files_and_needs_no_sdk_or_mailbox(self):
        files = {"question.json", "reply.json", ".handoff-check-existing"}
        for name in files:
            (self.folder / name).write_bytes(b"private-marker")
        result = self.cli("check-folder", self.folder.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            dict(
                scope="local_folder",
                hard_link=True,
                no_overwrite=True,
                read_back=True,
                cleanup=True,
            ),
        )
        self.assertEqual(list(self.home.iterdir()), [self.folder])
        self.assertEqual(
            {p.name: p.read_bytes() for p in self.folder.iterdir()},
            {name: b"private-marker" for name in files},
        )

    def test_requires_explicit_path_and_rejects_mailbox(self):
        self.assertEqual(self.cli("check-folder").returncode, 2)
        self.assertNotEqual(self.cli("check-folder", "").returncode, 0)
        rejected = self.cli("--db", "demo.db", "check-folder", self.folder)
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(list(self.home.iterdir()), [self.folder])

    def test_missing_or_regular_file_path_is_never_created_or_replaced(self):
        path = self.folder / "missing"
        for exists in (False, True):
            if exists:
                path.write_bytes(b"untouched")
            result = self.cli("check-folder", path)
            self.assertEqual(result.returncode, 1)
            self.assert_report(json.loads(result.stderr), "folder")
            self.assertEqual(path.exists(), exists)
        self.assertEqual(path.read_bytes(), b"untouched")

    def test_rejects_symlink_to_directory(self):
        alias = self.home / "alias"
        try:
            alias.symlink_to(self.folder, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlinks are unavailable")
        result = self.cli("check-folder", alias)
        self.assertEqual(result.returncode, 1)
        self.assert_report(json.loads(result.stderr), "folder")

    def test_cannot_create_child_directory(self):
        with (
            patch(
                "folder_check.mkdtemp", side_effect=PermissionError("private-marker")
            ),
            self.assertRaises(FolderCheckFailed) as caught,
        ):
            check_folder(self.folder)
        self.assert_report(caught.exception.report, "setup")
        self.assertEqual(list(self.folder.iterdir()), [])

    def assert_failure(self, stage, link):
        with (
            patch("os.link", side_effect=link),
            self.assertRaises(FolderCheckFailed) as caught,
        ):
            check_folder(self.folder)
        self.assert_report(caught.exception.report, stage)

    def test_unsupported_hard_links_leave_no_files_and_allow_retry(self):
        self.assert_failure("publish", OSError("private-marker"))
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertTrue(check_folder(self.folder)["hard_link"])
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_second_link_must_explicitly_refuse_an_existing_target(self):
        link = os.link

        def silent_success(src, dst):
            if not Path(dst).exists():
                link(src, dst)

        self.assert_failure("conflict", silent_success)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_detects_incomplete_contents_after_publication(self):
        link = os.link

        def truncate(src, dst):
            link(src, dst)
            Path(dst).write_bytes(b"")

        self.assert_failure("read_back", truncate)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_cleanup_never_removes_an_unexpected_file(self):
        link = os.link

        def add_file(src, dst):
            link(src, dst)
            (Path(dst).parent / "unexpected").write_bytes(b"untouched")

        self.assert_failure("cleanup", add_file)
        (child,) = self.folder.glob(".handoff-check-*")
        self.assertEqual((child / "unexpected").read_bytes(), b"untouched")

    def test_replacement_at_a_probe_path_is_preserved(self):
        link = os.link

        def replace_source(src, dst):
            link(src, dst)
            Path(src).unlink()
            Path(src).write_bytes(b"replacement")

        self.assert_failure("cleanup", replace_source)
        (child,) = self.folder.glob(".handoff-check-*")
        (remaining,) = child.iterdir()
        self.assertEqual(remaining.read_bytes(), b"replacement")
