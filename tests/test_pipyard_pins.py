"""Private checkpoints for synthetic Pipyard deliveries."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

import link
from mail_check import isolated_env
from pipyard_mail import demo, load_pin, pin_exchange, resume_exchange, save_pin


@unittest.skipUnless(os.name == "posix", "Private POSIX folders required")
class PinStorageTest(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        env = patch.dict(os.environ, isolated_env(self.root), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.folder = self.root / "pins"
        self.folder.mkdir(mode=0o700)
        self.pin = dict(key="a" * 32, binding="pipyard:pin:v1:" + "b" * 64)

    def assert_rejected(self, op="op", folder=None, error=ValueError):
        folder = folder or self.folder
        self.assertRaises(error, load_pin, folder, op)
        self.assertRaises(error, save_pin, folder, op, self.pin)

    def test_identical_questions_resume_in_reverse_order(self):
        db = self.root / "work.db"
        args = ["--db", str(db), "create", "work", "lead", "desk"]
        link.run_mailbox_command(link.cli().parse_args(args))
        address = (db, "work", "lead", "desk")
        generation = "e" * 32
        first = dict(
            provider="worker",
            id="00000000-0000-4000-8000-000000000001",
            receipt="a" * 32,
            key="b" * 32,
            text="Ready?",
        )
        second = dict(first, receipt="c" * 32, key="d" * 32)
        for op, ticket in (("A:1", first), ("A:2", second)):
            pin = pin_exchange(*address, ticket, generation=generation)
            self.assertEqual(save_pin(self.folder, op, pin), "saved")
        for op, ticket, reply in (("A:2", second, 2), ("A:1", first, 4)):
            pin = load_pin(self.folder, op)
            saved = dict(ticket, status="answered", reply="Yes.")
            result = resume_exchange(*address, pin, saved, generation=generation)
            self.assertEqual(result["reply_id"], reply)

    def test_racing_writers_agree_on_one_pin(self):
        start = Barrier(4, timeout=10)
        other = dict(self.pin, binding="pipyard:pin:v1:" + "c" * 64)

        def save(pin):
            start.wait()
            try:
                return save_pin(self.folder, "op", pin)
            except ValueError:
                return "conflict"

        with ThreadPoolExecutor(max_workers=4) as pool:
            pins = [self.pin, other] * 2
            results = list(pool.map(save, pins))
        self.assertCountEqual(
            results, ["saved", "already_saved", "conflict", "conflict"]
        )
        winner = pins[results.index("saved")]
        (path,) = self.folder.iterdir()
        original = path.read_bytes()
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual(save_pin(self.folder, "op", winner), "already_saved")
        with self.assertRaises(ValueError):
            save_pin(self.folder, "op", dict(winner, key="d" * 32))
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(load_pin(self.folder, "op"), winner)

    def test_copied_checkpoint_cannot_change_operation(self):
        save_pin(self.folder, "one", self.pin)
        (source,) = self.folder.iterdir()
        save_pin(self.folder, "two", self.pin)
        (target,) = set(self.folder.iterdir()) - {source}
        target.write_bytes(source.read_bytes())
        self.assert_rejected("two")

    def test_invalid_operations_and_pins_leave_no_files(self):
        for op in (None, "", "../out", "_x", "a/b", "a\n", "é", "x" * 129):
            with self.subTest(op=op):
                self.assert_rejected(op)
        for pin in (
            None,
            {},
            dict(self.pin, extra="x"),
            dict(self.pin, key="A" * 32),
            dict(self.pin, key="a" * 31),
            dict(self.pin, binding=None),
            dict(self.pin, binding="b" * 64),
            dict(self.pin, binding=self.pin["binding"][:-1]),
        ):
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                save_pin(self.folder, "op", pin)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_reject_corrupt_records_without_replacing_them(self):
        save_pin(self.folder, "op", self.pin)
        (path,) = self.folder.iterdir()
        raw = path.read_bytes().strip()
        for data in (
            raw[:5],
            raw[:-1] + b"," + raw[1:],
            raw.replace(b"a" * 32, b"X" * 32),
        ):
            path.write_bytes(data)
            self.assert_rejected()
            self.assertEqual(path.read_bytes(), data)

    def test_reject_symlinks_and_shared_permissions(self):
        save_pin(self.folder, "op", self.pin)
        (path,) = self.folder.iterdir()
        alias = self.root / "alias"
        alias.symlink_to(self.folder)
        self.assert_rejected(folder=alias, error=OSError)
        self.folder.chmod(0o750)
        self.assert_rejected()
        self.folder.chmod(0o700)
        path.chmod(0o640)
        self.assert_rejected()
        path.chmod(0o600)
        outside = path.rename(self.root / "outside")
        path.symlink_to(outside)
        self.assert_rejected()

    def test_demo_files_preserve_the_original_pair(self):
        report = demo(checkpoints=True)
        self.assertEqual(report["recovered"], dict(report["first"], duplicate=True))
        self.assertEqual(report["second"]["reply_id"], 4)

    def test_unreadable_temporary_file_is_not_published(self):
        old = os.umask(0o400)
        try:
            with self.assertRaises(ValueError):
                save_pin(self.folder, "op", self.pin)
        finally:
            os.umask(old)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(save_pin(self.folder, "op", self.pin), "saved")

    def test_failed_publication_leaves_no_checkpoint(self):
        with patch("os.link", side_effect=InterruptedError):
            self.assertRaises(InterruptedError, save_pin, self.folder, "op", self.pin)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertRaises(FileNotFoundError, load_pin, self.folder, "op")
        self.assertEqual(save_pin(self.folder, "op", self.pin), "saved")
