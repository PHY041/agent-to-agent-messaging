"""Render explicit, per-role stdio settings. Never edit a client's files."""

import json
from pathlib import Path
import sys


NAME = "agent_mail"
ACCESS_FLAGS = {"read": [], "reply-only": ["--reply-only"], "write": ["--write"]}
PYTHON_ARGS = ["-E", "-s", "-B", "-X", "utf8"]
ENTRY = Path(__file__).resolve().with_name("mailbox_mcp.py")


def server(
    db: Path,
    room: str,
    role: str,
    access: str,
    *,
    expected_file: str | None = None,
    read_sent: bool = False,
) -> dict:
    # Resolving a venv interpreter symlink can silently lose the installed SDK.
    pin = [] if expected_file is None else [f"--expect-file={expected_file}"]
    return {
        "command": sys.executable,
        "args": [
            *PYTHON_ARGS,
            str(ENTRY),
            "--db",
            str(db.absolute()),
            "--room",
            room,
            "--as",
            role,
            *pin,
            *ACCESS_FLAGS[access],
            *(["--read-sent"] if read_sent else []),
        ],
    }


def acp_server(config):
    return {"name": NAME, **config, "env": []}


def render(config: dict, output: str) -> str:
    if output == "mcp":
        return json.dumps({"mcpServers": {NAME: config}}, indent=2, ensure_ascii=False)
    if output == "acp":
        return json.dumps(
            {"mcpServers": [acp_server(config)]}, indent=2, ensure_ascii=False
        )

    # Quote strings and arrays as data. Keep Unicode intact in TOML and YAML.
    def literal(value):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")

    if output == "codex":
        settings = "\n".join(f"{k} = {literal(v)}" for k, v in config.items())
        return f"[mcp_servers.{NAME}]\n{settings}"
    if output == "dsh-patch":
        settings = {"serverName": NAME, "transport": "stdio", **config}
        return (
            f"- insert:\n    - id: mcp-{NAME}\n"
            "      name: '@deepseek-ai/dsh-mcp-client'\n"
            "      config:\n"
            + "\n".join(f"        {k}: {literal(v)}" for k, v in settings.items())
        )
    raise ValueError("Unknown client format")
