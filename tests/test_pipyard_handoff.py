"""Run the documented restart example from a downloaded source tree."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mail_check import isolated_env, isolated_mailbox
from pipyard_handoff import _host


SOURCE = Path(__file__).resolve().parents[1]


class PipyardHandoffTest(unittest.TestCase):
    def run_example(self, *args):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            existing = root / "demo.db"
            existing.write_bytes(b"leave this mailbox alone")
            result = subprocess.run(
                [sys.executable, "-B", "-S", str(SOURCE / "pipyard_mail.py"), *args],
                cwd=root,
                env=isolated_env(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(existing.read_bytes(), b"leave this mailbox alone")
            self.assertEqual(list(root.iterdir()), [existing])
            return result

    def test_clean_checkout_handoff(self):
        result = self.run_example("--handoff")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        first = dict(question_id=1, reply_id=2, duplicate=False)
        second = dict(question_id=3, reply_id=4, duplicate=False)
        self.assertEqual(
            json.loads(result.stdout),
            dict(
                before_import=0,
                imported=[first, second],
                acknowledged=2,
                replayed=[dict(first, duplicate=True), dict(second, duplicate=True)],
                pending_reply_ids=[4],
                message_count=4,
            ),
        )
        for page in ("README.md", "README.zh-CN.md", "docs/handoff.md"):
            self.assertIn(
                "python3 pipyard_mail.py --handoff",
                (SOURCE / page).read_text(encoding="utf8"),
            )

    def test_separate_demo_modes(self):
        for args in (("--checkpoints", "--handoff"), ("--handoff", "--db", "demo.db")):
            with self.subTest(args=args):
                result = self.run_example(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)

    def test_restart_rejects_a_different_answer_with_identical_text(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            mail = isolated_mailbox(root)
            mail("create", "review", "lead", "reviewer")
            _host(root, "prepare")
            history = root / "history.json"
            snapshot = json.loads(history.read_text(encoding="utf8"))
            pins = json.loads((root / "tasks.json").read_text(encoding="utf8"))
            first, second = (pins[op]["key"] for op in ("first", "second"))
            rows = snapshot["rows"]
            self.assertEqual(rows[first]["reply"], rows[second]["reply"])
            self.assertNotEqual(rows[first]["receipt"], rows[second]["receipt"])
            rows[first] = rows[second]
            history.write_text(json.dumps(snapshot), encoding="utf8")
            with self.assertRaises(subprocess.CalledProcessError):
                _host(root, "restore")
            self.assertFalse(mail("thread", "review")["messages"])
