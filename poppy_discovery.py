"""Poppy 1.0 discovery for a configured HTTPS loopback test, without I/O."""

import re

from link import require


_PATH = "/poppy/conversations"


def domain(origin: str) -> str:
    """Keep the explicit nonstandard port in organization.domain (section 3.1)."""
    pattern = r"https://127\.0\.0\.1:([1-9][0-9]{0,4})"
    match = isinstance(origin, str) and re.fullmatch(pattern, origin)
    require(
        match and int(match[1]) <= 65535 and int(match[1]) != 443,
        "Expected an explicit nonstandard HTTPS loopback port",
    )
    return origin.removeprefix("https://")


def document(origin: str) -> dict:
    """Build /.well-known/poppy.json for a signed-out company with no issuer."""
    return {
        "protocol_version": "1.0",
        "organization": {"name": "Local test mailbox", "domain": domain(origin)},
        "agent": {
            "protocols": [
                {
                    "type": "poppy",
                    "endpoint": origin + _PATH,
                    "description": "Exchange synthetic text messages with a local mailbox.",
                }
            ]
        },
    }


def discover(origin: str, document: dict) -> str:
    """Select the single pinned route. The caller checks OAuth metadata separately."""
    expected = domain(origin)
    require(
        isinstance(document, dict)
        and document.get("protocol_version") == "1.0"
        and "auth" not in document,
        "Expected the local signed-out Poppy 1.0 profile",
    )
    organization = document.get("organization")
    require(
        isinstance(organization, dict)
        and organization.get("domain") == expected
        and isinstance(organization.get("name"), str)
        and organization["name"].strip(),
        "Unexpected Poppy organization",
    )
    agent = document.get("agent")
    protocols = agent.get("protocols") if isinstance(agent, dict) else None
    require(
        isinstance(protocols, list) and len(protocols) == 1,
        "Expected one Poppy conversation protocol",
    )
    route = protocols[0]
    require(
        isinstance(route, dict)
        and route.get("type") == "poppy"
        and route.get("access", "session") == "session"
        and isinstance(route.get("description"), str)
        and route["description"].strip()
        and route.get("endpoint") == origin + _PATH,
        "Unexpected Poppy conversation endpoint",
    )
    return origin + _PATH
