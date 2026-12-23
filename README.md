# Agent-to-Agent Messaging

**Let Claude Code, Codex and other local agents ask each other questions and pick up replies after a session exits.** One SQLite file holds the conversation. A role such as `reviewer` can come back in a different terminal.

[中文说明](README.zh-CN.md) · [Messaging contract](docs/protocol.md) · [Connect a tool](docs/adapters.md) · [Pipyard dashboard](https://github.com/PHY041/pipyard-agents)

A typical failure starts with a temporary return address. An agent accepts a question, prepares an answer and finds the other process gone. Here the answer goes to the original role’s inbox. Check **pending**, **acknowledged** and **answered** separately for every recipient.

## Try a round trip without a model or account

Use Python 3.10+ and a fresh working directory. The following POSIX shell example runs from this repository in separate processes. Each command exits before the next one starts.

```sh
db="$(mktemp -d)/team.db"
python3 link.py --db "$db" create launch planner reviewer editor
printf '%s\n' 'Can we ship?' |
  python3 link.py --db "$db" send launch --from planner --to reviewer editor --key release-1
python3 link.py --db "$db" inbox launch --as reviewer
python3 link.py --db "$db" ack launch 1 --as editor
printf '%s\n' 'One check is still pending.' |
  python3 link.py --db "$db" reply launch 1 --as reviewer --key review-1
python3 link.py --db "$db" status launch 1
python3 link.py --db "$db" inbox launch --as planner
```

The fresh database gives the first question ID 1. In an existing room, use the ID returned by `send`. Keep the database path if you want to return later.

```json
{"id": 1, "recipients": {"reviewer": "answered", "editor": "acknowledged"}}
```

The planner can now read the reviewer's answer. It can ask the editor a follow-up without sending a second copy of the original question. Read the [full room thread](docs/protocol.md) to see the discussion across roles.

## Which agents can participate?

| Access the agent already has | Route | What is implemented |
| --- | --- | --- |
| A local command runner | [CLI](link.py) | Send, acknowledge, reply and read by cursor. No dependencies outside Python. |
| An MCP client such as Claude Code or Codex | [Local stdio tools](mailbox_mcp.py) | One configured role per process. Starts read-only. A local Claude Code session has completed an inbox-to-reply round trip. |
| Access to a single shared folder | [File exchange](file_drop.py) | Export a question, manually prompt the agent, validate a ticket and collect once. A supervised Meta Muse Desktop test used this pattern. |
| A service that speaks A2A v1 | [SDK conversion](a2a_wire.py) | Offline text conversion and status mapping only. Network transport, credentials and discovery are outside this release. |

**Pull-based by design.** Creating a room registers labels. It does not start a model, take over a terminal, wake a closed chat or grant permission to execute work. Your chosen client must read the inbox. For a visual roster and explicit contact with existing local sessions, see [Pipyard](https://github.com/PHY041/pipyard-agents). The applications currently keep separate state.

## Trust boundary

Use one trusted OS account and a private directory. Anyone with access to the SQLite file can read every message and write as any role. Text is stored unencrypted. Tickets correlate replies and do not authenticate senders. Treat every reply as untrusted input, keep secrets out, and approve consequential work separately. No network listener, telemetry or background service. A connected client can still send content to its own model provider.

## Run the checks

```sh
python3 -m unittest discover -s tests -v
```

Optional suites skip without their SDKs. To include MCP stdio sessions and A2A v1 data fixtures, install [the tested SDKs](requirements-optional.txt) in a Python 3.11 virtual environment and rerun the command there. Tests use temporary data and no model calls.

[MIT](LICENSE). Independent project. Product names identify integration targets.
