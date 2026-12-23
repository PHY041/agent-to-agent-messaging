"""Optional A2A v1 text conversion. No transport, persistence or execution.

Pass a private, stable UUID per local room and database as scope. Use only
with peers that accept client-generated context IDs. Scope is never sent.
"""

from uuid import UUID, uuid5

from a2a.types import (
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    SendMessageResponse,
    Task,
    TaskState,
)
from google.protobuf.json_format import MessageToDict


def peer_context(scope: UUID | str, peer: str) -> UUID:
    """Stable context shared with a paired recipient. Keep the scope private."""
    namespace = UUID(str(scope))
    if not namespace.int:
        raise ValueError("Use a unique private UUID for this room")
    return uuid5(namespace, "peer:" + peer)


def direct_text(message: Message, role: Role) -> str:
    """Validate the paired loopback profile, a subset of A2A messages."""
    if not (
        isinstance(message, Message)
        and message.role == role
        and message.message_id.strip()
        and message.context_id.strip()
        and not message.task_id
        and len(message.parts) == 1
    ):
        raise ValueError("Expected an identified A2A message without a task")
    part = message.parts[0]
    if not (
        part.WhichOneof("content") == "text"
        and part.media_type in ("", "text/plain")
        and part.text.strip()
        and part.text.isprintable()
        and len(part.text) <= 2000
    ):
        raise ValueError("Expected one printable A2A text line")
    return part.text


def to_request(message: dict, *, peer: str, scope: UUID | str) -> SendMessageRequest:
    """Build a single addressed request, without exporting the local envelope."""
    targets, mid, body = message["to"], message["id"], message["text"]
    if not (
        isinstance(peer, str)
        and peer.strip()
        and isinstance(targets, list)
        and peer in targets
        and peer != message["source"]
    ):
        raise ValueError("Select one addressed peer")
    if type(mid) is not int or mid < 1:
        raise ValueError("Expected a positive local message ID")
    if not (
        isinstance(body, str)
        and body.strip()
        and body.isprintable()
        and len(body) <= 2000
    ):
        raise ValueError("Expected a single printable text message")
    context = peer_context(scope, peer)
    return SendMessageRequest(
        message=Message(
            context_id=str(context),
            message_id=str(uuid5(context, str(mid))),
            role=Role.ROLE_USER,
            parts=[Part(text=body)],
        ),
        configuration=SendMessageConfiguration(
            accepted_output_modes=["text/plain"], history_length=0
        ),
    )


def to_wire(message: dict, *, peer: str, scope: UUID | str) -> dict:
    """Return ProtoJSON fields only, without a JSON-RPC envelope or headers."""
    return MessageToDict(to_request(message, peer=peer, scope=scope))


def _text(parts):
    return "\n".join(
        p.text for p in parts if p.WhichOneof("content") == "text" and p.text.strip()
    )


def from_response(response, *, context_id: str, task_id: str | None = None) -> dict:
    """Map a correlated SDK response. The caller must match it to its request."""
    if isinstance(response, SendMessageResponse):
        payload = response.WhichOneof("payload")
        if not payload:
            raise ValueError("Missing response payload")
        response = getattr(response, payload)
    if not isinstance(response, (Message, Task)):
        raise TypeError("Expected an A2A Message, Task or SendMessageResponse")
    if not context_id or response.context_id != context_id:
        raise ValueError("Wrong or missing peer context")
    remote_id = response.id if isinstance(response, Task) else response.task_id
    if task_id is not None and (not task_id or remote_id != task_id):
        raise ValueError("Wrong or missing task ID")
    result = {"task_id": remote_id} if remote_id else {}
    if isinstance(response, Message):
        if response.role != Role.ROLE_AGENT or not response.message_id:
            raise ValueError("Expected an identified agent reply")
        text = _text(response.parts)
        return (
            dict(result, status="answered", reply=text)
            if text
            else dict(result, status="unconfirmed")
        )
    if not remote_id:
        raise ValueError("Missing task ID")
    state = response.status.state
    if state == TaskState.TASK_STATE_COMPLETED:
        # History can contain unrelated answers. A status note is not an output.
        text = _text(p for artifact in response.artifacts for p in artifact.parts)
        if text:
            return dict(result, status="answered", reply=text)
    statuses = {
        TaskState.TASK_STATE_COMPLETED: "completed",
        TaskState.TASK_STATE_SUBMITTED: "submitted",
        TaskState.TASK_STATE_WORKING: "working",
        TaskState.TASK_STATE_FAILED: "failed",
        TaskState.TASK_STATE_CANCELED: "canceled",
        TaskState.TASK_STATE_REJECTED: "rejected",
        TaskState.TASK_STATE_INPUT_REQUIRED: "input_required",
        TaskState.TASK_STATE_AUTH_REQUIRED: "auth_required",
    }
    return dict(result, status=statuses.get(state, "unconfirmed"))
