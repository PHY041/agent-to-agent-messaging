"""Carry only two JSON files between independent mailboxes and processes."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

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

        # Same text and local sender, but a different parent with its own ID.
        note = ("send", "desk", "--from", "lead", "--to", "editor", "observer")
        self.other = self.receiver(*note, "--key", "note", body=self.question)["id"]
        received = self.command("receive")
        self.local_id = received["id"]
        self.assertEqual(received, dict(id=self.local_id, duplicate=False))
        self.assertNotEqual(self.local_id, mid)

    def command(self, action, rid=None, reviewer="editor", *, rejected=None):
        script = Path(__file__).resolve().parents[1] / "file_peer.py"
        cmd = [sys.executable, "-B", "-S", "-X", "utf8", script]
        cmd.extend(["--db", self.peer / "demo.db"])
        cmd.extend([action, "desk", "lead", reviewer, self.folder])
        if rid is not None:
            cmd.extend(["--reply-id", str(rid)])
        child = subprocess.run(
            cmd,
            cwd=self.peer,
            env=isolated_env(self.peer),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf8",
            timeout=20,
        )
        if rejected:
            self.assertEqual(child.returncode, 1, child.stderr)
            self.assertFalse(child.stdout)
            error = json.loads(child.stderr)
            self.assertEqual(error["code"], "file_peer_failed")
            self.assertEqual(error["stage"], rejected)
            for private in (self.ticket, str(self.peer), "private-value", "Traceback"):
                self.assertNotIn(private, child.stderr)
            return
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertFalse(child.stderr)
        return json.loads(child.stdout)

    def answer(self, mid, body, role="editor"):
        args = ("reply", "desk", str(mid), "--as", role, "--key", f"answer-{mid}")
        return self.receiver(*args, "--if-unanswered", body=body)["id"]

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
