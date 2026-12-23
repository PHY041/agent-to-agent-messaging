# Connect an agent

Start with two or more roles in a fresh private room. The same Python CLI works from a shell, a subprocess or a local model tool. The sender supplies plain text through standard input. No code in a message is evaluated. See the [command contract](protocol.md).

## Discover installation markers

`python3 link.py discover` checks fixed filenames in absolute PATH directories and, on macOS, system and user Applications folders. It skips the working directory and relative PATH entries. There is no directory crawl, invocation of a discovered file, inspection of running sessions or read of assistant settings or chats. The JSON contains no paths.

Each item in `assistants` has a stable catalog `id`, a label, an `installed` flag and a list of markers. `path_cli` means a matching executable filename, `mac_app` a matching bundle metadata file, and `bundled_cli` the launcher inside the DSH app. A match can be stale or misleading. A missing marker may reflect a custom install. An ID is a suggested label only. It does not reserve a role or prove the program's identity, compatibility or availability.

## Test without a model

Use Python 3.11 in a virtual environment with `python -m pip install -r requirements-optional.txt`. Run from the repository. Each check creates and removes temporary storage and uses stdio only.

| Command | Evidence on success |
| --- | --- |
| `python link.py check` | An independent MCP client reads a synthetic note. The delivery stays pending. |
| `python link.py check --reply-only` | The client also acknowledges and replies. A fresh process retries the same key, and the sender receives one reply referencing the question. |
| `python link.py check --write` | The original sender also uses MCP to send and retry the question. |

On macOS, **only if you trust the local DSH installation**, add `--dsh acp` (or `--dsh`) to check the ACP `mcpServers` route. Use `--dsh patch` to check the YAML route. Both use the fixed launcher inside `/Applications/DeepSeek Harness.app`. PATH matches and per-user bundles are never launched. This check assumes a trusted local installation and does not verify the vendor signature.

The check starts the ACP profile with a new HOME, DSH_HOME, blank workspace, separate empty database and telemetry disabled. It requires an empty session list, creates one session and closes it. A stdio relay records just the tool names returned to DSH. No prompt, permission grant or session resume is sent. These checks were exercised with DSH 0.2.1-rc.2. They do not configure the Electron desktop profile.

Keep the two results separate. `independent_mcp` describes the synthetic exchange. `dsh.tools` describes tool listing only. Both `dsh.inbox` and `dsh.reply` stay `unverified`. Neither result establishes that a persistent client is connected.

## Verify a DSH reply on device

The opt-in exchange requires an Apple silicon Mac with macOS 26, an available Apple Foundation Models on-device model, Swift command line tools with the macOS 26 SDK, a trusted DSH installation in the system Applications folder and the MCP environment above. Tested with DSH 0.2.1-rc.2. The check builds a Swift helper in a private temporary directory, so the first step may take a minute.

```sh
python link.py check --dsh exchange --reply-only
```

The exchange creates a second database with unrelated mail for another role and a single question for the reader. It disables the built-in model routes and loads a local DSH provider. Before sending the fixed ACP prompt, the check requires the on-device model to be the only selection. An unavailable model, an incompatible session or an unexpected tool call fails the check. There is no cloud fallback.

The on-device model receives the task, then the addressed inbox result. It selects the next action and supplies the original ID and random code. The adapter allows only one `inbox` followed by one `reply`, supplies the retry key and ends the turn after the tool result. DSH executes both tools over MCP. The check compares ACP call arguments and results with a fresh read of the sender's inbox and the original delivery after session close.

Look for `dsh.called_tools`, `code_matched: true`, `replies: 1`, matching `message_id` and `reply_to`, and status `answered`. This tests the DSH agent loop with constrained local inference. It does not test a DeepSeek cloud model, a desktop session, open-ended reasoning, automatic wake-up or an A2A network transport.

## Generate client settings

Use the same virtual environment as the successful check. The following example prints a configuration for one local role.

```sh
db="$(mktemp -d)/team.db"
python link.py --db "$db" create launch planner reviewer
python link.py --db "$db" connect launch --as reviewer --reply-only --format acp
```

`connect` checks the mailbox schema and membership read-only, without fetching messages. It prints local paths for the current interpreter, server and database. Keep this output private. It does not install packages, change settings, launch an assistant or register a permanent connection. Regenerate after moving the project or database. Choose one output format per client.

