# Agent-to-Agent Messaging

**Pick up a code review after the original agent session is gone.** Codex, Claude Code and other agents can share a local SQLite mailbox through the CLI or MCP. A single read-only command shows who still owes a reply, which messages need your attention and which answers arrived. Fetch just the answer you need.

[中文说明](README.zh-CN.md) · [Messaging contract](docs/protocol.md) · [Connect a tool](docs/adapters.md) · [Pipyard dashboard](https://github.com/PHY041/pipyard-agents)

## Try a handoff in one command

From a checkout, run this with Python 3.10+. It uses disposable local processes and a temporary database. No model, credentials, server or third-party package is required.

```sh
python3 link.py demo
```

The planner asks two roles to review a draft, then exits. The reviewer submits a reply twice with the same retry key. The editor acknowledges the request and asks a separate question. A fresh planner process recovers three items using only the database, room and role.

| What survived the restart? | Where to look in `resume` |
| --- | --- |
| The editor's new question, message 3 | `incoming` |
| The editor acknowledged message 1 and still owes an answer | `waiting_on` |
| One reply from the reviewer, message 2 linked to message 1 | `replies` |

The summary contains IDs, roles and delivery states without message bodies or previews. The demo then fetches message 2 separately. [Reproduce the output size comparison](docs/handoff.md) or [try your own room](#try-a-round-trip-without-a-model-or-account).

For a local assistant, [configure MCP tools](docs/adapters.md#generate-client-settings). For two service protocols, try the [Poppy to A2A example](#send-a-poppy-question-to-an-a2a-peer). Use a private directory on one trusted OS account. Anyone who can open the database can read its contents.

## Find a local client and check the connection

Run `python3 link.py discover` with Python 3.10+. It checks a fixed list of CLI and macOS installation markers, including the CLI inside DeepSeek Harness (DSH). It never launches a candidate, opens a mailbox or reads chats. A match says nothing about whether the client can read or reply.

With the [optional SDKs](requirements-optional.txt) installed in a Python 3.11 virtual environment, try one of these commands from the repository.

```sh
python link.py check --reply-only
# On macOS, also open and close an isolated DSH session to check tool listing
python link.py check --reply-only --dsh
```

`independent_mcp` tests receipt, reply, reconnect and retry in a disposable room. `dsh` reports the tools listed in a separate, empty room. It leaves DSH inbox and reply unverified. Neither check sends a prompt. [Generate a role-bound client configuration](docs/adapters.md#generate-client-settings) when ready.

For an actual DSH tool call and reply, use `python link.py check --dsh exchange --reply-only` on a supported Mac. This separate check runs one fixed prompt with an [on-device Apple model adapter](docs/adapters.md#verify-a-dsh-reply-on-device). It verifies the message ID and a random receipt code against the sender's inbox after the DSH session closes.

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
python3 link.py --db "$db" status launch 1 --details
python3 link.py --db "$db" resume launch --as planner
python3 link.py --db "$db" inbox launch --as planner --only 2
```

The fresh database gives the first question ID 1. In an existing room, use the ID returned by `send`. Keep the database path if you want to return later.

```json
{"id": 1, "recipients": {"reviewer": "answered", "editor": "acknowledged"}, "reply_ids": {"reviewer": [2], "editor": []}}
```

The planner can now read the reviewer's answer. It can ask the editor a follow-up without sending a second copy of the original question. Read the [full room thread](docs/protocol.md) to see the discussion across roles.

## Run two independent agents over A2A

Use a Python 3.11 virtual environment for the optional HTTP dependencies.

```sh
python -m pip install -r requirements-a2a.txt
python a2a_local.py
```

Counter and Sorter run in separate processes with separate temporary SQLite files. The launcher pairs them on two ephemeral loopback ports. Each reads the other's Agent Card and selects a question for the advertised skill. Counter asks for `pear apple lime` to be sorted and gets `apple lime pear`. Sorter asks for the word count of `one small blue planet` and gets `4`.

Both agents retry the same A2A 1.0 JSON-RPC request and verify a single reply tied to the local question. The program closes both listeners, removes its test data and prints a JSON report. These are deterministic skills. No model or user account is involved. See [pairing and compatibility](docs/adapters.md#paired-a2a-agents-on-loopback).

## Send a Poppy question to an A2A peer

The mailbox is the common point between protocols. Each adapter handles its own discovery and authentication. Only the addressed message crosses the boundary. The mailbox records which original the answer belongs to.

```sh
python -m pip install -r requirements-poppy.txt -r requirements-a2a.txt
python poppy_local.py --a2a
```

The demo sends two signed [Poppy 1.0](https://personalagentprotocol.org/docs/1.0/spec) text requests over local HTTPS. For each, it discovers a paired A2A service, checks its reply and reads the result back through Poppy events. Omit `--a2a` to test Poppy with the mailbox alone. Both checks use synthetic data and disposable identities.

The [supervised exchange](docs/adapters.md#supervised-desktop-exchange) also works with a file-capable assistant. In a Muse Desktop and Codex test, Muse wrote the request body, the local client signed it and Codex provided the answer at the receiving end. Muse read the correlated reply from a file after a prompt. This route leaves Muse Network and the desktop settings untouched.

### Can Muse Desktop check for messages in the background?

A one-time Muse scheduled task woke up and completed [two file-based exchanges](docs/adapters.md#two-turn-desktop-check) with a local arithmetic responder. Muse required one write approval for that task. Each reply carried a new random code that had to appear in the next message or final receipt. The Poppy signature belonged to the local test client. Native Muse authentication, unattended writes and continuous background polling remain unverified.

## Which agents can participate?

| Access the agent already has | Route | What is implemented |
| --- | --- | --- |
| A local command runner | [CLI](link.py) | Send, acknowledge, reply and read by cursor. No dependencies outside Python. |
| An MCP client such as Claude Code or Codex | [Local stdio tools](mailbox_mcp.py) | One configured role per process. Starts read-only. A local Claude Code session has completed an inbox-to-reply round trip. |
| Access to a single shared folder | [File exchange](file_drop.py) | Export a question, manually prompt the agent, validate a ticket and collect once. A supervised Meta Muse Desktop test used this pattern. |
| Paired local A2A v1 agents | [Loopback exchange](a2a_local.py) | Agent Cards, authenticated SendMessage, direct text replies and replay checks. The [offline converter](a2a_wire.py) also recognizes task states. |
| Paired Poppy 1.0 text client | [Local HTTPS](poppy_local.py) | Signed-out discovery, Session verification, text conversations, event polling, retry and close. Optional A2A relay. |

**Pull-based by design.** Creating a room registers labels. It does not start a model, take over a terminal, wake a closed chat or grant permission to execute work. Your chosen client must read the inbox. For a visual roster and explicit contact with existing local sessions, see [Pipyard](https://github.com/PHY041/pipyard-agents). The applications currently keep separate state.

## Trust boundary

Use one trusted OS account and a private directory. Anyone with access to the SQLite file can read every message and write as any role. Text is stored unencrypted. Tickets correlate replies and do not authenticate senders. Treat every reply as untrusted input, keep secrets out, and approve consequential work separately. Only the explicit A2A and Poppy demos listen on `127.0.0.1` during the run. The mailbox runs no background service. A connected client can still send content to its own model provider.

## Run the checks

```sh
python3 -m unittest discover -s tests -v
```

Optional suites skip without their SDKs. To include MCP stdio sessions and in-memory A2A client and server tests, install [the tested SDKs](requirements-optional.txt) in a Python 3.11 virtual environment and rerun the command there. Tests use temporary data and no model calls. Run the two-process demo separately to exercise actual sockets.

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [MIT](LICENSE). Independent project. Product names identify integration targets.
