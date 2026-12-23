"""Use only synthetic launchers and app bundles."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import discovery


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.apps = self.home / "Applications"
        self.bin = self.home / "bin"
        self.bin.mkdir()

    def launcher(self, name):
        target = self.bin / (name + (".cmd" if os.name == "nt" else ""))
        target.write_text("invalid test launcher")
        target.chmod(0o700)
        return target

    def scan(self, *bins):
        entries = discovery.discover(
            path=os.pathsep.join(map(str, bins)), app_roots=[self.apps]
        )
        return {item["id"]: item for item in entries if item["installed"]}

    def test_bundled_dsh_with_empty_path(self):
        cli = self.apps / "DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
        cli.parent.mkdir(parents=True)
        cli.touch(mode=0o700)
        with (
            patch("discovery.sys.platform", "darwin"),
            patch("discovery.SYSTEM_APPLICATIONS", self.home / "system"),
        ):
            clients = discovery.discover(path="", home=self.home)
        self.assertEqual([c["id"] for c in clients if c["installed"]], ["dsh"])
        dsh = next(c for c in clients if c["id"] == "dsh")
        self.assertEqual(dsh["markers"], ["bundled_cli"])
        self.assertEqual(len(clients), len({c["id"] for c in clients}))
        for client in clients:
            self.assertEqual(client["installed"], bool(client["markers"]))
            self.assertEqual(set(client), {"id", "label", "installed", "markers"})

    def test_metadata_only_and_no_paths(self):
        for name in ("claude", "codex", "muse", "unrelated"):
            self.launcher(name)
        self.assertNotIn("muse", self.scan(self.bin))
        for app in ("Claude", "ChatGPT", "Muse"):
            info = self.apps / f"{app}.app" / "Contents" / "Info.plist"
            info.parent.mkdir(parents=True)
            info.write_text("unread test data")
        with ExitStack() as stack:
            for operation in (
                "subprocess.Popen",
                "os.system",
                "os.scandir",
                "os.listdir",
                "builtins.open",
                "io.open",
                "os.open",
            ):
                stack.enter_context(patch(operation, side_effect=AssertionError))
            found = self.scan(self.bin, self.bin)
        self.assertEqual(set(found), {"claude", "codex", "chatgpt", "muse"})
        self.assertEqual(found["muse"]["label"], "Meta Muse")
        self.assertEqual(found["muse"]["markers"], ["mac_app"])
        self.assertEqual(found["claude"]["markers"], ["path_cli", "mac_app"])
        self.assertEqual(found["codex"]["markers"], ["path_cli"])
        self.assertEqual(found["chatgpt"]["markers"], ["mac_app"])
        self.assertNotIn(self.home.name, json.dumps(found, ensure_ascii=False))

    def test_default_environment_and_explicit_override(self):
        self.launcher("gemini")
        info = self.apps / "Cursor.app" / "Contents" / "Info.plist"
        info.parent.mkdir(parents=True)
        info.touch()
        with (
            patch("discovery.sys.platform", "darwin"),
            patch("discovery.SYSTEM_APPLICATIONS", self.home / "system"),
            patch.dict(os.environ, HOME=str(self.home), PATH=str(self.bin)),
        ):
            clients = discovery.discover()
            self.assertEqual(
                {c["id"] for c in clients if c["installed"]}, {"gemini", "cursor"}
            )
            empty = discovery.discover(path="", app_roots=[])
            self.assertFalse(any(c["installed"] for c in empty))

    def test_skip_empty_relative_current_and_missing_entries(self):
        self.launcher("dsh")
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.home)
        self.assertEqual(self.scan("bin"), {})
        os.chdir(self.bin)
        self.assertEqual(self.scan("", ".", self.bin, self.bin / "x"), {})

    @unittest.skipIf(os.name == "nt", "POSIX execute bits and symlinks")
    def test_skip_invalid_targets_and_cwd_alias(self):
        self.launcher("codex").chmod(0o600)
        (self.bin / "gemini").mkdir()
        (self.bin / "dsh").symlink_to(self.bin / "missing")
        (self.bin / "claude").symlink_to(self.bin / "claude")
        self.assertEqual(self.scan(self.bin), {})
        self.launcher("opencode")
        alias = self.home / "alias"
        alias.symlink_to(self.bin, target_is_directory=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.bin)
        self.assertEqual(self.scan(alias), {})