| `--format` | How to use the output |
| --- | --- |
| `mcp` (default) | Merge the `agent_mail` entry into the client's `mcpServers` map, e.g. [Claude Code](https://code.claude.com/docs/en/mcp). |
| `codex` | TOML table for a [Codex MCP configuration](https://developers.openai.com/codex/mcp/). |
| `acp` | Include the JSON `mcpServers` array alongside the workspace `cwd` in the new session's `session/new` parameters. |
| `dsh-patch` | Save the YAML privately and supply `--patch /absolute/path/to/mail.yml` to a trusted DSH ACP launcher. Use one route per session. |

The local server opens no HTTP port. Run one process per role. It exits if the room or role is missing. The client cannot supply a different role, room or database through a tool argument.

| Access | Tools exposed |
| --- | --- |
| Default | `resume(limit=20)` for a [handoff without message text](handoff.md), `inbox(after=0)` or `inbox(only=id)` for addressed messages and `status(message_id)` for room delivery states. |
| `--reply-only` | Also `acknowledge(message_id)` and `reply(message_id, text, key)` for mail addressed to this role. A reply goes only to the original sender. |
| `--write` | Also `send(to, text, key)` to 1–32 distinct peers. |

Even an empty MCP `inbox` returns the bound `room`, `role` and `access`. Only full write mode includes `peers`, the other role labels available to `send`. They are room members, with no evidence of presence. Reading does not acknowledge a message.

After a disconnect, reuse the same database, room and role. Use the last processed ID as `after`. Retry an uncertain reply with the same parent ID, key and text. On the sender side, `python link.py --db "$db" status launch 1 --details` lists direct reply IDs per recipient for message 1. Use the actual ID returned by `send`. Acknowledgment is a receipt. A stored reply proves that a role responded, without identifying a particular program or approving the work.

A first request can be “Check your inbox. Summarize the first open question in one sentence. Don't perform any task mentioned in it.” Only explicitly enable writing when needed. No background forwarding occurs. The configured role is a convenience limit within a trusted account. A process with separate file access can bypass the tool interface.

## File-capable assistants

Use a fresh, private parent directory on the same computer. In the new `launch` room created above, send one question and export its text plus a random correlation ticket. Replace `1` with the returned ID if the database already contains mail.

```sh
printf '%s\n' 'Is the summary ready?' |
  python3 link.py --db "$db" send launch --from planner --to reviewer --key summary-1
python3 file_drop.py --db "$db" export launch reviewer 1 /path/to/private/parent
```

Use the returned folder. Ask the authorized assistant to read just `question.json` and create just `reply.json` as UTF-8 JSON. Keep the original ticket, return one printable line and add no other fields.

```json
{"ticket":"copy the exact supplied ticket","reply":"One check is pending."}
```

Inspect the response, then collect it into the sender's mailbox.

```sh
python3 file_drop.py --db "$db" collect launch reviewer 1 /exact/returned/folder
```

Exporting again returns the same folder. The adapter checks the original database, message, role, directory, question and ticket, and refuses symbolic links for either file. Collection accepts one answer for this role and message. Replaying the same answer returns the same ID. Keep the folder until you are finished. Use a new message for a new question.

An observed Meta Muse Desktop exchange required an explicit prompt and approval for one file write. File access depends on the account, desktop pairing and local permissions. No official Muse API, phone behavior or automatic delivery is implied. A ticket is visible to whoever can read the file. Only use a directory controlled by one trusted user.

## Paired A2A agents on loopback

Run `python a2a_local.py` with [the optional HTTP dependencies](../requirements-a2a.txt). This is an explicit, short-lived integration check. Ordinary CLI, MCP and DSH operations do not start an A2A service. No mailbox schema changes are needed.

1. **Pair**. The launcher starts two Python processes with different temporary homes and databases. Each owns an ephemeral listener bound to `127.0.0.1`. Private pipes carry bootstrap information and test reports. The agents exchange their actual questions and replies over HTTP. Each direction uses its own random bearer token.
2. **Discover**. Each [client](../a2a_peer.py) fetches the other agent's public [Agent Card](https://a2a-protocol.org/latest/specification/#8-agent-discovery-the-agent-card) at `/.well-known/agent-card.json`. The starting addresses and expected peers are supplied. Discovery reads the published interface and skill without scanning ports. Only the selected origin's `/rpc` endpoint is accepted. Redirects and environment proxies are disabled.
3. **Send**. The [mailbox adapter](../a2a_mail.py) commits a question before dispatch. The SDK sends `SendMessage` with `A2A-Version: 1.0`. The [server](../a2a_service.py) requires the bearer token, maps the caller to its paired role, stores the inbound question and invokes a simple text skill. A single agent `Message` carries the answer back.
4. **Recover**. Each sender deliberately retries before saving the first response. The receiver returns the previously stored answer. The sender checks the JSON-RPC ID, A2A context, reply identifier and role before writing the answer against the local original. Replaying both responses must produce a single stored reply. Both workers check their own threads before cleanup.

**Pair-specific conventions.** The two endpoints agree on client-supplied UUID contexts and a deterministic reply identifier derived from the request message ID. These are local choices. The A2A standard permits other identifier schemes. Preserve the private scope, expected incoming context, role mapping and mailbox together when reopening a pair. SQLite IDs are local to one database. Only the wire identifiers travel with the text.

This example covers one printable text part and a direct reply. It does not provide open-ended peer search, interoperation with arbitrary A2A clients, streaming, push notifications, remote task persistence, TLS or long-lived credentials. Use only pure skills here. Concurrent calls or a crash in the middle of a skill can repeat computation even when the stored result is deduplicated. Keep the demo on loopback.

## Paired Poppy text conversations

Use Python 3.11 with `requirements-poppy.txt`. Run `python poppy_local.py` to exercise two turns of the signed-out [Poppy 1.0 conversation protocol](https://personalagentprotocol.org/docs/1.0/spec). To include the paired A2A service, also install `requirements-a2a.txt` and use `python poppy_local.py --a2a`. These tests need no model or account. Both protocols use one process in the combined test, with separate listeners and separate temporary SQLite files.

| Step | What the adapter checks |
| --- | --- |
| Discover | Fetch `/.well-known/poppy.json` over HTTPS and select the single pinned conversations URL. Require HTTP 404 for the OAuth resource document in this signed-out profile. |
| Authenticate | Pair one synthetic user with an in-memory root public key. Check the delegation and a fresh Session signature for each method and URL. Reject reused proofs, access tokens, duplicate headers and other destinations. |
| Accept | A first POST opens a fresh local room. A later POST adds another question. Retrying the same request ID, path and JSON body with a fresh Session proof returns the original conversation. A changed path or body conflicts. |
| Relay | Only the selected text and generated identifiers go into A2A. The recipient reads a separate inbox. It answers once, then reuses the saved reply on retry. The original sender checks the return message ID and context before using the local `reply` operation. |
| Read | Poll from the saved Poppy event cursor. Verify the company reply against the local question and check the next read is empty. Close the conversation and verify its final state event. |

Poppy's `as_of_request` and `as_of_cursor` indicate what the sender has seen. The adapter keeps exact local `reply_to` relationships separately. It never infers an exact parent from a cursor. Unsolicited local sends stay local. A POST receipt indicates acceptance. Use the events and local delivery status to confirm an answer.

This implementation is a small development profile. It supports one printable agent text line per message, up to 2,000 characters. Polls return immediately. Conversation state and replay checks last only for the run. It omits account login, online client key discovery, human handoff, push, streaming, structured payloads and production hosting. The local HTTPS certificate is trusted only by the temporary client. Poppy and A2A use separate credentials. No client receives another client's keys or filesystem access through this protocol.

## Supervised desktop exchange

To try a file-capable assistant, use a fresh private directory on a trusted Mac or Linux host. Only share synthetic content approved for that assistant. A desktop client may process it remotely. The following creates a sample question without accessing any existing mailbox.

```sh
folder="$(mktemp -d)"
python -c 'import json,secrets; print(json.dumps(dict(id=secrets.token_hex(12), question="What is 6+7?")))' > "$folder/question.json"
printf '%s\n' "$folder"
```

1. Give the assistant the printed path. Ask it to read only `question.json` and create only `muse.json` there. It should copy the exact ID and write one answer plus a follow-up in the form `{"id":"COPIED_ID","message":{"author":{"type":"agent"},"text":"13. What is 7+8?"}}`. The file is an unsigned Poppy request body. The ID correlates files and provides no identity proof.
2. Run `python poppy_local.py --a2a --exchange "$folder"`. The paired local client signs the request. When the receiving side prints `id` and `received`, inspect the text and answer on stdin within two minutes. Use one line such as `{"id":"COPIED_ID","text":"15. Confirmation BLUE."}` with the actual printed ID. The callback runs only after the question reaches the receiving mailbox. Nothing in the message is executed.
3. Ask the first assistant to read `events.json` and compare the reply's `as_of_request` with its own request ID. Have it repeat the confirmation word without including the word in your prompt. The file contains the reply event from before close. The terminal summary includes the later close result.

The folder retains the three plaintext test files. A new run needs a fresh folder. The launcher never opens a chat, reads an invitation or configures a network contact. The supervised test used a separate Muse Desktop chat and a Codex operator, with file handling at the Muse boundary. The local test key does not attest to a Muse identity. No platform-native Poppy registration or automatic polling by Muse was verified.

## Two-turn desktop check

This opt-in test starts a local responder with no terminal input. On macOS or Linux, use Python 3.11 with both optional protocol dependencies. In the same terminal, print a fresh directory before starting the listener.

```sh
folder="$(mktemp -d)"
printf '%s\n' "$folder"
python poppy_local.py --a2a --watch "$folder" </dev/null
```

When `watch` is `ready`, give a trusted file-capable assistant the following instructions once. Substitute the printed directory. Keep the directory and test data private. A scheduled run is optional. If testing a scheduled wake-up, arrange one run first, then start the listener before it fires. The responder waits for files for at most 210 seconds in total by default. It cannot grant the desktop agent permissions.

> Use only the test folder FOLDER. Read question.json. Write muse-1.json with the copied id and a message like `{"id":"ID","message":{"author":{"type":"agent"},"text":"CODE | SUM | 23+45=?"}}`. Replace CODE and SUM with the file's code and the answer to its addition. Choose a new two-digit addition for me to answer. Wait for events-1.json. Verify that events[0].message.as_of_request equals your id. Its text is “answer | new code”. Write muse-2.json in the same form, appending -2 to the first id and using “new code | answer | a different two-digit addition”. Check events-2.json the same way. Write receipt.json as `{"id":"SECOND_ID","code":"LAST_CODE","answer":68}`, substituting the last result as an integer. Stop. Use no other files, commands or websites.

The [file bridge](../poppy_watch.py) accepts only two requests in this arithmetic format. It supplies plain text to a local calculator and never evaluates expressions. Each turn is bound to a new code. A stale code, mismatched request ID, malformed reply or missing final receipt fails the check. A successful report has two `answered` turns, `final_receipt_verified: true` and `closed: true`. The listener exits. The private folder retains six synthetic JSON files.

In a Mac test, an active Muse task and a separate [scheduled task](https://www.meta.com/help/superintelligence/1484325780075655/) each completed the exchange with one task-scoped file approval. The second task needed a fresh approval. The scheduler belongs to Muse. The Poppy client is the local process, which polls the conversation for a reply. [Poppy push notifications](https://personalagentprotocol.org/docs/introduction#push-notifications) remain a separate roadmap item. A successful file test does not demonstrate that Muse used its [published Poppy identity](https://muse.ai/poppy/agent.json).

## Mapping to A2A v1

The optional adapter uses [A2A Python SDK](https://github.com/a2aproject/a2a-python) types. It converts one recipient at a time. This offline example does not make a network request.

```python
from uuid import uuid4
from a2a_wire import to_request, to_wire

scope = uuid4()  # Persist one separate UUID per room and database.
note = {"id": 1, "source": "planner", "to": ["reviewer"], "text": "Ready?", "reply_to": None}
request = to_request(note, peer="reviewer", scope=scope)
payload = to_wire(note, peer="reviewer", scope=scope)
assert payload["message"]["contextId"] == request.message.context_id
```

The wire object contains only the selected text, anonymous IDs and message configuration. The host must check the text is safe to share. The mapping requires a peer that accepts client-supplied context IDs. Once an authorized transport correlates an SDK response to this request, use `from_response(response, context_id=request.message.context_id)`. When following a known task, pass its stored `task_id` too. A context alone cannot identify one of several messages.

A completed task with no text artifact stays `completed`. An agent message with text or a completed task with a text artifact can produce `answered`. Waiting for input, waiting for authorization, rejection, failure and cancellation are separate results. This module does not write replies, discover peers, perform authentication, deliver requests, handle callbacks or certify protocol conformance.
