"""Verify the disposable conference from outside the checkout."""

from importlib.util import find_spec
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mail_check import isolated_env
import peer_demo


SCRIPT = Path(__file__).resolve().parents[1] / "peer_demo.py"
HAS_CRYPTO = find_spec("cryptography") is not None


class PeerDemoTests(unittest.TestCase):
    def cli(self, *args, bare=False, node=None):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            marker = root / "phone.db"
            marker.write_bytes(b"untouched")
            env = isolated_env(root)
            env["PATH"] = str(Path(node).parent if node else root)
            python = [sys.executable, "-B", "-X", "utf8"]
            if bare:
                python.append("-S")
            result = subprocess.run(
                [*python, SCRIPT, *args],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf8",
                timeout=30,
            )
            self.assertEqual(list(root.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched")
            self.assertNotIn(str(root), result.stdout + result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            return result

    def test_missing_crypto_reports_setup_instead_of_success(self):
        result = self.cli(bare=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("requirements-peer.txt", result.stderr)

    def test_rejects_guest_count_outside_conference_limits(self):
        for count in ("1", "6"):
            with self.subTest(count=count):
                result = self.cli("--guests", count, bare=True)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("--guests", result.stderr)

    @unittest.skipUnless(HAS_CRYPTO, "Needs peer dependencies")
    def test_missing_node_reports_required_version(self):
        result = self.cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("Node", result.stderr)
        self.assertIn("22.16", result.stderr)

    def require_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Needs Node >= 22.16")
        with TemporaryDirectory() as tmp:
            version = subprocess.check_output(
                [node, "--version"], env=isolated_env(Path(tmp)), text=True, timeout=10
            )
        if tuple(map(int, version.lstrip("v").split(".")[:2])) < (22, 16):
            self.skipTest("Needs Node >= 22.16")
        return node

    @unittest.skipUnless(HAS_CRYPTO, "Needs peer dependencies")
    def test_default_and_largest_conferences_report_only_verified_counts(self):
        node = self.require_node()
        for guests, args in ((2, ()), (5, ("--guests", "5"))):
            with self.subTest(guests=guests):
                result = self.cli(*args, node=node)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(
                    json.loads(result.stdout),
                    dict(
                        ok=True,
                        mode="local",
                        participants=guests + 1,
                        completed_threads=guests,
                        rounds_per_guest=3,
                        late_joiners=1,
                        observations=3 * guests * (guests - 1),
                        duplicates=0,
                    ),
                )

    @unittest.skipUnless(HAS_CRYPTO, "Needs peer dependencies")
    def test_bad_parent_or_repeated_observation_cannot_pass(self):
        import peer

        self.require_node()
        history = peer.history
        transport = peer.request
        for fault in ("parent", "observation"):

            def altered(*call):
                row = history(*call)
                if row["observations"]:
                    if fault == "parent":
                        row["messages"][-1]["reply_to"] = None
                    else:
                        # Preserve the expected count while duplicating one turn.
                        row["observations"][-1] = row["observations"][0]
                return row

            with self.subTest(fault=fault), TemporaryDirectory() as tmp:
                with patch.object(peer, "history", altered):
                    with self.assertRaisesRegex(ValueError, "Conference check failed"):
                        peer_demo.conference(peer, Path(tmp).resolve(), 2)
                self.assertIs(peer.request, transport)
