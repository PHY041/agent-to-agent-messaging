"""Resume a private, temporary mailbox across separate CLI processes."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from file_drop import mailbox
from link import MAX_ID, explain_resume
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

    def run_cli(self, command):
        cli = Path(__file__).resolve().parents[1] / "link.py"
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                "-B",
                "-S",
                str(cli),
                "--db",
                str(self.db),
                *command.split(),
            ],
            cwd=self.root,
            env=isolated_env(self.root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf8",
            timeout=20,
        )

    def explain(self, args):
        result = self.run_cli("resume " + args)
        result.check_returncode()
        self.assertEqual(result.stderr, "")
        return result.stdout

    @staticmethod
    def wait_commands(page):
        return [
            line.split(" | ")[-1]
            for line in page.splitlines()
            if " | inbox " in line and "--wait" in line
        ]

    def assert_resume(
        self, role, *, room="work", incoming=(), waiting_on=(), replies=(), limit=None
    ):
        groups = dict(incoming=incoming, waiting_on=waiting_on, replies=replies)
        command = f"resume {room} --as {role}"
        if limit is not None:
            command += f" --limit {limit}"
        count = 20 if limit is None else limit
        largest = max(map(len, groups.values()))
        suffix = ""
        for start in range(0, max(1, largest), count):
            page = self.call(command + suffix)
            if start + count < largest:
                cursor = page.pop("next_cursor")
                self.assertIsInstance(cursor, str)
                self.assertTrue(cursor)
                suffix = f" --cursor {cursor}"
            # Compare all fields, including empty lists and the end of pagination.
            self.assertEqual(
                page,
                dict(
                    room=room,
                    role=role,
                    totals={k: len(rows) for k, rows in groups.items()},
                    **{
                        k: list(rows[start : start + count])
                        for k, rows in groups.items()
                    },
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

    def test_explain_preserves_paging_and_read_only_metadata(self):
        self.call(
            "send work --from lead --to docs dev ops --key private1", "Hidden plan"
        )
        self.call("ack work 1 --as docs")
        self.call("reply work 1 --as dev --key private2", "Hidden answer")
        self.call("send work --from ops --to lead --key private3", "Hidden question")
        self.call("ack work 3 --as lead")

        before = self.db.read_bytes()
        args = "work --as lead --limit 1"
        view = self.call("resume " + args)
        cursor = view["next_cursor"]
        first = self.explain(args + " --explain")
        self.assertIn("Waiting on others (1 shown, 2 total)", first)
        self.assertIn(
            "#1  docs acknowledged receipt and still owes a reply. | "
            "inbox work --as lead --replies-to 1 --replies-from docs --pending-replies --wait 30\n",
            first,
        )
        self.assertIn("Waits skip handled replies.", first)
        self.assertNotIn("#1  ops", first)
        self.assertIn(
            "#3  From ops. You acknowledged it. Your reply is pending.", first
        )
        self.assertIn("#2  dev replied to #1.", first)
        self.assertIn(
            "Read questions still awaiting your reply | inbox work --as lead --unanswered --ids 3\n",
            first,
        )
        self.assertEqual(first.count("--only"), 1)
        self.assertIn("inbox work --as lead --only 2\n", first)
        self.assertIn(
            "Read replies still pending review | inbox work --as lead --pending-replies --ids 2\n",
            first,
        )
        self.assertIn(f"Next page  --cursor {cursor}\n", first)
        after = args + f" --cursor {cursor} --explain en"
        last = self.explain(after)
        self.assertIn("#1  ops has not acknowledged or replied.", last)
        self.assertEqual(last.count("reply_timeout"), 1)
        self.assertIn("Replies to review (0 shown, 1 total)", last)
        self.assertNotIn("--ids", last)
        self.assertNotIn("--only", last)
        self.assertNotIn("--cursor", last)
        for secret in ("Hidden", "private", str(self.db)):
            self.assertNotIn(secret, first + last)
        self.assertEqual(self.call("resume " + args), view)
        self.assertEqual(self.db.read_bytes(), before)

        self.call("reply work 1 --as ops --key late", "Another answer")
        empty = self.explain(after)
        self.assertEqual(empty.count("(0 shown, 1 total)"), 3)
        self.assertNotIn("#", empty)
        self.assertNotIn("--cursor", empty)
        self.assertNotIn("reply_timeout", empty)

    def test_explain_wait_commands_follow_each_visible_recipient(self):
        self.call("create 评审 主持人 编辑 开发 运维")
        self.call(
            "send 评审 --from 主持人 --to 编辑 开发 运维 --key private1", "Hidden"
        )
        self.call("ack 评审 1 --as 编辑")
        self.call("reply 评审 1 --as 开发 --key private2", "Hidden update")
        args = "评审 --as 主持人"

        def commands(suffix=""):
            page = self.explain(args + suffix + " --explain zh")
            for secret in ("Hidden", "private", str(self.db)):
                self.assertNotIn(secret, page)
            waits = self.wait_commands(page)
            self.assertEqual(page.count("reply_timeout"), 1 if waits else 0)
            if waits:
                self.assertIn("只等未处理的回信", page)
            return waits

        before = self.db.read_bytes()
        cursor = self.call("resume " + args + " --limit 1")["next_cursor"]
        copied = commands()
        self.assertEqual(
            copied,
            [
                f"inbox 评审 --as 主持人 --replies-to 1 --replies-from {peer} --pending-replies --wait 30"
                for peer in ("编辑", "运维")
            ],
        )
        self.assertEqual(commands(" --limit 1"), copied[:1])
        self.assertEqual(commands(f" --limit 1 --cursor {cursor}"), copied[1:])
        self.assertEqual(self.db.read_bytes(), before)

        self.call("reply 评审 1 --as 开发 --key private3", "Hidden progress")
        self.call("reply 评审 1 --as 运维 --key private4", "Hidden status")
        self.assertEqual(commands(), copied[:1])
        self.call("reply 评审 1 --as 编辑 --key private5", "Hidden review")
        before = self.db.read_bytes()
        for command, mid in zip(copied, (5, 4)):
            self.assertEqual(
                self.call(command), self.call(f"inbox {args} --only {mid}")
            )
        self.assertEqual(commands(), [])
        self.assertEqual(self.db.read_bytes(), before)

    def test_saved_wait_skips_replies_handled_by_another_session(self):
        self.call("send work --from lead --to docs dev --key review", "Ready?")
        self.call("reply work 1 --as dev --key build", "Unrelated")
        page = self.explain("work --as lead --explain")
        [saved] = self.wait_commands(page)
        self.call("reply work 1 --as docs --key draft", "First draft")
        self.call("ack work 3 --as lead")
        self.call("reply work 1 --as docs --key update", "Updated")
        self.call("reply work 4 --as lead --key follow", "Any changes?")
        self.call("reply work 1 --as docs --key final", "Final draft")

        before = self.db.read_bytes()
        self.assertEqual(self.call(saved), self.call("inbox work --as lead --only 6"))
        history = saved.removesuffix(" --pending-replies --wait 30")
        self.assertEqual([m["id"] for m in self.call(history)["messages"]], [3, 4, 6])
        self.assertEqual(self.db.read_bytes(), before)

    def test_explain_wait_commands_require_valid_parent_ids(self):
        self.call("send work --from lead --to docs --key ask", "Ready?")
        view = self.call("resume work --as lead")
        demo = explain_resume(view, "en", reply_commands=False)
        self.assertNotIn("--wait", demo)
        self.assertNotIn("reply_timeout", demo)
        row = view["waiting_on"][0]
        row["id"] = MAX_ID
        self.assertIn(
            f"--replies-to {MAX_ID} --replies-from docs --pending-replies --wait 30",
            explain_resume(view, "en", reply_commands=True),
        )
        for bad in (True, "1 --after 3", 0, MAX_ID + 1):
            with self.subTest(mid=bad), self.assertRaises(ValueError):
                row["id"] = bad
                explain_resume(view, "en", reply_commands=True)

    def test_explain_read_command_selects_only_visible_unanswered_originals(self):
        self.call("create 审阅 甲 乙 丙")
        self.call("send 审阅 --from 甲 --to 乙 --key private1", "Hidden")
        self.call("ack 审阅 1 --as 乙")
        self.call("send 审阅 --from 甲 --to 乙 --key private2", "Hidden")
        self.call("reply 审阅 2 --as 乙 --key done", "Answered")
        self.call("send 审阅 --from 乙 --to 甲 丙 --key group", "Waiting")
        self.call("reply 审阅 4 --as 丙 --key answer", "Direct reply")
        self.call("send 审阅 --from 丙 --to 乙 甲 --key private6", "Hidden")
        self.call("send 审阅 --from 甲 --to 乙 --key private7", "Hidden")
        args = "审阅 --as 乙 --limit 2"
        view = self.call("resume " + args)
        cursor = view["next_cursor"]
        self.call("send 审阅 --from 甲 --to 乙 --key late", "Later")
        before = self.db.read_bytes()
        for suffix, expected in (("", [1, 6]), (f" --cursor {cursor}", [7])):
            page = self.explain(args + suffix + " --explain zh")
            for hidden in ("private", "Hidden", "Answered", "Later", str(self.db)):
                self.assertNotIn(hidden, page)
            lines = [line for line in page.splitlines() if "--unanswered" in line]
            self.assertEqual(len(lines), 1)
            label, command = lines[0].strip().split(" | ")
            self.assertEqual(label, "读取仍待我回复的原信")
            self.assertEqual(
                command,
                "inbox 审阅 --as 乙 --unanswered --ids " + " ".join(map(str, expected)),
            )
            if not suffix:
                copied = command
            result = self.call(command)
            self.assertEqual(result["answered_ids"], [])
            rows = result["messages"]
            self.assertEqual([m["id"] for m in rows], expected)
            self.assertTrue(all(m["reply_to"] is None for m in rows))
        self.assertEqual(self.db.read_bytes(), before)
        self.call("reply 审阅 1 --as 乙 --key finished", "Done")
        updated = self.call(copied)
        self.assertEqual(updated["answered_ids"], [1])
        self.assertEqual([m["id"] for m in updated["messages"]], [6])
        refreshed = self.explain("审阅 --as 乙 --explain")
        self.assertIn("inbox 审阅 --as 乙 --unanswered --ids 6 7 8\n", refreshed)
        self.assertIn("inbox 审阅 --as 乙 --only 5\n", refreshed)

    def test_explain_uses_only_valid_batch_ids_in_read_commands(self):
        view = self.call("resume work --as dev")

        def render(ids):
            view["totals"]["incoming"] = len(ids)
            view["incoming"] = [
                dict(id=mid, source="lead", status="pending") for mid in ids
            ]
            return explain_resume(view, "en", reply_commands=True)

        self.assertNotIn("--ids", render([]))
        ids = [*range(1, 100), MAX_ID]
        expected = "inbox work --as dev --unanswered --ids " + " ".join(map(str, ids))
        self.assertIn(expected + "\n", render(ids))
        for bad in ([True], ["1 --after 3"], [0], [MAX_ID + 1], [1, 1], ids + [100]):
            with self.subTest(ids=bad), self.assertRaises(ValueError):
                render(bad)

    def test_explain_reply_commands_select_only_the_visible_answers(self):
        self.call("create 评审 主持人 编辑 开发")
        self.call("send 评审 --from 主持人 --to 编辑 开发 --key q", "Plan?")
        self.call("reply 评审 1 --as 开发 --key draft", "Partial")
        self.call("send 评审 --from 开发 --to 编辑 --key side", "Private")
        self.call("reply 评审 1 --as 编辑 --key ok", "Reviewed")
        self.call("reply 评审 1 --as 开发 --key done", "Final")
        self.call("reply 评审 1 --as 开发 --key done", "Final")
        before = self.db.read_bytes()
        args = "评审 --as 主持人 --limit 2"
        first = self.call("resume " + args)
        pages = [
            self.explain(args + " --explain zh"),
            self.explain(args + " --cursor " + first["next_cursor"] + " --explain zh"),
        ]
        for page, expected in zip(pages, ([5, 4], [2])):
            [batch] = [
                line.strip()
                for line in page.splitlines()
                if "--pending-replies --ids" in line
            ]
            label, command = batch.split(" | ")
            self.assertEqual(label, "读取仍待处理的回信")
            self.assertEqual(
                command,
                "inbox 评审 --as 主持人 --pending-replies --ids "
                + " ".join(map(str, expected)),
            )
            if expected == [5, 4]:
                saved = command
            result = self.call(command)
            self.assertEqual([m["id"] for m in result["messages"]], expected)
            self.assertEqual(result["handled_ids"], [])
            commands = [
                line.split(" | ")[-1] for line in page.splitlines() if "--only" in line
            ]
            self.assertEqual(
                commands, [f"inbox 评审 --as 主持人 --only {mid}" for mid in expected]
            )
            for command, mid in zip(commands, expected):
                [message] = self.call(command)["messages"]
                self.assertEqual((message["id"], message["reply_to"]), (mid, 1))
        with self.assertRaises(ValueError):
            self.call("inbox 评审 --as 主持人 --only 1")
        self.assertEqual(self.db.read_bytes(), before)
        self.call("ack 评审 5 --as 主持人")
        refreshed = self.explain(args + " --explain zh")
        self.assertNotIn("--only 5", refreshed)
        self.assertIn("--only 2", refreshed)
        self.call("reply 评审 1 --as 编辑 --key later", "Later")
        before = self.db.read_bytes()
        result = self.call(saved)
        self.assertEqual([m["id"] for m in result["messages"]], [4])
        self.assertEqual(result["handled_ids"], [5])
        self.assertEqual(self.db.read_bytes(), before)
        refreshed = self.explain(args + " --explain zh")
        self.assertIn("--pending-replies --ids 6 4\n", refreshed)

    def test_pending_reply_command_uses_only_distinct_ids_on_the_page(self):
        view = self.call("resume work --as lead")

        def render(ids):
            view["replies"] = [dict(id=mid, source="dev", reply_to=1) for mid in ids]
            view["totals"]["replies"] = len(ids)
            return explain_resume(view, "en", reply_commands=True)

        ids = [MAX_ID, *range(100, 1, -1)]
        self.assertIn("--pending-replies --ids " + " ".join(map(str, ids)), render(ids))
        for invalid in ([2, 2], ids + [101]):
            with self.assertRaises(ValueError):
                render(invalid)

    def test_followups_are_pending_replies_until_acknowledged_or_answered(self):
        q = self.call("send work --from lead --to dev --key ask", "Ready?")["id"]
        a = self.call(f"reply work {q} --as dev --key answer", "Almost")["id"]
        self.assert_resume("dev")
        self.assert_resume("lead", replies=[dict(id=a, source="dev", reply_to=q)])
        follow = self.call(f"reply work {a} --as lead --key follow", "When?")["id"]
        self.assert_resume("lead")
        self.assert_resume("dev", replies=[dict(id=follow, source="lead", reply_to=a)])
        self.assertIn(
            f"#{follow}  lead replied to #{a}. | inbox work --as dev --only {follow}",
            self.explain("work --as dev --explain"),
        )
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

        first = self.call("resume large --as lead --limit 100")
        anchor = first["waiting_on"][-1]["recipient"]
        self.call(f"reply large {mid} --as {anchor} --key done", "Done")
        last = self.call("resume large --as lead --cursor " + first["next_cursor"])
        self.assertEqual(last["waiting_on"], waiting[100:])
        self.assertEqual(last["totals"], dict(incoming=0, waiting_on=100, replies=0))
        self.assertNotIn("next_cursor", last)
        self.assertEqual(len(self.call("resume large --as lead")["replies"]), 1)

    def test_continue_after_answers_and_new_messages(self):
        ids = []
        sent = []
        replies = []
        for i in range(3):
            send = f"send work --from docs --to lead --key doc{i}"
            ids.append(self.call(send, "Question")["id"])
            send = f"send work --from lead --to dev ops --key req{i}"
            mid = self.call(send, "More work")["id"]
            sent.append(mid)
            reply = self.call(f"reply work {mid} --as dev --key answer{i}", "Yes")
            replies.append(reply["id"])

        first = self.call("resume work --as lead --limit 1")
        self.call(f"reply work {ids[0]} --as lead --key done", "Finished")
        self.call(f"ack work {replies[-1]} --as lead")
        self.call(f"ack work {replies[1]} --as lead")
        self.call("send work --from docs --to lead --key late", "New")
        self.call("send work --from lead --to dev --key extra", "Extra")
        cmd = "resume work --as lead --limit 2 --cursor " + first["next_cursor"]
        before = self.db.read_bytes()
        rest = self.call(cmd)
        self.assertEqual([r["id"] for r in rest["incoming"]], ids[1:])
        self.assertEqual([r["id"] for r in rest["replies"]], replies[:1])
        self.assertEqual([r["id"] for r in rest["waiting_on"]], sent[1:])
        self.assertEqual(rest["totals"], dict(incoming=2, waiting_on=3, replies=1))
        self.assertNotIn("next_cursor", rest)
        self.assertEqual(self.call(cmd), rest)
        fresh = self.call("resume work --as lead")
        self.assertEqual(fresh["totals"], dict(incoming=3, waiting_on=4, replies=1))
        self.assertEqual(self.db.read_bytes(), before)

    def test_continuations_belong_to_one_address_and_reject_invalid_input(self):
        self.call("create 交接 主持人 甲 乙")
        self.call("send 交接 --from 主持人 --to 乙 甲 --key test", "Body")
        first = self.call("resume 交接 --as 主持人 --limit 1")
        cursor = first["next_cursor"]
        self.assertNotIn("Body", cursor)
        self.assertNotIn("test", cursor)
        text = self.explain("交接 --as 主持人 --limit 1 --explain zh")
        self.assertIn("房间 交接 | 当前角色 主持人", text)
        self.assertIn("等对方回复（本页 1 项，共 2 项）", text)
        self.assertIn("#1  乙 尚未确认收件或回复。", text)
        self.assertIn(f"下一页  --cursor {cursor}", text)
        self.assertIn(
            "#1  甲 尚未确认收件或回复。",
            self.explain(f"交接 --as 主持人 --cursor {cursor} --explain zh"),
        )
        last = self.call(f"resume 交接 --as 主持人 --cursor {cursor}")
        self.assertEqual(last["waiting_on"][0]["recipient"], "甲")
        self.call("create other 主持人 甲 乙")
        before = self.db.read_bytes()
        for args in (
            f"other --as 主持人 --cursor {cursor}",
            f"交接 --as 甲 --cursor {cursor}",
            "交接 --as 主持人 --cursor=",
            "交接 --as 主持人 --cursor " + "1" * 301,
            "交接 --as 主持人 --cursor v1:交接:主持人:1:0:1:未知:0",
            "交接 --as 主持人 --cursor v1:交接:主持人:1:0:0::0",
            "交接 --as 主持人 --cursor v1:交接:主持人:1:2:0::0",
            f"交接 --as 主持人 --cursor v1:交接:主持人:{2**63}:1:0::0",
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.call("resume " + args)
        self.assertEqual(self.db.read_bytes(), before)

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

    def test_inbox_batch_can_resume_across_gaps_and_new_arrivals(self):
        cmd = "inbox work --as lead"
        self.assertEqual(self.call(cmd + " --limit 1"), dict(room="work", messages=[]))
        first = self.call("send work --from dev --to ops lead --key one", "First")["id"]
        self.call("send work --from ops --to dev --key gap", "Unrelated")
        request = self.call("send work --from lead --to docs --key ask", "Ready?")["id"]
        reply = self.call(f"reply work {request} --as docs --key ans", "Yes")["id"]
        self.call("send work --from dev --to docs --key tail", "Another role")
        self.call("create other lead dev")
        self.call("send other --from dev --to lead --key more", "Another room")

        before = self.db.read_bytes()
        full = self.call(cmd)
        page = self.call(cmd + " --limit 1")
        self.assertEqual(
            page, dict(room="work", messages=full["messages"][:1], next_after=first)
        )
        self.assertEqual(page["messages"][0]["to"], ["ops", "lead"])
        self.assertEqual(self.call(cmd + " --after 0 --limit 1"), page)
        self.assertEqual(self.call(cmd + " --limit 2"), full)
        tail = self.call(f"{cmd} --after {page['next_after']} --limit 1")
        self.assertEqual(tail, dict(room="work", messages=full["messages"][1:]))
        self.assertEqual(tail["messages"][0]["reply_to"], request)
        self.assertEqual(self.db.read_bytes(), before)

        late = self.call("send work --from docs --to lead --key late", "Later")["id"]
        self.assertEqual(self.call(cmd + " --limit 1"), page)
        self.assertEqual(
            self.call(f"{cmd} --after {first} --limit 1")["next_after"], reply
        )
        new = self.call(f"{cmd} --after {reply} --limit 100")
        self.assertEqual(new, self.call(f"{cmd} --only {late}"))

    def test_direct_reply_pages_survive_ack_retry_and_new_arrivals(self):
        q = self.call("send work --from lead --to dev docs --key q", "Ready?")["id"]
        cmd = f"inbox work --as lead --replies-to {q}"
        empty = dict(room="work", messages=[])
        self.assertEqual(self.call(cmd), empty)
        first = self.call(f"reply work {q} --as dev --key a", "Almost")["id"]
        self.call(f"ack work {first} --as lead")
        self.call("send work --from docs --to lead --key n", "Other note")
        second = self.call(f"reply work {q} --as docs --key b", "Ready")["id"]
        retry = f"reply work {q} --as dev --key c"
        third = self.call(retry, "Done")["id"]
        self.assertEqual(self.call(retry, "Done"), dict(id=third, duplicate=True))
        follow = self.call(f"reply work {second} --as lead --key d", "When?")["id"]
        nested = self.call(f"reply work {follow} --as docs --key e", "Now")["id"]
        self.call("send work --from ops --to lead --key end", "Unrelated tail")

        before = self.db.read_bytes()
        expected = self.call(f"inbox work --as lead --ids {first} {second} {third}")
        self.assertEqual(self.call(cmd), expected)
        messages = expected["messages"]
        self.assertTrue(all(m["reply_to"] == q for m in messages))
        page = self.call(cmd + " --limit 2")
        self.assertEqual(
            page, dict(room="work", messages=messages[:2], next_after=second)
        )
        next_cmd = cmd + f" --after {page['next_after']} --limit 1"
        self.assertEqual(self.call(next_cmd), dict(room="work", messages=messages[2:]))
        self.assertEqual(self.call(cmd + f" --after {third}"), empty)
        self.assertEqual(
            self.call(f"inbox work --as lead --replies-to {follow}"),
            self.call(f"inbox work --as lead --only {nested}"),
        )
        self.assertEqual(self.db.read_bytes(), before)

        late = self.call(f"reply work {q} --as docs --key late", "Update")["id"]
        self.assertEqual(self.call(next_cmd)["next_after"], third)
        self.assertEqual(
            self.call(cmd + f" --after {third}"),
            self.call(f"inbox work --as lead --only {late}"),
        )

    def test_reply_key_pages_use_the_original_room_and_sender(self):
        self.call("send work --from lead --to dev docs --key=-x", "Ready?")
        self.call("reply work 1 --as dev --key=-x", "Tests passed")
        self.call("send work --from ops --to lead --key note", "Unrelated")
        self.call("reply work 1 --as docs --key=-x", "Reviewed")
        self.call("ack-many work 2 4 --as lead")
        self.call("reply work 4 --as lead --key follow", "Which draft?")
        self.call("reply work 5 --as docs --key version", "Second")
        self.call("create other lead dev")
        self.call("send other --from lead --to dev --key=-x", "Other room")
        self.call("reply other 7 --as dev --key done", "Other answer")

        before = self.db.read_bytes()
        for address, parent, expected in (
            ("work --as lead", 1, [2, 4]),
            ("work --as dev", 2, []),
            ("work --as docs", 4, [5]),
            ("other --as lead", 7, [8]),
        ):
            with self.subTest(address=address):
                cmd = f"inbox {address}"
                result = self.call(cmd + " --replies-to-key=-x")
                self.assertEqual(result, self.call(f"{cmd} --replies-to {parent}"))
                self.assertEqual([m["id"] for m in result["messages"]], expected)
        page = "inbox work --as lead --replies-to-key=-x --limit 1"
        first = self.call(page)
        self.assertEqual(
            first, self.call("inbox work --as lead --replies-to 1 --limit 1")
        )
        self.assertEqual(first["next_after"], 2)
        tail = self.call(page + f" --after {first['next_after']}")
        self.assertEqual(tail, self.call("inbox work --as lead --only 4"))
        self.assertEqual(self.db.read_bytes(), before)

    def test_reply_key_miss_and_unavailable_mailbox_are_distinct(self):
        self.call("send work --from dev --to lead --key private", "Hidden")
        cmd = "inbox work --as lead --replies-to-key private"

        def assert_error(code):
            result = self.run_cli(cmd)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertEqual(json.loads(result.stderr)["code"], code)
            for secret in ("Hidden", "private", str(self.db), "Traceback"):
                self.assertNotIn(secret, result.stderr)

        assert_error("lookup_not_found")
        self.db = self.root / "missing.db"
        assert_error("lookup_unavailable")
        self.assertFalse(self.db.exists())
        self.db.write_bytes(b"not a database")
        assert_error("lookup_unavailable")
        self.assertEqual(self.db.read_bytes(), b"not a database")

    def test_reply_key_rejects_bad_keys_and_conflicting_selectors(self):
        self.call("send work --from lead --to dev --key test", "Ready?")
        self.call("reply work 1 --as dev --key done", "Yes")
        cmd = "inbox work --as lead --replies-to-key="
        for key in ("", "bad!", "x" * 129):
            with self.subTest(key=key):
                result = self.run_cli(cmd + key)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    json.loads(result.stderr), {"error": "Invalid message key"}
                )
        for selector in ("--only 2", "--ids 2", "--replies-to 1"):
            with self.subTest(selector=selector):
                result = self.run_cli(f"{cmd}test {selector}")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_invalid_options_and_bounds(self):
        mid = self.call("send work --from lead --to docs --key test", "Test")["id"]
        before = self.db.read_bytes()
        for command in (
            "resume work",
            "resume work --as docs --limit 0",
            "resume work --as docs --limit -1",
            "resume work --as docs --limit 101",
            "resume work --as docs --limit invalid",
            "resume work --as docs --explain invalid",
            "inbox work --as docs --explain",
            "thread work --replies-to 1",
            f"inbox work --as lead --replies-to {mid} --only {mid}",
            f"inbox work --as lead --ids 1 2 --replies-to {mid}",
            f"inbox work --as lead --replies-to {mid} --limit 101",
            f"inbox work --as lead --replies-to {mid} --after -1",
            "inbox work --as docs --only 0",
            "inbox work --as docs --only -1",
            "inbox work --as docs --only invalid",
            "inbox work --as docs --limit 0",
            "inbox work --as docs --limit -1",
            "inbox work --as docs --limit 101",
            "inbox work --as docs --limit 1.5",
            f"inbox work --as docs --only {mid} --limit 1",
            f"inbox work --as docs --limit 1 --only {mid}",
            "thread work --limit 1",
            f"inbox work --as docs --only {2**63}",
            f"inbox work --as docs --only {mid} --after 0",
            f"inbox work --as docs --after 0 --only {mid}",
            f"inbox work --as docs --after {mid} --only {mid}",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.call(command)
        self.assertEqual(self.db.read_bytes(), before)
