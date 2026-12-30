"""Every call opens a fresh SQLite connection to a temporary mailbox."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bench_resume import compare, compare_replies
import link


class RoomTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "local.db"
        self.call("create work lead docs dev extra")

    def call(self, command, text=""):
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO(text)), redirect_stdout(output):
            link.main(["--db", str(self.path), *command.split()])
        return json.loads(output.getvalue())

    def test_reopen_and_reply(self):
        message = self.call(
            "send work --from lead --to docs dev --key question", "进度？🌱\n"
        )
        mid = message["id"]
        self.assertIsInstance(mid, int)
        note = dict(
            id=mid, text="进度？🌱", source="lead", to=["docs", "dev"], reply_to=None
        )
        self.assertEqual(self.call("inbox work --as docs")["messages"], [note])
        self.assertEqual(self.call("inbox work --as extra")["messages"], [])
        self.assertEqual(
            self.call(f"inbox work --as dev --after {mid}")["messages"], []
        )
        status = f"status work {mid}"
        self.assertEqual(
            self.call(status)["recipients"], {"docs": "pending", "dev": "pending"}
        )
        self.call(f"ack work {mid} --as docs")
        reply = f"reply work {mid} --as dev --key answer"
        rid = self.call(reply, "Ready")["id"]
        self.assertEqual(self.call(reply, "Ready"), {"id": rid, "duplicate": True})
        self.assertEqual(self.call(f"ack work {mid} --as dev")["status"], "answered")
        self.assertEqual(
            self.call(status)["recipients"], {"docs": "acknowledged", "dev": "answered"}
        )
        response = dict(id=rid, text="Ready", source="dev", to=["lead"], reply_to=mid)
        self.assertEqual(self.call("inbox work --as lead")["messages"], [response])
        self.assertEqual(self.call("inbox work --as docs")["messages"], [note])
        self.assertEqual(self.call("thread work")["messages"], [note, response])

    def test_fingerprint_survives_receipts_replies_and_retries(self):
        self.call("send work --from lead --to dev docs --key q", "进度？🌱")
        read = "inbox work --as dev --only 1"
        plain = self.call(read)
        self.assertNotIn("fingerprint", plain)
        saved = self.call(read + " --fingerprint")
        token = saved["fingerprint"]
        # Preserve the wire format for receipts saved by older clients.
        self.assertEqual(
            token, "63f0d9d944736a6a625e9ecf77013aa0b9b0aa3fcf4259d284fa3e3bc2bf9c3b"
        )
        self.assertEqual(saved, dict(plain, fingerprint=token))
        guard = f" --expect-fingerprint={token}"
        self.call("ack work 1 --as dev" + guard)
        self.call("reply work 1 --as docs --key peer", "Ready")
        self.assertEqual(self.call(read + guard), saved)
        reply = "reply work 1 --as dev --key answer --if-unanswered" + guard
        self.assertEqual(self.call(reply, "OK"), dict(id=3, duplicate=False))
        self.assertEqual(self.call(reply, "OK"), dict(id=3, duplicate=True))
        self.assertEqual(self.call(read + guard), saved)
        self.assertEqual(self.call("ack work 1 --as dev" + guard)["status"], "answered")

    def test_fingerprint_checks_the_selected_delivery_before_writing(self):
        self.call("send work --from lead --to dev docs --key q", "First")
        self.call("send work --from lead --to dev docs --key another", "First")
        saved = self.call("inbox work --as dev --only 1 --fingerprint")
        guard = " --expect-fingerprint=" + saved["fingerprint"]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE messages SET body='Replacement' WHERE id=1")
        before = self.path.read_bytes()
        for command in (
            "inbox work --as dev --only 1",
            "inbox work --as dev --only 2",
            "ack work 1 --as dev",
            "reply work 1 --as dev --key answer --if-unanswered",
        ):
            with (
                self.subTest(command=command),
                self.assertRaises(link.CliError) as caught,
            ):
                self.call(command + guard, "OK")
            self.assertEqual(caught.exception.report["code"], "message_changed")
            for private in ("Replacement", "First", saved["fingerprint"]):
                self.assertNotIn(private, str(caught.exception.report))
            self.assertEqual(self.path.read_bytes(), before)

    def test_fingerprint_binds_an_identical_answer_to_its_question(self):
        self.call("send work --from lead --to dev --key q", "Review build A?")
        self.call("reply work 1 --as dev --key answer", "OK")
        read = "inbox work --as lead --only 2"
        saved = self.call(read + " --fingerprint")
        self.assertNotIn("Review build A?", str(saved))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE messages SET body='Review build B?' WHERE id=1")
        self.assertEqual(self.call(read)["messages"], saved["messages"])
        guard = " --expect-fingerprint=" + saved["fingerprint"]
        before = self.path.read_bytes()
        for command in (
            read,
            "ack work 2 --as lead --replies-to 1",
            "reply work 2 --as lead --key next",
        ):
            with self.subTest(command=command):
                with self.assertRaises(link.CliError) as caught:
                    self.call(command + guard, "Thanks")
                self.assertEqual(caught.exception.report["code"], "message_changed")
                self.assertEqual(self.path.read_bytes(), before)

    def test_fingerprint_requires_one_addressed_message(self):
        self.call("send work --from lead --to dev docs --key q", "Ready?")
        read = "inbox work --as dev --only 1"
        token = self.call(read + " --fingerprint")["fingerprint"]
        guard = " --expect-fingerprint=" + token
        for command in (
            "inbox work --as dev --fingerprint",
            "inbox work --as dev --ids 1" + guard,
            "inbox work --as extra --only 1 --fingerprint",
            "inbox work --as docs --only 1" + guard,
            read + " --unanswered --fingerprint",
            read + " --pending-replies" + guard,
            read + " --expect-fingerprint=",
            read + " --expect-fingerprint=bad",
            read + guard + guard,
            "ack work 1 --as dev --expect-fingerprint=bad",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.call(command)
        self.assertEqual(self.call("status work 1")["recipients"]["dev"], "pending")

    def test_room_receipt_never_grants_sender_details_or_a_batch(self):
        self.call("send work --from lead --to dev --key q", "Ready?")
        self.assertEqual(self.call("status work 1")["recipients"], {"dev": "pending"})
        with self.assertRaises(ValueError):
            self.call("status work 1 --as docs")
        with link.read_snapshot(self.path) as db:
            for command in (
                "status work 1 --as docs --details",
                "statuses work 1 --as docs",
                "status work 1 --as unknown",
                "status work 1",
            ):
                args = link.cli().parse_args(command.split())
                args.room_receipt = True
                with self.subTest(command=command), self.assertRaises(ValueError):
                    link.handle(db, args)

    def test_mailbox_file_check_protects_every_mcp_writer(self):
        self.call("send work --from lead --to docs --key q", "Ready?")
        before = self.path.read_bytes()
        for action in (
            "send work --from lead --to docs --key followup",
            "reply work 1 --as docs --key a",
            "ack work 1 --as docs",
            "ack-many work 1 --as docs",
        ):
            with self.subTest(action=action):
                with self.assertRaisesRegex(ValueError, "Mailbox changed"):
                    self.call(action + " --expect-file=other", "Ready")
                self.assertEqual(self.path.read_bytes(), before)

    def test_mailbox_file_check_before_commit_rolls_back(self):
        original = link.mailbox_file_id(self.path)
        action = f"send work --from lead --to docs --key q --expect-file={original}"
        before = self.path.read_bytes()
        # Simulate a late change without moving an open SQLite file.
        with (
            patch("link.mailbox_file_id", side_effect=[original, original, None]),
            patch("link.post", wraps=link.post) as write,
            self.assertRaisesRegex(ValueError, "Mailbox changed"),
        ):
            self.call(action, "Ready?")
        write.assert_called_once()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.call(action, "Ready?"), {"id": 1, "duplicate": False})

    def test_saved_reply_matches_only_the_original_exchange(self):
        self.call("send work --from lead --to dev docs --key q", "Ready?")
        self.call("reply work 1 --as dev --key a", "Ready")
        self.call("reply work 1 --as docs --key a", "Ready")
        args = dict(room="work", role="dev", parent=1, key="a", text="Ready", mid=2)

        def matches(**changes):
            return link.saved_reply_matches(self.path, **(args | changes))

        before = self.path.read_bytes()
        self.assertTrue(matches())
        self.assertFalse(matches(mid=3))
        self.assertFalse(matches(key="b"))
        self.assertFalse(matches(text="Changed"))
        self.assertFalse(matches(room="other"))
        self.assertEqual(self.path.read_bytes(), before)
        self.call("ack work 2 --as lead")
        self.assertTrue(matches())
        self.call("reply work 2 --as lead --key next", "Thanks")
        self.assertTrue(matches())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO deliveries(message,role) VALUES(2,'extra')")
        self.assertFalse(matches())

    def test_conditional_reply_preserves_replay_and_other_recipients(self):
        self.call("send work --from lead --to docs dev --key question", "Ready?")
        self.call("ack work 1 --as docs")
        command = "reply work 1 --as docs --if-unanswered --key "
        first = self.call(command + "a", "Ready")
        before = self.path.read_bytes()
        self.assertEqual(self.call(command + "a", "Ready"), dict(first, duplicate=True))
        with self.assertRaisesRegex(ValueError, "Key already used"):
            self.call(command + "a", "Changed")
        with self.assertRaises(link.CliError) as caught:
            self.call(command + "b", "Ready")
        self.assertEqual(caught.exception.report["code"], "reply_already_recorded")
        self.assertEqual(self.path.read_bytes(), before)
        self.call("reply work 1 --as dev --key a --if-unanswered", "Pending")
        self.call("reply work 1 --as docs --key b", "Follow-up")
        answers = self.call("inbox work --as lead --replies-to 1")["messages"]
        self.assertEqual(
            [m["text"] for m in answers], ["Ready", "Pending", "Follow-up"]
        )

    def test_guarded_reply_distinguishes_begin_failure_from_later_errors(self):
        self.call("send work --from lead --to dev --key q", "Ready?")
        command = "reply work 1 --as dev --key a"
        guarded = command + " --if-unanswered"
        connect = sqlite3.connect
        with closing(connect(self.path)) as writer, writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch(
                "sqlite3.connect",
                side_effect=lambda *a, **kw: connect(*a, timeout=0, **kw),
            ):
                with self.assertRaises(link.CliError) as failed:
                    self.call(guarded, "Reviewed")
                self.assertEqual(failed.exception.report["code"], "reply_not_started")
                with self.assertRaises(sqlite3.OperationalError):
                    self.call(command, "Reviewed")
        with patch(
            "link.handle", side_effect=sqlite3.OperationalError("storage error")
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.call(guarded, "Reviewed")
        self.assertEqual(self.call("status work 1")["recipients"], {"dev": "pending"})
        self.assertEqual(self.call(guarded, "Reviewed"), {"id": 2, "duplicate": False})

    def test_ack_many_commits_once_and_preserves_other_deliveries(self):
        for key in ("seen", "answered", "new", "skipped"):
            self.call(f"send work --from lead --to docs dev --key {key}", key)
        self.call("ack work 1 --as dev")
        self.call("reply work 2 --as dev --key done", "Done")
        statements = []
        connect = sqlite3.connect

        def trace(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        command = "ack-many work 3 1 2 --as dev"
        with patch("sqlite3.connect", side_effect=trace):
            result = self.call(command)
        self.assertEqual(
            result,
            dict(
                receipts=[
                    dict(id=3, role="dev", status="acknowledged"),
                    dict(id=1, role="dev", status="acknowledged"),
                    dict(id=2, role="dev", status="answered"),
                ]
            ),
        )
        self.assertEqual(statements.count("BEGIN IMMEDIATE"), 1)
        self.assertEqual(statements.count("COMMIT"), 1)
        self.assertEqual(sum(sql.startswith("UPDATE") for sql in statements), 1)
        self.assertFalse(any("body" in sql or "token" in sql for sql in statements))
        rows = self.call("statuses work 1 2 3 4 --as lead")["statuses"]
        self.assertEqual(
            [r["recipients"] for r in rows],
            [
                dict(docs="pending", dev=s)
                for s in ("acknowledged", "answered", "acknowledged", "pending")
            ],
        )
        before = self.path.read_bytes()
        self.assertEqual(self.call(command), result)
        self.assertEqual(self.path.read_bytes(), before)

    def test_ack_many_rejects_invalid_selections_and_rolls_back_partial_updates(self):
        self.call("send work --from lead --to dev --key a", "First")
        self.call("send work --from lead --to dev --key b", "Second")
        self.call("send work --from lead --to docs --key c", "Other role")
        self.call("create side lead dev")
        self.call("send side --from lead --to dev --key a", "Other room")
        before = self.path.read_bytes()
        for bad in (1, 3, 4, 999, 0, -1, 2**63):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call(f"ack-many work 1 {bad} 2 --as dev")
        for cmd in (
            "ack-many work --as dev",
            "ack-many work 1 2",
            "ack work 1 2 --as dev",
        ):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.call(cmd)
        self.assertEqual(self.path.read_bytes(), before)

        # Force a short update after validation. The successful row must also roll back.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """CREATE TRIGGER skip_second BEFORE UPDATE ON deliveries
                   WHEN OLD.message=2 BEGIN SELECT RAISE(IGNORE); END"""
            )
        with self.assertRaisesRegex(ValueError, "Incomplete acknowledgment"):
            self.call("ack-many work 1 2 --as dev")
        rows = self.call("statuses work 1 2 --as lead")["statuses"]
        self.assertEqual([row["recipients"]["dev"] for row in rows], ["pending"] * 2)

    def test_ack_by_parent_rejects_the_whole_mixed_selection_even_on_retry(self):
        for key in ("a", "b"):
            self.call(f"send work --from lead --to docs dev --key {key}", "Review?")
        self.call("reply work 1 --as dev --key a", "Ready")
        self.call("reply work 2 --as dev --key b", "Ready")
        self.call("reply work 1 --as docs --key a", "Ready")
        self.call("send work --from docs --to lead --key note", "Ready")
        before = self.path.read_bytes()
        reports = []
        for command in (
            "ack work 4",
            "ack-many work 3 4",
            "ack-many work 5 6",
            "ack work 99",
        ):
            with self.subTest(command=command):
                with self.assertRaises(link.CliError) as error:
                    self.call(command + " --as lead --replies-to 1")
                reports.append(error.exception.report)
        self.assertEqual(reports, [reports[0]] * 4)
        self.assertEqual(reports[0]["code"], "ack_selection_mismatch")
        self.assertEqual(set(reports[0]), {"code", "error", "hint"})
        for parent in (0, -1, 2**63, 99):
            with self.subTest(parent=parent), self.assertRaises(ValueError):
                self.call(f"ack work 3 --as lead --replies-to {parent}")
        with self.assertRaises(link.CliError) as repeated:
            self.call("ack work 3 --as lead --replies-to 2 --replies-to 1")
        self.assertEqual(repeated.exception.report["code"], "repeated_selector")
        self.assertEqual(self.path.read_bytes(), before)

        command = "ack-many work 5 3 --as lead --replies-to 1"
        result = self.call(command)
        self.assertEqual([r["id"] for r in result["receipts"]], [5, 3])
        self.assertEqual(self.call(command), result)
        self.call("reply work 3 --as lead --key follow", "Thanks")
        retry = self.call(command)
        self.assertEqual(
            [r["status"] for r in retry["receipts"]], ["acknowledged", "answered"]
        )
        before = self.path.read_bytes()
        for command in (
            "ack-many work 4 3 --as lead --replies-to 2",
            "ack work 7 --as dev --replies-to 1",
        ):
            with self.assertRaises(ValueError):
                self.call(command)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.call("ack work 7 --as dev --replies-to 3")["id"], 7)
        self.assertEqual(self.call("ack work 4 --as lead --replies-to 2")["id"], 4)

    def test_ack_by_responder_keeps_the_inbox_filter_on_retry(self):
        self.call("send work --from lead --to dev docs --key q", "Review?")
        for role, key in (("dev", "a"), ("docs", "a"), ("dev", "b")):
            self.call(f"reply work 1 --as {role} --key {key}", "Ready")
        page = self.call(
            "inbox work --as lead --replies-to-key q --replies-from dev --pending-replies"
        )
        self.assertEqual([m["id"] for m in page["messages"]], [2, 4])
        self.call("send work --from lead --to dev --key next", "Review?")
        self.call("reply work 5 --as dev --key c", "Ready")
        guard = "--as lead --replies-to 1 --replies-from dev"
        before = self.path.read_bytes()
        for command in (
            f"ack work 3 {guard}",
            f"ack-many work 2 3 {guard}",
            f"ack-many work 2 6 {guard}",
            "ack work 2 --as lead --replies-from dev",
            "ack-many work 2 4 --as lead --replies-from dev",
            "ack work 2 --as lead --replies-to 1 --replies-from extra",
            "ack work 2 --as lead --replies-to 1 --replies-from DEV",
            "ack work 2 --as lead --replies-to 1 --replies-from bad/role",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.call(command)
        with self.assertRaises(link.CliError) as repeated:
            self.call(f"ack work 3 {guard} --replies-from docs")
        self.assertEqual(repeated.exception.report["code"], "repeated_selector")
        self.assertEqual(self.path.read_bytes(), before)

        command = f"ack-many work 4 2 {guard}"
        batch = self.call(command)
        self.assertEqual([r["id"] for r in batch["receipts"]], [4, 2])
        self.assertEqual(self.call(command), batch)
        self.call("reply work 2 --as lead --key follow", "When?")
        self.assertEqual(self.call(f"ack work 2 {guard}")["status"], "answered")
        for handled in (2, 4):
            with self.assertRaises(ValueError):
                self.call(
                    f"ack-many work 3 {handled} --as lead --replies-to 1 --replies-from docs"
                )
        self.assertEqual(self.call("status work 3")["recipients"], {"lead": "pending"})
        docs = self.call("ack work 3 --as lead --replies-to 1 --replies-from docs")
        self.assertEqual(docs["status"], "acknowledged")

    def test_ack_by_parent_requires_a_valid_delivery_chain_in_the_same_room(self):
        self.call("send work --from lead --to dev --key q", "Review?")
        self.call("reply work 1 --as dev --key a", "Ready")
        self.call("create side lead dev")
        for change in (
            "UPDATE messages SET room='side' WHERE id=1",
            "UPDATE messages SET source='docs' WHERE id=1",
            "UPDATE messages SET source='extra' WHERE id=2",
            "UPDATE deliveries SET status='pending' WHERE message=1",
        ):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(change)
            before = self.path.read_bytes()
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.call("ack work 2 --as lead --replies-to 1")
            self.assertEqual(self.path.read_bytes(), before)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE messages SET room='work', source='lead' WHERE id=1")
                db.execute("UPDATE messages SET source='dev' WHERE id=2")
                db.execute("UPDATE deliveries SET status='answered' WHERE message=1")

    def test_resume_on_old_mailbox_before_and_after_create(self):
        def index_columns():
            with closing(sqlite3.connect(self.path)) as db:
                return [
                    row[2] for row in db.execute("PRAGMA index_info(resume_messages)")
                ]

        columns = ["room", "id", "source", "reply_to"]
        self.assertEqual(index_columns(), columns)
        self.call("send work --from lead --to dev docs --key ask", "Private")
        self.call("send work --from docs --to lead --key check", "Private")
        # Simulate the original three-table mailbox on this temporary copy.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP INDEX resume_messages")
            db.execute("DROP INDEX replies_by_parent")
            db.execute("DROP TABLE exports")
        before = self.path.read_bytes()
        cmd = "resume work --as lead --limit 1"
        first = self.call(cmd)
        more = cmd + " --cursor " + first["next_cursor"]
        last = self.call(more)
        self.assertEqual(last["waiting_on"][0]["recipient"], "docs")
        self.assertEqual(self.path.read_bytes(), before)
        self.call("send work --from docs --to extra --key other", "Unrelated")
        self.assertEqual(index_columns(), [])

        self.call("create new lead dev")
        self.call("create another lead dev")
        self.assertEqual(index_columns(), columns)
        self.assertEqual(self.call(cmd), first)
        self.assertEqual(self.call(more), last)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM exports").fetchone(), (0,)
            )
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_reply_index_installs_only_on_successful_room_creation(self):
        def columns():
            with closing(sqlite3.connect(self.path)) as db:
                return [
                    row[2] for row in db.execute("PRAGMA index_info(replies_by_parent)")
                ]

        indexed = ["room", "reply_to", "id", "source"]
        self.assertEqual(columns(), indexed)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP INDEX replies_by_parent")
        self.call("send work --from lead --to dev docs --key q", "Review")
        self.call("reply work 1 --as dev --key start", "Partial")
        self.call("ack work 2 --as lead")
        self.call("reply work 1 --as docs --key answer", "Ready")
        self.call("reply work 2 --as lead --key follow", "When?")
        self.call("reply work 1 --as dev --key finish", "Done")
        with self.assertRaises(ValueError):
            self.call("create work lead dev")

        page = "inbox work --as lead --replies-to 1 --limit 2"
        queries = (
            page,
            page + " --after 3",
            "statuses work 4 1 --as lead --details",
            "lookup work --as lead --key q --details",
        )
        before = self.path.read_bytes()
        expected = [self.call(cmd) for cmd in queries]
        self.assertEqual(expected[0]["next_after"], 3)
        self.assertEqual([m["id"] for m in expected[1]["messages"]], [5])
        self.assertEqual(
            expected[2]["statuses"][1]["reply_ids"], {"dev": [2, 5], "docs": [3]}
        )
        self.assertEqual(columns(), [])
        self.assertEqual(self.path.read_bytes(), before)

        self.call("create other lead dev")
        self.assertEqual(columns(), indexed)
        with closing(sqlite3.connect(self.path)) as db:
            indexes = {
                row[1]: row[4] for row in db.execute("PRAGMA index_list(messages)")
            }
            self.assertEqual(indexes["replies_by_parent"], 1)  # Partial index.
        self.assertEqual([self.call(cmd) for cmd in queries], expected)
        self.call("reply work 1 --as docs --key update", "Late update")
        self.assertEqual(self.call(queries[3])["reply_ids"]["docs"], [3, 6])

    def test_inbox_filters_before_python_decodes_unrelated_mail(self):
        first = self.call("send work --from lead --to dev --key prior", "Earlier")["id"]
        hidden = self.call("send work --from lead --to docs --key other", "Unrelated")[
            "id"
        ]
        self.call("create side lead dev")
        self.call("send side --from lead --to dev --key side", "Other room")
        group = self.call("send work --from lead --to extra dev docs --key g", "Group")[
            "id"
        ]
        self.call(f"ack work {group} --as dev")
        self.call(f"reply work {group} --as docs --key reply", "Other reply")

        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA query_only=ON")
            decoded = []

            def observe(raw):
                decoded.append(raw.decode())
                return decoded[-1]

            db.text_factory = observe
            args = link.cli().parse_args(f"inbox work --as dev --after {first}".split())
            result = link.handle(db, args)
            self.assertEqual(decoded.count("Group"), 1)
            self.assertTrue(
                set(decoded).isdisjoint(
                    {"Earlier", "Unrelated", "Other room", "Other reply"}
                )
            )

        self.assertEqual(result, self.call(f"inbox work --as dev --only {group}"))
        self.assertEqual(result["messages"][0]["to"], ["extra", "dev", "docs"])
        self.assertEqual(
            self.call(f"inbox work --as dev --after {group}")["messages"], []
        )
        with self.assertRaises(ValueError):
            self.call(f"inbox work --as dev --only {hidden}")
        thread = self.call(f"thread work --after {first}")["messages"]
        self.assertEqual(
            [m["text"] for m in thread], ["Unrelated", "Group", "Other reply"]
        )
        self.assertEqual(thread[-1]["reply_to"], group)
        self.assertEqual(thread[1], result["messages"][0])

    def test_inbox_ids_read_only_selected_bodies_in_request_order(self):
        first = self.call("send work --from lead --to dev --key a", "First")["id"]
        self.call("send work --from lead --to dev --key b", "Skip me")
        last = self.call("send work --from lead --to extra dev docs --key c", "Last")[
            "id"
        ]
        self.call(f"ack work {first} --as dev")
        command = "inbox work --as dev"
        selected = f"{command} --ids {last} {first}"
        expected = [
            self.call(f"{command} --only {mid}")["messages"][0] for mid in (last, first)
        ]
        self.assertEqual(expected[0]["to"], ["extra", "dev", "docs"])
        self.assertEqual(
            self.call(f"{command} --ids {last}"), self.call(f"{command} --only {last}")
        )
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP INDEX resume_messages")
            db.execute("DROP INDEX replies_by_parent")
            db.execute("PRAGMA query_only=ON")
            decoded, statements = [], []

            def observe(raw):
                decoded.append(raw.decode())
                return decoded[-1]

            db.text_factory = observe
            db.set_trace_callback(statements.append)
            result = link.handle(db, link.cli().parse_args(selected.split()))
            self.assertLessEqual(len(statements), 3)
            self.assertEqual(decoded.count("First"), 1)
            self.assertEqual(decoded.count("Last"), 1)
            self.assertNotIn("Skip me", decoded)
        before = self.path.read_bytes()
        self.assertEqual(result, dict(room="work", messages=expected))
        self.assertEqual(self.call(selected), result)
        self.assertEqual(self.path.read_bytes(), before)

    def test_unanswered_rechecks_only_the_selected_role_and_preserves_order(self):
        for key in ("first", "second", "third", "fourth", "later"):
            self.call(f"send work --from lead --to dev docs --key {key}", key)
        self.call("ack work 1 --as dev")
        self.call("reply work 3 --as docs --key other", "Other role")
        self.call("reply work 2 --as dev --key partial", "Partial")
        self.call("reply work 2 --as dev --key done", "Complete")
        self.call("reply work 4 --as dev --key review", "Reviewed")
        before = self.path.read_bytes()
        inbox = "inbox work --as dev"
        expected = self.call(f"{inbox} --ids 3 1")
        self.assertNotIn("answered_ids", expected)
        query = f"{inbox} --ids 4 3 2 1 --unanswered"
        self.assertEqual(self.call(query), dict(expected, answered_ids=[4, 2]))
        with link.read_snapshot(self.path) as db:
            decoded = []

            def observe(raw):
                decoded.append(raw.decode())
                return decoded[-1]

            db.text_factory = observe
            link.handle(db, link.cli().parse_args(query.split()))
            for body in ("second", "fourth", "later", "Other role", "Partial"):
                self.assertNotIn(body, decoded)
        self.assertEqual(
            self.call(f"{inbox} --only 1 --unanswered"),
            dict(self.call(f"{inbox} --only 1"), answered_ids=[]),
        )
        self.assertEqual(
            self.call(f"{inbox} --unanswered --only 2"),
            dict(room="work", messages=[], answered_ids=[2]),
        )
        self.assertEqual(len(self.call(f"{inbox} --ids 4 3 2 1")["messages"]), 4)
        self.assertEqual(self.path.read_bytes(), before)

    def test_unanswered_fails_before_body_access_on_invalid_or_completed_batches(self):
        self.call("create side lead dev")
        self.call("send work --from lead --to dev --key ask", "Question")
        self.call("send work --from lead --to docs --key other", "Other")
        self.call("send side --from lead --to dev --key side", "Side")
        self.call("send work --from dev --to lead --key mine", "Mine")
        self.call("reply work 4 --as lead --key direct", "Reply")
        self.call("send work --from lead --to dev --key closed", "Closed")
        self.call("reply work 6 --as dev --key yes", "Done")
        base = "inbox work --as dev --unanswered"
        parser = link.cli()
        with link.read_snapshot(self.path) as db:

            def no_body(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and column in ("body", "token"):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(no_body)
            for tail in (
                "",
                "--after 0",
                "--ids 1 --limit 1",
                "--only 1 --replies-to 4",
                "--ids 1 --replies-to-key mine",
                "--ids 1 1",
                "--ids 1 2",
                "--ids 1 3",
                "--ids 1 4",
                "--ids 1 5",
                "--only 5",
                "--ids 1 99",
                "--ids 1 0",
                f"--ids 1 {2**63}",
                "--ids " + " ".join(map(str, range(1, 102))),
            ):
                with self.subTest(tail=tail), self.assertRaises(ValueError):
                    link.handle(db, parser.parse_args(f"{base} {tail}".split()))
            full = link.handle(db, parser.parse_args(f"{base} --ids 6".split()))
            self.assertEqual(full, dict(room="work", messages=[], answered_ids=[6]))

    def test_unanswered_read_is_one_snapshot_across_a_concurrent_reply(self):
        self.call("send work --from lead --to dev --key ask", "Question")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        query = "inbox work --as dev --unanswered --ids 1"
        with link.read_snapshot(self.path) as reader:
            args = link.cli().parse_args(query.split())
            first = link.handle(reader, args)
            self.call("reply work 1 --as dev --key yes", "Done")
            self.assertEqual(link.handle(reader, args), first)
        self.assertEqual(first["answered_ids"], [])
        self.assertEqual(first["messages"][0]["id"], 1)
        with patch("link.read_snapshot", wraps=link.read_snapshot) as snapshot:
            self.assertEqual(
                self.call(query), dict(room="work", messages=[], answered_ids=[1])
            )
            snapshot.assert_called_once_with(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE deliveries SET status='pending' WHERE message=1")
        with self.assertRaisesRegex(ValueError, "Inconsistent reply receipt"):
            self.call(query)

    def test_pending_replies_rechecks_a_saved_list_without_reading_handled_mail(self):
        self.call("send work --from lead --to dev docs --key ask", "Review?")
        self.call("reply work 1 --as dev --key a", "Acknowledged reply")
        self.call("reply work 1 --as docs --key b", "Answered reply")
        self.call("reply work 1 --as dev --key c", "Still pending")
        self.call("reply work 3 --as lead --key follow", "More detail?")
        self.call("reply work 5 --as docs --key detail", "Nested reply")
        self.call("ack work 2 --as lead")
        self.call("reply work 1 --as docs --key late", "New arrival")
        inbox = "inbox work --as lead"
        before = self.path.read_bytes()
        history = self.call(f"{inbox} --ids 6 3 4 2")
        self.assertEqual([m["id"] for m in history["messages"]], [6, 3, 4, 2])
        query = f"{inbox} --pending-replies --ids 6 3 4 2"
        expected = dict(self.call(f"{inbox} --ids 6 4"), handled_ids=[3, 2])
        self.assertEqual(self.call(query), expected)
        self.assertEqual(
            self.call(f"{inbox} --only 6 --pending-replies"),
            dict(room="work", messages=[history["messages"][0]], handled_ids=[]),
        )
        with link.read_snapshot(self.path) as db:
            decoded = []

            def observe(raw):
                decoded.append(raw.decode())
                return decoded[-1]

            db.text_factory = observe
            self.assertEqual(
                link.handle(db, link.cli().parse_args(query.split())), expected
            )
            for text in (
                "Acknowledged reply",
                "Answered reply",
                "New arrival",
                "More detail?",
            ):
                self.assertNotIn(text, decoded)
        self.assertEqual(self.path.read_bytes(), before)

    def test_pending_replies_rejects_invalid_batches_before_reading_bodies(self):
        self.call("send work --from lead --to dev --key ask", "Question")
        self.call("reply work 1 --as dev --key a", "Pending")
        self.call("reply work 1 --as dev --key b", "Handled")
        self.call("ack work 3 --as lead")
        self.call("send work --from dev --to lead --key other", "Original")
        self.call("reply work 4 --as lead --key mine", "Another inbox")
        self.call("create side lead dev")
        self.call("send side --from lead --to dev --key side", "Other room")
        self.call("reply side 6 --as dev --key side", "Other reply")
        base = "inbox work --as lead --pending-replies"
        parser = link.cli()
        with link.read_snapshot(self.path) as db:

            def no_body(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and column in ("body", "token"):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(no_body)
            for tail in (
                "",
                "--after 0",
                "--only 4",
                "--only 2 --limit 1",
                "--ids 2 --replies-to 1",
                "--ids 2 --replies-to-key ask",
                "--ids 2 2",
                "--ids 2 4",
                "--ids 2 5",
                "--ids 2 7",
                "--ids 2 99",
            ):
                with self.subTest(tail=tail), self.assertRaises(ValueError):
                    link.handle(db, parser.parse_args(f"{base} {tail}".split()))
            done = link.handle(db, parser.parse_args(f"{base} --only 3".split()))
            self.assertEqual(done, dict(room="work", messages=[], handled_ids=[3]))
        for tail in ("--unanswered --only 2", "--ids 2 --after 0", "--only 2 --wait 1"):
            with (
                self.subTest(tail=tail),
                redirect_stderr(io.StringIO()),
                self.assertRaises((ValueError, SystemExit)),
            ):
                self.call(f"{base} {tail}")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE messages SET reply_to=1 WHERE id=7"
            )  # Cross-room parent.
            db.execute("UPDATE deliveries SET status='answered' WHERE message=3")
        with self.assertRaises(ValueError):
            self.call("inbox side --as lead --pending-replies --only 7")
        with self.assertRaises(ValueError):
            self.call(f"{base} --ids 2 3")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE deliveries SET status='pending' WHERE message=1")
        with self.assertRaises(ValueError):
            self.call(f"{base} --only 2")

    def test_pending_replies_uses_one_snapshot_across_an_acknowledgment(self):
        self.call("send work --from lead --to docs --key ask", "Question")
        self.call("reply work 1 --as docs --key a", "Answer")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        query = "inbox work --as lead --pending-replies --only 2"
        with link.read_snapshot(self.path) as reader:
            args = link.cli().parse_args(query.split())
            first = link.handle(reader, args)
            self.call("ack work 2 --as lead")
            self.assertEqual(link.handle(reader, args), first)
        self.assertEqual(first["messages"][0]["id"], 2)
        with patch("link.read_snapshot", wraps=link.read_snapshot) as snapshot:
            self.assertEqual(
                self.call(query), dict(room="work", messages=[], handled_ids=[2])
            )
            snapshot.assert_called_once_with(self.path)

    def test_invalid_inbox_batch_fails_before_fetching_any_body(self):
        own = self.call("send work --from lead --to dev --key a", "Mine")["id"]
        hidden = self.call("send work --from lead --to docs --key b", "Other role")[
            "id"
        ]
        self.call("create side lead dev")
        side = self.call("send side --from lead --to dev --key c", "Other room")["id"]
        parser = link.cli()
        command = "inbox work --as dev --ids"
        with closing(sqlite3.connect(self.path)) as db:

            def deny_body(action, table, column, *_):
                if (
                    action == sqlite3.SQLITE_READ
                    and table == "messages"
                    and column == "body"
                ):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(deny_body)
            for bad in (own, hidden, side, 999, 0, -1, 2**63):
                args = parser.parse_args(f"{command} {own} {bad}".split())
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    link.handle(db, args)
        invalid = (
            "",
            "1 --after 0",
            "1 --only 1",
            "1 --limit 2",
            " ".join(map(str, range(1, 102))),
        )
        for suffix in invalid:
            with (
                self.subTest(suffix=suffix),
                redirect_stderr(io.StringIO()),
                self.assertRaises((ValueError, SystemExit)),
            ):
                self.call(f"{command} {suffix}")

    def test_room_and_inbox_reads_do_not_issue_one_select_per_message(self):
        parser = link.cli()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP INDEX resume_messages")
            db.execute("DROP INDEX replies_by_parent")
            for i in range(50):
                args = parser.parse_args(
                    f"send work --from lead --to docs extra dev --key k{i}".split()
                )
                args.text = f"Note {i}"
                link.handle(db, args)
            for cmd in ("inbox work --as dev", "thread work"):
                with self.subTest(command=cmd):
                    statements = []
                    db.set_trace_callback(statements.append)
                    page = link.handle(db, parser.parse_args(cmd.split()))
                    db.set_trace_callback(None)
                    self.assertEqual(len(page["messages"]), 50)
                    self.assertTrue(
                        all(
                            row["to"] == ["docs", "extra", "dev"]
                            for row in page["messages"]
                        )
                    )
                    self.assertLessEqual(len(statements), 2)

    def test_inbox_batch_does_not_decode_the_next_body(self):
        self.call("send work --from lead --to docs --key first", "Selected")
        self.call("send work --from lead --to dev --key skip", "Other role")
        self.call("send work --from lead --to docs --key next", "Next page")
        args = link.cli().parse_args("inbox work --as docs --limit 1".split())
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA query_only=ON")
            decoded = []

            def decode(value):
                decoded.append(value.decode())
                return decoded[-1]

            db.text_factory = decode
            page = link.handle(db, args)
            self.assertEqual(page["next_after"], page["messages"][0]["id"])
            self.assertEqual(decoded.count("Selected"), 1)
            self.assertTrue(set(decoded).isdisjoint({"Other role", "Next page"}))

    def test_pending_parent_filters_before_paging_and_decoding(self):
        self.call("send work --from lead --to dev docs --key ask", "Ready?")
        for mid, role in enumerate(("dev", "docs", "dev", "docs", "dev"), 2):
            self.call(f"reply work 1 --as {role} --key r{mid}", f"Answer {mid}")
        self.call("ack-many work 2 6 --as lead")
        self.call("reply work 3 --as lead --key follow", "Details?")
        self.call("reply work 7 --as docs --key detail", "Answer 8")
        before = self.path.read_bytes()
        inbox = "inbox work --as lead"
        history = self.call(f"{inbox} --replies-to 1")
        self.assertEqual([m["id"] for m in history["messages"]], [2, 3, 4, 5, 6])
        first, last = (self.call(f"{inbox} --only {i}") for i in (4, 5))
        query = f"{inbox} --pending-replies --limit 1"
        for parent in ("--replies-to 1", "--replies-to-key ask"):
            cmd = f"{query} {parent}"
            self.assertEqual(self.call(cmd), dict(first, next_after=4))
            self.assertEqual(self.call(f"{cmd} --after 4"), last)
            self.assertEqual(self.call(f"{cmd} --replies-from dev"), first)
            self.assertEqual(
                self.call(f"{cmd} --after 5"), dict(room="work", messages=[])
            )
        with link.read_snapshot(self.path) as db:
            decoded = []

            def observe(raw):
                decoded.append(raw.decode())
                return decoded[-1]

            db.text_factory = observe
            args = link.cli().parse_args(f"{query} --replies-to 1".split())
            self.assertEqual(link.handle(db, args), dict(first, next_after=4))
            self.assertEqual(
                [s for s in decoded if s.startswith("Answer ")], ["Answer 4"]
            )
        self.assertEqual(self.path.read_bytes(), before)

    def test_pending_parent_uses_one_snapshot_then_refreshes_receipts(self):
        self.call("send work --from lead --to dev --key ask", "Ready?")
        self.call("reply work 1 --as dev --key a", "First")
        self.call("reply work 1 --as dev --key b", "Second")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        resolve = link._sent_by_key

        def handle_after_lookup(*args):
            parent = resolve(*args)
            self.call("ack-many work 2 3 --as lead")
            return parent

        cmd = "inbox work --as lead --pending-replies --replies-to-key ask --limit 1"
        first = self.call("inbox work --as lead --only 2")
        with patch("link._sent_by_key", new=handle_after_lookup):
            self.assertEqual(self.call(cmd), dict(first, next_after=2))
        self.assertEqual(self.call(cmd), dict(room="work", messages=[]))
        self.assertEqual(self.call(f"{cmd} --after 2"), dict(room="work", messages=[]))

    def test_reply_filter_checks_sender_before_selecting_text(self):
        self.call("send work --from dev --to lead --key other", "Another sender")
        self.call("create side lead dev")
        self.call("send side --from lead --to dev --key elsewhere", "Another room")
        parser = link.cli()
        with closing(sqlite3.connect(self.path)) as db:

            def metadata_only(action, table, column, *_):
                if (
                    action == sqlite3.SQLITE_READ
                    and table == "messages"
                    and column in ("body", "token")
                ):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(metadata_only)
            for parent in (1, 2, 999, 0, -1, 2**63):
                cmd = f"inbox work --as lead --replies-to {parent} --after 999"
                with self.subTest(parent=parent), self.assertRaises(ValueError) as exc:
                    link.handle(db, parser.parse_args(cmd.split()))
                if 0 < parent <= link.MAX_ID:
                    self.assertEqual(
                        str(exc.exception), "Parent message unavailable for this sender"
                    )

    def test_reply_filter_bounds_body_reads_even_without_an_index(self):
        self.call("send work --from lead --to dev --key ask", "Parent")
        self.call("send work --from dev --to lead --key note", "Unrelated")
        parser = link.cli()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP INDEX resume_messages")
            db.execute("DROP INDEX replies_by_parent")
            for i in range(101):
                args = parser.parse_args(f"reply work 1 --as dev --key r{i}".split())
                args.text = f"Answer {i}"
                link.handle(db, args)
        cmd = "inbox work --as lead --replies-to 1"
        before = self.path.read_bytes()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA query_only=ON")
            decoded = []

            def observe(raw):
                decoded.append(raw.decode())
                return decoded[-1]

            db.text_factory = observe
            page = link.handle(db, parser.parse_args(cmd.split()))
            self.assertEqual([m["id"] for m in page["messages"]], list(range(3, 23)))
            self.assertEqual(page["next_after"], 22)
            self.assertEqual(
                [v for v in decoded if v.startswith("Answer ")],
                [f"Answer {i}" for i in range(20)],
            )
            self.assertTrue(set(decoded).isdisjoint({"Parent", "Unrelated"}))
        page = self.call(cmd + " --limit 100")
        self.assertEqual(len(page["messages"]), 100)
        self.assertEqual(page["next_after"], 102)
        self.assertEqual(
            self.call(cmd + " --after 102"),
            self.call("inbox work --as lead --only 103"),
        )
        self.assertEqual(self.path.read_bytes(), before)

    def test_index_benchmark_checks_all_six_pages_without_speed_thresholds(self):
        result = compare(2)
        self.assertEqual(result["settled_pairs"], 2)
        for name in ("first_ms", "last_ms", "file_bytes"):
            self.assertEqual(set(result[name]), {"plain", "indexed"})
        self.assertGreater(result["file_bytes"]["plain"], 0)

    def test_reply_benchmark_compares_equivalent_reads_and_inserts(self):
        report = compare_replies(3, batch=2)
        self.assertEqual(report["settled_pairs"], 3)
        self.assertEqual(report["pairs_per_write"], 2)
        for metric in (
            "file_bytes",
            "oldest_ms",
            "newest_ms",
            "full_page_ms",
            "details_ms",
            "batch_details_ms",
            "write_ms",
        ):
            self.assertEqual(set(report[metric]), {"resume_only", "with_replies"})
            self.assertTrue(all(value >= 0 for value in report[metric].values()))

    def test_resume_query_never_requests_message_text_or_retry_keys(self):
        self.call("send work --from lead --to docs dev --key request", "Private")
        reads = set()

        def audit(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ and table == "messages":
                reads.add(column)
            return sqlite3.SQLITE_OK

        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA query_only=ON")
            db.set_authorizer(audit)
            first = link.resume(db, "work", "lead", 1)
            last = link.resume(db, "work", "lead", 1, first["next_cursor"])
            self.assertNotIn("next_cursor", last)
        self.assertIn("source", reads)
        self.assertTrue(reads.isdisjoint({"token", "body"}))

    def test_key_scope_and_content_conflicts(self):
        send = "send work --from lead --to docs dev --key k"
        mid = self.call(send, "Hello")["id"]
        retry = self.call("send work --from lead --to dev docs --key k", "Hello")
        self.assertEqual(retry, {"id": mid, "duplicate": True})
        with self.assertRaises(ValueError):
            self.call(send, "Changed")
        with self.assertRaises(ValueError):
            self.call("send work --from lead --to docs --key k", "Hello")
        self.call("send work --from docs --to lead --key k", "Hello")
        with self.assertRaises(ValueError):
            self.call(f"reply work {mid} --as docs --key k", "Hello")
        self.call("create other lead docs")
        self.call("send other --from lead --to docs --key k", "Hello")
        self.assertEqual(len(self.call("thread work")["messages"]), 2)
        self.assertEqual(len(self.call("thread other")["messages"]), 1)

    def test_repeated_sender_or_recipient_stops_before_reading_the_note(self):
        for options, option, hint in (
            ("--from dev --from=lead --to docs", "--from", "sender"),
            ("--from lead --to dev --to=docs", "--to", "--to ROLE1 ROLE2"),
            ("--to dev docs --from lead --to dev", "--to", "--to ROLE1 ROLE2"),
            ("--to dev --to dev --from lead", "--to", "--to ROLE1 ROLE2"),
        ):
            with self.subTest(options=options):
                with (
                    patch("link.read_note", side_effect=AssertionError),
                    self.assertRaises(link.CliError) as error,
                ):
                    self.call(f"send work {options} --key private-key", "Private")
                report = error.exception.report
                self.assertEqual(report["code"], "repeated_selector")
                self.assertEqual(report["option"], option)
                self.assertIn(hint, report["hint"])
                for value in ("dev", "docs", "lead", "private-key"):
                    self.assertNotIn(value, json.dumps(report))

    def test_repeated_role_stops_before_lookup_or_client_setup(self):
        for command in (
            "connect work --write --verify",
            "resume work",
            "lookup work --key private",
            "lookup-many work --key a --key b",
            "status work 1 --own-replies",
            "statuses work 1 2 --details",
            "inbox work",
            "reply work 1 --key private",
            "ack work 1",
            "ack-many work 1 2",
        ):
            with self.subTest(command=command):
                with (
                    patch("link.read_note", side_effect=AssertionError),
                    patch("link.check_address", side_effect=AssertionError),
                    patch("link.run_mailbox_command", side_effect=AssertionError),
                    self.assertRaises(link.CliError) as error,
                ):
                    self.call(f"{command} --as dev --as=docs")
                report = error.exception.report
                self.assertEqual(report["code"], "repeated_selector")
                self.assertEqual(report["option"], "--as")
                self.assertNotIn("dev", json.dumps(report))
                self.assertNotIn("docs", json.dumps(report))

    def test_repeated_database_cannot_create_either_mailbox(self):
        a, b = (self.path.with_name(f"{name} file.db") for name in ("one", "two"))
        with self.assertRaises(link.CliError) as error:
            link.main(["--db", str(a), f"--db={b}", "create", "work", "dev", "docs"])
        self.assertFalse(a.exists() or b.exists())
        report = error.exception.report
        self.assertEqual(report["code"], "repeated_selector")
        self.assertEqual(report["option"], "--db")
        for path in (a, b):
            self.assertNotIn(path.name, json.dumps(report))

    def test_group_retry_keeps_both_recipients_and_their_independent_receipts(self):
        send = "send work --from lead --key group --to"
        self.assertEqual(self.call(f"{send} dev docs", "Ready?")["id"], 1)
        self.call("reply work 1 --as dev --key answer", "Yes")
        self.call("ack work 1 --as docs")
        before = self.path.read_bytes()
        with self.assertRaises(link.CliError):
            self.call(f"{send} dev --to docs", "Ready?")
        self.assertEqual(
            self.call(f"{send} docs dev", "Ready?"), dict(id=1, duplicate=True)
        )
        for role in ("dev", "docs"):
            [question] = self.call(f"inbox work --as {role}")["messages"]
            self.assertEqual(question["to"], ["dev", "docs"])
        receipt = self.call("status work 1 --details")
        self.assertEqual(
            receipt["recipients"], {"dev": "answered", "docs": "acknowledged"}
        )
        self.assertEqual(receipt["reply_ids"], {"dev": [2], "docs": []})
        self.assertEqual(self.path.read_bytes(), before)

    def test_repeated_selector_fails_before_reading_input_or_mailbox(self):
        cases = (
            ("lookup work --as lead", "--key", "-私信", "second", "lookup-many"),
            ("lookup work --as lead", "--key", "", "second", "lookup-many"),
            ("inbox work --as lead", "--only", "321", "654", "--ids"),
            ("inbox work --as lead", "--only", "0", "654", "--ids"),
            ("inbox work --as lead", "--replies-to", "321", "654", "statuses"),
            (
                "inbox work --as lead",
                "--replies-to-key",
                "first",
                "second",
                "lookup-many",
            ),
            ("send work --from lead --to dev", "--key", "first", "second", "original"),
            ("reply work 1 --as dev", "--key", "first", "first", "original"),
        )
        for command, flag, first, second, hint in cases:
            with self.subTest(command=command, flag=flag, first=first):
                with (
                    patch("link.read_note", side_effect=AssertionError),
                    patch("link.run_mailbox_command", side_effect=AssertionError),
                    self.assertRaises(link.CliError) as error,
                ):
                    self.call(f"{command} {flag}={first} {flag} {second}")
                report = error.exception.report
                self.assertEqual(report["code"], "repeated_selector")
                self.assertEqual(report["option"], flag)
                self.assertIn(hint, report["hint"])
                for value in ("私信", "first", "second", "321", "654", str(self.path)):
                    self.assertNotIn(value, json.dumps(report, ensure_ascii=False))

    def test_invalid_selector_ids_do_not_echo_input(self):
        for option in ("--only", "--replies-to"):
            stderr = io.StringIO()
            with (
                self.subTest(option=option),
                redirect_stderr(stderr),
                self.assertRaises(SystemExit) as error,
            ):
                self.call(f"inbox work --as dev {option} private-token")
            self.assertEqual(error.exception.code, 2)
            self.assertIn(option, stderr.getvalue())
            self.assertNotIn("private-token", stderr.getvalue())

    def test_repeated_write_keys_cannot_turn_a_retry_into_a_new_message(self):
        send = "send work --from lead --to dev --key=--key"
        reply = "reply work 1 --as dev --key=-答复"
        for command, mid in ((send, 1), (reply, 2)):
            self.assertEqual(self.call(command, "Note")["id"], mid)
            before = self.path.read_bytes()
            with self.assertRaises(link.CliError):
                self.call(command + " --key=other", "Note")
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(self.call(command, "Note"), dict(id=mid, duplicate=True))
        self.assertEqual(len(self.call("thread work")["messages"]), 2)

    def test_explicit_batches_keep_order_and_single_selectors_reset_between_calls(self):
        for key in ("a", "b"):
            self.call(f"send work --from lead --to dev --key {key}", "Question")
        self.call("reply work 2 --as dev --key r2", "Answer B")
        self.call("reply work 1 --as dev --key r1", "Answer A")
        rows = self.call("lookup-many work --as lead --key a --key=b --details")
        ids = [row["reply_ids"]["dev"][0] for row in rows["statuses"]]
        self.assertEqual(ids, [4, 3])
        page = self.call(f"inbox work --as lead --ids {ids[0]} --ids={ids[1]}")
        self.assertEqual([row["reply_to"] for row in page["messages"]], [1, 2])
        parser = link.cli()
        for mid in ids:
            args = parser.parse_args(f"inbox work --as lead --only={mid}".split())
            self.assertEqual(args.only, mid)

    def test_lookup_recovers_a_receipt_by_room_sender_and_exact_key(self):
        token = "--key=-审查:1"
        question = self.call(f"send work --from lead --to dev docs {token}", "Ask")
        mid = question["id"]
        rid = self.call(f"reply work {mid} --as dev {token}", "Private reply")["id"]
        self.call("create other lead dev")
        other = self.call(f"send other --from dev --to lead {token}", "Other")["id"]

        query = f"lookup work --as dev {token}"
        before = self.path.read_bytes()
        with patch("link.read_note", side_effect=AssertionError):
            self.assertEqual(
                self.call(query),
                dict(id=rid, reply_to=mid, recipients={"lead": "pending"}),
            )
            self.assertEqual(
                self.call(f"lookup work {token} --as lead --details"),
                dict(
                    id=mid,
                    reply_to=None,
                    recipients={"dev": "answered", "docs": "pending"},
                    reply_ids={"dev": [rid], "docs": []},
                ),
            )
            self.assertEqual(self.call(f"lookup other --as dev {token}")["id"], other)
        self.assertEqual(self.path.read_bytes(), before)

        follow = self.call(f"reply work {rid} --as lead --key follow", "Private")["id"]
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA query_only=ON")
            reads = set()

            def audit(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and table == "messages":
                    reads.add(column)
                return sqlite3.SQLITE_OK

            db.set_authorizer(audit)
            args = link.cli().parse_args((query + " --details").split())
            result = link.handle(db, args)
        self.assertIn("token", reads)
        self.assertNotIn("body", reads)
        self.assertEqual(
            result,
            dict(
                id=rid,
                reply_to=mid,
                recipients={"lead": "answered"},
                reply_ids={"lead": [follow]},
            ),
        )

    def test_lookup_many_recovers_only_this_sender_in_key_order(self):
        self.call("send work --from lead --to docs dev --key=-问题", "Private")
        self.call("send work --from lead --to dev --key Q", "Still open")
        self.call("reply work 1 --as dev --key=-问题", "First reply")
        self.call("reply work 1 --as docs --key foreign", "Second reply")
        self.call("reply work 3 --as lead --key follow", "Nested")
        self.call("ack work 4 --as lead")
        self.call("create other lead dev")
        self.call("send other --from lead --to dev --key elsewhere", "Other room")
        before = self.path.read_bytes()
        keys = ["follow", "foreign", "Q", "q", "-问题", "elsewhere"]
        query = "lookup-many work --as lead " + " ".join("--key=" + k for k in keys)
        for flag in ("", " --details"):
            expected = []
            for i, key in enumerate(keys):
                if i in (1, 3, 5):
                    expected.append(dict(index=i, code="lookup_not_found"))
                else:
                    row = self.call(f"lookup work --as lead --key={key}{flag}")
                    expected.append(dict(index=i, **row))
            data = self.call(query + flag)
            self.assertEqual(data, {"statuses": expected})
        self.assertEqual(expected[0]["reply_to"], 3)
        self.assertEqual(expected[2]["reply_ids"], {"dev": []})
        self.assertEqual(expected[4]["reply_ids"], {"docs": [4], "dev": [3]})
        self.assertEqual(self.path.read_bytes(), before)

    def test_lookup_many_is_bounded_and_reads_no_bodies(self):
        base = "lookup-many work --as lead"
        for extra in (
            "--key=x --key=x",
            "--key=",
            "--key=bad!",
            "--key=" + "x" * 129,
            " ".join(f"--key=k{i}" for i in range(101)),
        ):
            with self.subTest(extra=extra), patch("link.read_snapshot") as opened:
                with self.assertRaises(ValueError):
                    self.call(f"{base} {extra}")
                opened.assert_not_called()
        self.call("send work --from lead --to docs --key k99", "Private")
        args = link.cli().parse_args(
            (base + " --details").split() + [f"--key=k{i}" for i in range(100)]
        )
        with link.read_snapshot(self.path) as db:
            statements = []
            db.set_trace_callback(statements.append)

            def deny_body(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and (table, column) == (
                    "messages",
                    "body",
                ):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(deny_body)
            rows = link.handle(db, args)["statuses"]
        self.assertEqual(len(rows), 100)
        self.assertEqual(rows[-1]["id"], 1)
        self.assertEqual(rows[-1]["index"], 99)
        reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        self.assertEqual(len(reads), 4)
        self.assertEqual(
            self.call(base + " --key=none"),
            {"statuses": [{"index": 0, "code": "lookup_not_found"}]},
        )

    def test_lookup_many_keeps_one_snapshot_and_fails_as_a_unit(self):
        self.call("send work --from lead --to docs --key first", "Ready?")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        query = "lookup-many work --as lead --key first --key later --details"
        read = link._status_rows

        def change_after_selection(*args):
            self.call("reply work 1 --as docs --key answer", "Yes")
            self.call("send work --from lead --to docs --key later", "Next?")
            return read(*args)

        with patch("link._status_rows", new=change_after_selection):
            before = self.call(query)["statuses"]
        self.assertEqual(before[0]["reply_ids"], {"docs": []})
        self.assertEqual(before[1]["code"], "lookup_not_found")
        after = self.call(query)["statuses"]
        self.assertEqual(after[0]["reply_ids"], {"docs": [2]})
        self.assertEqual(after[1]["id"], 3)
        with patch(
            "link._status_rows", side_effect=sqlite3.OperationalError("private")
        ):
            with self.assertRaises(link.CliError) as failure:
                self.call(query)
            self.assertEqual(failure.exception.report, link.LOOKUP_UNAVAILABLE)
        self.path.rename(self.path.with_suffix(".offline"))
        with self.assertRaises(link.CliError) as unavailable:
            self.call(query)
        self.assertEqual(unavailable.exception.report, link.LOOKUP_UNAVAILABLE)
        self.assertFalse(self.path.exists())

    def test_lookup_requires_a_sender_and_never_falls_back_to_another_scope(self):
        self.call("send work --from lead --to dev --key Private", "Secret")
        self.call("create other lead dev")
        for options in (
            "work --as dev --key Private",
            "other --as lead --key Private",
            "work --as lead --key private",
        ):
            with self.subTest(options=options):
                with self.assertRaises(ValueError) as caught:
                    self.call(f"lookup {options} --details")
                self.assertEqual(
                    str(caught.exception),
                    "No message found for this room, sender and key",
                )
        for key in ("", "not!valid", "x" * 129):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, "Invalid message key"),
            ):
                self.call(f"lookup work --as lead --key={key}")
        for options in ("--key Private", "--as lead", "1 --as lead --key Private"):
            with (
                self.subTest(options=options),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                self.call(f"lookup work {options}")

    def test_lookup_miss_is_only_about_the_current_snapshot(self):
        query = "lookup work --as lead --key in-flight"
        args = link.cli().parse_args(
            "send work --from lead --to dev --key in-flight".split()
        )
        args.text = "Not yet committed"
        with closing(sqlite3.connect(self.path)) as writer, writer:
            writer.execute("BEGIN IMMEDIATE")
            sent = link.handle(writer, args)
            with self.assertRaises(link.CliError) as caught:
                self.call(query)
            self.assertEqual(caught.exception.report["code"], "lookup_not_found")
            self.assertNotIn(args.text, str(caught.exception.report))
        self.assertEqual(self.call(query)["id"], sent["id"])

    def test_key_and_reply_page_share_a_snapshot_during_a_concurrent_reply(self):
        self.call("send work --from lead --to dev --key ask", "Ready?")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        resolve = link._sent_by_key

        def deliver_after_lookup(*args):
            resolved = resolve(*args)
            self.call("reply work 1 --as dev --key answer", "Ready.")
            return resolved

        cmd = "inbox work --as lead --replies-to-key ask"
        with patch("link._sent_by_key", new=deliver_after_lookup):
            self.assertEqual(self.call(cmd)["messages"], [])
        self.assertEqual(self.call(cmd), self.call("inbox work --as lead --only 2"))

    def test_resume_transaction_rejects_writes(self):
        args = link.cli().parse_args(
            ["--db", str(self.path), "resume", "work", "--as", "lead"]
        )
        with link.mailbox_transaction(args) as db:
            self.assertTrue(db.in_transaction)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                db.execute("UPDATE rooms SET name=name")

    def interrupted_open(self, command, original, index):
        # Use a fresh path for each case, even if a failed open left a file.
        self.path = self.path.with_name(f"review #测试 %23 {index}.db")
        self.path.write_bytes(original)
        parked = self.path.with_suffix(".offline")
        connect = sqlite3.connect

        def move_before_open(*args, **kwargs):
            self.path.rename(parked)
            return connect(*args, **kwargs)

        with patch("sqlite3.connect", side_effect=move_before_open):
            with self.assertRaises(sqlite3.OperationalError):
                self.call(command, "Synthetic")
        self.assertFalse(self.path.exists())
        self.assertEqual(parked.read_bytes(), original)
        parked.rename(self.path)

    def test_reads_do_not_recreate_a_mailbox_moved_during_open(self):
        self.call("send work --from lead --to dev --key q", "Ready?")
        self.call("reply work 1 --as dev --key a", "Yes")
        original = self.path.read_bytes()
        for index, command in enumerate(
            (
                "inbox work --as lead --only 2",
                "inbox work --as lead --replies-to 1",
                "thread work",
                "resume work --as lead",
                "status work 1 --details",
                "statuses work 1 --as lead --details",
            )
        ):
            with self.subTest(command=command):
                expected = self.call(command)
                self.interrupted_open(command, original, index)
                self.assertEqual(self.call(command), expected)
                self.assertEqual(self.path.read_bytes(), original)

    def test_writes_do_not_recreate_a_mailbox_moved_during_open(self):
        self.call("send work --from lead --to dev --key q", "Ready?")
        self.call("send work --from lead --to dev --key other", "Next?")
        original = self.path.read_bytes()
        for index, command in enumerate(
            (
                "send work --from lead --to dev --key next",
                "reply work 1 --as dev --key answer --if-unanswered",
                "ack work 1 --as dev",
                "ack-many work 1 2 --as dev",
                "create another lead dev",
            )
        ):
            with self.subTest(command=command):
                self.interrupted_open(command, original, index)
                self.call(command, "Synthetic")

    def test_lookup_cannot_recreate_a_mailbox_lost_during_open(self):
        connect = sqlite3.connect
        parked = self.path.with_suffix(".offline")

        def disconnect(*args, **kwargs):
            self.path.rename(parked)
            return connect(*args, **kwargs)

        with patch("sqlite3.connect", side_effect=disconnect):
            with self.assertRaises(link.CliError) as caught:
                self.call("lookup work --as lead --key test")
        self.assertTrue(parked.is_file())
        self.assertFalse(self.path.exists())
        self.assertEqual(caught.exception.report["code"], "lookup_unavailable")
        self.assertNotIn(str(self.path), str(caught.exception.report))

    def test_details_correlate_only_direct_replies_per_recipient(self):
        mid = self.call("send work --from lead --to dev docs extra --key a", "Ready?")[
            "id"
        ]
        self.call(f"ack work {mid} --as docs")
        self.call("send work --from dev --to lead --key b", "Unrelated")
        command = f"status work {mid} --details"
        self.assertEqual(
            self.call(command)["reply_ids"], {"docs": [], "dev": [], "extra": []}
        )
        reply = f"reply work {mid} --as dev --key"
        first = self.call(reply + " c", "Partial")["id"]
        self.call(reply + " c", "Partial")
        self.call(f"reply work {first} --as lead --key d", "Follow-up")
        second = self.call(reply + " e", "Done")["id"]
        self.assertEqual(
            self.call(command),
            dict(
                id=mid,
                recipients={
                    "docs": "acknowledged",
                    "dev": "answered",
                    "extra": "pending",
                },
                reply_ids={"docs": [], "dev": [first, second], "extra": []},
            ),
        )

    def test_own_replies_are_direct_ordered_and_limited_to_the_recipient(self):
        self.call("send work --from lead --to dev docs --key ask", "Ready?")
        query = "status work 1 --as dev --own-replies"

        def expected(state, ids):
            return dict(id=1, recipients={"dev": state}, reply_ids={"dev": ids})

        self.assertEqual(self.call(query), expected("pending", []))
        self.call("ack work 1 --as dev")
        self.call("reply work 1 --as docs --key separate", "Another answer")
        self.assertEqual(self.call(query), expected("acknowledged", []))
        first = self.call("reply work 1 --as dev --key a", "Checking")["id"]
        self.call("reply work 1 --as dev --key a", "Checking")
        self.call("ack work 3 --as lead")
        self.call("reply work 3 --as lead --key nested", "Thanks")
        self.call("reply work 4 --as dev --key deep", "Nested")
        self.call("send work --from dev --to lead --key unrelated", "Noise")
        second = self.call("reply work 1 --as dev --key b", "Done")["id"]
        before = self.path.read_bytes()
        self.assertEqual(self.call(query), expected("answered", [first, second]))
        self.assertEqual(
            self.call("status work 4 --own-replies --as dev"),
            dict(id=4, recipients=dict(dev="answered"), reply_ids=dict(dev=[5])),
        )
        self.assertEqual(self.path.read_bytes(), before)

    def test_own_replies_require_the_addressed_role_and_never_load_text(self):
        self.call("send work --from lead --to dev --key ask", "Question")
        self.call("reply work 1 --as dev --key answer", "Private answer")
        self.call("create side lead dev")
        for args in (
            "work 1",
            "work 1 --as extra",
            "work 1 --as lead",
            "side 1 --as dev",
            "work 0 --as dev",
            "work 99 --as dev",
            "work 1 --as dev --details",
        ):
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                self.assertRaises((ValueError, SystemExit)),
            ):
                self.call(f"status {args} --own-replies")

        def metadata(action, table, column, *_):
            if (
                action == sqlite3.SQLITE_READ
                and table == "messages"
                and column in ("body", "token")
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        command = "status work 1 --as dev --own-replies"
        with link.read_snapshot(self.path) as db:
            db.set_authorizer(metadata)
            result = link.handle(db, link.cli().parse_args(command.split()))
        self.assertEqual(result["reply_ids"], {"dev": [2]})
        with self.assertRaises(ValueError):
            self.call("status work 1 --as dev --details")

    def test_own_replies_uses_one_snapshot_and_rejects_inconsistent_receipts(self):
        self.call("send work --from lead --to dev --key ask", "Question")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        command = "status work 1 --as dev --own-replies"
        with link.read_snapshot(self.path) as reader:
            query = link.cli().parse_args(command.split())
            before = link.handle(reader, query)
            self.call("reply work 1 --as dev --key response", "Answer")
            self.assertEqual(link.handle(reader, query), before)
        self.assertEqual(self.call(command)["reply_ids"], {"dev": [2]})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE deliveries SET status='pending' WHERE message=1")
        with self.assertRaisesRegex(ValueError, "Inconsistent reply receipt"):
            self.call(command)

    def test_batch_own_replies_groups_by_original_without_loading_bodies(self):
        self.call("send work --from lead --to dev docs --key one", "One")
        self.call("send work --from docs --to dev --key two", "Two")
        self.call("send work --from lead --to dev --key three", "Three")
        self.call("ack work 2 --as dev")
        self.call("reply work 1 --as docs --key other", "Other role")
        self.call("reply work 1 --as dev --key a", "Partial")
        self.call("reply work 5 --as lead --key nested", "Follow-up")
        self.call("reply work 1 --as dev --key b", "Final")
        self.call("ack work 7 --as lead")
        command = "statuses work 3 1 2 --as dev --own-replies"
        expected = [
            self.call(f"status work {mid} --as dev --own-replies") for mid in (3, 1, 2)
        ]
        self.assertEqual(
            [r["reply_ids"] for r in expected],
            [{"dev": []}, {"dev": [5, 7]}, {"dev": []}],
        )
        self.assertEqual(
            [r["recipients"]["dev"] for r in expected],
            ["pending", "answered", "acknowledged"],
        )
        before = self.path.read_bytes()
        self.assertEqual(self.call(command), {"statuses": expected})
        self.assertEqual(
            self.call("statuses work 1 --as dev --own-replies"),
            {"statuses": [expected[1]]},
        )
        with link.read_snapshot(self.path) as db:
            statements = []
            db.set_trace_callback(statements.append)
            data = link.handle(db, link.cli().parse_args(command.split()))
            self.assertEqual(data["statuses"], expected)
            self.assertFalse(any("body" in sql or "token" in sql for sql in statements))
            self.assertEqual(sum("reply_to" in sql for sql in statements), 1)
        self.assertEqual(self.path.read_bytes(), before)

    def test_batch_own_replies_checks_every_delivery_before_reply_ids(self):
        self.call("send work --from lead --to dev --key first", "First")
        self.call("send work --from lead --to docs --key private", "Private")
        self.call("create side lead dev")
        self.call("send side --from lead --to dev --key third", "Third")
        self.call("reply work 1 --as dev --key answer", "Answer")
        parser = link.cli()
        with link.read_snapshot(self.path) as db:
            statements = []
            db.set_trace_callback(statements.append)
            for bad in (0, 1, 2, 3, 4, 99, 2**63):
                cmd = f"statuses work 1 {bad} --as dev --own-replies"
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    link.handle(db, parser.parse_args(cmd.split()))
            self.assertFalse(any("reply_to" in sql for sql in statements))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.call("statuses work 1 --as dev --own-replies --details")
        with self.assertRaises(ValueError):
            self.call("statuses work 1 --as dev")

    def test_status_as_checks_the_sender_before_reading_deliveries(self):
        mid = self.call("send work --from lead --to dev docs --key ask", "Question")[
            "id"
        ]
        rid = self.call(f"reply work {mid} --as dev --key answer", "Answer")["id"]
        follow = self.call(f"reply work {rid} --as lead --key follow", "Follow-up")[
            "id"
        ]
        self.call("create other lead dev")
        parser = link.cli()
        with closing(sqlite3.connect(self.path)) as db:
            statements = []
            db.set_trace_callback(statements.append)
            for flag in ("", " --details"):
                query = f"status work {mid}{flag}"
                self.assertEqual(self.call(query + " --as lead"), self.call(query))
                self.assertEqual(
                    self.call(f"status work --as lead {mid}{flag}"), self.call(query)
                )
                for role in ("dev", "docs", "extra", "outsider"):
                    with (
                        self.subTest(flag=flag, role=role),
                        self.assertRaises(ValueError),
                    ):
                        link.handle(
                            db, parser.parse_args(f"{query} --as {role}".split())
                        )
                with self.assertRaises(ValueError):
                    link.handle(
                        db,
                        parser.parse_args(
                            f"status other {mid}{flag} --as lead".split()
                        ),
                    )
                mixed = f"statuses work {mid} {rid} --as lead{flag}"
                with self.assertRaises(ValueError):
                    link.handle(db, parser.parse_args(mixed.split()))
            self.assertTrue(statements)
            self.assertFalse(
                any("deliveries" in sql or "reply_to" in sql for sql in statements)
            )
        # Sender is relative to the selected message, even within the same thread.
        command = f"status work {rid} --details --as dev"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA query_only=ON")

            def metadata_only(action, table, column, *_):
                if (
                    action == sqlite3.SQLITE_READ
                    and table == "messages"
                    and column in ("body", "token")
                ):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(metadata_only)
            result = link.handle(db, link.cli().parse_args(command.split()))
        self.assertEqual(result["reply_ids"], {"lead": [follow]})
        with self.assertRaisesRegex(ValueError, "did not send"):
            self.call(f"status work {rid} --as lead --details")

    def test_batch_status_matches_single_reads_in_one_snapshot(self):
        first = self.call("send work --from lead --to dev docs --key one", "First")[
            "id"
        ]
        second = self.call("send work --from lead --to extra --key two", "Second")["id"]
        self.call(f"ack work {first} --as docs")
        self.call(f"reply work {first} --as dev --key answer", "Answer")
        self.call(f"reply work {second} --as extra --key other", "Other")
        self.call(f"reply work {first} --as dev --key update", "Update")
        original = self.path.read_bytes()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA query_only=ON")
            for flag in ("", " --details"):
                command = f"statuses work {second} {first} --as lead{flag}"
                expected = [
                    self.call(f"status work {mid} --as lead{flag}")
                    for mid in (second, first)
                ]
                self.assertEqual(self.call(command), {"statuses": expected})
                statements = []
                db.set_trace_callback(statements.append)
                page = link.handle(db, link.cli().parse_args(command.split()))
                self.assertEqual(page["statuses"], expected)
                self.assertEqual(
                    list(page["statuses"][1]["recipients"]), ["dev", "docs"]
                )
                self.assertLessEqual(len(statements), 4 if flag else 3)
                self.assertFalse(
                    any("body" in sql or "token" in sql for sql in statements)
                )
        self.assertEqual(self.path.read_bytes(), original)

    def test_batch_status_rejects_an_invalid_selection_as_a_whole(self):
        mid = self.call("send work --from lead --to docs --key a", "Ask")["id"]
        self.call("create other lead docs")
        other = self.call("send other --from lead --to docs --key b", "Other")["id"]
        for bad in (mid, other, 0, -1, 2**63, 99999):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call(f"statuses work {mid} {bad} --as lead --details")
        for cmd in ("statuses work --as lead", f"statuses work {mid}"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.call(cmd)

    def test_fixed_membership_and_delivery_scope(self):
        self.call("create other lead docs")
        mid = self.call("send work --from lead --to docs --key x", "Check")["id"]
        for cmd in [
            "create work lead guest",
            "create new lead lead",
            "inbox work --as guest",
            "send work --from lead --to guest --key y",
            "send work --from lead --to lead --key y",
            "send work --from lead --to docs docs --key y",
            f"reply other {mid} --as docs --key z",
            f"reply work {mid} --as dev --key z",
            f"ack work {mid} --as dev",
            f"ack other {mid} --as docs",
            f"status other {mid}",
        ]:
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                self.call(cmd, "Test")
        self.assertEqual(
            self.call(f"status work {mid}")["recipients"], {"docs": "pending"}
        )

    def test_plain_single_line_only(self):
        for text in ("", "   ", "one\ntwo", "\x1b[2J", "x" * 2001):
            with self.assertRaises(ValueError):
                self.call("send work --from lead --to docs --key k", text)
        self.assertEqual(self.call("thread work")["messages"], [])

    def test_unicode_and_numeric_roles(self):
        self.call("create 发布 123 文案 开发-1")
        self.call("send 发布 --from 123 --to 文案 开发-1 --key 试验:1", "上线吗？")
        self.assertEqual(
            self.call("inbox 发布 --as 文案")["messages"][0]["source"], "123"
        )
        for role in ("!", "a/b", "a,b", "_bad", ".bad", "a" * 65):
            with self.subTest(role=role), self.assertRaises(ValueError):
                self.call("create new lead " + role)


if __name__ == "__main__":
    unittest.main()
