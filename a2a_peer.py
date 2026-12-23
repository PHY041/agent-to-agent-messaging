"""A2A v1 client for one explicitly selected loopback text peer."""

from contextlib import asynccontextmanager
import json
import re

import httpx
from a2a import types as t
from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH

from a2a_wire import direct_text
from link import require


def _check_card(card, endpoint):
    # ClientFactory negotiates a transport and can fall back to older versions.
    require(len(card.supported_interfaces) == 1, "Expected one A2A interface")
    interface = card.supported_interfaces[0]
    require(
        interface.url == endpoint
        and interface.protocol_binding == "JSONRPC"
        and interface.protocol_version == "1.0"
        and not interface.tenant,
        "Unexpected A2A endpoint or protocol",
    )
    require(len(card.skills) == 1, "Expected one A2A skill")
    skill = card.skills[0]
    modes = ["text/plain"]
    require(
        skill.id.strip()
        and skill.name.strip()
        and list(card.default_input_modes) == list(card.default_output_modes) == modes
        and (not skill.input_modes or list(skill.input_modes) == modes)
        and (not skill.output_modes or list(skill.output_modes) == modes),
        "Expected a named plain text skill",
    )


async def _check_response(response):
    require(response.status_code == 200, "Unexpected A2A HTTP status")
    if response.request.method == "POST":
        # The SDK unwraps 'result' without correlating the JSON-RPC envelope.
        await response.aread()
        data = response.json()
        require(
            isinstance(data, dict)
            and set(data) == {"jsonrpc", "id", "result"}
            and data["jsonrpc"] == "2.0"
            and data["id"] == json.loads(response.request.content)["id"]
            and isinstance(data["result"], dict)
            and set(data["result"]) == {"message"},
            "Expected a correlated JSON-RPC message",
        )


@asynccontextmanager
async def peer_client(port: int, token: str, *, transport=None, read_timeout=5):
    """Discover a public card and authorize only SendMessage on its pinned route."""
    require(type(port) is int and 1 <= port <= 65535, "Invalid loopback port")
    require(
        isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token),
        "Invalid bearer token",
    )
    base = f"http://127.0.0.1:{port}"
    card_url = httpx.URL(base + AGENT_CARD_WELL_KNOWN_PATH)
    endpoint = base + "/rpc"

    async def authorize(request):
        if request.method == "GET" and request.url == card_url:
            return
        require(
            request.method == "POST"
            and request.url == httpx.URL(endpoint)
            and json.loads(request.content).get("method") == "SendMessage",
            "Unexpected A2A request",
        )
        request.headers["Authorization"] = f"Bearer {token}"

    async with httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(5, read=read_timeout),
        headers={"A2A-Version": "1.0"},
        event_hooks={"request": [authorize], "response": [_check_response]},
    ) as http:
        card = await A2ACardResolver(http, base).get_agent_card()
        _check_card(card, endpoint)
        config = ClientConfig(
            httpx_client=http, streaming=False, supported_protocol_bindings=["JSONRPC"]
        )
        async with ClientFactory(config).create(card) as client:
            yield card, client


async def send(client, request: t.SendMessageRequest) -> t.Message:
    """Send one request and return one agent message in the same context."""
    direct_text(request.message, t.Role.ROLE_USER)
    events = [event async for event in client.send_message(request)]
    require(
        len(events) == 1 and events[0].HasField("message"),
        "Expected one A2A reply",
    )
    reply = events[0].message
    direct_text(reply, t.Role.ROLE_AGENT)
    require(reply.context_id == request.message.context_id, "Wrong A2A context")
    return reply
