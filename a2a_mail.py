"""Map a single paired A2A text peer onto the existing local mailbox contract."""

from argparse import Namespace
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
import os
import re
import sqlite3
import sys
from threading import Event, Lock, get_ident
from time import monotonic, sleep
from uuid import UUID, uuid5

from a2a.types import Message, Part, Role

from a2a_wire import direct_text, from_response, to_request
from file_drop import CollectionError, mailbox, read_one, valid_lookup
from link import (
    CliError,
    LOOKUP_NOT_FOUND,
    MAX_ID,
    check_address,
    handle,
    mailbox_transaction,
    read_snapshot,
    require,
)


_WORKER_LOCKS = sys.platform in ("darwin", "linux")
if _WORKER_LOCKS:
    import fcntl


def _claim(folder, fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(fd)
        # A previous owner may have removed this directory after we opened
        # it. A lock on the old inode cannot exclude a newly arriving worker.
        if not os.path.samestat(info, folder.lstat()):
            return False
    except (BlockingIOError, FileNotFoundError):
        return False
    if info.st_uid != os.geteuid() or info.st_mode & 0o077 or os.listdir(fd):
        raise RuntimeError("Expected an empty private A2A lock directory")
    return True


@contextmanager
def _worker_turn(db, room, peer, message_id, *, timeout=4):
    """Serialize one inbound mailbox key without holding a SQLite transaction."""
    if not _WORKER_LOCKS:
        yield
        return
    key = uuid5(UUID(message_id), f"{db.stat().st_ino}:{room}:{peer}")
    folder = db.parent / f".a2a-{key.hex}.lock"
    deadline = monotonic() + timeout
    while True:
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            pass  # The OS releases the lock even if a worker exits abruptly.
        try:
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            pass
        else:
            with ExitStack() as turn:
                turn.callback(os.close, fd)
                if _claim(folder, fd):
                    turn.callback(folder.rmdir)
                    yield
                    return
        if monotonic() >= deadline:
            raise TimeoutError("A2A request still active. Retry the same request.")
        sleep(0.02)


def reply_id(request_id):
    # A convention of this pair, not an A2A requirement. A context can have
    # multiple outstanding questions and cannot by itself identify the parent.
    return str(uuid5(UUID(request_id), "reply"))


def _send_key(key):
    require(isinstance(key, str) and key, "Missing local request key")
    token = "a2a:send:" + key
    # The CLI validates the full token on send. A snapshot bypasses its parser.
    require(re.fullmatch(r"[\w.:-]{1,128}", token), "Invalid local request key")
    return token


def received_key(answer_id):
    """Local key for a verified reply from the paired peer."""
    return "a2a:received:" + answer_id


def _answer_text(answer, message_id, context_id):
    direct_text(answer, Role.ROLE_AGENT)
    require(answer.message_id == reply_id(message_id), "Wrong parent ID")
    return from_response(answer, context_id=context_id)["reply"]


class _InFlight:
    """One active request. Share only committed text, never a mutable SDK message."""

    def __init__(self, text):
        self.text = text
        self.owner = get_ident()
        self.done = Event()
        self.answer = None
        self.failure = RuntimeError

    def wait(self, text):
        require(text == self.text, "Conflicting A2A request text")
        require(self.owner != get_ident(), "Recursive A2A request")
        self.done.wait()
        if self.answer is None:
            # Do not propagate the worker's exception, traceback or private data.
            raise self.failure("The concurrent A2A request failed")
        return self.answer


class AnswerWriteNotStarted(ValueError):
    """The receiver's guarded reply could not begin its write transaction."""


class SkillOutcomeUnknown(RuntimeError):
    """The question exists but the mailbox cannot confirm the skill's outcome."""


class MailPair:
    """One fixed peer per authenticated route. Network data never selects a role."""

    def __init__(
        self,
        db,
        room,
        role,
        peer,
        scope,
        *,
        incoming_context,
        write_guard=nullcontext,
        retry_unanswered=True,
    ):
        require(type(retry_unanswered) is bool, "Expected a boolean retry_unanswered")
        db = db.absolute()
        require(role != peer and peer in check_address(db, room, role), "Invalid peer")
        self._db = db
        self.local = partial(mailbox, db)
        self._write_guard = write_guard
        self._retry_unanswered = retry_unanswered
        self.room, self.role, self.peer = room, role, peer
        self.scope = UUID(str(scope))
        self.incoming_context = UUID(str(incoming_context))
        require(self.scope.int and self.incoming_context.int, "Invalid pairing")
        self._lock = Lock()
        self._inflight: dict[str, _InFlight] = {}

    def _write(self, *args, **kwargs):
        # An enclosing conversation can close while the skill is running.
        with self._write_guard():
            return self.local(*args, **kwargs)

    def _post(self, source, target, key, body):
        return self._write(
            "send", self.room, "--from", source, "--to", target, "--key", key, body=body
        )

    def _reply(self, parent, source, key, body):
        # Either mailbox can be answered through a different adapter while
        # the skill or peer runs. Guard the first answer in the write itself.
        return self._write(
            "reply",
            self.room,
            str(parent),
            "--as",
            source,
            "--key",
            key,
            "--if-unanswered",
            body=body,
        )

    def prepare(self, key, text):
        """Commit before dispatch. Reusing the local key recreates the same wire ID."""
        require(
            isinstance(text, str)
            and text.strip()
            and len(text) <= 2000
            and text.isprintable(),
            "Expected a single printable line",
        )
        mid = self._post(self.role, self.peer, _send_key(key), text)["id"]
        return mid, self.request(mid)

    def request_by_key(self, key):
        """Recover a prepared request with the original key, without posting it."""
        token = _send_key(key)
        with read_snapshot(self._db) as db:
            mid = self._question_id(db, self.role, self.peer, token)
            original = self._inbox_note(db, mid, self.role, self.peer, None)
        return mid, to_request(original, peer=self.peer, scope=self.scope)

    def request(self, mid):
        original = read_one(self.local, self.room, self.peer, mid)
        require(
            original["source"] == self.role
            and original["reply_to"] is None
            and original["to"] == [self.peer],
            "Expected an original outbound question",
        )
        return to_request(original, peer=self.peer, scope=self.scope)

    def accept(self, mid, answer):
        """Only write a direct reply that matches the original local request."""
        request = self.request(mid).message
        text = _answer_text(answer, request.message_id, request.context_id)
        return self._reply(mid, self.peer, received_key(answer.message_id), text)

    def _inbox_text(self, db, mid, source, recipient, parent):
        return self._inbox_note(db, mid, source, recipient, parent)["text"]

    def _inbox_note(self, db, mid, source, recipient, parent):
        # An absent selector would turn a targeted read into an inbox scan.
        require(type(mid) is int and 1 <= mid <= MAX_ID, "Invalid message ID")
        args = Namespace(
            action="inbox", room=self.room, role=recipient, only=mid, after=None
        )
        page = handle(db, args)
        [note] = page["messages"]
        require(
            page["room"] == self.room
            and note["id"] == mid
            and note["source"] == source
            and note["to"] == [recipient]
            and note["reply_to"] == parent,
            "Inbox mismatch",
        )
        return note

    def _replay_id(self, db, mid, request_key, answer_key) -> int | None:
        """Require the adapter receipt and the question's direct replies to agree."""

        def lookup(role, key, details=False):
            args = Namespace(
                action="lookup", room=self.room, role=role, key=key, details=details
            )
            return handle(db, args)

        try:
            receipt = lookup(self.role, answer_key)
        except CliError as exc:
            if exc.report != LOOKUP_NOT_FOUND:
                raise
            receipt = None
        else:
            require(
                valid_lookup(receipt, [self.peer], details=False)
                and receipt["reply_to"] == mid,
                "Stored A2A receipt does not match the request",
            )

        # A local reply can have the right parent and roles but a different key.
        # Never fetch its text or treat an uncertain lookup as a reason to run a skill.
        state = lookup(self.peer, request_key, details=True)
        require(
            valid_lookup(state, [self.role], details=True)
            and state["id"] == mid
            and state["reply_to"] is None,
            "Invalid A2A question status",
        )
        if receipt is None:
            require(
                not state["reply_ids"][self.role]
                and state["recipients"][self.role] in ("pending", "acknowledged"),
                "Cannot verify a stored A2A answer",
            )
            return None
        require(
            state["reply_ids"] == {self.role: [receipt["id"]]}
            and state["recipients"] == {self.role: "answered"},
            "Expected one matching A2A answer",
        )
        return receipt["id"]

    def _check_incoming_ids(self, message_id, context_id):
        for value in (context_id, message_id):
            require(
                isinstance(value, str)
                and len(value) == 36
                and str(UUID(value)) == value,
                "Expected a canonical UUID",
            )
        require(str(self.incoming_context) == context_id, "Unexpected peer context")

    def _question(self, message):
        text = direct_text(message, Role.ROLE_USER)
        context_id, message_id = message.context_id, message.message_id
        self._check_incoming_ids(message_id, context_id)
        return context_id, message_id, text

    def incoming_message(self, message_id, *, context_id):
        """Rebuild one inbound text message from a trusted pair and job record.

        The mailbox stores the request ID and text. The caller must retain
        the original context separately and reopen the same pairing.
        """
        self._check_incoming_ids(message_id, context_id)
        with read_snapshot(self._db) as db:
            mid = self._question_id(db, self.peer, self.role, "a2a:in:" + message_id)
            text = self._inbox_text(db, mid, self.peer, self.role, None)
        require(isinstance(text, str), "Invalid stored question")
        message = Message(
            role=Role.ROLE_USER,
            context_id=context_id,
            message_id=message_id,
            parts=[Part(text=text)],
        )
        direct_text(message, Role.ROLE_USER)
        return message

    def receive(self, message, skill):
        """Persist an inbound request and return its stored answer on replay.

        By default, a retry can repeat a pure skill. Set retry_unanswered=False
        on every receiver to stop on a saved question without a verified answer.
        A local transaction cannot deduplicate external effects.
        """
        context_id, message_id, text = self._question(message)
        answer = self._receive_once(message_id, text, skill)
        return Message(
            role=Role.ROLE_AGENT,
            context_id=context_id,
            message_id=reply_id(message_id),
            parts=[Part(text=answer)],
        )

    def _receive_once(self, message_id, text, skill):
        # Each pair has one room, sender and accepted context. Never hold the
        # registry lock during mailbox I/O, a skill call or a wait.
        with self._lock:
            pending = self._inflight.get(message_id)
            first = pending is None
            if first:
                pending = _InFlight(text)
                self._inflight[message_id] = pending
        if not first:
            return pending.wait(text)
        try:
            # A separate worker must repeat the durable checks after acquiring
            # its turn, even if this process has never seen the request before.
            with _worker_turn(self._db, self.room, self.peer, message_id):
                answer = self._resolve(message_id, text, skill)
            pending.answer = answer
            return pending.answer
        except SkillOutcomeUnknown:
            pending.failure = SkillOutcomeUnknown
            raise
        except ValueError:
            pending.failure = ValueError
            raise
        finally:
            with self._lock:
                del self._inflight[message_id]
                pending.done.set()

    def stored_answer(self, message):
        """Require an existing inbound question. Never create one on a miss."""
        _, message_id, text = self._question(message)
        with read_snapshot(self._db) as db:
            _, saved = self._stored_request(db, message_id, text)
            return saved

    def _question_id(self, db, source, recipient, key):
        receipt = handle(
            db,
            Namespace(
                action="lookup", room=self.room, role=source, key=key, details=False
            ),
        )
        require(
            valid_lookup(receipt, [recipient], details=False)
            and receipt["reply_to"] is None,
            "Invalid A2A request receipt",
        )
        return receipt["id"]

    def _stored_request(self, db, message_id, text):
        key = "a2a:in:" + message_id
        mid = self._question_id(db, self.peer, self.role, key)
        return mid, self._checked_answer(db, mid, text, key, "a2a:answer:" + message_id)

    def record_verified_answer(self, message, answer):
        """Record an independently confirmed result without invoking a skill.

        Local recovery only. The caller verifies the business outcome. The
        mailbox verifies the pair, question, reply identity and stored state.
        """
        require(not self._retry_unanswered, "Set retry_unanswered=False for recovery")
        context_id, message_id, text = self._question(message)
        args = Namespace(
            db=self._db,
            action="reply",
            room=self.room,
            role=self.role,
            key="a2a:answer:" + message_id,
            text=_answer_text(answer, message_id, context_id),
            if_unanswered=True,
        )
        # Never create a question to repair a missing result. Resolve its local
        # ID and check competing replies in the same transaction as the write.
        with (
            _worker_turn(self._db, self.room, self.peer, message_id, timeout=0),
            self._write_guard(),
            mailbox_transaction(args) as db,
        ):
            with self._lock:
                if message_id in self._inflight:
                    raise TimeoutError("A2A request still active")
            args.id, saved = self._stored_request(db, message_id, text)
            require(saved is None or saved == args.text, "Conflicting saved answer")
            return handle(db, args)

    def _checked_answer(self, db, mid, text, request_key, answer_key):
        original = self._inbox_text(db, mid, self.peer, self.role, None)
        require(original == text, "Stored question does not match the request")
        rid = self._replay_id(db, mid, request_key, answer_key)
        if rid is not None:
            return self._inbox_text(db, rid, self.role, self.peer, mid)
        return None

    def _resolve(self, message_id, text, skill):
        request_key = "a2a:in:" + message_id
        answer_key = "a2a:answer:" + message_id
        item = self._post(self.peer, self.role, request_key, text)
        require(type(item.get("duplicate")) is bool, "Invalid send receipt")
        mid = item["id"]
        # Use the same mailbox handlers as the CLI. Verify both receipts and
        # the addressed envelopes in one snapshot, with no cross-request cache.
        try:
            with read_snapshot(self._db) as db:
                # Even a new question can be answered between _post and this read.
                saved = self._checked_answer(db, mid, text, request_key, answer_key)
                if saved is not None:
                    return saved
        except (OSError, sqlite3.Error, OverflowError):
            raise RuntimeError("Mailbox snapshot unavailable") from None

        # A worker may have finished its work and exited before saving the
        # reply. Only the first insert proves this request is new.
        if item["duplicate"] and not self._retry_unanswered:
            raise SkillOutcomeUnknown(
                "Saved question has no verified reply. Check the previous attempt."
            )

        # A slow skill must never keep a SQLite read transaction open.
        answer = skill(text)
        require(
            isinstance(answer, str)
            and answer.isprintable()
            and answer.strip()
            and len(answer) <= 2000,
            "Invalid skill output",
        )
        try:
            self._reply(mid, self.role, answer_key, answer)
        except CollectionError as exc:
            if exc.report["code"] == "reply_not_started":
                raise AnswerWriteNotStarted(str(exc)) from None
            raise
        return answer
