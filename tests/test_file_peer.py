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

    def command(
        self, action, rid=None, reviewer="editor", *, options=(), rejected=None
    ):
        script = Path(__file__).resolve().parents[1] / "file_peer.py"
        cmd = [sys.executable, "-B", "-S", "-X", "utf8", script]
        if action in ("receipt", "receipt-status"):
            home = self.address[0].parent
            cmd.extend(["--db", self.address[0]])
            cmd.extend([action, "launch", "planner", "reviewer", self.box])
        else:
            home = self.peer
            cmd.extend(["--db", self.peer / "demo.db"])
            cmd.extend([action, "desk", "lead", reviewer, self.folder])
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

    def receipt_status(self, *, rejected=None):
        def snapshot():
            return {
                path: (path.stat().st_mtime_ns, path.read_bytes())
                for path in (self.address[0], *self.box.iterdir())
            }

        before = snapshot()
        result = self.command("receipt-status", rejected=rejected)
        self.assertEqual(snapshot(), before)
        return result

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

    def test_verify_recovers_local_id_when_receipt_arrives_during_wait(self):
        saved, local = self.collect_answer()
        self.sender("ack", "launch", str(saved), "--as", "planner")
        self.command("receipt", saved)
        staged = self.folder / "staged.json"
        shutil.copyfile(self.receipt, staged)
        result = self.wait_during(lambda _: staged.rename(self.returned))
        self.assertEqual(result, self.command("verify", local))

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
        shutil.copyfile(self.reply, self.box / "reply.json")
        collect = (*self.address, self.box, "collect")
        first = exchange(*collect, if_unanswered=True)
        self.assertFalse(first["duplicate"])
        self.assertNotEqual(first["id"], rid)
        self.assertEqual(
            exchange(*collect, if_unanswered=True), dict(first, duplicate=True)
        )
        result = self.sender("inbox", "launch", "--as", "planner")
        returned = dict(
            id=first["id"], source="reviewer", to=["planner"], text=answer, reply_to=mid
        )
        self.assertEqual(result["messages"], [returned])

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
