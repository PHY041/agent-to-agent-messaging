"""Verify the account-free first run including no access to caller mail."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import mail_check
from handoff_demo import explain_demo, run_demo
from link import main


CONVERSATIONS = (
    ("README.md", "en", "Can we publish the draft?", "Please verify the totals."),
    ("README.zh-CN.md", "zh", "这份草稿可以发布了吗？", "请先核对总数。"),
)


class SourceTests(unittest.TestCase):
    """Check a downloaded source tree without relying on Git or installed SDKs."""

    root = Path(__file__).resolve().parents[1]

    def test_readmes_open_with_the_conversation_and_one_command(self):
        for page, language, question, answer in CONVERSATIONS:
            with self.subTest(page=page):
                lines = (self.root / page).read_text(encoding="utf-8").splitlines()[:20]
                preview = "\n".join(lines)
                self.assertIn(question, preview)
                self.assertIn(answer, preview)
                self.assertLess(preview.index(question), preview.index(answer))
                suffix = " zh" if language == "zh" else ""
                self.assertIn("python3 link.py demo --chat" + suffix, lines)

    def test_guides_include_the_files_they_link_to(self):
        for page in (
            "README.md",
            "README.zh-CN.md",
            "CONTRIBUTING.md",
            "docs/adapters.md",
            "docs/benchmarks.md",
            "docs/handoff.md",
            "docs/protocol.md",
        ):
            guide = self.root / page
            text = guide.read_text(encoding="utf-8")
            for link in re.findall(r"\]\(([^)]+)\)", text):
                path = link.partition("#")[0]
                if not path or ":" in path or path.startswith("//"):
                    continue
                with self.subTest(page=page, path=path):
                    target = (guide.parent / path).resolve()
                    self.assertTrue(target.is_relative_to(self.root))
                    self.assertTrue(target.is_file(), f"{page} links to missing {path}")

    def test_optional_install_includes_each_adapter_manifest(self):
        setup = self.root / "requirements-optional.txt"
        lines = setup.read_text(encoding="utf-8").splitlines()
        includes = {line.split()[1] for line in lines if line.startswith("-r ")}
        for name in ("mcp", "a2a", "poppy"):
            path = f"requirements-{name}.txt"
            with self.subTest(path=path):
                self.assertIn(path, includes)
                self.assertTrue((self.root / path).is_file(), f"Missing {path}")

    def test_readme_handoffs_recover_the_acknowledged_reply(self):
        for page, language, room, sender, reviewer in (
            ("README.md", "", "launch", "planner", "reviewer"),
            ("README.zh-CN.md", " zh", "发布", "负责人", "复核"),
        ):
            with self.subTest(page=page), TemporaryDirectory() as folder:
                text = (self.root / page).read_text(encoding="utf-8")
                # Compare fixed arguments with the guide. Never execute Markdown.
                read = ("inbox", room, "--as", sender, "--replies-to", "1")
                demo = "python3 link.py demo --explain" + language
                lookup = 'python3 link.py --db "$db" ' + " ".join(read)
                self.assertTrue(demo in text.splitlines(), f"{page} is missing {demo}")
                self.assertTrue(f"`{lookup}`" in text, f"{page} is missing {lookup}")
                mail = mail_check.isolated_mailbox(Path(folder).resolve())
                mail("create", room, sender, reviewer)
                mail(
                    "send",
                    room,
                    "--from",
                    sender,
                    "--to",
                    reviewer,
                    "--key",
                    "q",
                    body="Ready?",
                )
                mail("reply", room, "1", "--as", reviewer, "--key", "a", body="Yes")
                mail("ack", room, "2", "--as", sender)
                mail(
                    "send",
                    room,
                    "--from",
                    reviewer,
                    "--to",
                    sender,
                    "--key",
                    "n",
                    body="Separate note",
                )
                [answer] = mail(*read)["messages"]
                self.assertEqual(
                    answer,
                    dict(id=2, source=reviewer, to=[sender], reply_to=1, text="Yes"),
                )

    def test_reply_filter_diagnostic_matches_guide(self):
        guide = (self.root / "docs/adapters.md").read_text(encoding="utf-8")
        self.assertTrue(
            hasattr(mail_check, "CheckFailed"),
            "Update mail_check.py with the rest of the source",
        )
        expected = mail_check.CheckFailed("reply_filter", timed_out=False).report
        examples = re.findall(r"```json\n(.*?)\n```", guide, re.DOTALL)
        self.assertTrue(
            any(
                json.loads(block) == expected
                for block in examples
                if '"mcp_check_failed"' in block
            ),
            "docs/adapters.md is missing the current reply_filter diagnostic",
        )


class DemoTest(unittest.TestCase):
    def standalone(self, *options):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            marker = root / "demo.db"
            marker.write_bytes(b"untouched")
            result = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    "-B",
                    "-S",
                    str(Path(__file__).resolve().parents[1] / "link.py"),
                    "demo",
                    *options,
                ],
                cwd=root,
                env=mail_check.isolated_env(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=25,
                check=True,
            )
            self.assertEqual(result.stderr, b"")
            self.assertEqual(list(root.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b"untouched")
            return result.stdout.decode("utf-8")

    def test_standalone_without_site_packages(self):
        report = json.loads(self.standalone())
        self.assertEqual(report["retry"], "deduplicated")
        self.assertEqual(
            report["resume"]["totals"], dict(incoming=1, waiting_on=1, replies=1)
        )
        self.assertNotIn("text", json.dumps(report["resume"]))
        self.assertEqual(report["selected_reply"]["reply_to"], 1)
        self.assertNotIn("json_bytes", report)

    def test_conversation_shows_one_exchange_before_recovery_and_retry(self):
        default = self.standalone("--chat")
        for _, language, question, answer in CONVERSATIONS:
            with self.subTest(language=language):
                text = self.standalone("--chat", language)
                prompt, response, *details = [s for s in text.splitlines() if s.strip()]
                self.assertIn("Planner", prompt)
                self.assertIn(question, prompt)
                self.assertIn("Reviewer", response)
                self.assertIn(answer, response)
                self.assertEqual(text.count(answer), 1)
                if language == "en":
                    self.assertEqual(text, default)
                    checks = (
                        "restart",
                        "retried",
                        "only one reply",
                        "local simulation",
                        "no ai account",
                    )
                else:
                    checks = (
                        "重启",
                        "重试",
                        "只有一封回信",
                        "本机模拟",
                        "无需 ai 账号",
                    )
                explanation = "\n".join(details).lower()
                for phrase in checks:
                    self.assertIn(phrase, explanation)

    def test_conversation_does_not_print_an_unverified_exchange(self):
        def changed_inbox(root):
            mail = mail_check.isolated_mailbox(root)

            def call(*args, **kwargs):
                result = mail(*args, **kwargs)
                if args[0] == "inbox" and args[3] == "reviewer":
                    result["messages"][0]["text"] = "Different question"
                return result

            return call

        with (
            patch("handoff_demo.isolated_mailbox", changed_inbox),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaisesRegex(ValueError, "Wrong review request"),
        ):
            main(["demo", "--chat"])
        self.assertEqual(output.getvalue(), "")

    def test_conversation_rejects_other_modes_and_caller_mail(self):
        for args in (
            ["--db", "private.db", "demo", "--chat"],
            ["demo", "--chat", "invalid"],
            ["demo", "--chat", "--explain"],
            ["demo", "--chat", "--history", "0"],
            ["demo", "--chat", "--file"],
            ["demo", "--chat", "--file-peer"],
            ["demo", "--chat", "--shared-folder"],
        ):
            with self.subTest(args=args):
                with (
                    redirect_stderr(io.StringIO()),
                    redirect_stdout(io.StringIO()) as output,
                    self.assertRaises(SystemExit) as error,
                ):
                    main(args)
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(output.getvalue(), "")

    def test_explain_shows_roles_ids_and_retry_without_the_reply_body(self):
        with redirect_stdout(io.StringIO()) as output:
            main(["demo", "--explain"])
        text = output.getvalue()
        self.assertIn("Room demo | Role planner", text)
        self.assertIn("#1  editor acknowledged receipt and still owes a reply.", text)
        self.assertIn("#3  From editor. You have not acknowledged it yet.", text)
        self.assertIn("#2  reviewer replied to #1.", text)
        self.assertIn("Retry returned reply #2 again. No duplicate was stored.", text)
        self.assertNotIn("Please verify the totals.", text)
        self.assertNotIn("--only", text)  # The disposable mailbox is already gone.
        self.assertNotIn("--ids", text)
        self.assertNotIn("--wait", text)
        self.assertNotIn("JSON size", text)

    def test_resume_measures_actual_outputs(self):
        report = run_demo(100)
        sizes = report["json_bytes"]
        self.assertEqual(sizes["prior_acknowledged_replies"], 100)
        self.assertLess(sizes["resume_and_one_reply"], sizes["full_inbox"])
        self.assertEqual(report["selected_reply"]["reply_to"], 201)
        self.assertEqual(report["resume"]["totals"]["replies"], 1)
        text = explain_demo(report, "zh")
        self.assertIn("#201  editor 已确认收件，尚未回复。", text)
        self.assertIn("#203  来自 editor，我还没有确认收件。", text)
        self.assertIn("#202  reviewer 回复了 #201。", text)
        self.assertIn("重试仍返回回信 #202，没有重复入库。", text)
        self.assertIn(f"完整收件箱 {sizes['full_inbox']} 字节", text)
        self.assertIn(f"摘要加一封回信 {sizes['resume_and_one_reply']} 字节", text)
        self.assertNotIn(report["selected_reply"]["text"], text)
        self.assertNotIn("--only", text)
        self.assertNotIn("--ids", text)

    def test_demo_rejects_database_and_out_of_range_history(self):
        for args in (
            ["--db", "private.db", "demo"],
            ["--db", "private.db", "demo", "--explain"],
            ["demo", "--explain", "invalid"],
            ["demo", "--exp"],
        ):
            with (
                self.subTest(args=args),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                main(args)
        for count in [-1, 501]:
            with self.assertRaises(ValueError):
                run_demo(count)
