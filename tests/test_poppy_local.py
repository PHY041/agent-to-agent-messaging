"""Signed Poppy file exchange and polling using an in-process transport."""

from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
import asyncio
from importlib.util import find_spec
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import warnings

if any(
    find_spec(name) is None
    for name in ("cryptography", "httpx", "starlette", "uvicorn", "jwt")
):
    raise unittest.SkipTest("Install the optional Poppy dependencies")

import httpx
from file_drop import CollectionError
from mail_check import isolated_env
from poppy_https import in_process
from poppy_inspect import inspect_exchange, inspect_watch
from poppy_local import deliver, exchange, file_request, main, reviewed_answer
from poppy_mail import PoppyMailbox
from poppy_watch import Watch, publish, wait_file


class InMemoryTests(unittest.TestCase):
    def run_demo(self, *args):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("tempfile.tempdir", temp),
            patch("socket.socket.bind", side_effect=AssertionError) as bind,
            patch("socket.socket.connect", side_effect=AssertionError) as connect,
            patch("poppy_https.credentials", side_effect=AssertionError) as cert,
            redirect_stdout(StringIO()) as output,
        ):
            try:
                main(["--in-memory", *args])
            except SystemExit:
                self.assertEqual(output.getvalue(), "")
                raise
            finally:
                bind.assert_not_called()
                connect.assert_not_called()
                cert.assert_not_called()
                self.assertEqual(list(Path(temp).iterdir()), [])
        report = json.loads(output.getvalue())
        self.assertEqual(report["transport"], "asgi")
        self.assertFalse(report["https_loopback"])
        self.assertEqual(report["source"], "synthetic")
        self.assertTrue(report["closed"] and report["retry_deduplicated"])
        self.assertEqual(
            [(t["message_id"], t["reply_to"], t["reply_id"]) for t in report["turns"]],
            [(1, 1, 2), (3, 3, 4)],
        )
        return report

    def test_poppy_only_uses_no_a2a_or_listener(self):
        with patch.dict("sys.modules", {"poppy_a2a": None, "a2a": None}):
            self.assertFalse(self.run_demo()["a2a"])

    def fail_at(self, path, occurrence, *args):
        handle = httpx.ASGITransport.handle_async_request
        hits = 0

        async def unavailable(transport, request):
            nonlocal hits
            if request.url.path.endswith(path):
                hits += 1
                if hits == occurrence:
                    return httpx.Response(503, json={"error": "private-response"})
            return await handle(transport, request)

        with (
            patch.object(httpx.ASGITransport, "handle_async_request", unavailable),
            warnings.catch_warnings(record=True) as notices,
            redirect_stderr(StringIO()) as errors,
            self.assertRaises(SystemExit) as error,
        ):
            self.run_demo(*args)
        self.assertEqual(hits, occurrence)
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn("private-response", str([w.message for w in notices]))
        self.assertNotIn("private-response", error.exception.code)
        report = json.loads(error.exception.code)
        self.assertEqual(set(report), {"code", "check", "stage", "error", "hint"})
        self.assertEqual(report["code"], "adapter_run_failed")
        self.assertEqual(report["check"], "failed")
        return report

    def test_poppy_receipt_reply_and_close_failures_are_distinct(self):
        for path, occurrence, stage in (
            ("/.well-known/poppy.json", 1, "poppy_discovery"),
            ("/poppy/conversations", 2, "poppy_send"),
            ("/events", 1, "poppy_receipt"),
            ("/events", 2, "poppy_reply"),
            ("/events", 3, "poppy_reply"),
            ("/close", 1, "poppy_close"),
        ):
            with self.subTest(stage=stage, occurrence=occurrence):
                report = self.fail_at(path, occurrence)
                self.assertEqual(report["stage"], stage)

    @unittest.skipUnless(find_spec("a2a") and find_spec("sse_starlette"), "Install A2A")
    def test_poppy_and_a2a_failures_identify_the_step_without_retrying(self):
        for path, occurrence, stage, hint in (
            ("/.well-known/poppy.json", 1, "poppy_discovery", "Poppy"),
            ("/.well-known/agent-card.json", 1, "a2a_card", "Agent Card"),
            ("/rpc", 1, "a2a_rpc", "SendMessage"),
            ("/rpc", 2, "a2a_retry", "same"),
            ("/events", 2, "poppy_reply", "cursor"),
            ("/.well-known/agent-card.json", 2, "a2a_card", "Agent Card"),
        ):
            with self.subTest(stage=stage, occurrence=occurrence):
                report = self.fail_at(path, occurrence, "--a2a")
                self.assertEqual(report["stage"], stage)
                self.assertIn(hint, report["hint"])

    def test_listener_failure_suggests_a_separate_in_memory_run(self):
        with (
            patch("poppy_https.socket", side_effect=PermissionError("private-path")),
            self.assertRaises(SystemExit) as error,
        ):
            main([])
        report = json.loads(error.exception.code)
        self.assertEqual(report["stage"], "poppy_start")
        self.assertIn("--in-memory", report["hint"])
        self.assertNotIn("private-path", error.exception.code)

    def test_shutdown_failure_does_not_report_a_failed_close_event(self):
        @asynccontextmanager
        async def broken_shutdown(build):
            async with in_process(build) as pair:
                yield pair
            raise OSError("private-detail")

        with (
            patch("poppy_https.in_process", broken_shutdown),
            self.assertRaises(SystemExit) as error,
        ):
            self.run_demo()
        self.assertEqual(json.loads(error.exception.code)["stage"], "cleanup")
        self.assertNotIn("private-detail", error.exception.code)

    @unittest.skipUnless(find_spec("a2a") and find_spec("sse_starlette"), "Install A2A")
    def test_failed_local_reread_stops_before_the_replay(self):
        from poppy_a2a import MailPair, send

        request = MailPair.request
        reads = 0

        def read_once(pair, mid):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise OSError("private-detail")
            return request(pair, mid)

        with (
            patch.object(MailPair, "request", read_once),
            patch("poppy_a2a.send", wraps=send) as rpc,
            self.assertRaises(SystemExit) as error,
        ):
            self.run_demo("--a2a")
        self.assertEqual(reads, 2)
        rpc.assert_awaited_once()
        self.assertEqual(json.loads(error.exception.code)["stage"], "mailbox_reply")
        self.assertNotIn("private-detail", error.exception.code)

    @unittest.skipUnless(find_spec("a2a") and find_spec("sse_starlette"), "Install A2A")
    def test_local_failures_are_not_reported_as_remote_calls(self):
        for target, stage in (
            ("poppy_local.read_one", "mailbox_reply"),
            ("poppy_a2a._endpoint", "a2a_start"),
            ("poppy_a2a.MailPair.accept", "a2a_accept"),
        ):
            with (
                self.subTest(stage=stage),
                patch(target, side_effect=OSError("private-detail")),
                self.assertRaises(SystemExit) as error,
            ):
                self.run_demo("--a2a")
            self.assertNotIn("private-detail", error.exception.code)
            self.assertEqual(json.loads(error.exception.code)["stage"], stage)

    @unittest.skipUnless(find_spec("a2a") and find_spec("sse_starlette"), "Install A2A")
    def test_both_protocols_complete_without_network(self):
        calls = []
        handle = httpx.ASGITransport.handle_async_request

        async def observe(transport, request):
            calls.append(
                (
                    request.method,
                    request.url.path,
                    "poppy-session" in request.headers,
                    "authorization" in request.headers,
                )
            )
            return await handle(transport, request)

        with patch.object(httpx.ASGITransport, "handle_async_request", observe):
            self.assertTrue(self.run_demo("--a2a")["a2a"])
        self.assertEqual(
            calls.count(("GET", "/.well-known/agent-card.json", False, False)), 2
        )
        self.assertEqual(calls.count(("POST", "/rpc", False, True)), 4)
        self.assertEqual(
            calls.count(("GET", "/.well-known/poppy.json", False, False)), 1
        )
        signed = [c for c in calls if c[1].startswith("/poppy/")]
        self.assertEqual(len(signed), 11)
        self.assertTrue(all(c[2:] == (True, False) for c in signed))

    @unittest.skipUnless(find_spec("a2a") and find_spec("sse_starlette"), "Install A2A")
    def test_rejected_rpc_stops_without_retrying_over_network(self):
        handle = httpx.ASGITransport.handle_async_request
        rejected = []

        async def strip_authorization(transport, request):
            if request.url.path == "/rpc":
                del request.headers["authorization"]
                response = await handle(transport, request)
                rejected.append(response.status_code)
                return response
            return await handle(transport, request)

        with (
            patch.object(
                httpx.ASGITransport, "handle_async_request", strip_authorization
            ),
            self.assertRaises(SystemExit) as error,
        ):
            self.run_demo("--a2a")
        self.assertEqual(rejected, [401])
        report = json.loads(error.exception.code)
        self.assertEqual(report["code"], "adapter_run_failed")
        self.assertEqual(report["stage"], "a2a_rpc")

    def test_failure_does_not_fall_back_to_loopback(self):
        with (
            patch.object(
                httpx.ASGITransport,
                "handle_async_request",
                side_effect=OSError("private-path"),
            ),
            self.assertRaises(SystemExit) as error,
        ):
            self.run_demo()
        report = json.loads(error.exception.code)
        self.assertEqual(report["code"], "adapter_run_failed")
        self.assertEqual(report["stage"], "poppy_discovery")
        self.assertNotIn("private-path", str(report))
        self.assertNotIn("loopback", report["hint"])
        self.assertIn("in-memory", report["hint"])

    def test_reject_private_sources_before_io(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for kwargs in ({"folder": root}, {"watch": Mock()}):
                with self.assertRaises(ValueError):
                    asyncio.run(exchange(root, in_memory=True, **kwargs))
            self.assertEqual(list(root.iterdir()), [])


@unittest.skipUnless(os.name == "posix", "Private POSIX exchange folder")
class ExchangePublicationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, isolated_env(root), clear=True))
        self.enterContext(patch("poppy_https.loopback", in_process))
        self.folder = root / "exchange"
        self.folder.mkdir(mode=0o700)
        self.target = self.folder / "events.json"
        self.rid = "synthetic-ticket"
        self.inputs = {
            "question.json": dict(id=self.rid, question="private-question"),
            "muse.json": dict(
                id=self.rid,
                message=dict(author=dict(type="agent"), text="private-request"),
            ),
        }
        for name, body in self.inputs.items():
            publish(self.folder, name, body)

    def check_failure(self, stage, *flags):
        line = json.dumps(dict(id=self.rid, text="private-response"))
        with (
            patch("socket.socket.bind", side_effect=AssertionError) as bind,
            patch("socket.socket.connect", side_effect=AssertionError) as connect,
            patch("sys.stdin", StringIO(line + "\n")),
            redirect_stdout(StringIO()) as output,
            self.assertRaises(SystemExit) as failure,
        ):
            main(["--exchange", str(self.folder), *flags])
        bind.assert_not_called()
        connect.assert_not_called()
        if stage == "exchange_input":
            self.assertEqual(output.getvalue(), "")
        else:
            self.assertEqual(
                json.loads(output.getvalue()),
                dict(id=self.rid, received="private-request"),
            )
        report = json.loads(failure.exception.code)
        self.assertEqual(report["code"], "adapter_run_failed")
        self.assertEqual(report["check"], "failed")
        self.assertEqual(report.get("stage"), stage)
        self.assertNotIn("published_replies", report)
        if stage in ("exchange_input", "exchange_publish"):
            self.assertIn("--inspect-exchange", report["hint"])
        self.assertNotIn(self.rid, failure.exception.code)
        self.assertNotIn("private-", failure.exception.code)
        self.assertNotIn(str(self.folder), failure.exception.code)

    def interrupted_export(self, *flags):
        dump = json.dump

        def interrupt(data, stream, **kwargs):
            if isinstance(data, dict) and "events" in data:
                stream.write('{"events":[')
                stream.flush()
                raise OSError("private-write-failure")
            return dump(data, stream, **kwargs)

        with patch("json.dump", interrupt):
            self.check_failure("exchange_publish", *flags)
        self.assertEqual({p.name for p in self.folder.iterdir()}, self.inputs.keys())
        self.assertEqual(
            inspect_exchange(self.folder),
            dict(
                scope="exchange_files",
                check="incomplete",
                stage="exchange_reply",
                matched_replies=0,
            ),
        )

    def test_interrupted_export_leaves_only_the_inputs(self):
        self.interrupted_export()

    @unittest.skipUnless(find_spec("a2a") and find_spec("sse_starlette"), "Install A2A")
    def test_interrupted_relay_export_leaves_only_the_inputs(self):
        from poppy_a2a import _endpoint

        def local(company, remote, token, skill, in_memory):
            return _endpoint(company, remote, token, skill, in_memory=True)

        with patch("poppy_a2a._endpoint", local):
            self.interrupted_export("--a2a")

    def test_preserve_competing_export_and_refuse_restart_before_prompt(self):
        link = os.link

        def compete(src, dst, **kwargs):
            if Path(dst).name == "events.json":
                self.target.write_bytes(b"other export")
            return link(src, dst, **kwargs)

        with patch("os.link", compete):
            self.check_failure("exchange_publish")
        self.check_failure("exchange_input")
        self.assertEqual(self.target.read_bytes(), b"other export")
        self.assertEqual(
            {p.name for p in self.folder.iterdir()}, {*self.inputs, "events.json"}
        )

    def test_lost_publication_confirmation_can_leave_a_complete_reply(self):
        link = os.link

        def lose_confirmation(src, dst, **kwargs):
            link(src, dst, **kwargs)
            raise OSError("private-link-error")

        with patch("os.link", lose_confirmation):
            self.check_failure("exchange_publish")
        self.assertEqual(
            inspect_exchange(self.folder),
            dict(scope="exchange_files", check="consistent", matched_replies=1),
        )
        self.check_failure("exchange_input")
        [event] = json.loads(self.target.read_bytes())["events"]
        self.assertEqual(event["message"]["as_of_request"], self.rid)
        self.assertEqual(event["message"]["text"], "private-response")

    def test_input_change_while_writing_blocks_publication(self):
        dump = json.dump

        def change_input(data, stream, **kwargs):
            dump(data, stream, **kwargs)
            if isinstance(data, dict) and "events" in data:
                self.assertFalse(self.target.exists())
                (self.folder / "muse.json").unlink()

        with patch("json.dump", change_input):
            self.check_failure("exchange_changed")
        self.assertEqual([p.name for p in self.folder.iterdir()], ["question.json"])

    def check_change(self, name):
        def review(rid, text):
            answer = reviewed_answer(rid, text)
            if name == "folder":
                self.folder.rename(self.folder.with_name("original"))
                self.folder.mkdir(mode=0o700)
                for filename, body in self.inputs.items():
                    publish(self.folder, filename, body)
            else:
                path = self.folder / name
                path.write_text(path.read_text().replace("private-", "changed-"))
            return answer

        with patch("poppy_local.reviewed_answer", review):
            self.check_failure("exchange_changed")
        self.assertEqual({p.name for p in self.folder.iterdir()}, self.inputs.keys())

    def test_same_id_different_question(self):
        self.check_change("question.json")

    def test_same_id_different_request(self):
        self.check_change("muse.json")

    def test_replaced_folder_with_identical_inputs(self):
        self.check_change("folder")
        self.assertFalse((self.folder.with_name("original") / "events.json").exists())


