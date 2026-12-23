"""Resume a private, temporary mailbox across separate CLI processes."""

from pathlib import Path
import tempfile
import unittest

from file_drop import mailbox
from mail_check import isolated_env


class ResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "room.db"
        self.call("create work lead docs dev ops")

    def call(self, command, text=""):
        # Each invocation starts a fresh interpreter. Only the mailbox persists.
        return mailbox(
            self.db,
            *command.split(),
            body=text,
            cwd=self.root,
            env=isolated_env(self.root),
        )

    def assert_resume(
        self, role, *, room="work", incoming=(), waiting_on=(), replies=(), limit=None
    ):
        groups = dict(incoming=incoming, waiting_on=waiting_on, replies=replies)
        command = f"resume {room} --as {role}"
        if limit is not None:
            command += f" --limit {limit}"
        count = 20 if limit is None else limit
        # Compare the full response to catch extra fields such as text or retry keys.
        self.assertEqual(
            self.call(command),
            dict(
                room=room,
                role=role,
                totals={k: len(rows) for k, rows in groups.items()},
                **{k: list(rows[:count]) for k, rows in groups.items()},
            ),
        )

    def test_recipient_states_order_and_independent_limits(self):
        self.assert_resume("lead")
        group = self.call(
            "send work --from lead --to ops dev docs --key proposal", "Plan?"
        )["id"]
        retry = self.call(
            "send work --from lead --to docs dev ops --key proposal", "Plan?"
        )
        self.assertEqual(retry, dict(id=group, duplicate=True))
        self.call(f"ack work {group} --as ops")
        first = self.call(f"reply work {group} --as dev --key partial", "Reviewing")[
            "id"
        ]
        command = f"reply work {group} --as dev --key done"
        last = self.call(command, "Reviewed")["id"]
        self.assertEqual(self.call(command, "Reviewed"), dict(id=last, duplicate=True))
        direct = self.call("send work --from lead --to dev --key next", "Next?")["id"]
        one = self.call("send work --from docs --to lead ops --key draft", "草稿？")[
            "id"
        ]
        self.call(f"ack work {one} --as lead")
        two = self.call("send work --from dev --to lead --key ready", "Ready?")["id"]
        self.call("send work --from docs --to ops --key unrelated", "Other")

        before = self.db.read_bytes()
        # Dev already answered the group question even though two peers have not.
        self.assert_resume(
            "dev",
            incoming=[dict(id=direct, source="lead", status="pending")],
            waiting_on=[dict(id=two, recipient="lead", status="pending")],
        )
        for limit in (None, 1, 2):
            with self.subTest(limit=limit):
                self.assert_resume(
                    "lead",
                    limit=limit,
                    incoming=[
                        dict(id=one, source="docs", status="acknowledged"),
                        dict(id=two, source="dev", status="pending"),
                    ],
                    waiting_on=[
                        dict(id=group, recipient="ops", status="acknowledged"),
                        dict(id=group, recipient="docs", status="pending"),
                        dict(id=direct, recipient="dev", status="pending"),
                    ],
                    replies=[
                        dict(id=last, source="dev", reply_to=group),
                        dict(id=first, source="dev", reply_to=group),
                    ],
                )
        self.assertEqual(self.db.read_bytes(), before)

    def test_followups_are_pending_replies_until_acknowledged_or_answered(self):
        q = self.call("send work --from lead --to dev --key ask", "Ready?")["id"]
        a = self.call(f"reply work {q} --as dev --key answer", "Almost")["id"]
        self.assert_resume("dev")
        self.assert_resume("lead", replies=[dict(id=a, source="dev", reply_to=q)])
        follow = self.call(f"reply work {a} --as lead --key follow", "When?")["id"]
        self.assert_resume("lead")
        self.assert_resume("dev", replies=[dict(id=follow, source="lead", reply_to=a)])
        self.call(f"ack work {follow} --as dev")
        self.assert_resume("dev")
        self.assert_resume("lead")

    def test_default_and_maximum_limit_count_each_recipient(self):
        peers = [f"peer{i}" for i in range(101)]
        self.call("create large lead " + " ".join(peers))
        targets = " ".join(reversed(peers))
        mid = self.call(f"send large --from lead --to {targets} --key group", "Hello")[
            "id"
        ]
        waiting = [dict(id=mid, recipient=p, status="pending") for p in reversed(peers)]
        for limit in (None, 100):
            with self.subTest(limit=limit):
                self.assert_resume(
                    "lead", room="large", waiting_on=waiting, limit=limit
                )

    def test_exact_lookup_keeps_the_envelope_and_never_acknowledges(self):
        q = self.call("send work --from lead --to ops dev --key q", "查收？")["id"]
        self.call("send work --from ops --to dev --key more", "Another question")
        a = self.call(f"reply work {q} --as dev --key answer", "已收到。")["id"]
        before = self.db.read_bytes()
        for role, row in (
            (
                "dev",
                dict(
                    id=q, source="lead", to=["ops", "dev"], text="查收？", reply_to=None
                ),
            ),
            (
                "lead",
                dict(id=a, source="dev", to=["lead"], text="已收到。", reply_to=q),
            ),
        ):
            self.assertEqual(
                self.call(f"inbox work --as {role} --only {row['id']}"),
                dict(room="work", messages=[row]),
            )
        self.assertEqual(
            self.call("inbox work --as lead --after 0"),
            self.call(f"inbox work --as lead --only {a}"),
        )
        self.assert_resume(
            "lead",
            waiting_on=[dict(id=q, recipient="ops", status="pending")],
            replies=[dict(id=a, source="dev", reply_to=q)],
        )
        self.assertEqual(self.db.read_bytes(), before)

    def test_room_membership_and_exact_delivery_scope(self):
        self.call("create other lead docs ops")
        q = self.call("send other --from lead --to docs ops --key ask", "Elsewhere")[
            "id"
        ]
        self.call(f"reply other {q} --as docs --key answer", "Other reply")
        self.call("send other --from ops --to lead --key back", "Another room")
        self.assert_resume("lead")
        local = self.call("send work --from lead --to docs ops --key ask", "Local")[
            "id"
        ]
        reply = self.call(f"reply work {local} --as docs --key answer", "Direct")["id"]
        for command in (
            "resume work --as guest",
            "resume missing --as lead",
            f"inbox work --as guest --only {local}",
            f"inbox work --as lead --only {local}",
            f"inbox work --as dev --only {local}",
            f"inbox work --as ops --only {reply}",
            f"inbox work --as docs --only {q}",
            f"inbox work --as docs --only {reply + 1}",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.call(command)

    def test_invalid_options_and_bounds(self):
        mid = self.call("send work --from lead --to docs --key test", "Test")["id"]
        before = self.db.read_bytes()
        for command in (
            "resume work",
            "resume work --as docs --limit 0",
            "resume work --as docs --limit -1",
            "resume work --as docs --limit 101",
            "resume work --as docs --limit invalid",
            "inbox work --as docs --only 0",
            "inbox work --as docs --only -1",
            "inbox work --as docs --only invalid",
            f"inbox work --as docs --only {2**63}",
            f"inbox work --as docs --only {mid} --after 0",
            f"inbox work --as docs --after 0 --only {mid}",
            f"inbox work --as docs --after {mid} --only {mid}",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.call(command)
        self.assertEqual(self.db.read_bytes(), before)
