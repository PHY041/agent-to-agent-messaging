"""Transfer questions, replies and optional receipts between private mailboxes."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import file_peer
from file_drop import exchange, read_file
from mail_check import isolated_env, isolated_mailbox


class FilePeerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        origin, self.peer = root / "origin", root / "peer"
        origin.mkdir()
        self.peer.mkdir()
        self.sender = isolated_mailbox(origin)
        self.receiver = isolated_mailbox(self.peer)
        self.sender("create", "launch", "planner", "reviewer")
        self.receiver("create", "desk", "lead", "editor", "observer")
        self.question = "可以发布了吗？"
        send = ("send", "launch", "--from", "planner", "--to", "reviewer")
        mid = self.sender(*send, "--key", "draft", body=self.question)["id"]
        self.address = (origin / "demo.db", "launch", "reviewer", mid)
        exported = exchange(*self.address, origin, "export", if_unanswered=True)
        self.box = Path(exported["folder"])
        self.folder = self.peer / "incoming"
        self.folder.mkdir()
        self.note = self.folder / "question.json"
        shutil.copyfile(self.box / "question.json", self.note)
        self.ticket = read_file(self.note)["ticket"]
        self.reply = self.folder / "reply.json"
        self.receipt = self.box / "handoff-receipt.json"
        self.returned = self.folder / self.receipt.name

        # Same text and local sender, but a different parent with its own ID.
        note = ("send", "desk", "--from", "lead", "--to", "editor", "observer")
        self.other = self.receiver(*note, "--key", "note", body=self.question)["id"]
        received = self.command("receive")
        self.local_id = received["id"]
        self.assertEqual(received, dict(id=self.local_id, duplicate=False))
        self.assertNotEqual(self.local_id, mid)

    def command(self, action, rid=None, reviewer=None, *, options=(), rejected=None):
        script = Path(__file__).resolve().parents[1] / "file_peer.py"
        cmd = [sys.executable, "-B", "-S", "-X", "utf8", script]
        if action in ("stage-reply", "collect-status", "receipt", "receipt-status"):
            home = self.address[0].parent
            cmd.extend(["--db", self.address[0]])
            cmd.extend([action, "launch", "planner", reviewer or "reviewer", self.box])
        else:
            home = self.peer
            cmd.extend(["--db", self.peer / "demo.db"])
            cmd.extend([action, "desk", "lead", reviewer or "editor", self.folder])
        if rid is not None:
            cmd.extend(["--reply-id", str(rid)])
        cmd.extend(options)
        child = subprocess.run(
            cmd,
            cwd=home,
            env=isolated_env(home),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf8",
            timeout=20,
        )
        if rejected == "usage":
            self.assertEqual(child.returncode, 2, child.stderr)
            self.assertFalse(child.stdout)
            return
        if rejected:
            self.assertEqual(child.returncode, 1, child.stderr)
            self.assertFalse(child.stdout)
            error = json.loads(child.stderr)
            self.assertEqual(error["code"], "file_peer_failed")
            self.assertEqual(error["stage"], rejected)
            for private in (self.ticket, str(home), "private-value", "Traceback"):
                self.assertNotIn(private, child.stderr)
            return error
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertFalse(child.stderr)
        return json.loads(child.stdout)

    def answer(self, mid, body, role="editor"):
        args = ("reply", "desk", str(mid), "--as", role, "--key", f"answer-{mid}")
        return self.receiver(*args, "--if-unanswered", body=body)["id"]

    def draft(self, key, body):
        args = ("reply", "desk", str(self.local_id), "--as", "editor", "--key", key)
        return self.receiver(*args, body=body)["id"]

    def collect_answer(self, local=None):
        if local is None:
            local = self.answer(self.local_id, "Private review 🌱")
        self.command("pack", local)
        shutil.copyfile(self.reply, self.box / "reply.json")
        saved = exchange(*self.address, self.box, "collect", if_unanswered=True)
        self.assertNotEqual(saved["id"], local)
        return saved["id"], local

    def read_status(self, action, db, folder, **kwargs):
        def snapshot():
            return {
                path: (path.stat().st_mtime_ns, path.read_bytes())
                for path in (db, *folder.iterdir())
            }

        before = snapshot()
        result = self.command(action, **kwargs)
        self.assertEqual(snapshot(), before)
        return result

    def collect_status(self, **kwargs):
        return self.read_status("collect-status", self.address[0], self.box, **kwargs)

    def receipt_status(self, *, rejected=None):
        return self.read_status(
            "receipt-status", self.address[0], self.box, rejected=rejected
        )

    def pack_status(self, **kwargs):
        return self.read_status(
            "pack-status", self.peer / "demo.db", self.folder, **kwargs
        )

    def manual_reply(self):
        return self.sender(
            "reply",
            "launch",
            str(self.address[-1]),
            "--as",
            "reviewer",
            "--key",
            "manual",
            body=read_file(self.reply)["reply"],
        )["id"]

    def test_collect_status_tracks_handoff_without_mutating_files_or_mailbox(self):
        parent = self.address[-1]
        self.assertEqual(self.collect_status(), dict(reply_to=parent, status="waiting"))
        local = self.answer(self.local_id, "private-value")
        self.command("pack", local)
        self.command("stage-reply", options=("--from-file", self.reply))
        self.assertEqual(self.collect_status(), dict(reply_to=parent, status="staged"))
        saved = exchange(*self.address, self.box, "collect", if_unanswered=True)["id"]
        self.assertNotEqual(saved, local)
        expected = dict(id=saved, reply_to=parent, status="pending")
        self.assertEqual(self.collect_status(), expected)
        self.receipt_status(rejected="receipt")
        self.sender("ack", "launch", str(saved), "--as", "planner")
        handled = dict(expected, status="handled")
        self.assertEqual(self.collect_status(), handled)
        self.command("receipt", saved)
        self.assertEqual(self.collect_status(), handled)

    def test_collect_status_requires_original_export_and_no_transfer_options(self):
        for options in (
            ("--reply-id", "2"),
            ("--wait", "1"),
            ("--from-file", self.note),
        ):
            self.collect_status(options=options, rejected="usage")
        self.collect_status(reviewer="observer", rejected="collection")
        with patch.object(self, "box", self.folder):
            self.collect_status(rejected="collection")
        packed = dict(ticket="other", reply="private-value")
        (self.box / "reply.json").write_text(json.dumps(packed), encoding="utf8")
        self.collect_status(rejected="collection")

    def test_collect_status_rejects_premature_receipt_and_lost_or_changed_reply(self):
        self.collect_answer()
        data = file_peer._receipt_data(read_file(self.note), read_file(self.reply))
        self.receipt.write_text(json.dumps(data), encoding="utf8")
        self.collect_status(rejected="collection")
        self.receipt.unlink()
        reply = self.box / "reply.json"
        changed = dict(read_file(reply), reply="private-value")
        reply.write_text(json.dumps(changed), encoding="utf8")
        self.collect_status(rejected="collection")
        reply.unlink()
        self.collect_status(rejected="collection")

    def test_receipt_status_recovers_sender_ids_without_writing(self):
        saved, _ = self.collect_answer()
        self.receipt_status(rejected="receipt")
        self.sender("ack", "launch", str(saved), "--as", "planner")
        expected = dict(id=saved, reply_to=self.address[-1], status="ready")
        self.assertEqual(self.receipt_status(), expected)
        self.command("receipt", rejected="usage")
        self.command("receipt-status", saved, rejected="usage")
        self.command("receipt-status", options=("--wait", "1"), rejected="usage")
        self.assertFalse(self.receipt.exists())
        self.command("receipt", saved)
        self.assertEqual(
            self.receipt_status(), dict(expected, status="already_prepared")
        )
        wrong = dict(read_file(self.receipt), ticket="other")
        self.receipt.write_text(json.dumps(wrong), encoding="utf8")
        self.receipt_status(rejected="receipt")

    def test_receipt_status_never_infers_collection_from_matching_text(self):
        body = "private-value"
        self.command("pack", self.answer(self.local_id, body))
        shutil.copyfile(self.reply, self.box / "reply.json")
        self.receipt_status(rejected="receipt")
        manual = self.manual_reply()
        self.sender("ack", "launch", str(manual), "--as", "planner")
        self.receipt_status(rejected="receipt")
        self.collect_status(rejected="collection")

    def test_receipt_status_requires_original_export_and_unchanged_files(self):
        saved, _ = self.collect_answer()
        self.sender("ack", "launch", str(saved), "--as", "planner")
        with patch.object(self, "box", self.folder):
            self.receipt_status(rejected="receipt")
        reply = self.box / "reply.json"
        changed = dict(read_file(reply), reply="private-value")
        reply.write_text(json.dumps(changed), encoding="utf8")
        self.receipt_status(rejected="receipt")
        reply.unlink()
        self.receipt_status(rejected="receipt")
        shutil.copyfile(self.reply, reply)
        question = self.box / "question.json"
        question.write_bytes(b"{")
        self.receipt_status(rejected="question")
        question.unlink()
        self.receipt_status(rejected="question")

    def test_receipt_requires_handling_and_matches_without_changing_local_state(self):
        saved, local = self.collect_answer()
        self.command("receipt", saved, rejected="receipt")
        self.assertFalse(self.receipt.exists())
        self.sender("ack", "launch", str(saved), "--as", "planner")
        databases = (self.address[0], self.peer / "demo.db")
        before = [path.read_bytes() for path in databases]
        prepared = dict(
            id=saved, reply_to=self.address[-1], status="prepared", receipt="handled"
        )
        self.assertEqual(self.command("receipt", saved), prepared)
        data = read_file(self.receipt)
        self.assertEqual(set(data), {"ticket", "status", "sha256"})
        self.assertEqual(data["ticket"], self.ticket)
        self.assertEqual(data["status"], "handled")
        self.assertRegex(data["sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            self.command("receipt", saved), dict(prepared, status="already_prepared")
        )
        for rid in (local, None):
            pending = self.command("verify", rid, rejected="verify")
            self.assertEqual(pending["reason"], "receipt_pending")
        shutil.copyfile(self.receipt, self.returned)
        expected = dict(
            id=local, reply_to=self.local_id, status="matched", receipt="handled"
        )
        self.assertEqual(self.command("verify", local), expected)
        self.assertEqual(self.command("verify", local), expected)
        self.assertEqual(self.command("verify"), expected)
        self.assertEqual([path.read_bytes() for path in databases], before)

    def test_verify_wait_expires_without_resending_and_rejects_incomplete_files(self):
        saved, local = self.collect_answer()
        paths = (self.peer / "demo.db", self.note, self.reply)
        before = [path.read_bytes() for path in paths]
        wait = ("--wait", "1")
        error = self.command("verify", options=wait, rejected="verify")
        self.assertEqual(error["reason"], "receipt_timeout")
        self.assertFalse(self.returned.exists())
        self.returned.write_bytes(b"{")
        invalid = self.command("verify", local, options=wait, rejected="verify")
        self.assertNotIn(invalid.get("reason"), ("receipt_pending", "receipt_timeout"))
        self.assertEqual(self.returned.read_bytes(), b"{")
        self.sender("ack", "launch", str(saved), "--as", "planner")
        self.command("receipt", saved)
        shutil.copyfile(self.receipt, self.returned)
        result = self.command("verify", local, options=("--wait", "240"))
        self.assertEqual(result, self.command("verify"))
        self.assertEqual([path.read_bytes() for path in paths], before)

    def wait_during(self, on_sleep):
        argv = [
            "file_peer.py",
            "--db",
            str(self.peer / "demo.db"),
            "verify",
            "desk",
            "lead",
            "editor",
            str(self.folder),
            "--wait",
            "10",
        ]
        with (
            patch.object(sys, "argv", argv),
            patch("file_peer.sleep", side_effect=on_sleep),
            redirect_stdout(StringIO()) as out,
        ):
            file_peer.main()
        return json.loads(out.getvalue())

    def prepare_receipt(self):
        saved, local = self.collect_answer()
        self.sender("ack", "launch", str(saved), "--as", "planner")
        self.command("receipt", saved)
        return local

    def test_verify_recovers_local_id_when_receipt_arrives_during_wait(self):
        local = self.prepare_receipt()
        incoming = self.peer / "returned 收据.json"
        shutil.copyfile(self.receipt, incoming)
        source = ("--from-file", incoming)
        paths = (self.peer / "demo.db", self.note, self.reply, incoming)
        before = [path.read_bytes() for path in paths]
        expected = dict(id=local, reply_to=self.local_id, status="prepared")

        def publish(_):
            self.assertEqual(self.command("stage-receipt", options=source), expected)

        result = self.wait_during(publish)
        self.assertEqual(result, self.command("verify", local))
        self.assertEqual(
            self.command("stage-receipt", local, options=source),
            dict(expected, status="already_prepared"),
        )
        self.assertFalse(self.returned.samefile(incoming))
        self.assertEqual(read_file(self.returned), read_file(incoming))
        self.assertEqual([path.read_bytes() for path in paths], before)

    def test_stage_receipt_requires_one_source_and_never_waits(self):
        source = ("--from-file", self.receipt)
        for options in ((), source * 2, source + ("--wait", "1")):
            self.command("stage-receipt", options=options, rejected="usage")
        self.command("verify", options=source, rejected="usage")

    def test_stage_receipt_requires_a_unique_local_match_and_original_files(self):
        local = self.prepare_receipt()
        source = ("--from-file", self.receipt)
        later = self.draft("later", "Different draft")
        self.command("stage-receipt", later, options=source, rejected="selection")
        self.draft("same", read_file(self.reply)["reply"])
        for rid in (local, None):
            self.command("stage-receipt", rid, options=source, rejected="selection")
        self.reply.unlink()
        self.command("stage-receipt", options=source, rejected="verify")
        self.note.unlink()
        self.command("stage-receipt", options=source, rejected="question")
        self.assertFalse(self.returned.exists())

    def test_stage_receipt_checks_input_before_publishing_and_keeps_conflicts(self):
        self.prepare_receipt()
        incoming = self.peer / "download.json"
        source = ("--from-file", incoming)
        valid = read_file(self.receipt)
        other = ("0" if self.ticket[0] != "0" else "1") + self.ticket[1:]
        foreign = file_peer._receipt_data(
            dict(read_file(self.note), ticket=other),
            dict(read_file(self.reply), ticket=other),
        )
        different_answer = file_peer._receipt_data(
            read_file(self.note), dict(read_file(self.reply), reply="Other draft")
        )
        for data in (
            b"{",
            b'{"status":"handled",' + self.receipt.read_bytes()[1:],
            json.dumps(foreign).encode(),
            json.dumps(different_answer).encode(),
            json.dumps(dict(valid, status="pending")).encode(),
            json.dumps(dict(valid, extra="private-value")).encode(),
        ):
            incoming.write_bytes(data)
            self.command("stage-receipt", options=source, rejected="incoming")
            self.assertEqual(incoming.read_bytes(), data)
            self.assertFalse(self.returned.exists())

        shutil.copyfile(self.receipt, incoming)
        for data in (b"{", json.dumps(foreign).encode()):
            self.returned.write_bytes(data)
            self.command("stage-receipt", options=source, rejected="publish")
            self.assertEqual(self.returned.read_bytes(), data)
            self.assertEqual(
                set(self.folder.iterdir()), {self.note, self.reply, self.returned}
            )

    def test_wait_rejects_a_replacement_mailbox_even_with_identical_ids(self):
        saved, _ = self.collect_answer()
        self.sender("ack", "launch", str(saved), "--as", "planner")
        self.command("receipt", saved)

        def replace(_):
            db = self.peer / "demo.db"
            original = db.rename(self.peer / "original.db")
            shutil.copyfile(original, db)
            shutil.copyfile(self.receipt, self.returned)

        with self.assertRaises(SystemExit) as failure:
            self.wait_during(replace)
        error = json.loads(failure.exception.code)
        self.assertEqual(error["stage"], "selection")
        self.assertNotIn("reason", error)

    def test_wait_releases_the_mailbox_and_rechecks_for_identical_replies(self):
        self.collect_answer()

        def add_duplicate(_):
            self.draft("another", read_file(self.reply)["reply"])

        with self.assertRaises(SystemExit) as failure:
            self.wait_during(add_duplicate)
        self.assertEqual(json.loads(failure.exception.code)["stage"], "selection")

    def test_wait_is_single_bounded_and_only_for_verify(self):
        for action, rid in (("receive", None), ("pack", 3), ("receipt", 2)):
            self.command(action, rid, options=("--wait", "1"), rejected="usage")
        for value in ("0", "-1", "241", "1.5"):
            self.command("verify", options=("--wait", value), rejected="usage")
        self.command("verify", options=("--wait", "1") * 2, rejected="usage")

    def test_answered_reply_allows_receipt_but_never_replaces_a_conflict(self):
        saved, local = self.collect_answer()
        self.sender(
            "reply",
            "launch",
            str(saved),
            "--as",
            "planner",
            "--key",
            "follow",
            body="Thank you.",
        )
        self.assertEqual(self.receipt_status()["id"], saved)
        self.assertEqual(self.collect_status()["status"], "handled")
        self.assertEqual(self.command("receipt", saved)["status"], "prepared")
        shutil.copyfile(self.receipt, self.returned)
        self.assertEqual(self.command("verify", local)["status"], "matched")
        self.receipt.write_bytes(b"{")
        self.receipt_status(rejected="receipt")
        self.command("receipt", saved, rejected="publish")
        self.assertEqual(self.receipt.read_bytes(), b"{")

    def test_receipt_rejects_another_reply_even_with_same_text_and_parent(self):
        saved, _ = self.collect_answer()
        other = self.manual_reply()
        self.sender("ack-many", "launch", str(saved), str(other), "--as", "planner")
        self.assertEqual(self.receipt_status()["id"], saved)
        self.command("receipt", other, rejected="receipt")
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.command("receipt", saved)["status"], "prepared")

    def test_verify_recovers_only_the_returned_reply_after_later_drafts(self):
        self.draft("first", "Earlier draft")
        saved, local = self.collect_answer(self.draft("selected", "Private review 🌱"))
        self.sender("ack", "launch", str(saved), "--as", "planner")
        self.command("receipt", saved)
        shutil.copyfile(self.receipt, self.returned)
        later = self.draft("later", "private-value")
        paths = (self.peer / "demo.db", self.note, self.reply, self.returned)
        before = [path.read_bytes() for path in paths]
        self.command("verify", later, rejected="verify")
        self.command("verify", reviewer="observer", rejected="selection")
        expected = self.command("verify", local)
        self.assertEqual(self.command("verify"), expected)
        self.assertEqual([path.read_bytes() for path in paths], before)

    def test_valid_receipt_cannot_recover_a_reply_from_another_question(self):
        # A file answer can come from another copy of the question. This
        # mailbox has that answer only under a different, same-text parent.
        self.draft("local", "Different answer")
        self.answer(self.other, "private-value")
        self.reply.write_text(
            json.dumps(dict(ticket=self.ticket, reply="private-value")), encoding="utf8"
        )
        shutil.copyfile(self.reply, self.box / "reply.json")
        saved = exchange(*self.address, self.box, "collect", if_unanswered=True)
        self.sender("ack", "launch", str(saved["id"]), "--as", "planner")
        self.command("receipt", saved["id"])
        self.command(
            "stage-receipt", options=("--from-file", self.receipt), rejected="selection"
        )
        self.assertFalse(self.returned.exists())
        shutil.copyfile(self.receipt, self.returned)
        self.command("verify", rejected="selection")

    def test_verify_refuses_to_assign_a_receipt_to_two_identical_answers(self):
        saved, local = self.collect_answer()
        self.sender("ack", "launch", str(saved), "--as", "planner")
        self.command("receipt", saved)
        shutil.copyfile(self.receipt, self.returned)
        self.answer(self.other, read_file(self.reply)["reply"])
        self.assertEqual(self.command("verify", local)["status"], "matched")
        self.assertEqual(self.command("verify")["id"], local)
        same = self.draft("another", read_file(self.reply)["reply"])
        for rid in (local, same, None):
            self.command("verify", rid, rejected="selection")

    def test_verify_checks_the_local_reply_and_both_transferred_files(self):
        saved, local = self.collect_answer()
        self.sender("ack", "launch", str(saved), "--as", "planner")
        self.command("receipt", saved)
        data = read_file(self.receipt)
        digest = data["sha256"]
        changed_digest = ("0" if digest[0] != "0" else "1") + digest[1:]
        for change in (
            dict(ticket="other"),
            dict(status="pending"),
            dict(sha256=changed_digest),
            dict(note="private-value"),
        ):
            with self.subTest(field=list(change)):
                self.returned.write_text(
                    json.dumps(dict(data, **change)), encoding="utf8"
                )
                self.command("verify", local, rejected="verify")
                self.command("verify", rejected="verify")
        shutil.copyfile(self.receipt, self.returned)
        self.command("verify", self.other, rejected="selection")
        changed = dict(read_file(self.reply), reply="private-value")
        self.reply.write_text(json.dumps(changed), encoding="utf8")
        self.command("verify", local, rejected="verify")
        self.command("verify", rejected="verify")
        self.reply.unlink()
        self.command("verify", rejected="verify")
        self.assertFalse(self.reply.exists())

    def new_download(self):
        # A second review with identical wording and a different ticket.
        other = ("0" if self.ticket[0] != "0" else "1") + self.ticket[1:]
        path = self.peer / "question 复核.json"
        path.write_text(
            json.dumps(dict(question=self.question, ticket=other)), encoding="utf8"
        )
        return path

    def test_receive_from_file_reuses_the_original_id_after_answering(self):
        incoming = self.new_download()
        self.note.unlink()
        source = ("--from-file", incoming)
        original = incoming.read_bytes()
        saved = self.command("receive", options=source)
        self.assertEqual(saved, dict(id=self.local_id + 1, duplicate=False))
        self.assertEqual(incoming.read_bytes(), original)
        self.assertEqual(read_file(self.note), read_file(incoming))
        self.assertFalse(self.note.samefile(incoming))
        published = self.note.read_bytes()
        again = dict(saved, duplicate=True)
        self.assertEqual(self.command("receive", options=source), again)
        self.command("pack", self.answer(saved["id"], "Reviewed"))
        incoming.write_text(json.dumps(read_file(incoming), indent=2), encoding="utf8")
        self.assertEqual(self.command("receive", options=source), again)
        self.assertEqual(self.command("receive"), again)
        self.assertEqual(self.note.read_bytes(), published)

    def test_receive_from_file_protects_an_existing_review_and_receipt(self):
        local = self.prepare_receipt()
        shutil.copyfile(self.receipt, self.returned)
        incoming = self.new_download()
        paths = (self.peer / "demo.db", self.note, self.reply, self.returned, incoming)
        before = [p.read_bytes() for p in paths]
        self.command("receive", options=("--from-file", incoming), rejected="publish")
        self.assertEqual([p.read_bytes() for p in paths], before)
        result = self.command(
            "receive", options=("--from-file", self.box / "question.json")
        )
        self.assertEqual(result, dict(id=self.local_id, duplicate=True))
        self.assertEqual(self.command("verify")["id"], local)

    def test_receive_from_file_refuses_partial_conflicting_and_orphaned_files(self):
        incoming = self.new_download()
        changed = dict(read_file(incoming), question="Different question")
        self.note.unlink()
        db = self.peer / "demo.db"
        before = db.read_bytes()
        for path, data in (
            (self.note, b"{"),
            (self.note, json.dumps(changed).encode()),
            (self.reply, b"old reply"),
            (self.returned, b"old receipt"),
        ):
            with self.subTest(file=path.name, size=len(data)):
                path.write_bytes(data)
                self.command(
                    "receive", options=("--from-file", incoming), rejected="publish"
                )
                self.assertEqual(list(self.folder.iterdir()), [path])
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(db.read_bytes(), before)
                path.unlink()

    def test_receive_from_file_checks_outputs_after_a_manual_copy(self):
        self.prepare_receipt()
        shutil.copyfile(self.receipt, self.returned)
        incoming = self.new_download()
        shutil.copyfile(incoming, self.note)
        db = self.peer / "demo.db"
        before = db.read_bytes()
        for remove in (None, self.reply):
            if remove:
                remove.unlink()
            self.command(
                "receive", options=("--from-file", incoming), rejected="publish"
            )
            self.assertEqual(db.read_bytes(), before)
            self.assertEqual(self.note.read_bytes(), incoming.read_bytes())
            self.assertEqual(self.returned.read_bytes(), self.receipt.read_bytes())

    def test_receive_from_file_rejects_invalid_source_address_and_key(self):
        incoming = self.new_download()
        source = ("--from-file", incoming)
        self.note.unlink()
        db = self.peer / "demo.db"
        before = db.read_bytes()
        self.command("receive", options=source * 2, rejected="usage")
        self.command("receive", options=source + ("--wait", "1"), rejected="usage")
        self.command("receive", 1, options=source, rejected="usage")
        self.command("receive", reviewer="missing", options=source, rejected="receive")
        self.command("receive", reviewer="lead", options=source, rejected="receive")
        incoming.write_text(
            json.dumps(dict(question="private-value", ticket=self.ticket)),
            encoding="utf8",
        )
        self.command("receive", options=source, rejected="receive")
        incoming.write_bytes(b"{")
        self.command("receive", options=source, rejected="incoming")
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(db.read_bytes(), before)

    def test_receive_from_file_refuses_a_symlinked_question(self):
        incoming = self.new_download()
        alias = self.peer / "alias.json"
        try:
            alias.symlink_to(incoming)
        except (OSError, NotImplementedError):
            self.skipTest("File symlinks are unavailable")
        self.note.unlink()
        db = self.peer / "demo.db"
        before = db.read_bytes()
        self.command("receive", options=("--from-file", alias), rejected="incoming")
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(db.read_bytes(), before)

    def test_receive_from_file_recovers_after_failed_publication(self):
        incoming = self.new_download()
        self.note.unlink()
        db = self.peer / "demo.db"
        before = db.read_bytes()
        argv = [
            "file_peer.py",
            "--db",
            str(db),
            "receive",
            "desk",
            "lead",
            "editor",
            str(self.folder),
            "--from-file",
            str(incoming),
        ]
        with (
            patch("sys.argv", argv),
            patch("file_peer.os.link", side_effect=OSError("private-value")),
            redirect_stdout(StringIO()) as output,
            self.assertRaises(SystemExit) as stopped,
        ):
            file_peer.main()
        self.assertEqual(json.loads(str(stopped.exception))["stage"], "publish")
        self.assertNotIn("private-value", str(stopped.exception))
        self.assertFalse(output.getvalue())
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(db.read_bytes(), before)
        saved = self.command("receive", options=("--from-file", incoming))
        self.assertEqual(saved, dict(id=self.local_id + 1, duplicate=False))

    def test_stage_reply_requires_one_source_and_no_reply_id_or_wait(self):
        source = ("--from-file", self.reply)
        for options in ((), source * 2, source + ("--wait", "1")):
            self.command("stage-reply", options=options, rejected="usage")
        self.command("stage-reply", 2, options=source, rejected="usage")
        self.command("pack", 3, options=source, rejected="usage")

    def test_stage_reply_checks_the_export_and_other_answers(self):
        self.command("pack", self.answer(self.local_id, "private-value"))
        source = ("--from-file", self.reply)
        self.command(
            "stage-reply", reviewer="observer", options=source, rejected="export"
        )
        with patch.object(self, "box", self.folder):
            self.command("stage-reply", options=source, rejected="export")
        self.manual_reply()
        self.command("stage-reply", options=source, rejected="export")
        self.assertFalse((self.box / "reply.json").exists())
        (self.box / "question.json").unlink()
        self.command("stage-reply", options=source, rejected="question")

    def test_stage_reply_rejects_bad_input_and_preserves_existing_files(self):
        source = ("--from-file", self.reply)
        valid = dict(ticket=self.ticket, reply="private-value")
        other = ("0" if self.ticket[0] != "0" else "1") + self.ticket[1:]
        for data in (
            b"{",
            b'{"reply":"ignored",' + json.dumps(valid).encode()[1:],
            json.dumps(dict(valid, ticket=other)).encode(),
            json.dumps(dict(valid, extra=True)).encode(),
            json.dumps(dict(valid, reply=" ")).encode(),
        ):
            self.reply.write_bytes(data)
            self.command("stage-reply", options=source, rejected="incoming")
            self.assertEqual(self.reply.read_bytes(), data)
            self.assertEqual(list(self.box.iterdir()), [self.box / "question.json"])

        target = self.box / "reply.json"
        self.reply.write_text(json.dumps(valid), encoding="utf8")
        for data in (b"{", json.dumps(dict(valid, reply="First reply")).encode()):
            target.write_bytes(data)
            self.command("stage-reply", options=source, rejected="publish")
            self.assertEqual(target.read_bytes(), data)
            self.assertEqual(
                set(self.box.iterdir()), {self.box / "question.json", target}
            )

    def test_stage_reply_refuses_symlinked_source(self):
        self.command("pack", self.answer(self.local_id, "private-value"))
        alias = self.peer / "alias.json"
        try:
            alias.symlink_to(self.reply)
        except (OSError, NotImplementedError):
            self.skipTest("File symlinks are unavailable")
        self.command("stage-reply", options=("--from-file", alias), rejected="incoming")
        self.assertFalse((self.box / "reply.json").exists())

    def test_stage_reply_keeps_a_competing_publication(self):
        self.command("pack", self.answer(self.local_id, "private-value"))
        target = self.box / "reply.json"
        winner = dict(ticket=self.ticket, reply="Other answer")
        link = file_peer.os.link

        def compete(source, destination):
            self.assertEqual(read_file(Path(source)), read_file(self.reply))
            self.assertEqual(destination, target)
            with target.open("x", encoding="utf8") as stream:
                json.dump(winner, stream)
            link(source, destination)

        argv = [
            "file_peer.py",
            "--db",
            str(self.address[0]),
            "stage-reply",
            "launch",
            "planner",
            "reviewer",
            str(self.box),
            "--from-file",
            str(self.reply),
        ]
        with (
            patch("sys.argv", argv),
            patch("file_peer.os.link", side_effect=compete),
            redirect_stdout(StringIO()) as output,
            self.assertRaises(SystemExit) as stopped,
        ):
            file_peer.main()
        self.assertEqual(json.loads(str(stopped.exception))["stage"], "publish")
        self.assertFalse(output.getvalue())
        self.assertEqual(read_file(target), winner)
        self.assertEqual(set(self.box.iterdir()), {self.box / "question.json", target})

    def test_independent_ids_and_retries_return_one_answer_to_the_original(self):
        mid, local = self.address[-1], self.local_id
        inbox = self.receiver("inbox", "desk", "--as", "editor", "--only", str(local))
        expected = dict(
            id=local, source="lead", to=["editor"], text=self.question, reply_to=None
        )
        self.assertEqual(inbox["messages"], [expected])
        answer = "Ready 🌱"
        rid = self.answer(local, answer)
        self.assertEqual(self.command("receive"), dict(id=local, duplicate=True))
        before = (self.peer / "demo.db").read_bytes()
        packed = self.command("pack", rid)
        self.assertEqual(packed, dict(id=rid, reply_to=local, status="prepared"))
        self.assertEqual(
            read_file(self.reply),
            dict(ticket=read_file(self.note)["ticket"], reply=answer),
        )
        self.assertEqual(
            self.command("pack", rid), dict(packed, status="already_prepared")
        )
        self.assertEqual((self.peer / "demo.db").read_bytes(), before)
        incoming = self.address[0].parent / "review 复核.json"
        shutil.copyfile(self.reply, incoming)
        source = ("--from-file", incoming)
        target = self.box / "reply.json"
        before = self.address[0].read_bytes()
        staged = self.command("stage-reply", options=source)
        self.assertEqual(staged, dict(reply_to=mid, status="prepared"))
        self.assertFalse(incoming.samefile(target))
        again = dict(staged, status="already_prepared")
        self.assertEqual(self.command("stage-reply", options=source), again)
        self.assertEqual(self.address[0].read_bytes(), before)
        self.assertEqual(incoming.read_bytes(), self.reply.read_bytes())
        collect = (*self.address, self.box, "collect")
        first = exchange(*collect, if_unanswered=True)
        self.assertFalse(first["duplicate"])
        self.assertNotEqual(first["id"], rid)
        self.assertEqual(self.command("stage-reply", options=source), again)
        self.assertEqual(
            exchange(*collect, if_unanswered=True), dict(first, duplicate=True)
        )
        result = self.sender("inbox", "launch", "--as", "planner")
        returned = dict(
            id=first["id"], source="reviewer", to=["planner"], text=answer, reply_to=mid
        )
        self.assertEqual(result["messages"], [returned])
        target.unlink()
        changed = dict(read_file(incoming), reply="private-value")
        incoming.write_text(json.dumps(changed), encoding="utf8")
        self.command("stage-reply", options=source, rejected="incoming")
        self.assertFalse(target.exists())
        self.assertEqual(
            self.command("stage-reply", options=("--from-file", self.reply)), staged
        )
        self.assertEqual(read_file(target), read_file(self.reply))

    def test_pack_status_selects_only_a_reply_to_the_imported_question(self):
        self.answer(self.other, "private-value")
        self.pack_status(rejected="selection")
        rid = self.answer(self.local_id, "private-value")
        self.pack_status(reviewer="observer", rejected="selection")
        expected = dict(id=rid, reply_to=self.local_id, status="ready")
        self.assertEqual(self.pack_status(), expected)
        self.command("pack", rejected="usage")
        self.pack_status(rid=rid, rejected="usage")
        self.pack_status(options=("--wait", "1"), rejected="usage")
        self.pack_status(options=("--from-file", self.note), rejected="usage")
        self.assertFalse(self.reply.exists())
        self.command("pack", rid)
        self.assertEqual(self.pack_status(), dict(expected, status="already_prepared"))

    def test_pack_status_never_guesses_among_drafts(self):
        first = self.draft("first", "private-value")
        later = self.draft("later", "Different answer")
        error = self.pack_status(rejected="selection")
        self.assertEqual(error["reason"], "multiple_replies")
        self.assertEqual(error["reply_to"], self.local_id)
        self.assertNotIn("id", error)
        statuses = self.receiver(
            "statuses",
            "desk",
            str(error["reply_to"]),
            "--as",
            "editor",
            "--own-replies",
        )
        self.assertEqual(statuses["statuses"][0]["reply_ids"]["editor"], [first, later])
        wrong = self.pack_status(reviewer="observer", rejected="selection")
        self.assertNotIn("reply_to", wrong)
        self.command("pack", first)
        self.assertEqual(
            self.pack_status(),
            dict(id=first, reply_to=self.local_id, status="already_prepared"),
        )
        self.draft("same", "private-value")
        self.assertNotIn("reply_to", self.pack_status(rejected="selection"))

    def test_pack_status_checks_the_question_and_existing_reply(self):
        self.command("pack", self.answer(self.local_id, "private-value"))
        packed = read_file(self.reply)
        for data in (
            b"{",
            json.dumps(dict(packed, reply="Different answer")).encode(),
            json.dumps(dict(packed, ticket="other")).encode(),
        ):
            self.reply.write_bytes(data)
            self.pack_status(rejected="selection")
        self.reply.unlink()
        changed = dict(read_file(self.note), question="Different question")
        shutil.copyfile(self.new_download(), self.note)
        self.pack_status(rejected="selection")
        self.note.write_text(json.dumps(changed), encoding="utf8")
        self.pack_status(rejected="selection")
        self.note.write_bytes(b"{")
        self.pack_status(rejected="question")

    def test_pack_status_checks_returned_receipts_and_rejects_orphans(self):
        rid = self.prepare_receipt()
        shutil.copyfile(self.receipt, self.returned)
        self.assertEqual(
            self.pack_status(),
            dict(id=rid, reply_to=self.local_id, status="already_prepared"),
        )
        changed = dict(read_file(self.returned), status="pending")
        self.returned.write_text(json.dumps(changed), encoding="utf8")
        self.pack_status(rejected="selection")
        shutil.copyfile(self.receipt, self.returned)
        self.reply.unlink()
        self.pack_status(rejected="selection")

    def test_pack_status_rejects_a_symlink_to_the_matching_reply(self):
        self.command("pack", self.answer(self.local_id, "private-value"))
        original = self.reply.rename(self.peer / "saved.json")
        try:
            self.reply.symlink_to(original)
        except (OSError, NotImplementedError):
            self.skipTest("File symlinks are unavailable")
        self.pack_status(rejected="selection")
        self.assertTrue(self.reply.is_symlink())

    def test_pack_requires_the_selected_parent_and_its_local_reviewer(self):
        correct = self.answer(self.local_id, "Assigned answer")
        other = self.answer(self.other, "Separate answer")
        observer = self.answer(self.other, "Observer answer", "observer")
        for rid, role in (
            (self.local_id, "editor"),
            (other, "editor"),
            (observer, "observer"),
            (correct, "observer"),
        ):
            with self.subTest(rid=rid, role=role):
                self.command("pack", rid, role, rejected="selection")
                self.assertFalse(self.reply.exists())
        self.assertEqual(self.command("pack", correct)["reply_to"], self.local_id)
        self.assertEqual(read_file(self.reply)["reply"], "Assigned answer")

    def test_changed_text_with_the_same_ticket_cannot_redirect_an_answer(self):
        rid = self.answer(self.local_id, "Original answer")
        before = (self.peer / "demo.db").read_bytes()
        changed = dict(read_file(self.note), question="Changed question")
        self.note.write_text(json.dumps(changed), encoding="utf8")
        self.command("receive", rejected="receive")
        self.command("pack", rid, rejected="selection")
        self.assertFalse(self.reply.exists())
        self.assertEqual((self.peer / "demo.db").read_bytes(), before)

    def test_invalid_question_never_writes_to_the_receiving_mailbox(self):
        before = (self.peer / "demo.db").read_bytes()
        original = self.note.read_bytes()
        question = read_file(self.note)
        for data in (
            b'{"ticket":"ignored",' + original[1:],
            b"\xff",
            b"[" * 1200 + b"]" * 1200,
            original.ljust(16385, b" "),
            json.dumps(dict(question, ticket="private-value")).encode(),
            json.dumps(dict(question, sender="observer")).encode(),
            *(
                json.dumps(dict(question, question=value)).encode()
                for value in (None, "  ", "a\nb", "x" * 2001)
            ),
        ):
            with self.subTest(size=len(data)):
                self.note.write_bytes(data)
                self.command("receive", rejected="question")
                self.assertEqual((self.peer / "demo.db").read_bytes(), before)

    def test_pack_never_replaces_a_different_or_incomplete_file(self):
        rid = self.answer(self.local_id, "Selected answer")
        for data in (
            b"{",
            json.dumps(dict(ticket=self.ticket, reply="Other answer")).encode(),
            json.dumps(dict(ticket="0" * 24, reply="Selected answer")).encode(),
        ):
            self.reply.write_bytes(data)
            self.command("pack", rid, rejected="publish")
            self.assertEqual(self.reply.read_bytes(), data)
            self.assertEqual(set(self.folder.iterdir()), {self.note, self.reply})
