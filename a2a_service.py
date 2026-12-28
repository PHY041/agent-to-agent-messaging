"""A loopback A2A v1 peer exposing one authenticated text-only operation."""

from contextlib import asynccontextmanager
import json
import re
from secrets import compare_digest

from a2a import types as sdk
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from a2a_wire import direct_text
from link import require


class _Executor(AgentExecutor):
    def __init__(self, respond):
        self.respond = respond

    async def execute(self, context, event_queue):
        # The SDK creates a transient task ID even for a direct message.
        message = sdk.Message()
        message.CopyFrom(context.message)
        message.ClearField("task_id")
        try:
            reply = await self.respond(message)
        except ValueError:
            raise sdk.InvalidParamsError("Mailbox rejected the message") from None
        except Exception:
            raise sdk.InternalError("Mailbox unavailable") from None
        try:
            direct_text(reply, sdk.Role.ROLE_AGENT)
            require(reply.context_id == context.context_id, "Wrong reply context")
        except ValueError:
            raise sdk.InvalidAgentResponseError() from None
        await event_queue.enqueue_event(reply)

    async def cancel(self, context, event_queue):
        raise sdk.UnsupportedOperationError()


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def _allowed(frame):
    # The SDK tolerates unknown fields and generates missing context IDs.
    # Restrict the wire shape before it normalizes the request.
    if not isinstance(frame, dict) or frame.keys() != {
        "jsonrpc",
        "method",
        "id",
        "params",
    }:
        return False
    if (
        frame["jsonrpc"] != "2.0"
        or frame["method"] != "SendMessage"
        or type(frame["id"]) not in (str, int)
    ):
        return False
    params = frame["params"]
    if not isinstance(params, dict) or params.keys() - {"message", "configuration"}:
        return False
    options = params.get("configuration", {})
    if (
        not isinstance(options, dict)
        or options.keys()
        - {"acceptedOutputModes", "historyLength", "returnImmediately"}
        or options.get("returnImmediately", False) is not False
        or options.get("historyLength", 0) != 0
        or options.get("acceptedOutputModes", []) not in ([], ["text/plain"])
    ):
        return False
    note = params.get("message")
    if not isinstance(note, dict) or note.keys() != {
        "messageId",
        "contextId",
        "role",
        "parts",
    }:
        return False
    parts = note["parts"]
    return (
        note["role"] == "ROLE_USER"
        and all(
            isinstance(note[k], str) and note[k] for k in ("messageId", "contextId")
        )
        and isinstance(parts, list)
        and len(parts) == 1
        and isinstance(parts[0], dict)
        and not parts[0].keys() - {"text", "mediaType"}
        and isinstance(parts[0].get("text"), str)
        and parts[0].get("mediaType", "text/plain") == "text/plain"
    )


@asynccontextmanager
async def service(
    port: int, token: str, name: str, skill: str, description: str, respond
):
    """Yield the application. The caller owns the loopback listener and token."""
    require(type(port) is int and 1 <= port <= 65535, "Invalid loopback port")
    require(
        isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token),
        "Invalid bearer token",
    )
    authorization = f"Bearer {token}".encode("ascii")

    async def guard(request, call_next):
        if request.method == "POST":
            headers = request.headers
            auth = headers.getlist("authorization")
            if len(auth) != 1 or not compare_digest(
                auth[0].encode("latin-1"), authorization
            ):
                return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            if headers.getlist("a2a-version") != ["1.0"]:
                return Response(status_code=400)
            if (
                headers.get("content-type", "").split(";")[0].strip().lower()
                != "application/json"
            ):
                return Response(status_code=415)
            try:
                frame = json.loads(await request.body(), object_pairs_hook=_unique)
            except (ValueError, RecursionError):
                return Response(status_code=400)
            if not _allowed(frame):
                return Response(status_code=400)
        response = await call_next(request)
        if (
            request.method in {"GET", "HEAD"}
            and request.url.path == AGENT_CARD_WELL_KNOWN_PATH
            and response.status_code in {200, 304}
        ):
            # An ephemeral port may serve a different peer after a restart.
            # Keep the SDK's ETag but require revalidation before every reuse.
            response.headers["Cache-Control"] = "private, max-age=0, must-revalidate"
        return response

    card = sdk.AgentCard(
        name=name,
        description=description,
        version="1.0.0",
        supported_interfaces=[
            sdk.AgentInterface(
                url=f"http://127.0.0.1:{port}/rpc",
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
        capabilities=sdk.AgentCapabilities(),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            sdk.AgentSkill(id=skill, name=skill, description=description, tags=["mail"])
        ],
        security_schemes={
            "bearer": sdk.SecurityScheme(
                http_auth_security_scheme=sdk.HTTPAuthSecurityScheme(scheme="bearer")
            )
        },
        security_requirements=[
            sdk.SecurityRequirement(schemes={"bearer": sdk.StringList()})
        ],
    )
    handler = DefaultRequestHandler(
        _Executor(respond), InMemoryTaskStore(), card, validate_input_modes=True
    )
    try:
        yield Starlette(
            routes=[
                *create_agent_card_routes(card),
                *create_jsonrpc_routes(handler, "/rpc"),
            ],
            middleware=[Middleware(BaseHTTPMiddleware, dispatch=guard)],
            max_body_size=32768,
        )
    finally:
        await handler.aclose()
