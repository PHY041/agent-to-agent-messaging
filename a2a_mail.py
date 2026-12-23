"""Map a single paired A2A text peer onto the existing local mailbox contract."""

from functools import partial
from uuid import UUID, uuid5

from a2a.types import Message, Part, Role

from a2a_wire import direct_text, from_response, to_request
from file_drop import mailbox
from link import check_address, require


def reply_id(request_id):
    # A convention of this pair, not an A2A requirement. A context can have
    # multiple outstanding questions and cannot by itself identify the parent.
    return str(uuid5(UUID(request_id), "reply"))


class MailPair:
    """One fixed peer per authenticated route. Network data never selects a role."""

    def __init__(self, db, room, role, peer, scope, *, incoming_context):
        require(role != peer and peer in check_address(db, room, role), "Invalid peer")
        self.local = partial(mailbox, db)
        self.room, self.role, self.peer = room, role, peer
        self.scope = UUID(str(scope))
        self.incoming_context = UUID(str(incoming_context))
        require(self.scope.int and self.incoming_context.int, "Invalid pairing")

    def _post(self, source, target, key, body):
        return self.local(
            "send", self.room, "--from", source, "--to", target, "--key", key, body=body
        )

    def _reply(self, parent, source, key, body):
        return self.local(
            "reply", self.room, str(parent), "--as", source, "--key", key, body=body
        )

    def _inbox(self, role, after):
        return self.local("inbox", self.room, "--as", role, "--after", str(after))[
            "messages"
        ]

    def prepare(self, key, text):
        """Commit before dispatch. Reusing the local key recreates the same wire ID."""
        require(
            isinstance(text, str)
            and text.strip()
            and len(text) <= 2000
            and text.isprintable(),
            "Expected a single printable line",
        )
        require(isinstance(key, str) and key, "Missing local request key")
        mid = self._post(self.role, self.peer, "a2a:send:" + key, text)["id"]
        return mid, self.request(mid)

    def request(self, mid):
        items = self._inbox(self.peer, mid - 1)
        require(
            items
            and items[0]["id"] == mid
            and items[0]["source"] == self.role
            and items[0]["reply_to"] is None
            and items[0]["to"] == [self.peer],
            "Expected an original outbound question",
        )
        return to_request(items[0], peer=self.peer, scope=self.scope)

    def accept(self, mid, answer):
        """Only write a direct reply that matches the original local request."""
        request = self.request(mid).message
        direct_text(answer, Role.ROLE_AGENT)
        require(answer.message_id == reply_id(request.message_id), "Wrong parent ID")
        data = from_response(answer, context_id=request.context_id)
        return self._reply(
            mid, self.peer, "a2a:received:" + answer.message_id, data["reply"]
        )

    def receive(self, message, skill):
        """Persist an inbound request and return its stored answer on replay.

        Use only pure skills. A local transaction cannot deduplicate external effects.
        """
        text = direct_text(message, Role.ROLE_USER)
        for value in (message.context_id, message.message_id):
            require(str(UUID(value)) == value, "Expected a canonical UUID")
        require(
            str(self.incoming_context) == message.context_id, "Unexpected peer context"
        )
        item = self._post(self.peer, self.role, "a2a:in:" + message.message_id, text)
        mid = item["id"]
        # Use the recipient's actual inbox, including when recovering a pending request.
        original = self._inbox(self.role, mid - 1)[0]
        require(
            original["id"] == mid and original["source"] == self.peer, "Inbox mismatch"
        )
        saved = []
        if item["duplicate"]:
            saved = [r for r in self._inbox(self.peer, mid) if r["reply_to"] == mid]
        require(len(saved) <= 1, "Ambiguous stored answer")
        if saved:
            require(saved[0]["source"] == self.role, "Unexpected reply author")
            answer = saved[0]["text"]
        else:
            answer = skill(original["text"])
            require(
                isinstance(answer, str)
                and answer.isprintable()
                and answer.strip()
                and len(answer) <= 2000,
                "Invalid skill output",
            )
            self._reply(mid, self.role, "a2a:answer:" + message.message_id, answer)
        return Message(
            role=Role.ROLE_AGENT,
            context_id=message.context_id,
            message_id=reply_id(message.message_id),
            parts=[Part(text=answer)],
        )
