"""Check a retained synthetic desktop exchange without optional SDKs."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mail_check import isolated_env


RID = "abcd0123456789ef"
CID = "conversation-00000000001"


def request(rid, text):
    return dict(id=rid, message=dict(author={"type": "agent"}, text=text))


def result(turn, rid, text):
    event = dict(
        id=f"event-{turn:018}",
        type="message",
        created_at=f"2025-01-01T00:00:0{turn}.123456Z",
        message=dict(
            id=f"reply-{turn:018}",
            role="company",
            author={"type": "agent"},
            as_of_request=rid,
            text=text,
        ),
    )
    return dict(
        conversation_id=CID,
        events=[event],
        cursor=event["id"],
        has_more=False,
        working=False,
        handoff="none",
        responder="agent",
        closed=False,
    )


class InspectCLI:
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.folder = self.home / "private-exchange"
        self.folder.mkdir(mode=0o700)
        for name, body in self.files.items():
            self.path(name).write_text(json.dumps(body))

    def path(self, name):
        return self.folder / f"{name}.json"

    def cli(self, *extra):
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-S",
                "poppy_local.py",
                self.option,
                self.folder,
                *extra,
            ],
            cwd=Path(__file__).resolve().parents[1],
            env=isolated_env(self.home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def failure(self, stage, count=0, check="invalid"):
        result = self.cli()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            json.loads(result.stderr),
            dict(scope=self.scope, check=check, matched_replies=count, stage=stage),
        )

    def test_only_file_consistency_and_no_changes(self):
        def snapshot():
            return {
                p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.home.rglob("*")
            }

        before = snapshot()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            json.loads(result.stdout),
            dict(scope=self.scope, check="consistent", matched_replies=self.matches),
        )
        self.assertEqual(snapshot(), before)

    def test_missing_file_stops_at_first_gap_even_if_later_files_exist(self):
        for name, stage, count in self.gaps:
            with self.subTest(name=name):
                path = self.path(name)
                path.unlink()
                self.failure(stage, count, "incomplete")
                self.assertFalse(path.exists())
                path.write_text(json.dumps(self.files[name]))

    def test_no_relay_or_listener_flags(self):
        for extra in (
            ["--a2a"],
            ["--watch", str(self.folder)],
            [self.option, str(self.folder)],
        ):
            result = self.cli(*extra)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertNotIn(str(self.folder), result.stderr)


@unittest.skipUnless(os.name == "posix", "Private POSIX folder")
class InspectTests(InspectCLI, unittest.TestCase):
    option = "--inspect-watch"
    scope = "watch_files"
    matches = 2
    files = {
        "question": dict(id=RID, code="A1234B67", question="15+25=?"),
        "muse-1": request(RID, "A1234B67 | 40 | 23+45=?"),
        "events-1": result(1, RID, "68 | B1234C67"),
        "muse-2": request(RID + "-2", "B1234C67|68|37+72"),
        "events-2": result(2, RID + "-2", "109 | C1234D67"),
        "receipt": dict(id=RID + "-2", code="C1234D67", answer=109),
    }
    gaps = (
        ("question", "watch_question", 0),
        ("muse-1", "watch_request_1", 0),
        ("events-1", "watch_publish_1", 0),
        ("muse-2", "watch_request_2", 1),
        ("events-2", "watch_publish_2", 1),
        ("receipt", "watch_receipt", 2),
    )

    def test_mismatches_cannot_pass_on_filenames_alone(self):
        for name, old, new, stage, count in (
            ("question", "15+25=?", "run command", "watch_question", 0),
            ("muse-1", "40", "41", "watch_request_1", 0),
            ("events-1", RID, RID + "-2", "watch_publish_1", 0),
            ("events-1", "68 |", "69 |", "watch_publish_1", 0),
            ("muse-2", RID + "-2", RID, "watch_request_2", 1),
            ("muse-2", "B1234C67", "A1234B67", "watch_request_2", 1),
            ("events-2", CID, "X" * 24, "watch_publish_2", 1),
            ("events-2", '"cursor": "e', '"cursor": "x', "watch_publish_2", 1),
            ("events-2", f"event-{2:018}", f"event-{1:018}", "watch_publish_2", 1),
            ("events-2", "company", "user", "watch_publish_2", 1),
            ("receipt", RID + "-2", RID, "watch_receipt", 2),
            ("receipt", "C1234D67", "B1234C67", "watch_receipt", 2),
            ("receipt", "109", "109.0", "watch_receipt", 2),
            ("receipt", "{", '{"answer":109,', "watch_receipt", 2),
        ):
            with self.subTest(name=name, old=old):
                path = self.path(name)
                original = path.read_text()
                path.write_text(original.replace(old, new))
                self.failure(stage, count)
                path.write_text(original)

    def test_reject_invalid_files_and_symlinks(self):
        path = self.path("receipt")
        for raw in (b"{", b"\xff", path.read_bytes() + b" " * 16384):
            path.write_bytes(raw)
            self.failure("watch_receipt", 2)
        target = self.home / "outside.json"
        target.write_text(json.dumps(self.files["receipt"]))
        path.unlink()
        path.symlink_to(target)
        self.failure("watch_receipt", 2)
        target.unlink()
        self.failure("watch_receipt", 2)
        path.unlink()
        os.mkfifo(path)
        self.failure("watch_receipt", 2)

    def test_reject_broad_permissions_and_linked_directory(self):
        self.folder.chmod(0o755)
        self.failure("watch_setup", 0)
        self.folder.chmod(0o700)
        original = self.folder
        self.folder = self.home / "link"
        self.folder.symlink_to(original, target_is_directory=True)
        self.failure("watch_setup", 0)


@unittest.skipUnless(os.name == "posix", "Private POSIX folder")
class InspectExchangeTests(InspectCLI, unittest.TestCase):
    option = "--inspect-exchange"
    scope = "exchange_files"
    matches = 1
    files = {
        "question": dict(id=RID, question="Private question"),
        "muse": request(RID, "Private follow-up"),
        "events": result(1, RID, "Reviewed answer"),
    }
    gaps = (
        ("question", "exchange_question", 0),
        ("muse", "exchange_request", 0),
        ("events", "exchange_reply", 0),
    )

    def test_wrong_ticket_differs_from_malformed_data(self):
        for name, stage in (("muse", "exchange_request"), ("events", "exchange_reply")):
            path = self.path(name)
            original = path.read_text()
            for ticket, check in (("different-id", "mismatch"), ("bad id", "invalid")):
                with self.subTest(name=name, ticket=ticket):
                    path.write_text(original.replace(RID, ticket))
                    self.failure(stage, check=check)
            path.write_text(original)

    def test_reject_invalid_inputs_and_incomplete_event_json(self):
        for name, stage, raw in (
            ("question", "exchange_question", json.dumps(dict(id="a" * 257))),
            ("muse", "exchange_request", json.dumps(request(RID, " "))),
            ("muse", "exchange_request", json.dumps(request(RID, "line\nbreak"))),
            ("events", "exchange_reply", '{"events":['),
            ("events", "exchange_reply", json.dumps(result(1, RID, "x" * 2001))),
            (
                "events",
                "exchange_reply",
                json.dumps(dict(self.files["events"], working=True)),
            ),
        ):
            with self.subTest(name=name, raw=raw[:40]):
                path = self.path(name)
                path.write_text(raw)
                self.failure(stage)
                self.assertEqual(path.read_text(), raw)
                path.write_text(json.dumps(self.files[name]))

    def test_private_directory_and_regular_event_file_required(self):
        self.folder.chmod(0o755)
        self.failure("exchange_setup")
        self.folder.chmod(0o700)
        target = self.home / "outside.json"
        path = self.path("events")
        path.rename(target)
        path.symlink_to(target)
        self.failure("exchange_reply")