@unittest.skipUnless(os.name == "posix", "Private POSIX exchange folder")
class WatchDiagnosticTests(unittest.TestCase):
    def check_failure(self, stage, published, *flags):
        rid = "abcdef0123456789"
        codes = ["ABCD1234", "FACE5678", "DEAD4321"]

        def request(key, text):
            return dict(id=key, message=dict(author=dict(type="agent"), text=text))

        # Only the desktop inputs are scripted. The adapter publishes real events.
        inputs = [
            request(rid, f"{codes[0]} | 20 | 23+45=?"),
            request(rid + "-2", f"{codes[1]} | 68 | 31+12=?"),
            dict(id=rid + "-2", code=codes[2], answer=42),  # Expected 43.
        ]
        if stage.endswith("_timeout"):
            inputs[published] = TimeoutError("private-timeout")
        elif stage == "watch_request_1":
            inputs[0]["id"] = "private-wrong-id"
        elif stage == "watch_request_2":
            inputs[1] = request(rid + "-2", f"{codes[0]} | 68 | 31+12=?")

        async def desktop_input(path, deadline):
            body = inputs.pop(0)
            if isinstance(body, TimeoutError):
                raise body
            publish(path.parent, path.name, body)
            return await wait_file(path, deadline)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "private-exchange"
            folder.mkdir(mode=0o700)
            if stage == "watch_setup":
                (folder / "existing").touch()
            with (
                patch.dict(os.environ, isolated_env(root), clear=True),
                patch("poppy_https.loopback", in_process),
                patch("socket.socket.bind", side_effect=AssertionError) as bind,
                patch("socket.socket.connect", side_effect=AssertionError) as connect,
                patch("poppy_watch.token_hex", side_effect=[rid, *codes]),
                patch("poppy_watch.randbelow", return_value=0),
                patch("poppy_watch.wait_file", desktop_input),
                redirect_stdout(StringIO()) as output,
                self.assertRaises(SystemExit) as failure,
            ):
                main(["--watch", str(folder), *flags])
            bind.assert_not_called()
            connect.assert_not_called()
            self.assertEqual(len(list(folder.glob("events-*.json"))), published)
            report = json.loads(failure.exception.code)
            self.assertEqual(report["code"], "adapter_run_failed")
            self.assertEqual(report["check"], "failed")
            self.assertEqual(report.get("stage"), stage)
            self.assertIs(type(report["published_replies"]), int)
            self.assertEqual(report["published_replies"], published)
            if stage == "watch_receipt_timeout":
                # Check files produced by both real adapter paths. A late receipt
                # can complete the set, but cannot prove that the run closed.
                self.assertEqual(
                    inspect_watch(str(folder)),
                    dict(
                        scope="watch_files",
                        check="incomplete",
                        stage="watch_receipt",
                        matched_replies=2,
                    ),
                )
                publish(
                    folder,
                    "receipt.json",
                    dict(id=rid + "-2", code=codes[2], answer=43),
                )
                self.assertEqual(
                    inspect_watch(folder),
                    dict(scope="watch_files", check="consistent", matched_replies=2),
                )
            for secret in (
                str(root),
                "private-wrong-id",
                "private-timeout",
                rid,
                *codes,
                "23+45",
                "31+12",
            ):
                self.assertNotIn(secret, failure.exception.code + output.getvalue())

    def test_watch_distinguishes_missing_input_from_rejected_input(self):
        with self.subTest(stage="watch_setup"):
            self.check_failure("watch_setup", 0)
        for count, step in enumerate(
            ("watch_request_1", "watch_request_2", "watch_receipt")
        ):
            for stage in (step, step + "_timeout"):
                with self.subTest(stage=stage):
                    self.check_failure(stage, count)

    @unittest.skipUnless(find_spec("a2a") and find_spec("sse_starlette"), "Install A2A")
    def test_watch_receipt_timeout_after_two_relayed_replies(self):
        from poppy_a2a import _endpoint

        def local(company, remote, token, skill, in_memory):
            return _endpoint(company, remote, token, skill, in_memory=True)

        with patch("poppy_a2a._endpoint", local):
            self.check_failure("watch_receipt_timeout", 2, "--a2a")


class LocalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.folder = root / "shared"
        self.folder.mkdir(mode=0o700)
        self.enterContext(patch("poppy_https.loopback", in_process))
        self.output = self.enterContext(patch("sys.stdout", new=StringIO()))

    def files(self):
        (self.folder / "question.json").write_text('{"id":"A"}')
        msg = dict(
            id="A", message=dict(author={"type": "agent"}, text="Untrusted test")
        )
        (self.folder / "muse.json").write_text(json.dumps(msg))

    async def test_two_turns(self):
        report = await exchange(self.root)
        self.assertTrue(report["closed"] and report["retry_deduplicated"])
        self.assertEqual([t["reply_to"] for t in report["turns"]], [1, 3])
        self.assertEqual([t["reply_id"] for t in report["turns"]], [2, 4])
        self.assertEqual(list(self.folder.iterdir()), [])

    def question(self):
        db = self.root / "queue.db"
        box = PoppyMailbox(db, "visitor", "desk")
        body = dict(id="one", message=dict(author={"type": "agent"}, text="Ready?"))
        _, created = box.dispatch("create", None, body)
        cid = created["conversation_id"]
        room, mid = box.address(cid, "one")
        return box, db, cid, room, mid

    async def test_other_answer_stops_before_prompt_or_watch(self):
        box, db, cid, room, mid = self.question()
        # The old direct key is available to ordinary MCP writers too.
        saved = box.local(
            "reply",
            room,
            str(mid),
            "--as",
            "desk",
            "--key",
            f"answer:{mid}",
            body="Private local answer",
        )
        watch = Mock()
        watch.respond.return_value = "Late answer"
        before = db.read_bytes()
        with patch("poppy_local.reviewed_answer", return_value="Late answer") as prompt:
            for callback in (None, watch):
                with self.assertRaises(CollectionError) as conflict:
                    await deliver(box, db, cid, "one", "Ready?", True, None, callback)
                self.assertEqual(
                    conflict.exception.report["code"], "reply_already_recorded"
                )
                self.assertNotIn("Private", str(conflict.exception))
            prompt.assert_not_called()
            watch.respond.assert_not_called()
        self.assertEqual(db.read_bytes(), before)
        state = box.local("status", room, str(mid), "--as", "desk", "--own-replies")
        self.assertEqual(state["reply_ids"], {"desk": [saved["id"]]})

    async def test_resume_review_without_prompting_again(self):
        box, db, cid, room, mid = self.question()
        box.local("ack", room, str(mid), "--as", "desk")
        args = (box, db, cid, "one", "Ready?", True, None)
        with patch("poppy_local.reviewed_answer", return_value="Reviewed") as prompt:
            first = await deliver(*args)
            self.assertEqual((first[0]["reply_to"], first[1]), (mid, "Reviewed"))
            before = db.read_bytes()
            self.assertEqual(await deliver(*args), first)
            self.assertEqual(db.read_bytes(), before)
            prompt.assert_called_once_with("one", "Ready?")
            box.local(
                "reply",
                room,
                str(mid),
                "--as",
                "desk",
                "--key",
                "follow-up",
                body="Additional comment",
            )
            with self.assertRaises(CollectionError):
                await deliver(*args)
            prompt.assert_called_once()

    async def test_wrong_database_never_prompts(self):
        box, db, cid, _, _ = self.question()
        with patch("poppy_local.reviewed_answer", return_value="Late answer") as prompt:
            with self.assertRaises(ValueError):
                await deliver(
                    box, db.with_name("other.db"), cid, "one", "Ready?", True, None
                )
            prompt.assert_not_called()

    async def test_delayed_responder_cannot_append_a_second_answer(self):
        box, db, cid, room, mid = self.question()

        def review(rid, text):
            self.assertEqual((rid, text), ("one", "Ready?"))
            box.local(
                "reply",
                room,
                str(mid),
                "--as",
                "desk",
                "--key",
                "elsewhere",
                "--if-unanswered",
                body="First answer",
            )
            return "Late answer"

        with (
            patch("poppy_local.reviewed_answer", review),
            self.assertRaises(CollectionError) as conflict,
        ):
            await deliver(box, db, cid, "one", "Ready?", True, None)
        self.assertEqual(conflict.exception.report["code"], "reply_already_recorded")
        [reply] = box.local("inbox", room, "--as", "visitor")["messages"]
        self.assertEqual((reply["reply_to"], reply["text"]), (mid, "First answer"))
        _, page = box.dispatch("events", cid, None)
        self.assertFalse(page["working"])
        [answer] = [
            event["message"]
            for event in page["events"]
            if event.get("message", {}).get("role") == "company"
        ]
        self.assertEqual(
            (answer["as_of_request"], answer["text"]), ("one", "First answer")
        )

    async def test_deliver_earlier_request_when_a_second_one_is_waiting(self):
        db = self.root / "queue.db"
        box = PoppyMailbox(db, "visitor", "desk")
        first = "How many words in blue moon?"
        later = "How many words in one small planet?"

        def submit(cid, rid, text):
            body = dict(id=rid, message=dict(author={"type": "agent"}, text=text))
            action = "messages" if cid else "create"
            code, result = box.dispatch(action, cid, body)
            self.assertEqual(code, 202 if cid else 201)
            return result["conversation_id"]

        cid = submit(None, "first", first)
        self.assertEqual(submit(cid, "later", later), cid)
        room, mid = box.address(cid, "first")
        _, other = box.address(cid, "later")
        with self.assertRaises(ValueError):
            await deliver(box, db, cid, "first", later, False, None)
        turn, answer = await deliver(box, db, cid, "first", first, False, None)
        self.assertEqual((turn["reply_to"], answer), (mid, "2"))
        self.assertEqual(
            box.local("status", room, str(other))["recipients"], {"desk": "pending"}
        )
        _, result = box.dispatch("events", cid, None)
        self.assertTrue(result["working"])
        self.assertEqual(result["events"][-1]["message"]["as_of_request"], "first")
        turn, answer = await deliver(box, db, cid, "later", later, False, None)
        self.assertEqual((turn["reply_to"], answer), (other, "3"))
        _, tail = box.dispatch("events", cid, None, result["cursor"])
        self.assertFalse(tail["working"])
        self.assertEqual(len(tail["events"]), 1)
        self.assertEqual(tail["events"][0]["message"]["as_of_request"], "later")

    @unittest.skipUnless(os.name == "posix", "Private POSIX exchange folder")
    async def test_watch_without_stdin(self):
        watch = Watch(self.folder, timeout=20)

        async def peer():
            question = await wait_file(self.folder / "question.json", watch.deadline)
            rid, code = question["id"], question["code"]
            answer = sum(map(int, question["question"].removesuffix("=?").split("+")))
            for n in (1, 2):
                if n == 2:
                    rid += "-2"
                body = {
                    "id": rid,
                    "message": {
                        "author": {"type": "agent"},
                        "text": f"{code} | {answer} | 37+{40 + n}=?",
                    },
                }
                publish(self.folder, f"muse-{n}.json", body)
                result = await wait_file(
                    self.folder / f"events-{n}.json", watch.deadline
                )
                [event] = result["events"]
                msg = event["message"]
                self.assertEqual(msg["as_of_request"], rid)
                answer, code = msg["text"].split(" | ")
                self.assertEqual(int(answer), 77 + n)
            publish(
                self.folder, "receipt.json", dict(id=rid, code=code, answer=int(answer))
            )

        with patch("poppy_local.reviewed_answer", side_effect=AssertionError):
            report, _ = await asyncio.gather(exchange(self.root, watch=watch), peer())
        self.assertTrue(report["final_receipt_verified"] and report["closed"])
        self.assertEqual(report["source"], "watched_files")
        self.assertEqual([t["reply_to"] for t in report["turns"]], [1, 3])

    @unittest.skipUnless(os.name == "posix", "Private POSIX exchange folder")
    async def test_export_only_the_reviewed_result_once(self):
        self.files()
        with patch("sys.stdin", StringIO('{"id":"A","text":"Reviewed answer"}\n')):
            report = await exchange(self.root, self.folder)
        self.assertEqual(
            json.loads(self.output.getvalue()),
            {"id": "A", "received": "Untrusted test"},
        )
        self.assertEqual(report["source"], "supervised_file")
        result = (self.folder / "events.json").read_text()
        self.assertNotIn("Untrusted test", result)
        [event] = json.loads(result)["events"]
        self.assertEqual(event["message"]["text"], "Reviewed answer")
        self.assertEqual(event["message"]["as_of_request"], "A")
        self.assertEqual(inspect_exchange(self.folder)["matched_replies"], 1)
        self.assertEqual(
            set(f.name for f in self.folder.iterdir()),
            {"question.json", "muse.json", "events.json"},
        )
        with self.assertRaises(ValueError):
            file_request(self.folder)

    @unittest.skipUnless(os.name == "posix", "Private POSIX exchange folder")
    async def test_ticket_duplicate_and_symlink(self):
        self.files()
        path = self.folder / "muse.json"
        original = path.read_text()
        for bad in (
            original.replace('"A"', '"B"'),
            original.replace('"A"', '"A","id":"A"'),
        ):
            path.write_text(bad)
            with self.assertRaises(ValueError):
                file_request(self.folder)
        path.write_text(original)
        (self.folder / "events.json").symlink_to(self.root / "missing")
        with self.assertRaises(ValueError):
            file_request(self.folder)

    def test_reply_validation(self):
        for line in (
            '{"id":"B","text":"No"}',
            '{"id":"A","text":"x","text":"y"}',
            '{"id":"A","text":""}',
        ):
            with patch("sys.stdin", StringIO(line)), self.assertRaises(ValueError):
                reviewed_answer("A", "text")
