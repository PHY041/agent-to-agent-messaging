# Connect an agent

Start with two or more roles in a fresh private room. The same Python CLI works from a shell, a subprocess or a local model tool. The sender supplies plain text through standard input. No code in a message is evaluated. See the [command contract](protocol.md).

## Discover installation markers

`python3 link.py discover` checks fixed filenames in absolute PATH directories and, on macOS, system and user Applications folders. It skips the working directory and relative PATH entries. There is no directory crawl, invocation of a discovered file, inspection of running sessions or read of assistant settings or chats. The JSON contains no paths.

Each item in `assistants` has a stable catalog `id`, a label, an `installed` flag and a list of markers. `path_cli` means a matching executable filename, `mac_app` a matching bundle metadata file, and `bundled_cli` the launcher inside the DSH app. A match can be stale or misleading. A missing marker may reflect a custom install. An ID is a suggested label only. It does not reserve a role or prove the program's identity, compatibility or availability.

## Test without a model

Run from the repository root. Each independent check creates and removes temporary storage and uses stdio only. With an active Python 3.11 virtual environment, install [the MCP dependencies](../requirements-mcp.txt) using `python -m pip install -r requirements-mcp.txt`. Skip installation if the environment already has [all optional dependencies](../requirements-optional.txt).

For a fresh environment on macOS or Linux, use an unused `.venv` directory.

```sh
python3.11 -m venv .venv
./.venv/bin/python -m pip install -r requirements-mcp.txt
./.venv/bin/python link.py check --reply-only
```

On Windows with PowerShell and the Python launcher, use these commands instead.

```powershell
py -3.11 -m venv .venv
./.venv/Scripts/python.exe -m pip install -r requirements-mcp.txt
./.venv/Scripts/python.exe link.py check --reply-only
```

If the current Python cannot find `mcp`, `check` exits with status 1 and writes one JSON object to stderr. The fields `code=missing_mcp_sdk` and `check=not_run` indicate that neither the mailbox nor an assistant was opened. The suggested `setup` commands and `mcp_check` are for manual use. The latter keeps your requested access and omits any DSH launch. The separate `mailbox_demo` needs no SDK and tests only the CLI. A check that starts and fails has a different error.

Use the same interpreter for the following commands and for `connect`. Substitute the virtual environment's Python path for `python` if you haven't activated it.

| Command | Evidence on success |
| --- | --- |
| `python link.py check` | A read-only MCP client inspects the `inbox` and `status` arguments and reads a synthetic note. The delivery stays pending. |
| `python link.py check --reply-only` | The client also acknowledges and replies. A fresh process recovers the same reply ID, then tries another key with [`if_unanswered`](#what-if-two-clients-answer-for-the-same-role). The sender receives one reply. |
| `python link.py check --write` | The sender sends and retries a question, then reconnects with read-only access. Look for `verified` under `reply_lookup`, `reply_filter`, `reply_key_filter` and `status_keys`. [See what each result verifies](#how-do-i-recover-a-reply-after-acknowledging-it). |
| `python link.py check --write --batch` | [Recover two replies after a restart](#recover-two-out-of-order-replies), retry a reply and both receipts, and check that an intervening note remains pending. |
| `python link.py check --reply-only --file` | [Check a file reply against MCP](#check-a-file-reply-against-mcp). Each route goes first once. Both retries recover the original reply IDs. |

The first three commands test handoff reads and waits in a temporary room. Each check independently confirms that reading left the stored receipts unchanged.

| Report field | What `verified` means |
| --- | --- |
| `independent_mcp.unanswered` | [Rechecking questions](#how-do-i-recheck-questions-after-a-handoff) returned the open question in `messages` and only the answered question's ID in `answered_ids`. |
| `independent_mcp.pending_replies` | [Rechecking replies](#how-do-i-recheck-replies-after-a-handoff) by saved reply IDs, question ID and retry key returned the same pending reply. Only the saved list reported the acknowledged and answered IDs in `handled_ids`. |
| `independent_mcp.recipient_wait` | [Waiting for one recipient](#how-do-i-wait-for-a-direct-reply-over-mcp) by question ID and retry key returned only that recipient's reply. |
| `independent_mcp.pending_recipient_wait` | Both waits skipped handled replies from that recipient and a pending reply from someone else. |

These three commands report `advertised` for the optional `inbox` arguments `replies_to` (integer) and `replies_to_key` (string). The first four commands check that `status` lists an optional `keys` array of 1–100 distinct strings of 1–128 characters.

The first three commands also ask the reader to look up another sender's key and an unused key. Both must return indexed misses. This catches a server that lists `keys` but invokes an older CLI. Read-only and reply-only checks report `independent_mcp.status_keys` as `advertised` because two misses cannot establish that an answer can be recovered. Both write checks [recover answers by key](#how-can-i-recover-several-replies-with-only-retry-keys) before reporting `status_keys` as `verified`.

On macOS, **only if you trust the local DSH installation**, add `--dsh acp` (or `--dsh`) to any of the first three commands to test the ACP `mcpServers` route. Use `--dsh patch` to check the YAML route. Both use the fixed launcher inside `/Applications/DeepSeek Harness.app`. PATH matches and per-user bundles are never launched. This check assumes a trusted local installation and does not verify the vendor signature.

The check starts the ACP profile with a new HOME, DSH_HOME, blank workspace, separate empty database and telemetry disabled. It requires an empty session list, creates one session and closes it. A stdio relay records just the tool names returned to DSH. No prompt, permission grant or session resume is sent. These checks were exercised with DSH 0.2.1-rc.2. They do not configure the Electron desktop profile.

Keep the two results separate. `independent_mcp` describes the synthetic exchange. `dsh.tools` describes tool listing only. Both `dsh.inbox` and `dsh.reply` stay `unverified`. Neither result establishes that a persistent client is connected.

### Why did the MCP check stop?

When the independent check fails, the CLI exits with status 1, leaves stdout empty and writes a JSON diagnostic to stderr. The `stage` field identifies the active step. For example, a read-only sender gets the wrong answer or an unexpected second page during `python link.py check --write`.

```json
{
  "error": "Temporary MCP check failed at reply_filter.",
  "code": "mcp_check_failed",
  "check": "failed",
  "stage": "reply_filter",
  "hint": "Check that inbox(replies_to=parent) returns only that parent's answer, including after acknowledgment."
}
```

| Stage | What to check |
| --- | --- |
| `create_mailbox`, `cleanup` | Check temporary directory access and open files. Run `python link.py demo` to exercise the local mailbox. |
| `open_session`, `receive` | Use the same interpreter for `python link.py check`. Check the SDK installation first, then the reader's tools, role and inbox. |
| `reply_schema` | An older server can list the same tools while omitting `replies_to` or `replies_to_key`. Use `mailbox_mcp.py` and `link.py` from one release. Retry with the same permissions. |
| `sent_question` | With `--read-sent`, check that [selected originals](#how-do-i-read-several-originals-in-one-call) come back in request order and a mixed-sender selection returns no text. |
| `recipient_wait_schema` | Check that `inbox` lists two optional arguments, `replies_from` (string, 1–64 characters) and `wait` (integer, 1–240 seconds). |
| `recipient_wait` | The server listed both arguments. Check that the CLI can [wait for one recipient](#how-do-i-wait-for-a-direct-reply-over-mcp) by ID and by key without acknowledging either reply. |
| `pending_recipient_wait` | Check that `inbox` honors `pending_replies` together with `replies_from` and `wait`. [Test both parent selectors](#how-do-i-wait-for-a-direct-reply-over-mcp) and compare receipts before and after. |
| `unanswered_schema` | Check that `inbox` lists `unanswered` as an optional boolean with default `false`. |
| `unanswered` | The [handoff read](#how-do-i-recheck-questions-after-a-handoff) failed, returned the wrong result or changed a receipt. Check that the CLI supports `inbox --unanswered` even if the server lists the argument. |
| `pending_replies_schema` | Check that `inbox` lists `pending_replies` as an optional boolean with default `false`. |
| `pending_replies` | Check that `inbox --pending-replies` works with [saved IDs and both parent selectors](#how-do-i-recheck-replies-after-a-handoff). Compare the returned messages and stored receipts. Expect `handled_ids` only with saved IDs. |
| `key_schema` | Inspect `status` in `tools/list`. Check that `keys` is optional and accepts 1–100 distinct strings of 1–128 characters each. Use matching server and CLI files. |
| `key_scope` | Check that the CLI supports `lookup-many`. The reader must get two `lookup_not_found` rows in order, including for the key used only by the sender. |
| `send_question`, `retry_send` | Check the question ID. Retrying with the same key and content should return that ID. |
| `acknowledge` | Check the integer question ID, reader role and `acknowledged` state. A separate CLI process checks that only the target changed. The reader stops before sending its answer if either check fails. |
| `reply`, `retry_reply`, `verify_reply` | Run `python link.py check --reply-only`. The reader should answer the acknowledged question and recover the same reply ID after reconnecting. |
| `if_unanswered` | Use matching versions of `mailbox_mcp.py`, `file_drop.py` and `link.py`. The optional boolean must default to false. With it enabled, a new key after an answer must return `reply_already_recorded`. |
| `own_replies` | Check that `status` lists the optional boolean `own_replies` with default false. Use matching versions of `mailbox_mcp.py` and `link.py`. A reconnected recipient should recover its own reply ID from the question ID. |
| `prepare_filter`, `reply_lookup` | Check the temporary setup, then compare the sender's `status` results with the single reply fetched by ID. |
| `reply_filter` | [Test each parent separately](#how-do-i-recover-a-reply-after-acknowledging-it). Each should return its own answer, even after acknowledgment. |
| `reply_key_filter` | Compare the answers for each sender key with the answers for the corresponding question ID. |
| `recover_by_keys` | Check the order of the `status` rows and the `reply_to` of each selected answer. A key used only by another sender should return `lookup_not_found` in its own row. |
| `verify_receipts` | The first answer should remain acknowledged. The separate note and the other answer should remain pending. |

An expired check deadline or local subprocess timeout produces `mcp_check_timeout`. A missing SDK still produces `missing_mcp_sdk` with `check=not_run`. The [batch check](#why-did-the-batch-check-stop) has its own stages. These diagnostics omit message bodies, server logs and local paths. They cover the independent MCP exchange only.

### Recover two out-of-order replies

Run this from the repository root after installing the [MCP dependencies](../requirements-mcp.txt). It uses independent stdio server processes, synthetic reviews and a disposable SQLite mailbox. The command rejects `--db` and `--dsh`. It does not start an assistant, call a model or open a network listener.

```sh
python link.py check --write --batch
```

1. The lead submits two questions concurrently and closes its session. The reviewer answers the higher message ID first, discards the result of that call, sends a separate note and then answers the earlier question.
2. Before retrying, a fresh reviewer process [recovers both reply IDs](#how-do-i-find-my-own-replies-after-a-restart) in one `status` call with the higher question ID first. The check compares them with the lead's independently stored receipts. The reviewer then retries its first reply using the same question ID, key and text. A fresh lead checks the sender, recipient, text and `reply_to` of each answer.
3. The lead acknowledges only those two replies and discards the result. After reconnecting, it finds both replies by question ID even though they have left `resume.replies`.
4. The lead queries both original keys with the reviewer's `note` key between them. Only the middle row should report `lookup_not_found`. The lead uses the returned reply IDs to verify both answers before repeating the acknowledgment.

An independent CLI process checks each write **before the retry**. A successful retry alone could hide a missing first write. After both retries the check reads the stored reply IDs and delivery states again. It fails if either changed. The separate note must remain pending.

On success the command exits with status 0. `discarded_results` names the two completed calls whose return values the check ignored. This simulates losing results after the writes completed. It does not interrupt a database write or test a network outage. Keep the original request for an [identical retry](protocol.md#delivery-and-retries). Repeating a mailbox operation cannot deduplicate a model call or other external work.

```json
{
  "scope": "temporary",
  "access": "write",
  "batch_mcp": {
    "questions": 2, "recovered": 2, "duplicate_replies": 0,
    "own_replies": "verified",
    "status_keys": "verified",
    "acknowledged": 2, "unselected": "pending",
    "reply_retry": "deduplicated", "ack_retry": "verified",
    "discarded_results": ["reply", "acknowledge"]
  }
}
```

### Why did the batch check stop?

After the SDK is found, a failed batch check exits with status 1, leaves stdout empty and writes one JSON object to stderr. Look at `stage` to see where it stopped and `hint` for the next check. For example, if two answers point to the same question, the lead stops before requesting any acknowledgments.

```json
{
  "error": "Temporary MCP batch check failed at recover_replies.",
  "code": "batch_check_failed",
  "check": "failed",
  "stage": "recover_replies",
  "hint": "Compare status reply_ids with each reply_to. No acknowledgment was requested."
}
```

| Stage | What to check |
| --- | --- |
| `create_mailbox`, `cleanup` | Temporary directory access and open database handles. Try `python link.py demo` separately. |
| `open_session` | Verify the [MCP dependencies](../requirements-mcp.txt) in the same interpreter. Try `python link.py check`. |
| `key_schema` | Check that the server lists `status.keys` as an optional array of 1–100 distinct strings. Restart with matching server and CLI files. |
| `send_questions`, `reply` | Run `python link.py check --write` to isolate one exchange. A new write should return an integer ID and `duplicate: false`. |
| `retry_reply` | Check for the original integer reply ID and `duplicate: true`. A client that turns `5` into `5.0` or `true` into `1` fails the check before any acknowledgment. |
| `own_replies` | Check that `status` accepts `message_ids` with `own_replies=true` and returns both reviewer receipts in the requested order. The reply retry has yet to run. |
| `recover_replies` | Each question should have one distinct reply. Check the sender, recipient, text and original ID before acknowledging. |
| `acknowledge` | Check whether the first acknowledgment reached both selected replies and left the note pending. |
| `recover_after_ack` | The receipts are stored. Look up both replies by their question IDs and verify their contents before repeating the acknowledgment. |
| `recover_by_keys` | The first acknowledgment was stored. Compare the replies found by key with the two replies found by ID. The reviewer's note must stay out of the results. |
| `retry_ack` | Both acknowledgment calls have run. Check the integer IDs in `receipts` against the selected replies in request order. Pending work should stay the same. |
| `verify_storage` | Check the question sender’s direct reply IDs and the reviewer’s delivery states before and after retrying. |

The stage identifies the active step. Several failures can stop the same step. The check reports `batch_check_timeout` when its overall async deadline or a local mailbox subprocess times out. A missing SDK still returns `missing_mcp_sdk` with `check=not_run`. The diagnostic omits message bodies, paths and server logs. Rerunning the command creates a new disposable mailbox.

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
python link.py --db "$db" connect launch --as reviewer --reply-only --format acp --verify
```

`connect` checks the mailbox schema and membership read-only, without fetching messages. It prints local paths for the current interpreter, server and database. Keep this output private. It does not install packages, change settings, launch an assistant or register a permanent connection. Regenerate after moving the project or database. Choose one output format per client.

### Can I verify the server before exporting settings?

With `--verify`, the configured Python runs the [independent MCP check](#test-without-a-model) with the server's startup flags and your selected access. Only synthetic messages in a temporary room reach the check. The real address stays in the parent process. All access levels require the two `inbox` parent selectors, the `status.keys` schema, both handoff reads and verified [waits for one recipient](#how-do-i-wait-for-a-direct-reply-over-mcp) with and without `pending_replies`. Read access tests receipt, `--reply-only` adds a reply and a retry after reconnect, and `--write` also verifies recovery by multiple keys. Run the separate `--write --batch` check to test acknowledgment retries. Client setup remains a separate step.

On success, stdout contains exactly the same configuration as plain `connect`. On failure, the command exits nonzero with empty stdout and a JSON error on stderr. A recognized [check failure](#why-did-the-mcp-check-stop) preserves the stage and troubleshooting hint for the selected access. If verification cannot confirm a stage, run the suggested standalone check. For `missing_mcp_sdk`, use a virtual environment with the MCP dependencies and rerun the command. The server's `-E -s` flags ignore `PYTHONPATH` and user-site packages even when a shell import succeeds. Omit `--verify` to generate settings without starting any subprocess or requiring an SDK.

| `--format` | How to use the output |
| --- | --- |
| `mcp` (default) | Merge the `agent_mail` entry into the client's `mcpServers` map, e.g. [Claude Code](https://code.claude.com/docs/en/mcp). |
| `codex` | TOML table for a [Codex MCP configuration](https://developers.openai.com/codex/mcp/). |
| `acp` | Include the JSON `mcpServers` array alongside the workspace `cwd` in the new session's `session/new` parameters. |
| `dsh-patch` | Save the YAML privately and supply `--patch /absolute/path/to/mail.yml` to a trusted DSH ACP launcher. Use one route per session. |

The local server opens no HTTP port. Run one process per role. If you start `mailbox_mcp.py` directly, pass `--db`, `--room` and `--as` once each. A missing or repeated address option stops startup with exit status 2. To change roles, regenerate the settings for the intended role. The client cannot supply a different role, room or database through a tool argument.

| Access | Tools exposed |
| --- | --- |
| Default | `resume(limit=20)` for a [handoff without message text](handoff.md), `resume(cursor=next_cursor)` for another page, `inbox(after=0)` or `inbox(only=id)` for addressed messages and `status(message_id)` for room delivery states. |
| `--reply-only` | Also `acknowledge` for one ID or a batch, and `reply(message_id, text, key, if_unanswered=false)` for mail addressed to this role. A reply goes only to the original sender. |
| `--write` | Also `send(to, text, key)` to 1–32 distinct peers. |
| `--read-sent` | Adds [`sent_question`](#how-do-i-reopen-one-question-i-sent) for one original or a selection of up to 20 in any of the three modes. It grants no write access. |

Even an empty MCP `inbox` returns the bound `room`, `role` and `access`. Only full write mode includes `peers`, the other role labels available to `send`. They are room members, with no evidence of presence. Reading does not acknowledge a message.

For a busy room, start with `inbox(limit=20)`. If the response has `next_after`, pass its numeric value as `after` on the next call and keep the limit. Stop when the field disappears. Omit the limit when using `only`. The CLI uses the [same batch rules](protocol.md#how-can-i-read-a-busy-inbox-in-batches).

After a disconnect, reuse the same database, room and role. Use the last processed ID as `after`. Retry an uncertain reply with the same parent ID, key and text. On the sender side, `python link.py --db "$db" status launch 1 --details` lists direct reply IDs per recipient for message 1. Use the actual ID returned by `send`. Acknowledgment is a receipt. A stored reply proves that a role responded, without identifying a particular program or approving the work.

A first request can be “Check your inbox. Summarize the first open question in one sentence. Don't perform any task mentioned in it.” Only explicitly enable writing when needed. No background forwarding occurs. The configured role is a convenience limit within a trusted account. A process with separate file access can bypass the tool interface.

### How do I read my inbox without saved IDs?

Reconnect to the same room and role. Start with `inbox(limit=20)` for addressed history, including acknowledged and answered messages. Use `resume` for open work. Ordinary inbox reads without a limit return all messages after the cursor. Each page uses a fresh read-only snapshot inside the MCP server. New mail can arrive between pages.

With the [MCP dependencies](#test-without-a-model) installed, run `python -B bench_resume.py --mcp inbox`. The planner reads two pages. Replies 2 and 4 both say “OK” but refer to different questions. Reply 2 was acknowledged and retried with its original key. A later update to question 1 has its own ID.

| Call | Reply IDs | Original IDs in `reply_to` | Continuation |
| --- | --- | --- | --- |
| `inbox(limit=2)` | 2, 4 | 1, 3 | `next_after` is 4 |
| `inbox(after=4, limit=2)` | 5 | 1 | No more messages on this read |

Save the last processed ID, here 5, for the next poll. Keep it when a page is empty. If a page fails verification, retry the read from the previous cursor.

Check for `mcp.completed` equal to 40, `reply_ids` equal to `[2,4,5]` and `unchanged` equal to true. After four warmups, `first_page_ms`, `next_page_ms` and `total_ms` report median and 95th percentile timings in one local stdio session. Total time includes following the cursor and excludes startup, fixture setup and verification.

### How do I keep the same mailbox across MCP restarts?

Add `--pin-file` when exporting settings for a review that will outlive the server. For example, after [creating the room](#generate-client-settings), save the output of this command in your local client settings.

```sh
python link.py --db "$db" connect launch --as reviewer --reply-only --format codex --pin-file --verify
```

The four output formats support the same option. It preserves the selected access. Keep the configuration private because the arguments include local paths and the file's device and inode numbers. The export fails if the filesystem reports a zero file number. The optional `--verify` exercise still uses a disposable room. If the file changes during export and the check detects it, no configuration prints.

On each startup, the server checks the saved file identity before opening SQLite, then checks the room and role. Ordinary messages and receipts can change. If a different file occupies that path or the original is missing, the server exits before MCP initialization with `mailbox_changed` on stderr. Restore the original file and restart with the same settings. If the file matches but the room or role is unavailable, check membership and access before restarting.

Existing configurations keep opening the current file at the saved path. To opt in, verify the intended file first, then regenerate and replace the settings. A copy or restored backup can have a different file number even when its contents match. After an intentional replacement, check the restored conversation before exporting new settings.

Run `python -B -m unittest discover -s tests -k pin_file -v` with the [MCP dependencies](../requirements-mcp.txt) to test export, stale settings, reopening and an identical reply retry.

### What if another mailbox replaces the file?

Two reviews can both have a question numbered 1 and an answer numbered 2, even with identical rooms, roles and retry keys. If a different regular file replaces the mailbox between calls, the running MCP server returns `mailbox_changed` for all six tools. It withholds results if it detects a change during a call. A write may already have committed.

1. Pause writes. Locate the original file and check that no process is using the files before moving them. Keep both copies.
2. Put the original file back at the configured path. The same server can resume. For a send or reply, check `status(key=...)` and verify the parent before retrying. For an acknowledgment, check `status(message_id=..., own_replies=true)` for each selected ID.
3. To switch mailboxes intentionally, verify the new file, [regenerate any pinned settings](#how-do-i-keep-the-same-mailbox-across-mcp-restarts) and restart the server. Start with `resume` and read the new question before replying. Leave old IDs and keys behind.

The server checks device and inode at startup and around tool calls. Its writer checks again before opening SQLite, after taking the write lock and before committing. These checks do not lock the path. They can miss a temporary switch between checks, an in-place overwrite or a reused file identifier. Changing mounts may change the device number. Keep one private path per review.

Reproduce with the [MCP dependencies](../requirements-mcp.txt) and temporary local files. This includes a real stdio session, a switch before the writer opens the file and recovery after a committed send.

```sh
python -B -m unittest discover -s tests -k mailbox_file -v
```

### How do I read saved message IDs in order?

Pass one ID to MCP `inbox` with `{"only":2}` or request up to 100 distinct IDs with `{"only":[4,2]}`. Use each reply's own ID. The second call returns message 4 first. If either ID is missing or belongs to another inbox, the call fails without returning any bodies. Reading leaves receipts unchanged.

Each `only` call opens one fresh read-only SQLite snapshot in the running server, including calls with `unanswered` or `pending_replies`. It checks membership and delivery again without starting a child process. If a teammate answers between calls, the next `unanswered` check sees the committed answer. Use a [fingerprint](#how-do-i-check-a-saved-message-before-replying) to check a single message after a restore.

With the [MCP dependencies](../requirements-mcp.txt) installed, run `python -B -m unittest discover -s tests -k exact_inbox -v` to check snapshot reuse within a call, changes between calls, cancellation and error handling.

### How do I check a saved message before replying?

File pinning can miss an in-place restore. On a trusted first read, call `inbox(only=2, fingerprint=true)` and privately save the top-level `fingerprint` with this role and ID. A reply's fingerprint includes its immediate parent. Use the same saved value across CLI and MCP.

- Reopen with `inbox(only=2, expected_fingerprint=fp)`. Use a single number and omit delivery filters.
- To acknowledge the same reply, call `acknowledge(message_id=2, replies_to=1, expected_fingerprint=fp)`.
- To answer it, call `reply(message_id=2, text="Thanks", key="thanks", expected_fingerprint=fp)`. Keep the fingerprint, key and text on retry.

Here `fp` stands for the saved 64-character lowercase hex string. A mismatch returns `message_changed` without revealing the new text or changing the delivery. Stop and check the original. See [what the fingerprint covers](protocol.md#how-do-i-reopen-the-same-message-after-a-restore) before using it to resume a review.

### How do I recheck questions after a handoff?

Pass the `id` values from the `incoming` list in `resume` to `inbox` with `{"only":[1,3],"unanswered":true}`. In the [reviewer example](handoff.md#how-do-i-read-only-the-questions-i-still-need-to-answer), another session has answered question 3. The read returns question 1 in `messages` and `[3]` in `answered_ids`. Each list follows the requested order. The call leaves receipts unchanged and adds no new questions.

For one question use `{"only":1,"unanswered":true}`. Select 1–100 distinct originals addressed to this role. Keep `after` at zero and omit `limit` and both parent filters. A reply ID or an unavailable ID fails the entire call. The default `unanswered=false` keeps ordinary inbox reads unchanged.

Treat a failed call as an unknown outcome. Check the IDs, role and mailbox, then run `python link.py check` in the server's environment. If the check stops at [`unanswered_schema` or `unanswered`](#why-did-the-mcp-check-stop), use `mail_check.py`, `mailbox_mcp.py` and `link.py` from the same checkout and retry with the same permissions.

To reproduce a handoff across sessions, run `python -B -m unittest tests.test_mcp.StdioTest.test_unanswered_rechecks_selected_questions_after_reconnect`. Another session can still answer after a read. Use [`if_unanswered` on the reply](#what-if-two-clients-answer-for-the-same-role) to prevent a second answer.

### How do I recheck replies after a handoff?

In the [lead's example](handoff.md#which-replies-still-need-review), another session acknowledged reply 4 and followed up on reply 3. These `inbox` calls return only reply 2 in `messages`. They skip the other bodies and leave receipts unchanged.

| What you saved | Arguments |
| --- | --- |
| Question ID | `{"replies_to":1,"pending_replies":true,"limit":1}` |
| Retry key | `{"replies_to_key":"release","pending_replies":true,"limit":1}` |
| Reply IDs from `resume.replies` | `{"only":[4,3,2],"pending_replies":true}` |

With [one parent](protocol.md#which-direct-replies-still-need-review), the filter applies before pagination. Use `next_after` when present and keep the same filters. You can add `replies_from` and `wait`. These pages omit `handled_ids`.

With `only`, the example also returns `[4,3]` in `handled_ids`. Select 1–100 distinct replies addressed to this role. For one, pass `{"only":2,"pending_replies":true}`. Leave `after` at zero and omit `limit`, `wait`, `replies_from` and both parent filters. An original or unavailable ID fails the whole call. In all three calls, leave `unanswered` off. Omit `pending_replies` for historical reads.

If `check` or `connect --verify` stops at [`pending_replies_schema` or `pending_replies`](#why-did-the-mcp-check-stop), use `mailbox_mcp.py`, `mail_check.py` and `link.py` from the same checkout. Retry with the same permissions.

### How do I benchmark direct reply reads?

With the [MCP dependencies](#test-without-a-model) installed, run `python -B bench_resume.py --mcp parent`. It opens a fresh read-only session as the planner. The planner acknowledged reply 2 to question 1. Retrying that answer with its original key returns ID 2 again. A deliberate update gets ID 5. Reply 4 to question 3 is still pending.

| Read in this example | Expected IDs | Timing field |
| --- | --- | --- |
| `inbox(replies_to=1)` | `reply_ids` is `[2,5]`, both with `reply_to` 1 | `by_id_ms` |
| `inbox(replies_to_key="question-A", pending_replies=true)` | `pending_reply_ids` is `[5]` | `pending_by_key_ms` |

Check that `mcp.completed` is 40 and `unchanged` is true. Each field reports the median and 95th percentile of one independent call after four warmups. The calls select different messages. Timing excludes mailbox setup, server startup and verification.

Without `wait`, each call reads one fresh snapshot inside the MCP server. It checks the sender and original question before reading answers and validates the whole page before returning any text. A later page can see newly committed answers. Keep the same parent and filters when continuing with `next_after`. [Waiting](#how-do-i-wait-for-a-direct-reply-over-mcp) still uses a separate process.

### What if two clients answer for the same role?

Suppose a file assistant and an MCP client both handle question 1 as the reviewer in the same mailbox. On the file side, use [`collect --if-unanswered`](#file-capable-assistants) for a single check or [`collect --wait 30`](#when-should-a-job-check-for-a-reply-again) to wait for the file. Give the MCP client `--reply-only` or `--write` and call `reply` with the following arguments.

```json
{"message_id":1,"text":"Ready.","key":"review-1","if_unanswered":true}
```

The mailbox checks the role's receipt and records the reply in [one transaction](protocol.md#delivery-and-retries). An identical retry recovers the first ID for that key. If another key already answered for this role, MCP returns `isError=true` and `structuredContent.code=reply_already_recorded`. Stop and [check your own replies](#how-do-i-find-my-own-replies-after-a-restart). A transport failure or an invalid request gives no such confirmation.

If a guarded MCP reply returns `reply_not_started`, this attempt could not start its write transaction. Check `status` with the original `message_id` and `own_replies: true`. A different writer may have answered while you waited. Keep the same key and text for any retry.

Enable this option on every competing writer. Other recipients can still answer. For an intentional follow-up, omit the option and use a new key. This protects mailbox writes only. Both assistants might have already performed the work.

Run `python link.py check --reply-only` or `python link.py check --write` to verify the MCP behavior. Both report `independent_mcp.if_unanswered` as `verified` after a retry, a rejected second key and an independent inbox check. The [file demo](#try-a-file-handoff-in-one-command) uses only the standard library and checks a retry of the same file.

### Did my reply reach the right question?

Two questions can have the same text. Before MCP `reply` returns success, it opens a read-only snapshot and checks that the saved ID matches the room, replying role, retry key, original message ID and answer text. The original sender must be the only recipient and the replying role's delivery must be marked `answered`. This also applies to follow-ups and identical retries. The result still contains an integer `id` and a boolean `duplicate`. The CLI reports whether it reused an earlier write.

If the reply result is missing, malformed or inconsistent with the saved exchange, MCP returns `reply_unconfirmed`. A write may already have committed. If the client lost the connection, use the same recovery steps. For the example above, reconnect as the reviewer in the same room. Read-only access is enough.

1. Call `status` with `{"key":"review-1"}`. Check that `reply_to` is 1 and save the returned `id`.
2. Call `status` with `{"message_id":1,"own_replies":true}`. If the saved ID appears in your role's `reply_ids`, keep that reply. Other follow-ups may appear alongside it.
3. If the reads disagree or the key belongs to another question, stop and check the selection. If a read fails or the write might still be in progress, wait and check again. For a necessary retry keep the original ID, text, key and `if_unanswered` setting.

These checks confirm a local mailbox record. The sender may still need to open the answer.

### Can I check a reply without starting another process?

Yes. Every MCP `status` call now runs inside the open server, including [pages of replies you sent](#how-do-i-find-sent-replies-without-ids-or-keys). Each call opens a fresh read-only SQLite snapshot and checks the room and role. To see which requests had answers at the same point in time, pass up to 100 distinct [message IDs](#how-do-i-check-several-sent-messages-in-one-mcp-call) or [retry keys](#how-can-i-recover-several-replies-with-only-retry-keys) together. If another reviewer replies during the read, repeat the call to see the new reply. A failed read gives no permission to resend.

With the [MCP dependencies](#test-without-a-model) installed, run `python -B -m unittest tests.test_mcp -k status_recovery -k status_keys -k status_by_id -k sent_replies`. The tests block child process launches during the reads, commit a reply between calls, compare a batch against the CLI and check cancellation and failed reads.

### Check a file reply against MCP

Use the [Python 3.11 MCP environment](#test-without-a-model). Run this command on its own, without `--db`, `--write`, `--batch` or `--dsh`.

```sh
python link.py check --reply-only --file
```

One reviewer receives two synthetic questions in a temporary mailbox. The file collector answers the first question before MCP. MCP answers the second before the file collector. Both use the guard with different keys. The second writer must return `reply_already_recorded` each time. The check retries both successful replies and compares the sender's inbox with the [file receipts](#did-the-mailbox-save-my-file-reply). It starts no assistant, model or network listener.

```json
{"scope":"temporary","access":"reply-only","file_mcp":{"questions":2,"file_first":"verified","mcp_first":"verified","recovered":2,"duplicate_replies":0}}
```

On `file_check_failed` or `file_check_timeout`, read `stage` on stderr. At `mcp_guard`, check the later MCP reply. At `file_guard`, check the later file collection. At `retry_reply`, compare the returned IDs with the first replies. At `verify_storage`, check for missing, extra or misdirected answers. To reproduce both orders in the test suite, run `python -B -m unittest tests.test_mcp.StdioTest.test_file_and_mcp_guard_the_same_original_in_both_orders`.

### How do I find my own replies after a restart?

As the reviewer, reconnect to the same mailbox and room. Call `status` with `{"message_id":1,"own_replies":true}` for question 1. In the [CLI example](protocol.md#which-replies-did-my-role-send), `reply_ids.reviewer` contains `[2]`. This works with read-only access and includes replies already acknowledged by the sender. You do not need the file adapter's key or access to another role's inbox.

For multiple questions, call `status` with `{"message_ids":[2,1],"own_replies":true}`. In the [recipient example](protocol.md#which-questions-did-my-role-answer), `docs` sees question 2 first and finds its answer to question 1 second. Supply 1–100 distinct IDs addressed to your role. The response has a `statuses` list even for one ID. An invalid selection yields no partial results. Run `python link.py check --write --batch` to test recovery after a restart. Look for `batch_mcp.own_replies` set to `verified`.

Choose either `message_id` or `message_ids`. Omit `details`, `key` and `keys`. An empty reply list in a successful result means no stored answer from this role for that question in this snapshot. On `lookup_unavailable`, check the mailbox and role before repeating the read. Neither outcome authorizes a resend. Only the original sender can use `inbox(replies_to=1)` to read those reply bodies through MCP.

The read-only `python link.py check` reports `independent_mcp.own_replies` as `advertised` after inspecting the tool schema. With `--reply-only` or `--write`, the check also recovers the stored reply ID after a conflict and reports `verified`. To exercise a file answer followed by a read-only reconnect, run `python -B -m unittest tests.test_mcp.StdioTest.test_status_own_replies_after_a_file_answer_and_reconnect`.

### How do I find sent replies without IDs or keys?

Call `status` with `{"sent_replies":true}` to list your role's replies, newest first. The server fixes the room and role. Read-only access is enough. If you know the question ID, [use `own_replies`](#how-do-i-find-my-own-replies-after-a-restart) to check that question instead.

Reconnect as the reviewer in the [three-question example](protocol.md#how-can-i-recover-several-sent-messages-by-key). Ask for one reply with `{"sent_replies":true,"limit":1}`.

```json
{"room":"review","role":"reviewer","replies":[{"id":6,"reply_to":1,"recipient":"lead","status":"acknowledged"}],"next_before":6}
```

The lead acknowledged reply 6. To read its parent, pass the `reply_to` ID to `inbox` with `{"only":1}`. To continue, pass `next_before` to `status` with `{"sent_replies":true,"limit":1,"before":6}`. This returns reply 4 to question 2 and skips the separate note 5.

Only `limit` (1–100, default 20) and `before` go with `sent_replies=true`. The cursor must be a reply ID sent by this role in this room. Each page excludes the cursor and matches the [CLI result](protocol.md#how-do-i-find-replies-i-sent-without-an-id-or-key). Stop when `next_before` is absent. An empty `replies` list means no matching replies on this read. A cursor from another role or an unverified result gives `lookup_unavailable`. Neither outcome authorizes a resend.

Each page checks current receipts without reading message bodies or retry keys. If someone acknowledges an older reply between pages, the next page reflects that change. Omit `before` to refresh the newest replies.

### How do I reopen the questions behind several replies?

Keep every row from `status(sent_replies=true)`. Several replies can have the same `reply_to`. Pass each distinct parent ID to `inbox` once, in order of first appearance, then match each receipt to the returned message by ID. For one page in Python, use `list(dict.fromkeys(row["reply_to"] for row in page["replies"]))`. Skip the inbox call if the list is empty.

With the [MCP dependencies](#test-without-a-model) installed, run `python -B bench_resume.py --mcp sent`. In this separate example, the planner acknowledges two answers. The reviewer retries the first answer with its original key, then sends a new update with a different key.

| Result | Expected value |
| --- | --- |
| Reply IDs, newest first | `[5,4,2]` |
| Their original questions in `reply_to` | `[1,3,1]` |
| One read of both questions | `inbox(only=[1,3])` |

The benchmark verifies that the retry returned ID 2, the update is pending and the other two replies are acknowledged. Check `mcp.completed` for 40 and `unchanged` for true. After four warmups, `sent_ms`, `inbox_ms` and `total_ms` report the median and 95th percentile in one read-only local stdio session. The total includes selecting unique IDs and excludes setup, startup and result checks.

### Can I check what I sent if I lost the message ID?

Reconnect with the same room and sending role, even in read-only mode. Using the [lost ID example](protocol.md#how-can-i-recover-a-lost-message-id), call MCP `status` as the reviewer with `{"key":"check-1"}`. The result includes the reply ID, the original question ID in `reply_to` and each recipient's current status. It omits the text and key. Use `details=true` to include direct replies to that message.

Choose one selector per call from `key`, [`keys`](#how-can-i-recover-several-replies-with-only-retry-keys), `message_id`, `message_ids`, [`open_questions`](#which-of-my-questions-still-need-answers) and [`sent_replies`](#how-do-i-find-sent-replies-without-ids-or-keys). The server supplies the role. Keep the original key in your own workflow state and avoid putting secrets in it.

When a key lookup reports `isError=true`, inspect `structuredContent.code` if present. [Distinguish a completed read with no match from an unavailable mailbox](protocol.md#did-the-lookup-fail-or-is-the-key-missing). Invalid arguments and transport failures may have no structured code. In that case delivery is still unknown. A mailbox that becomes inaccessible during a session produces this result in `structuredContent`.

```json
{
  "code": "lookup_unavailable",
  "error": "Could not verify the message in the mailbox",
  "hint": "Restore access and repeat the lookup before considering a resend."
}
```

### How can I recover several replies with only retry keys?

Use the [three-question example](protocol.md#how-can-i-recover-several-sent-messages-by-key) and reconnect as the lead with read-only access. Call `status` with 1–100 distinct keys that you used to send messages or replies.

```json
{"keys":["check-1","missing","check-2","check-3"],"details":true}
```

Match each row of `statuses` to its input key by zero-based `index`. The first and third rows give reply IDs 6 and 4. The second row has `code=lookup_not_found`. The fourth row shows that question 3 is still pending. A failed read returns `lookup_unavailable` without partial results. Check again before considering a resend.

Call `inbox` with `{"only":[6,4]}`. Verify each `reply_to` against the corresponding `id` in the first result. This reads both acknowledged answers and skips the unrelated note. Only request IDs you received, up to 100 per call. Both reads leave delivery states unchanged.

Run `python link.py check --write` to test recovery with a fresh read-only sender. If the check stops at `key_schema`, use `mailbox_mcp.py`, `mail_check.py` and `link.py` from the same checkout and restart the server. At `recover_by_keys`, compare the indexed rows and returned answers with the [CLI example](protocol.md#how-can-i-recover-several-sent-messages-by-key).

With the MCP dependencies installed, reproduce the restart and out-of-order replies in a disposable room.

```sh
python -B -m unittest tests.test_mcp.StdioTest.test_recover_out_of_order_replies_by_keys_after_restart
```

### How do I recover a reply after acknowledging it?

If you saved the sender's retry key, call `inbox` with `{"replies_to_key":"check-1"}` as the lead in the [lost ID example](protocol.md#can-i-read-answers-using-only-the-retry-key). One read-only call finds the original and returns its direct answers. An empty page means the key matched but no answers followed the cursor. For an error, check `structuredContent.code` for [the two lookup outcomes](#can-i-check-what-i-sent-if-i-lost-the-message-id). Keep the same key on later pages and omit `only` and `replies_to`.

Use `resume` for open work. To read replies after acknowledgment, reconnect as the original sender and call MCP `inbox` with `{"replies_to":1}`. This works in read-only mode. Each page contains up to 20 direct answers by default, in ascending message ID order. Keep `replies_to` fixed and pass `next_after` as `after` for the next page. You can set `limit` to 1–100. Omit `only` and keep a separate cursor for each parent. [Reproduce the same exchange from the CLI](protocol.md#how-do-i-read-direct-replies-to-one-question).

To inspect just the IDs, call `status` with `{"message_id": 1, "details": true}`. In this example a reviewer replied twice with distinct keys and retried the first reply once. The other recipient has yet to answer.

```json
{"id":1,"recipients":{"reviewer":"answered","observer":"pending"},"reply_ids":{"reviewer":[2,3],"observer":[]}}
```

Call `inbox` with `{"only": 3}` to read the second answer. Check that its `reply_to` is 1. The lists contain only direct replies in ID order, so a follow-up to message 2 stays out of this result. Omitting `details` or passing `false` keeps the original room-wide delivery states. Only the role that sent the selected message may request details through MCP. The server binds that role at launch.

With [MCP installed](#test-without-a-model), run the first command to test a sender restart and the second to reproduce the two-answer case, including acknowledgment and a nested follow-up. Both use temporary data.

```sh
python link.py check --write
python -B -m unittest tests.test_mcp.StdioTest.test_status_details_find_direct_replies_for_read_only_sender
```

The first command verifies that a retried answer was stored once. The CLI then acknowledges that answer and adds another question, a separate note and an answer to the second question. A new read-only MCP session checks four ways of finding a reply.

| Field under `independent_mcp` | What `verified` means |
| --- | --- |
| `reply_lookup` | The sender finds the acknowledged answer's ID using `status(details=true)` and reads that answer with `inbox(only=id)`. |
| `reply_key_filter` | The sender reads both answers separately with `inbox(replies_to_key=key, limit=1)`. Each matches the answer retrieved by question ID. |
| `reply_filter` | The sender calls `inbox(replies_to=parent, limit=1)` separately for each question. Each result contains the expected answer with no extra page. |
| `status_keys` | The sender requests both keys in reverse question order with another role's key in between. Only that key misses. The returned IDs select both answers in order through `inbox(only=[...])`. |

A separate CLI read confirms the first answer is still acknowledged and the note and second answer are still pending.

### How do I wait for a direct reply over MCP?

In the [delayed reply example](protocol.md#how-do-i-wait-for-a-new-reply-to-one-question), the lead has processed reply 2 to question 1. Call `inbox` as the lead to wait up to 30 seconds for the next direct reply. Note 3 stays pending and the call returns reply 4.

```json
{"replies_to":1,"after":2,"wait":30}
```

Use exactly one parent selector. For the same question you can replace `"replies_to":1` with `"replies_to_key":"q"`. Omit `only` and leave `unanswered` off. All three access modes accept `wait` in whole seconds from 1 to 240. Omit it to check once.

For a group question, set `replies_from` to one original recipient. In the [two-reviewer example](protocol.md#how-do-i-read-replies-from-one-recipient), `{"replies_to_key":"q","replies_from":"dev","after":2,"wait":30}` skips reply 4 from `docs` and returns reply 5 from `dev`. Replies from other roles cannot end this wait or produce a `next_after`. Keep a separate cursor for each parent and recipient pair. Selecting a room member who never received the question returns `lookup_unavailable`.

Run `python link.py check` with any access level and omit `--batch`. In a temporary room, `dev` has already answered a group question. A one-second wait for `docs` by question ID must return `reply_timeout`. Once `docs` replies, the check waits by ID and by retry key with `limit=1`. Both calls must return only the answer from `docs` and leave both receipts pending. If the check stops at [`recipient_wait_schema` or `recipient_wait`](#why-did-the-mcp-check-stop), use `mailbox_mcp.py`, `mail_check.py` and `link.py` from one release and retry with the same permissions.

The check then simulates reusing a saved wait after another session acknowledged the first reply from `dev` and followed up on a second. Calling `inbox` with `{"replies_to_key":"review","replies_from":"dev","pending_replies":true,"wait":1,"limit":1}` must time out even though the reply from `docs` is still pending. Once `dev` replies again, waiting by question ID and by retry key with `limit=1` must return only that new reply and leave all receipts unchanged. The client measures both one-second timeout calls and rejects an early `reply_timeout`.

The first nonempty page follows the [usual `after`, `limit` and `next_after` rules](#how-do-i-recover-a-reply-after-acknowledging-it). By default an acknowledged reply can still match. Set [`"pending_replies":true`](#how-do-i-recheck-replies-after-a-handoff) to keep waiting past replies already acknowledged or answered. Waiting leaves receipts unchanged, releases database locks between polls and lets the server handle other requests in the same session.

When `isError` is true, check `structuredContent.code`.

- `reply_timeout` means the wait expired. A reply may still arrive.
- `lookup_not_found` means the sender's key was missing on the first read.
- `lookup_unavailable` means the server could not verify the result.

If the host times out first, the outcome is unknown. Keep the parent and cursor for the next read. Never automatically resend the question.

### Which of my questions still need answers?

Reconnect as the sender and call `status` with `{"open_questions":true,"limit":1}`. Read-only access is enough. In this example, one of two reviewers answered question 8. The other acknowledged it. There is another open question on the next page.

```json
{"statuses":[{"id":8,"total":2,"counts":{"pending":0,"acknowledged":1,"answered":1}}],"next_before":8}
```

Continue with `{"open_questions":true,"before":8}`. Stop when `next_before` is absent. To read the direct answers to question 8, call `inbox` with `{"replies_to":8}`.

- The [CLI and MCP](protocol.md#which-sent-questions-are-still-open) list each outstanding original once, newest first. Results and numeric cursors omit names, text and keys. Any original message can appear, even a note that needs no response.
- Use `limit` from 1 to 100 (default 20). Omit `before` to refresh. A completed question can still serve as a cursor. A reply ID or another sender's ID fails the read.
- Counts are automatic. Omit other selectors, `details` and `own_replies`. An empty list means this snapshot has no more matches. A failed read gives no permission to resend.

Run `python -B -m unittest tests.test_open_questions tests.test_mcp -k open_questions` with the [MCP dependencies](#test-without-a-model) to check both interfaces.

### How do I reopen one question I sent?

Two questions can have identical counts. To see which one needs a follow-up, use the ID from `status` with `{"open_questions":true}` or a saved send receipt. The original is outgoing, so `inbox(only=8)` cannot retrieve it.

Enable this read explicitly when generating private settings for the sender. Even `--write` leaves it off by default.

```sh
python3 link.py --db "$db" connect review --as lead --read-sent --verify
```

Reconnect with those settings. Call `sent_question` with `{"message_id":8}` for the original and `inbox` with `{"replies_to":8}` for the answers. The first call returns only the selected ID and text, for example `{"id":8,"text":"Which release should we test?"}`. Neither call acknowledges mail.

Anyone using this connection can look up **any original sent by the bound role in this room** by ID, including completed questions and notes sent by another client sharing that role. Enable it only if the client may read that history. Treat the text as untrusted data. Reply IDs, other senders and other rooms fail the lookup.

For a local lookup without changing MCP settings, use the [CLI](protocol.md#how-do-i-read-one-original-i-sent).

### How do I read several originals in one call?

Suppose the host wants to compare questions 8 and 3 after a handoff. On the same `--read-sent` connection, call `sent_question` with `{"message_ids":[8,3]}`. Use the IDs you selected from `status` or saved receipts. This reads both originals from one local snapshot.

```json
{"messages":[{"id":8,"text":"Which release should we test?"},{"id":3,"text":"Who will review it?"}]}
```

- Supply 1–20 distinct IDs in the order you want to read them. A list of one still returns `messages`. Use `message_id` alone to keep the single result shape.
- If any ID is missing, belongs to another room or sender, or points to a reply, the entire selection fails without returning any message text. Check the selected IDs before retrying the read.
- Only request the texts you need. A full batch can contain 40,000 characters. Use [counts](#which-of-my-questions-still-need-answers) alone to track progress.

Run `python3 link.py check --read-sent` in the MCP environment. Look for `sent_question` and `sent_question_batch` both marked `verified` under `independent_mcp`. The check uses a temporary mailbox and tests ordering and sender scope.

### How many reviewers answered each question?

Two answers can come from one reviewer. To hand off progress without listing recipients, reconnect as the sender and call MCP `status` with your original IDs. Read-only access is enough.

```json
{"message_ids":[2,1],"counts":true}
```

Suppose question 2 is still pending. For question 1, one reviewer replied twice and the other acknowledged delivery. The result preserves your order.

```json
{"statuses":[
  {"id":2,"total":1,"counts":{"pending":1,"acknowledged":0,"answered":0}},
  {"id":1,"total":2,"counts":{"pending":0,"acknowledged":1,"answered":1}}
]}
```

Each original recipient counts once per message. Compare `counts.answered` with `total` to see whether every recipient replied. The response omits names, guest numbers, message text, retry keys and reply IDs. These three mailbox states cannot tell you whether a message left the computer. To check uploads, use the [peer outbox](peer.md#how-many-reviewers-answered-this-question).

- Use one selector with `counts: true`. A single `message_id` or `key` returns one result. A batch takes 1–100 distinct `message_ids` or `keys` in one read-only snapshot. Even a single ID must belong to the sending role.
- An unavailable ID fails the entire batch. A missing key keeps its zero-based `index` and `lookup_not_found` in a key batch. An unverified read returns no partial counts. Check before resending.
- Omit `details`, `own_replies` and `sent_replies`. Without `counts`, a normal receipt can list recipients. Counts do not change anyone's access to the conversation.

With the [MCP dependencies](#test-without-a-model) installed, run `python -B -m unittest tests.test_mcp -k test_status_counts_` to reproduce this example and check missing keys, sender scope and batch limits.

### How do I check several sent messages in one MCP call?

As the lead in the [two-question example](protocol.md#how-can-i-check-several-sent-messages-at-once), call `status` with `{"message_ids":[2,1],"details":true}`. The running MCP server checks the whole batch in one fresh read-only snapshot. It returns a `statuses` list in your input order, including reply IDs even after acknowledgment. Omit `details` to skip the reply ID lists.

Supply either `message_id` or `message_ids`. Any current room member can check delivery states for one `message_id`. Sender details and batches of 1–100 distinct IDs require the original sending role, even for a one-item batch. For messages addressed to you, use [`own_replies=true`](#how-do-i-find-my-own-replies-after-a-restart). Each read rechecks membership without selecting message text or retry keys. One unavailable ID rejects the whole batch.

To measure recovery with the [MCP dependencies](#test-without-a-model), run `python -B bench_resume.py --mcp status`. This separate fixture acknowledges both replies so the [pending list](handoff.md#how-fast-can-i-recover-replies-without-saved-ids) is empty. It checks questions 3 and 1, then opens the returned reply IDs. Both answers say “OK”. Look for `mcp.completed` of 40, `reply_ids` of `[4,2]`, `reply_to` of `[3,1]` and `unchanged` set to true. Compare `status_ms`, `inbox_ms` and `total_ms` for this local stdio session. The total includes extracting the IDs and excludes setup, startup, four warmups and result checks.

To read [several direct replies](protocol.md#how-can-i-read-several-replies-without-the-messages-in-between), pass the selected `reply_ids` to `inbox` as `{"only":[5,3]}`. The result preserves the requested order, so you can check each `reply_to` against its question. Supply 1–100 distinct IDs from this inbox. Omit `limit` and leave `after` at zero. If any ID is unavailable, the call returns an error without partial messages. The [stdio test](../tests/test_mcp.py) covers mixed recipients and retrieval after a restart.

Once you have saved the replies, a client with `--reply-only` or `--write` can call `acknowledge` with `{"message_ids":[5,3]}`. This [records both receipts in one transaction](protocol.md#how-do-i-retry-several-acknowledgments-after-a-disconnect). An invalid selection changes nothing. Retry the same IDs after reconnecting to get their current states in order. For the original single-receipt result, pass `{"message_id":5}` instead. Read-only clients have no acknowledgment tool.

To restrict an acknowledgment to [one parent](protocol.md#how-can-i-acknowledge-replies-to-just-one-question), check that `acknowledge` lists the optional integer `replies_to` in `tools/list`. In that separate example, use `{"message_ids":[3,5],"replies_to":1}` or `{"message_id":3,"replies_to":1}`. If any selected ID belongs to another question, the call fails without changing any delivery. Recheck the IDs before retrying. Keep the guard on every attempt.

For [one reviewer](protocol.md#how-do-i-acknowledge-replies-from-one-reviewer), check for the optional string `replies_from` on `acknowledge` as well. If `inbox` used `{"replies_to_key":"review","replies_from":"dev","pending_replies":true}`, save each reply's `id` and check its `reply_to`. In that example, call `acknowledge` with `{"message_ids":[2,4],"replies_to":1,"replies_from":"dev"}`. Reply 3 from `docs` stays pending. Acknowledging just reply 2 uses `{"message_id":2,"replies_to":1,"replies_from":"dev"}`. Always pair `replies_from` with the numeric `replies_to` when acknowledging, including on retry.

### Did my acknowledgment change any receipts?

MCP checks each receipt against the requested ID, the bound role and the two valid states, `acknowledged` and `answered`. For a batch it also checks the count and order. If you request `[5,3]` and the mailbox returns `[3,5]`, the tool returns `ack_unconfirmed`. Check `status` with `{"message_ids":[5,3],"own_replies":true}` before retrying. For one message use `{"message_id":5,"own_replies":true}`.

If you also set `replies_to`, the tool can distinguish a rejected selection from an uncertain outcome. Suppose the lead saves replies 2 and 4 from `dev` in the [two-reviewer example](protocol.md#how-do-i-acknowledge-replies-from-one-reviewer). Check `isError` and `structuredContent.code` before doing more work.

| Result | What happened | Next read |
| --- | --- | --- |
| `ack_selection_mismatch` | The mailbox rejected the entire selection before writing. This attempt changed no receipts. | Reopen `inbox` with `{"replies_to":1,"replies_from":"dev"}`. Check the saved IDs against the replies you actually reviewed. |
| `ack_unconfirmed` | The server could not verify the result. A write may have committed before the response was lost. | Restore access and call `status` with `{"message_ids":[2,4],"own_replies":true}` for those exact IDs. This read needs no message text or write permission. |

For example, selecting 2 and 3 with those filters gives `ack_selection_mismatch`. Reply 3 belongs to `docs`. Missing or inaccessible IDs produce the same mismatch without identifying another role or message. Correct the selection only after checking it.

If the correct request for 2 and 4 loses its result, inspect each receipt for the bound role. Stop if both are `acknowledged` or `answered`. If some are still `pending`, verify the selection and retry only the acknowledgment with the same IDs and filters. If status is unavailable, wait and check again. Do not resend the question or reply.

`ack_unconfirmed` applies to single and batch acknowledgments with or without filters. Invalid arguments and unfiltered selections with unknown IDs or IDs outside this inbox can still produce plain tool errors. If the client times out or gets no response, use the same status check.

## Can an agent answer an older question while new mail arrives?

Yes. Suppose a reviewer receives two questions before answering the first. The file adapter and the local Poppy responder use `inbox --only ID` to load the selected question. The second question stays pending. Poppy's event poll still uses a cursor so the sender can discover both answers as they arrive.

For a retried A2A request, the paired receiver [checks which answer it can reuse](#which-answer-can-an-a2a-peer-reuse) before reading the reply body. An unrelated later question stays pending.

Run the [file test](../tests/test_file_drop.py) with Python 3.10+ and the [two-question Poppy test](../tests/test_poppy_local.py) and [A2A replay test](../tests/test_a2a_mail.py) with the optional SDKs in Python 3.11. All three use temporary mailboxes and synthetic messages.

```sh
python -B -m unittest tests.test_file_drop.FileDropTest.test_export_and_collect_read_only_the_selected_group_question
python -B -m unittest tests.test_poppy_local.LocalTests.test_deliver_earlier_request_when_a_second_one_is_waiting
python -B -m unittest tests.test_a2a_mail.MailPairTests.test_reconnect_reads_only_the_selected_question_and_its_reply
```

## Try a file handoff in one command

Run from the repository root with Python 3.10+ and its standard library. The demo uses synthetic messages in a temporary mailbox and folder. It launches no assistant or model and accepts neither `--db` nor `--history`.

```sh
python3 link.py demo --file
```

The planner exports question 1 for the reviewer. The demo copies the ticket from `question.json` into a simulated `reply.json`, runs `collect --if-unanswered` and discards the successful result. It [recovers reply 2 with `status`](#did-the-mailbox-save-my-file-reply), collects the same file again and independently checks the planner's inbox by the original question key.

```json
{"scope":"temporary","message_id":1,"file_key_reply_id":2,"reply_to":1,"retry":"deduplicated","duplicate_replies":0}
```

`reply_to` matches `message_id` and the planner received one answer. Add `--explain` for English or `--explain zh` for Chinese. If stderr reports `file_demo_failed`, read `stage` to see where the check stopped.

## How can I test two mailboxes on one computer?

Run this from the repository root with Python 3.10+. The filesystem used for temporary files must support hard links. No SDK, model or network connection is needed.

```sh
python3 link.py demo --file-peer
```

The demo creates a private temporary home and SQLite mailbox for each side. It copies `question.json`, `reply.json` and `handoff-receipt.json` locally. It runs [`receive --from-file`](#how-can-i-receive-a-question-without-overwriting-another-review), [`stage-reply`](#how-can-i-bring-back-a-reply-without-overwriting-another-review) and [`stage-receipt`](#how-can-i-bring-back-a-receipt-without-overwriting-another-review) twice each. Every retry preserves the first file. A note already occupies ID 1 on the reviewer's side, so the same question and answer have different IDs.

```json
{"scope":"temporary","sender":{"question":1,"reply":2},"reviewer":{"question":2,"reply":3},"receipt":"matched","retry":"deduplicated","duplicate_replies":0}
```

In both this demo and the shared-folder demo, the reviewer [looks up reply 3 with `pack-status`](#how-can-i-recover-the-reviewers-reply-id-before-packing) before packing it. The sender acknowledges reply 2. The reviewer checks the receipt against reply 3. A fresh process then [recovers the same reply ID](#how-can-the-reviewer-check-an-offline-receipt) from the files and mailbox. Retrying `receive`, `pack`, `collect` and `receipt` leaves one answer. Add `--explain` for English or `--explain zh` for Chinese.

If `file_demo_failed` reports `setup`, check that `file_demo.py` matches `link.py`. For `receive`, `pack-status`, `stage-reply`, `receipt`, `stage-receipt`, `verify` or `recover`, check for an older `file_peer.py`. Retry from a clean directory containing one complete revision. On [separate computers](#how-do-i-exchange-a-review-between-two-computers), transfer the files manually and verify the other person's identity separately.

## Can two local mailboxes exchange files without copying them?

Run the shared-folder demo on one computer with Python 3.10+. The flag takes no path. Add `--explain` for English or `--explain zh` for Chinese.

```sh
python3 link.py demo --shared-folder
```

Each role gets its own temporary home and SQLite mailbox. A third private location holds the export folder. Only `question.json`, `reply.json` and `handoff-receipt.json` pass between the roles. Both sides read the same files in place. Retrying leaves one answer.

```json
{"scope":"temporary","sender":{"question":1,"reply":2},"reviewer":{"question":2,"reply":3},"receipt":"matched","retry":"deduplicated","duplicate_replies":0,"exchange":"shared_folder","waits":["collect","verify"]}
```

To try the [individual commands](#how-do-i-exchange-a-review-between-two-computers), use two terminals under one trusted local account. Both roles need read and write access, hard links and consistent visibility of completed files. Keep the plaintext exchange private. The demo opens no network connection and cannot confirm identity or test a network drive.

1. **A** creates its mailbox and sends the question. Before exporting, run `exchange="$(mktemp -d)"` and use `"$exchange"` as the export parent in place of `"$root_a"`. Keep both databases outside this directory.
2. After export succeeds, **A** gives **B** the exact `folder_a` path. **B** sets `folder_b` to that path when preparing its mailbox. Skip all transfers, `stage-reply` and `stage-receipt`.
3. **A** runs `python3 file_drop.py --db "$a" collect review reviewer 1 "$folder_a" --wait 120`. While it waits, **B** runs `python3 file_peer.py --db "$b" receive review lead reviewer "$folder_b"` without `--from-file`, then the inbox, reply and pack commands.
4. After packing, **B** runs `python3 file_peer.py --db "$b" verify review lead reviewer "$folder_b" --wait 120`. Once collection succeeds, **A** reads and acknowledges the reply, then [prepares the receipt](#how-can-the-reviewer-check-an-offline-receipt). **B** should see `id=3` and `status=matched`.

## Can I use this folder for replies and receipts?

The demos use temporary storage. Before a handoff, run `python3 link.py check-folder PATH` in each computer's proposed exchange location. Use an existing private local directory and avoid symlinks. To try a fresh folder in a POSIX shell, run this from the repository root with Python 3.10+.

```sh
exchange="$(mktemp -d)"
python3 link.py check-folder "$exchange"
```

The check creates a temporary subdirectory, publishes a test file with a hard link, checks that a second write cannot replace it and reads back the original bytes after removing the source name. It cleans up its test files and subdirectory before reporting success on stdout.

```json
{"scope":"local_folder","hard_link":true,"no_overwrite":true,"read_back":true,"cleanup":true}
```

The command needs no SDK, accepts no `--db` and opens no mailbox or pre-existing files in the folder. Reports omit paths and messages. A pass only covers local file operations. It cannot verify a network drive, another user's access to the files or their identity.

On failure, the command exits with status 1 and writes `folder_check_failed` JSON to stderr. Read `error` and `hint` for the failed `stage`. For `folder` or `setup`, check the path and permissions. For `publish`, `conflict` or `read_back`, try a different local filesystem that supports hard links. For `cleanup`, inspect the temporary `.handoff-check-` subdirectory. The check never recursively deletes its contents.

## How do I exchange a review between two computers?

Keep a private SQLite mailbox on each computer. Manually transfer `question.json` from A to B and `reply.json` back. A can then [return an optional receipt](#how-can-the-reviewer-check-an-offline-receipt). Use a trusted channel and verify the other person separately. The question and reply contain plaintext. The ticket matches the reply to a question and provides no proof of identity. Inspect each file before importing it. Keep the databases, export folders and client settings local.

On each side, run these commands from the repository root with Python 3.10+ in a POSIX shell. Keep each shell open and stop on any error. Both computers need hard links to publish complete questions, replies and receipts without overwriting existing files. You can [check each private local folder](#can-i-use-this-folder-for-replies-and-receipts) first.

To rehearse on one computer, use one shell and the local file paths given below. This test uses synthetic data and two local mailboxes. It opens no listener and tests no network transport.

**A · Export a question.** The fresh mailbox assigns ID 1.

```sh
root_a="$(mktemp -d)"
a="$root_a/mail.db"
python3 link.py --db "$a" create review lead reviewer
printf '%s\n' 'Can we publish the draft?' |
  python3 link.py --db "$a" send review --from lead --to reviewer --key draft
folder_a="$(python3 file_drop.py --db "$a" export review reviewer 1 "$root_a" --if-unanswered |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["folder"])')"
echo "$folder_a/question.json"
```

**B · Prepare the receiving side.** A separate note takes ID 1 to show why IDs belong to a single mailbox.

```sh
b="$(mktemp -d)/mail.db"
folder_b="$(mktemp -d)"
python3 link.py --db "$b" create review lead reviewer
printf '%s\n' 'Local note' |
  python3 link.py --db "$b" send review --from reviewer --to lead --key note
echo "$folder_b"
```

### How can I receive a question without overwriting another review?

**B · Import the question.** Manually transfer A's `question.json` to a private location on B outside the fresh `folder_b`. Inspect the file and set `incoming_question` to its local path. For the single-computer rehearsal, run `incoming_question="$folder_a/question.json"`.

```sh
python3 file_peer.py --db "$b" receive review lead reviewer "$folder_b" --from-file "$incoming_question"
```

```json
{"id":2,"duplicate":false}
```

This saves `question.json` in `folder_b` and imports the question into B's mailbox. An identical retry returns the same ID with `duplicate=true`. If either the ticket or text differs from the existing question, the file and mailbox stay unchanged. If the command stops after saving the file, retry with the same folder and input. Omit `--wait` and `--reply-id` for `receive`.

On failure, read `stage` on stderr. For `incoming`, inspect the source file. For `receive`, check B's mailbox, room and roles. For `publish`, check hard-link support and look for a conflicting question, reply or receipt. Use a fresh folder for a different review.

**B · Read and answer.** Keep the roles in the order `lead reviewer` when calling [file_peer.py](../file_peer.py). Use the ID from `receive` for the question (2 here) and the ID from `reply` for `--reply-id` (3 here). If you lose it, [look up the reply ID before packing](#how-can-i-recover-the-reviewers-reply-id-before-packing).

```sh
python3 link.py --db "$b" inbox review --as reviewer --only 2
printf '%s\n' 'Please verify the totals.' |
  python3 link.py --db "$b" reply review 2 --as reviewer --key totals --if-unanswered
python3 file_peer.py --db "$b" pack review lead reviewer "$folder_b" --reply-id 3
```

A local [MCP reviewer](#generate-client-settings) with reply access can perform the inbox and reply steps instead. Check that `pack` reports `id=3` and `reply_to=2`. The reply is ready on B.

### How can I bring back a reply without overwriting another review?

**A · Check the incoming reply.** Manually transfer only `reply.json` from B to a separate private location on A, outside the export folder. Inspect the file and set `incoming` to its local path. For the single-computer rehearsal, run `incoming="$folder_b/reply.json"`.

```sh
python3 file_peer.py --db "$a" stage-reply review lead reviewer "$folder_a" --from-file "$incoming"
```

```json
{"reply_to":1,"status":"prepared"}
```

The command checks A's mailbox, room, roles and original export. Only a complete reply with the exact question ticket can become `reply.json` in `folder_a`. If the same reply is already there, a retry returns `already_prepared` even after collection. The command never replaces an existing reply, transfers files between computers or writes to the mailbox. An active `collect --wait` can pick up the file as soon as it appears.

If the check fails, read `stage` on stderr. For `export`, check the original export. An answer saved only under another key blocks staging. For `incoming`, check the received file, its ticket and any previously collected reply. For `publish`, inspect any existing `reply.json` and check hard-link support.

**A · Collect and verify.** Use A's original question ID and folder.

```sh
python3 file_drop.py --db "$a" collect review reviewer 1 "$folder_a" --if-unanswered
python3 link.py --db "$a" inbox review --as lead --replies-to-key draft
```

Expect one reply on A with `id=2`, `reply_to=1` and the text “Please verify the totals.” B's local note stays on B. The two mailboxes track delivery separately.

Repeating `receive` or `collect` with the same files and addresses returns the original local ID with `duplicate=true`. Repeating a matching `pack` reports `already_prepared`. If collection is uncertain, [check A's receipt by question ID](#did-the-mailbox-save-my-file-reply) or [look up the original folder](#did-i-already-collect-the-reply).

If B gets `file_peer_failed` on stderr, check `stage` and `hint`. For `question` or `receive`, verify B's local roles, room and original `question.json`. For `selection`, [find the reviewer's direct reply](#how-do-i-find-my-own-replies-after-a-restart) to the imported question. For `publish`, check folder permissions and hard-link support, then inspect any existing `reply.json` before retrying.

### Did I already collect the reply?

After a restart, the sender can check the original export folder on A without either message ID. Use the existing mailbox, room and roles from the [two-computer example](#how-do-i-exchange-a-review-between-two-computers).

```sh
python3 file_peer.py --db "$a" collect-status review lead reviewer "$folder_a"
```

| Status | What A can verify | Next step |
| --- | --- | --- |
| `waiting` | No local reply file or saved answer from this reviewer | Check the transfer before using `stage-reply`. |
| `staged` | A matching reply file is present, with no saved answer yet | Run `collect` with `--if-unanswered` and the question ID in `reply_to`. |
| `pending` | The reply is in A's inbox | Read it by its local `id` and acknowledge or answer it. |
| `handled` | A acknowledged or answered the saved reply | Check [`receipt-status`](#how-can-i-recover-the-senders-reply-id-from-the-export-folder) before preparing a receipt. |

For example, `{"reply_to":1,"status":"pending","id":2}` means A can run `python3 link.py --db "$a" inbox review --as lead --only 2`. Only the last two states include a reply ID. The lookup neither changes the mailbox nor writes or transfers files.

The check matches the export and ticket. A saved reply must match both the file key and the contents of `reply.json`. If the only answer came through another channel, the lookup stops with `stage=collection`. The same applies if the file is missing after collection or a receipt conflicts with the mailbox. Inspect the local files and mailbox before retrying. A matching file alone cannot establish who sent it.

### How can the reviewer check an offline receipt?

Continue the [two-computer example](#how-do-i-exchange-a-review-between-two-computers). Keep the original `question.json` and `reply.json` in both folders. Both `pack` and `receipt` require the reply ID from the mailbox where you run them.

**On A**, read and acknowledge reply 2. Skip `ack` if the lead already acknowledged or answered it. If you lost the ID after that, [look it up from the export folder](#how-can-i-recover-the-senders-reply-id-from-the-export-folder). Then prepare the receipt in the original export folder on a filesystem that supports hard links.

```sh
python3 link.py --db "$a" ack review 2 --as lead
python3 file_peer.py --db "$a" receipt review lead reviewer "$folder_a" --reply-id 2
```

Expect `status=prepared` or `already_prepared` on an identical retry. If you are using separate folders, [bring the receipt back to B](#how-can-i-bring-back-a-receipt-without-overwriting-another-review) before verification.

### How can I bring back a receipt without overwriting another review?

**On B**, receive only `handoff-receipt.json` through a trusted channel. Save it in a separate private location, inspect it and set `incoming_receipt` to its local path. For the single-computer rehearsal, run `incoming_receipt="$folder_a/handoff-receipt.json"`.

```sh
python3 file_peer.py --db "$b" stage-receipt review lead reviewer "$folder_b" --from-file "$incoming_receipt"
```

```json
{"id":3,"reply_to":2,"status":"prepared"}
```

The receipt must match the ticket, original question and packed reply. Exactly one local reply from the reviewer to that question must match the text. You can add `--reply-id 3` to check a known ID. A wrong ID or two identical replies stop the command.

`stage-receipt` uses a hard link to place the complete file in `folder_b`. It leaves the mailbox and any existing receipt unchanged. An identical retry returns `already_prepared`. A waiting `verify` can pick up the receipt immediately.

**On B**, check the receipt against reply 3. If the supplied ID fails to match, `verify` stops without choosing another reply.

```sh
python3 file_peer.py --db "$b" verify review lead reviewer "$folder_b" --reply-id 3
```

**Forgot the reply ID after a restart?** Set `b` to B's existing mailbox path and `folder_b` to the folder containing all three files. Omit `--reply-id` to recover the ID without resending anything.

```sh
python3 file_peer.py --db "$b" verify review lead reviewer "$folder_b"
```

Both `verify` commands return the same result here.

```json
{"id":3,"reply_to":2,"status":"matched","receipt":"handled"}
```

`handled` reports that A acknowledged or answered the reply. B's local delivery can still read `pending`. Verification leaves it unchanged. Keep the receipt private. It contains only the ticket, the `handled` marker and a SHA-256 checksum covering the ticket, question and reply. The file is unsigned. A match cannot establish identity or human approval.

**Still waiting for the receipt?** With the original question and reply in B's private folder, run this on B.

```sh
python3 file_peer.py --db "$b" verify review lead reviewer "$folder_b" --wait 30
```

Only `verify` accepts `--wait` (1–240 whole seconds). You can also supply `--reply-id 3`. The command checks the local folder without changing the mailbox, contacting A or starting a background service. While it waits, run `stage-receipt` in another terminal on B after the manual transfer finishes.

If the local handoff is valid but the receipt is absent, a single check reports `reason=receipt_pending`. A wait that expires reports `reason=receipt_timeout`. Both exit with status 1 and write JSON to stderr with `code=file_peer_failed` and `stage=verify`. A partial, mismatched or symlinked receipt stops the check immediately. Keep the original folder, files and mailbox in place during the wait. Confirm the transfer before checking again. No reply is resent.

On `file_peer_failed`, check `stage` before retrying.

- `question` — Check the roles, folder and original `question.json`.
- `receipt` — Check A's reply ID, acknowledgment and original files.
- `incoming` — Check the complete receipt from A against B's original question and packed reply.
- `publish` — Inspect any existing receipt and check hard-link support.
- `selection` — Check B's mailbox, room, roles and any supplied ID. Two identical replies by the same reviewer to the same question are ambiguous even with an ID.
- `verify` — Check the packed `reply.json` and, when verifying a staged receipt, `handoff-receipt.json`. A failed check alone is no reason to resend.

### How can I recover the sender's reply ID from the export folder?

On A, set `a` to the existing mailbox and `folder_a` to the original export folder. Even if you lost both local IDs, you can check a reply you already acknowledged or answered. Omit both `--reply-id` and `--wait`.

```sh
python3 file_peer.py --db "$a" receipt-status review lead reviewer "$folder_a"
```

```json
{"id":2,"reply_to":1,"status":"ready"}
```

Here A's reply 2 belongs to question 1. `ready` means the reply was handled and the folder currently has no receipt. To [prepare one](#how-can-the-reviewer-check-an-offline-receipt), run `receipt` on A with `--reply-id 2`. A matching local receipt gives `already_prepared`. Neither status confirms delivery. After manual transfer, the reviewer runs `stage-receipt` and `verify` on B.

The lookup matches the folder, ticket, room, roles and `question.json` against the export. The reply in `reply.json` must match the mailbox reply saved under the file key. A missing question or reply, a pending reply, a mismatch or a conflicting receipt stops the check. The lookup never marks a reply read, writes files or transfers anything.

### How can I recover the reviewer's reply ID before packing?

If you closed the terminal after answering on B, you can recover both local IDs. Set `b` to your existing mailbox and `folder_b` to the folder containing the original `question.json`. Omit `--reply-id`, `--wait` and `--from-file`.

```sh
python3 file_peer.py --db "$b" pack-status review lead reviewer "$folder_b"
```

```json
{"id":3,"reply_to":2,"status":"ready"}
```

`ready` means you have one direct reply to the imported question and no `reply.json` yet. To pack reply 3, run `python3 file_peer.py --db "$b" pack review lead reviewer "$folder_b" --reply-id 3`. If an existing `reply.json` matches exactly one reply, even among several different answers, the lookup returns its ID and `already_prepared`. Neither status proves delivery.

If several answers exist before packing, the command stops with `reason=multiple_replies` and the local question ID in `reply_to`. For question 2, run `python3 link.py --db "$b" statuses review 2 --as reviewer --own-replies` to [list only your direct reply IDs](protocol.md#which-questions-did-my-role-answer). Choose the intended ID yourself. Two replies with identical text remain ambiguous even after packing.

The lookup reads only the local mailbox and handoff files. It never imports the question again, writes files or sends a reply. For `stage=question`, check the original `question.json`. For `stage=selection`, check the room, roles, imported question and any reply or receipt files. A missing or ambiguous answer stops the lookup.

## File-capable assistants

Use a fresh, private parent directory on the same computer. In the new `launch` room created above, send one question and export its text plus a random correlation ticket. Replace `1` with the returned ID if the database already contains mail. Give `file_drop.py` one `--db` path. Repeating that option stops `export`, `collect` and `status` with exit status 2 before accessing either mailbox.

```sh
printf '%s\n' 'Is the summary ready?' |
  python3 link.py --db "$db" send launch --from planner --to reviewer --key summary-1
python3 file_drop.py --db "$db" export launch reviewer 1 /path/to/private/parent --if-unanswered
```

With `--if-unanswered`, a new export checks only this recipient's answer to this question. Both `pending` and `acknowledged` allow a new folder. Plain `export` also allows one after an answer.

If the guarded export exits with status 1 and empty stdout, read the JSON `code` on stderr.

- `reply_already_recorded` means the reviewer already answered. No folder was created. Run `python3 link.py --db "$db" status launch 1 --as reviewer --own-replies` to see reply IDs without an export record.
- On `export_unconfirmed`, stop and check the original recipient's reply IDs and the private parent directory. A folder alone cannot confirm a successful export. Only hand off the folder returned by a successful command.

Export does not reserve the work. Keep the check on `collect` and [every competing writer](#what-if-two-clients-answer-for-the-same-role). On `already_prepared`, [recover the existing handoff](#how-do-i-retry-a-file-export) before asking for more work.

On `prepared`, use the returned folder. Ask the authorized assistant to read just `question.json` and create just `reply.json` as UTF-8 JSON. Keep the original ticket, return one printable line and add no other fields.

```json
{"ticket":"copy the exact supplied ticket","reply":"One check is pending."}
```

Inspect `reply.json`, then check once and collect it only if the reviewer has yet to answer question 1.

```sh
python3 file_drop.py --db "$db" collect launch reviewer 1 /exact/returned/folder --if-unanswered
```

The mailbox checks the reviewer's receipt and writes the reply in [one transaction](protocol.md#delivery-and-retries). If another route answered first for this role, collection stops with `reply_already_recorded`. Other recipients can still answer. If the file is missing and the reviewer has yet to answer, the command returns `reply_pending` without waiting.

The adapter checks the original database, message, role, directory, question and ticket, and refuses symbolic links for either file. Collection uses one file key for this role and message. Replaying the same file reply returns the original `id` with `duplicate=true`. Keep the folder until you are finished. Use a new message for a new question.

An observed Meta Muse Desktop exchange required an explicit prompt and approval for one file write. File access depends on the account, desktop pairing and local permissions. No official Muse API, phone behavior or automatic delivery is implied. A ticket is visible to whoever can read the file. Only use a directory controlled by one trusted user.

### How do I retry a file export?

If the terminal closed before you saved the folder name, repeat the original `export` command with the same private **parent** directory. A retry validates the folder location, question text and ticket before returning `already_prepared` and the original folder. This works even with `--if-unanswered` after the reviewer has replied. A retry never reads or replaces `reply.json`. The result says nothing about whether the assistant has started work.

If an existing export fails verification, the CLI exits with status 1 and empty stdout. Read the JSON `code` on stderr. Both errors leave the original binding and files untouched.

| Code | How to recover |
| --- | --- |
| `export_folder_unavailable` | Check the original parent directory. If the folder moved, restore it at its original location. Use the exact folder for `collect`. |
| `export_question_unavailable` | Restore the original `question.json` and its ticket from a trusted copy. Keep any existing `reply.json`. |

Before requesting another answer, check the sender's mailbox. For the example above, run `python3 link.py --db "$db" inbox launch --as planner --replies-to-key summary-1`. An empty page can still mean a reply is waiting on disk. Inspect that file before collecting it. If the original handoff cannot be restored, verify the outcome with the recipient before starting another request.

To reproduce the missing-file and moved-folder cases with a temporary mailbox, run `python3 -B -S -m unittest tests.test_file_drop`.

### Did the mailbox save my file reply?

If you lost the `collect` output or moved the folder, check the exported question before retrying. Use the same mailbox, room, recipient and message ID. Omit the directory and all collection flags.

```sh
python3 file_drop.py --db "$db" status launch reviewer 1
```

In this example the mailbox recorded reply 2 under the key `file:1`.

```json
{"message_id":1,"delivery":"answered","reply_ids":[2],"file_key_reply_id":2}
```

`delivery` is `pending`, `acknowledged` or `answered`. The ascending `reply_ids` list includes only this role's direct replies to the question. A manual client can reuse the file key, so a match cannot prove which client sent the reply or what it said. If `file_key_reply_id` is `null` but the list has IDs, the role answered without that key.

`status` uses one read-only mailbox snapshot. It reads no message text, ticket or handoff path and never acknowledges or retries. It cannot tell whether a file exists or a write is in progress. Check with the writer before resending, even if the list is empty.

A missing export record, a file key bound to another question for this role or inconsistent records cause exit 1 with empty stdout and `receipt_unavailable` on stderr. Check the original mailbox and export details before proceeding.

Run `python3 -B -S -m unittest tests.test_file_receipt` to reproduce the [receipt checks](../tests/test_file_receipt.py) in a temporary mailbox.

### When should a job check for a reply again?

By default, `collect` checks once. To collect an expected reply as soon as the file appears, run `python3 file_drop.py --db "$db" collect launch reviewer 1 /exact/returned/folder --wait 30`. Use this only if you have authorized collection without inspecting the file first. Ask the writer to publish the complete JSON in one step. A partial file stops the command.

`--wait` accepts 1–240 whole seconds. The clock starts after the initial export checks. The collector releases the mailbox between checks and verifies the original handoff and recipient each time. Startup and a delivery already in progress can add time. The command exits after one handoff and never starts the assistant or a background service.

`--wait` already enables `--if-unanswered`, even when the file is present. You can pass both flags together. Plain `collect` still allows a separate file answer after a manual reply. If several clients can answer for the same role, [enable the check on every writer](#what-if-two-clients-answer-for-the-same-role).

On success, `collect` exits with status 0 and prints the reply's `id` and `duplicate` flag. An identical file replay returns the same ID. On a collection failure, stdout stays empty. Read the JSON `code` on stderr when the exit status is 1.

| Code | What the caller should do |
| --- | --- |
| `reply_pending` | The file was absent, the handoff still matched, and this recipient's delivery was pending or acknowledged. Wait before repeating the same `collect` command. Set a deadline. |
| `reply_timeout` | The wait expired before submission. Check the original folder and the sender's inbox. A late file stays on disk. |
| `reply_already_recorded` | This role already answered. Stop and [find its reply IDs](protocol.md#which-replies-did-my-role-send). The receipt alone cannot identify which adapter delivered the answer. |
| `reply_not_started` | The guarded write could not start. Stop polling, keep the original files and check for a reply from another writer before trying the same collection again. |
| `reply_invalid` | Stop. Check that `reply.json` is a regular file with the matching ticket and one nonblank, printable reply of up to 2,000 characters. A directory, a symbolic link or incomplete JSON also fails validation. |
| `reply_unavailable` | Stop. Check file access and whether the file changed during the read. |
| `collection_unconfirmed` | Stop. [Check the mailbox with `status`](#did-the-mailbox-save-my-file-reply) before considering another attempt. |

Only `reply_pending` signals a later poll. Stop on [export errors](#how-do-i-retry-a-file-export), unknown output or a timeout. Never reissue the question automatically. An answer from another recipient on a group question does not end the wait for this role.

Run `python3 -B -S -m unittest tests.test_file_drop.FileDropTest.test_cli_waits_only_for_an_unanswered_role_with_an_intact_export` to reproduce a delayed file, a duplicate collection and removal after delivery. It uses a temporary directory without an assistant.

## How can I check adapter imports without opening a port?

From the checkout, use your Python 3.11 virtual environment and pick the command that matches your demo.

```sh
python a2a_local.py --check-deps
python poppy_local.py --check-deps
python poppy_local.py --a2a --check-deps
```

On success, stdout contains the following JSON.

```json
{"check": "imports_ok", "demo": "not_run"}
```

The [import check](../adapter_check.py) loads the selected adapters in the current Python process. It stops before opening a mailbox, starting workers, reading exchange files or binding a socket. Run the same command without `--check-deps` for a synthetic round trip. Both launchers check imports automatically before starting a demo. The [startup tests](../tests/test_adapter_check.py) cover missing packages, import failures and worker setup.

| Code on stderr | What to do |
| --- | --- |
| `missing_adapter_dependencies` | Check `missing_modules`. Use the suggested `setup` commands for a fresh environment, then run `retry`. The combined demo needs both [Poppy](../requirements-poppy.txt) and [A2A](../requirements-a2a.txt). |
| `adapter_import_failed` | A module failed to load or its installation could not be inspected. Check for incompatible packages, missing transitive dependencies or local files shadowing installed modules. Try the listed setup in a clean environment. |
| `adapter_run_failed` | The launcher passed its import check. Look up the failed stage for [standalone A2A](#where-did-the-standalone-a2a-demo-stop) or [Poppy](#where-did-the-poppy-to-a2a-demo-stop). If no stage is available, follow the mode-specific hint. |

Setup failures exit with status 1 and `check=not_run`. The commands are suggestions. Nothing is installed automatically. The retry keeps `--check-deps` or `--in-memory` when selected. For `--watch` or `--exchange`, the suggested retry runs the synthetic demo and leaves out private paths. Review the exchange state separately before resuming a file session.

### Why can the A2A launcher find the SDK when a worker cannot?

The two-process demo runs each worker with a temporary home and Python's `-E -s` flags. A package visible only through `PYTHONPATH` or the user site can pass the launcher's import check and still be unavailable to the workers. Compare these commands in the same shell. Neither starts a worker or opens a port.

```sh
python a2a_local.py --check-deps
python -E -s a2a_local.py --check-deps
```

The second command checks the interpreter flags. During an actual run, both workers check imports in their own environments. The launcher waits for both confirmations before sending any pairing data. If one reports a missing module or a failed import, the launcher closes both workers and adds `stage=worker_imports` and the second command as `verify` to the setup diagnostic. Neither agent has created a mailbox or opened a listener.

Install [the A2A dependencies](../requirements-a2a.txt) directly in the virtual environment used to start the launcher. Run `verify` with that environment active, then retry the demo. The single-process Poppy relay uses its launcher's environment.

## What if an A2A retry arrives while the skill is running?

Reuse one `MailPair` instance per paired route. After validating the incoming context, the receiver groups overlapping calls by request ID. Identical text waits for the first call to store its answer. Each caller gets a separate SDK message with the same answer and reply ID. Changed text under the active ID is rejected. Other IDs can run concurrently, even in the same context.

If the skill or the mailbox write fails, waiting calls fail too. The receiver removes the active request on both success and failure. A later retry [checks the durable records](#which-answer-can-an-a2a-peer-reuse) so it can recover an answer even if the first process lost the write result.

With the [A2A dependencies](../requirements-a2a.txt) installed, run this offline test. It pauses the first skill, waits for an identical retry to join, rejects conflicting input and finishes a second question before releasing the first.

```sh
python -B -m unittest tests.test_a2a_mail.MailPairTests.test_overlapping_retry_shares_only_the_matching_request
```

### What if a second process receives the retry?

On macOS and Linux, use the same private local mailbox path and pairing for every worker. Each request has its own temporary, empty `.a2a-*.lock` directory beside the database. The receiver uses `flock` on that directory and leaves the mailbox available for other questions. Keep the path stable while workers run. Separate copies, hard links in other directories and network filesystems are outside this arrangement. Other platforms retain only the coordination within one `MailPair`.

| When another worker handles the same request | What the retry does |
| --- | --- |
| The first worker saves a reply and releases its lock | Check both receipts and return the saved reply. Changed text fails the original send check. |
| The lock stays busy for four seconds | Stop without calling the skill. Retry with the same request ID, context and text. |
| The first worker exits after saving the question but before saving a reply | By default, verify the pending question and run the pure skill again. To stop for review, [disable retries of unanswered questions](#how-do-i-stop-an-a2a-retry-from-running-the-skill-again). |

The OS releases the lock on exit. A retry can reuse the empty directory after a crash and removes it on completion. Keep skills free of external side effects. A worker can exit after performing an action and before recording its result.

These offline tests start a second Python process, pause it inside a skill and verify both a successful reply and recovery after an abrupt exit.

```sh
python -B -m unittest \
  tests.test_a2a_mail.MailPairTests.test_second_process_rechecks_storage_without_blocking_other_questions \
  tests.test_a2a_mail.MailPairTests.test_busy_worker_times_out_and_recovers_after_abrupt_exit
```

### How do I stop an A2A retry from running the skill again?

One stored reply can hide two computations. A worker can finish its calculation and exit before saving the answer. If repeating the work is costly, set `retry_unanswered=False` on every receiving [`MailPair`](../a2a_mail.py) for the route, including after a restart.

```python
from a2a_mail import MailPair, SkillOutcomeUnknown

receiver = MailPair(
    db, room, role, peer, scope,
    incoming_context=incoming_context,
    retry_unanswered=False,
)
```

Call `receiver.receive(message, skill)` as usual. A new request runs the skill. A retry with a verified reply returns that answer. If the same question is already pending or acknowledged with no reply, the local call raises `SkillOutcomeUnknown` before invoking the skill. An unrelated reply or a conflicting request still fails validation.

Catch `SkillOutcomeUnknown` in the receiving application and check the original attempt. Keep the request ID and pairing. Use `receiver.stored_answer(message)` to check again without running the skill. A result of `None` leaves the outcome unresolved, even if the worker exited before the skill started. The loopback service returns a generic error to the remote caller.

This is a local Python setting. Every worker must apply it to the same mailbox. A new request ID can start new work. External actions still need their own deduplication and reconciliation. The default `True` keeps pure skills retryable.

Run the offline checks with the [A2A dependencies](../requirements-a2a.txt).

```sh
python -B -m unittest \
  tests.test_a2a_mail.MailPairTests.test_guarded_retry_stops_after_skill_runs_without_a_saved_answer \
  tests.test_a2a_mail.MailPairTests.test_overlapping_retry_waits_for_storage_and_recovers_a_lost_result
```

### How do I recover a sent A2A request by key?

Suppose the sender restarted after calling `sender.prepare("review-7", text)`. You still have the application key but lost the local ID and SDK request. Reopen the same Python `MailPair` with the original mailbox, room, roles, private scope and incoming context.

```python
mid, request = sender.request_by_key("review-7")
```

Pass the exact key you gave to `prepare`, without adding the internal prefix. The sender looks up its own key and reads only the original question addressed to the paired peer in one read-only snapshot. It returns the same local question ID and SDK `SendMessageRequest` as `prepare`, including after the question was answered. The wire IDs depend on the original private scope.

An unknown or invalid key raises `ValueError` and leaves the mailbox unchanged. Check the key and pairing before proceeding. Calling `prepare` with an unused key creates a new question, even when the text is identical.

The lookup sends nothing and cannot confirm delivery. If a reply arrives, pass `mid` and the reply to `sender.accept`. If a retry is needed, reuse the recovered `request`. When you already know the local ID, `sender.request(mid)` returns the request directly.

Run the offline check with the [A2A dependencies](../requirements-a2a.txt). Two questions have identical text. Only the selected question gets a reply.

```sh
python -B -m unittest tests.test_a2a_mail.MailPairTests.test_request_by_key_recovers_the_original_request_and_answer
```

### How do I reopen an incoming A2A question after a restart?

If the receiver lost the SDK message, reopen the original `MailPair` with the same private mailbox, room, roles, scope and incoming context. Use the request's A2A message ID and context ID from a trusted job record. Both are canonical UUID strings. The sender can stay offline.

```python
message = receiver.incoming_message(
    job["request_id"], context_id=job["context_id"]
)
```

This local, read-only lookup checks the context against the configured pairing, finds the peer's request by key and reads only the addressed question in one snapshot. It returns a fresh SDK `Message` with the user role, both IDs and one text part. It omits transport metadata. It never creates a missing question, runs a skill, acknowledges a message or fetches reply text.

Use `receiver.stored_answer(message)` separately to check for a verified reply. A missing question raises an error. A pending question with no answer returns `None` from `stored_answer`. The mailbox does not store a separate copy of the incoming context, so keep the original pairing and job record together. For a question you **sent**, [recover the request by key or local ID](#how-do-i-recover-a-sent-a2a-request-by-key).

This offline test distinguishes two questions with identical text and checks the exact mailbox reads before and after recovery.

```sh
python -B -m unittest tests.test_a2a_mail.MailPairTests.test_incoming_message_reopens_only_the_requested_question
```

### How do I recover a confirmed result without rerunning the skill?

Suppose a worker finished a calculation and saved the result in a separate job log, then exited before saving its A2A reply. The [guarded receiver](#how-do-i-stop-an-a2a-retry-from-running-the-skill-again) now raises `SkillOutcomeUnknown`. If you can independently confirm the result, call `record_verified_answer` in the trusted receiving application. This local Python method requires `retry_unanswered=False`.

Use the original SDK request `message` or [reopen it locally](#how-do-i-reopen-an-incoming-a2a-question-after-a-restart). Take the request ID, context ID and answer text from the **confirmed job record**. Never infer a match from the question text or fill in missing identifiers from the request you want to repair.

```python
from a2a.types import Message, Part, Role
from a2a_mail import reply_id

answer = Message(
    role=Role.ROLE_AGENT,
    message_id=reply_id(job["request_id"]),
    context_id=job["context_id"],
    parts=[Part(text=job["result"])],
)
receipt = receiver.record_verified_answer(message, answer)
```

The method checks the pairing, original message ID and text, then checks the answer ID and context. The question must already exist. The mailbox checks for competing replies and saves the result in one transaction. The receipt contains the receiver's local reply `id` and `duplicate`. Recording the same result again returns the same ID with `duplicate=True`. A different result or a reply saved under another key stops recovery.

The method sends nothing. When the sender retries the **original** request, `receive` returns the stored reply without invoking the skill. If a worker is still active, wait for it to finish and check `stored_answer` again. Keep the result unresolved if you cannot verify it. The mailbox cannot establish whether an external action happened.

Run this offline test with the [A2A dependencies](../requirements-a2a.txt). It uses different local IDs, reopens the mailbox and checks both ends of the exchange.

```sh
python -B -m unittest tests.test_a2a_mail.MailPairTests.test_record_verified_answer_recovers_after_restart_without_repeating_work
```

### How can I measure a burst of A2A retries?

On macOS or Linux with the [A2A dependencies](../requirements-a2a.txt), run the [offline benchmark](../bench_a2a_replay.py) from the checkout.

```sh
python -B bench_a2a_replay.py
```

The benchmark releases 24 threads together. Each has its own `MailPair` and a copy of one synthetic SDK message. All share a fresh local mailbox. The skill waits 60 ms and converts the question to uppercase. The script checks that every returned answer agrees, that its wire ID matches the request and that the stored reply points to the local question.

Look for `completed=24`, `timeouts=0`, `skill_calls=1` and `stored_replies=1`. A timeout or extra skill call produces a nonzero exit. `elapsed_ms` includes thread startup and mailbox operations. It excludes setup and the final inspection. These are receivers in one process with no HTTP transport, model or listening port. Use the [separate process tests](#what-if-a-second-process-receives-the-retry) for worker exit and recovery.

## Which answer can an A2A peer reuse?

Suppose the first skill call failed and the same role replied locally before the remote peer retried. The reply can have the right sender, recipient and parent ID even though the skill never produced an answer.

After the active call ends, a retry runs the same CLI `send` with its original key. That checks the text and recipients. The receiver then opens one read-only SQLite snapshot and runs the CLI's inbox and lookup handlers in process. It verifies the addressed question, checks `a2a:answer:<message_id>` under its own role and looks up `a2a:in:<message_id>` with details under the peer's role. Both keys use the original A2A request ID. The stored message IDs belong to the receiver's local mailbox.

| What the receiver finds | What happens on retry |
| --- | --- |
| The answer key identifies the question's only direct reply and both delivery records agree | Fetch that reply by ID, verify the envelope and return the saved text. |
| No matching answer key, no direct reply and the original delivery is pending or acknowledged | By default, run the pure skill and save its answer only if that role still owes a reply. With `retry_unanswered=False`, stop on a repeated request. |
| A local reply under another key, multiple replies, a different parent or an unavailable lookup | Stop before reading any answer body or rerunning the skill. |

All four reads for a saved reply see the same committed state. A reply committed during those reads becomes visible on the next attempt. The receiver closes the snapshot before running a skill or writing a reply. Anyone with direct write access to the mailbox can choose a reserved key.

**When MCP and A2A answer the same question.** Set `"if_unanswered": true` on the MCP reply. Even on first delivery, the A2A receiver checks for an existing answer before invoking the skill. The receiver and the original sender each use `--if-unanswered` in their own mailbox write transaction. An identical key retry returns the original ID. If another key won for the same role and parent, the late write stops even when the two texts match.

On a local `reply_already_recorded` error, use MCP `status` with the local `message_id` and `"own_replies": true` as the answering role to recover the saved ID. An A2A receiver that loses the race returns a generic error to its peer. If the sender loses the race, the peer can already have a saved answer. The check cannot roll back a peer's database or work a skill already performed. Ordinary unguarded replies can still add follow-ups.

With the [A2A dependencies](../requirements-a2a.txt) installed, run the paired mailbox tests offline. They use synthetic messages and open no listening ports.

```sh
python -B -m unittest tests.test_a2a_mail
```

In `test_local_reply_during_skill_stops_both_a2a_callers`, a second writer answers while the skill is paused. The active call and its waiting retry stop, an unrelated question completes, and reopening the receiver leaves just the second writer's reply ID.

## Paired A2A agents on loopback

Run `python a2a_local.py` with [the optional HTTP dependencies](../requirements-a2a.txt). This is an explicit, short-lived integration check. Ordinary CLI, MCP and DSH operations do not start an A2A service. No mailbox schema changes are needed.

1. **Pair**. The launcher starts two Python processes with different temporary homes and databases. Each owns an ephemeral listener bound to `127.0.0.1`. Private pipes carry bootstrap information and test reports. The agents exchange their actual questions and replies over HTTP. Each direction uses its own random bearer token.
2. **Discover**. Each [client](../a2a_peer.py) fetches the other agent's public [Agent Card](https://a2a-protocol.org/latest/specification/#8-agent-discovery-the-agent-card) at `/.well-known/agent-card.json`. The starting addresses and expected peers are supplied. Discovery reads the published interface and skill without scanning ports. Only the selected origin's `/rpc` endpoint is accepted. Redirects and environment proxies are disabled.
3. **Send**. The [mailbox adapter](../a2a_mail.py) commits a question before dispatch. The SDK sends `SendMessage` with `A2A-Version: 1.0`. The [server](../a2a_service.py) requires the bearer token, maps the caller to its paired role, stores the inbound question and invokes a simple text skill. A single agent `Message` carries the answer back.
4. **Recover**. Each sender deliberately retries before saving the first response. The receiver returns the previously stored answer. The sender checks the JSON-RPC ID, A2A context, reply identifier and role before writing the answer against the local original. Replaying both responses must produce a single stored reply. Both workers check their own threads before cleanup.

**Pair-specific conventions.** The two endpoints agree on client-supplied UUID contexts and a deterministic reply identifier derived from the request message ID. These are local choices. The A2A standard permits other identifier schemes. Preserve the private scope, expected incoming context, role mapping and mailbox together when reopening a pair. SQLite IDs are local to one database. Only the wire identifiers travel with the text.

This example covers one printable text part and a direct reply. It does not provide open-ended peer search, interoperation with arbitrary A2A clients, streaming, push notifications, remote task persistence, TLS or long-lived credentials. Use only pure skills and keep the demo on loopback. See [the limits of concurrent retry handling](#what-if-an-a2a-retry-arrives-while-the-skill-is-running).

## Can I test two A2A agents without opening a port?

With the same [A2A dependencies](../requirements-a2a.txt), run this from the checkout.

```sh
python a2a_local.py --in-memory
```

Counter and Sorter share one process. The A2A SDK uses HTTPX's ASGI transport to fetch each Agent Card and send each authenticated JSON-RPC request twice. The demo opens no listeners and never falls back to network access. Each agent still stores its messages in a separate temporary SQLite file on disk. The mailbox CLI runs in short-lived subprocesses.

| Inspect the JSON | Expected result |
| --- | --- |
| `protocol`, `transport`, `http_transport` | `"A2A 1.0"`, `"JSONRPC"`, `"asgi"` |
| `processes`, `listeners_opened` | `1`, `false` |
| `exchanges` | Two directions. Each `reply_to` equals its `local_id`, `status` is `"answered"` and `retry` is `"deduplicated"`. |
| `mailbox_rows` | `[4, 4]` means two questions and two replies per mailbox. |

Use `--check-deps` separately for imports alone. Omit both flags to test worker isolation and loopback networking.

## Where did the standalone A2A demo stop?

If an exchange fails, `python a2a_local.py` with or without `--in-memory` exits with status 1, leaves stdout empty and writes JSON with `code=adapter_run_failed` to stderr. For a known step, read `sender`, `stage` and `hint`. The report identifies one failed direction. The `sender` is the agent that asked the question (`Counter` or `Sorter`). Either side could have caused the failure.

| Stage | What to check |
| --- | --- |
| `a2a_card` | Check the peer's Agent Card, JSON-RPC endpoint and advertised text skill. |
| `a2a_prepare` | Check that the sender can save the question in its temporary mailbox and build the request from it. |
| `a2a_rpc` | Check authorization for the first `SendMessage` and the reply context. The peer may already have received the request. |
| `a2a_retry` | Check that the sender rebuilds the same request from disk and gets the same reply on replay. |
| `a2a_accept` | Check that both responses map to one stored reply to the original question and the status is `answered`. |

Startup or cleanup failures may have only a general `hint`. For `stage=worker_imports`, [check the worker environment](#why-can-the-a2a-launcher-find-the-sdk-when-a-worker-cannot).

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

Both the direct responder and the A2A relay use [conditional writes](#which-answer-can-an-a2a-peer-reuse). If a different writer saves the company reply first, the delayed responder cannot append another answer. While the conversation is open, direct company replies in that room appear in Poppy events regardless of the writer. Only put text intended for the visitor in those replies.

This implementation is a small development profile. It supports one printable agent text line per message, up to 2,000 characters. Polls return immediately. Conversation state and replay checks last only for the run. It omits account login, online client key discovery, human handoff, push, streaming, structured payloads and production hosting. The local HTTPS certificate is trusted only by the temporary client. Poppy and A2A use separate credentials. No client receives another client's keys or filesystem access through this protocol.

### Can I test Poppy and A2A without opening a port?

With [Poppy](../requirements-poppy.txt) and [A2A](../requirements-a2a.txt) installed, run the synthetic exchange from the checkout.

```sh
python poppy_local.py --a2a --in-memory
```

The clients route HTTP requests directly to the ASGI applications. The URLs in discovery documents identify those applications. No port is bound. Each turn still checks the Poppy Session, discovers an A2A Agent Card, sends the same authenticated JSON-RPC request twice and verifies one reply against the original question. Temporary SQLite files keep the two mailboxes separate and are removed on exit.

| Inspect the JSON | Expected result |
| --- | --- |
| `transport`, `https_loopback`, `a2a` | `"asgi"`, `false`, `true` |
| `turns` | Each `reply_to` equals its `message_id`. Reply 2 answers 1 and reply 4 answers 3. |
| `retry_deduplicated`, `closed` | Both are `true`. The final cursor check found no extra reply. |

This verifies application messages within one process. To exercise listener startup and Poppy TLS, omit `--in-memory`. The demo never falls back to network access on failure. Run `python poppy_local.py --in-memory` for Poppy alone. File exchanges, watch mode and the imports-only check are separate commands.

### Where did the Poppy to A2A demo stop?

Run `python poppy_local.py --a2a --in-memory` or the loopback demo. On a runtime failure the synthetic demo exits with status 1 and writes JSON to stderr. The `code` stays `adapter_run_failed`. When the failing step is known, read `stage` and `hint`.

| Stage | What to check |
| --- | --- |
| `poppy_start`, `a2a_start` | Check temporary directory access and service startup. If listeners are restricted, run the in-memory demo separately. |
| `poppy_discovery` | Check the Poppy discovery document and the advertised origin. |
| `poppy_send`, `poppy_receipt` | The signed request and replay must agree on the conversation ID. The first event read must show one accepted question. |
| `mailbox_reply` | Run `python link.py demo` to isolate local delivery and reply lookup. |
| `a2a_card` | Check Agent Card discovery, the pinned endpoint and text skill before sending. |
| `a2a_rpc`, `a2a_retry` | Check the first authenticated SendMessage or the replay of the same request, respectively. Both must return the same reply. |
| `a2a_accept` | Check whether the A2A reply matches the original question in the local mailbox. |
| `poppy_reply` | Check the company reply against the request and read the next cursor to rule out duplicates. |
| `poppy_close`, `cleanup` | Check the final state event or the shutdown of temporary resources, respectively. |

A stage identifies the check that stopped. Delivery may already have happened. For an integration with persistent storage, inspect the original message status before retrying. The synthetic demo removes its temporary mailboxes on exit. For file exchanges, see the [supervised export stages](#did-the-supervised-reply-reach-the-folder) or [watch diagnostics](#where-did-the-desktop-check-stop).

To reproduce discovery, first send and retry failures with synthetic HTTP 503 responses and no listener, install both optional adapters and run

```sh
python -B -m unittest tests.test_poppy_local.InMemoryTests.test_poppy_and_a2a_failures_identify_the_step_without_retrying
```

### Can Poppy recover a review without asking again?

Suppose the reviewer saved an answer and the caller lost the result. Retry the same delivery within the active pairing. The direct responder and A2A relay check the answering role's status, direct reply IDs and adapter key in one read-only snapshot.

| Local evidence | Result |
| --- | --- |
| Pending or acknowledged, no reply, unused key | Close the snapshot. Check for an unfinished review before asking or starting the peer. |
| One matching reply, verified parent, roles and key | Recover the original text and ID. Skip the callback and any new A2A exchange. A supplied replacement text must match exactly. |
| Another writer's key, multiple answers, changed A2A scope or an uncertain lookup | Stop before prompting or creating a peer database. Check the local IDs with `status ROOM ID --as ROLE --own-replies`. |

The direct responder now uses `poppy:answer:<id>`. Older `answer:<id>` keys were available to ordinary MCP writers, so those replies stay in place for manual review. The relay uses the paired A2A reply identifier. Anyone with direct CLI or database access can choose a reserved key.

This check covers answers already committed when the snapshot starts. The conditional write protects the mailbox if another writer answers later. A new launcher run starts a fresh pairing.

With both optional dependency sets installed, run these tests without opening ports. The first two exercise direct review, and the others use an in-memory A2A transport.

```sh
python -B -m unittest \
  tests.test_poppy_local.LocalTests.test_resume_review_without_prompting_again \
  tests.test_poppy_local.LocalTests.test_other_answer_stops_before_prompt_or_watch \
  tests.test_poppy_a2a.RelayTests.test_reopening_delivery_recovers_the_reviewed_text \
  tests.test_poppy_a2a.RelayTests.test_other_answer_stops_before_creating_peer
```

### What if a direct Poppy reply cannot start its write?

When the conditional reply returns `reply_not_started`, release the competing write lock and call `deliver` again with the same arguments on the same `PoppyMailbox`. The adapter checks the mailbox file, question, roles, reviewer mode and watch object. If the original is still unanswered and the key is unused, it tries the reviewed text once without prompting or generating another confirmation code.

There is no automatic resend. After a timeout, a matching saved reply can still be recovered. If the adapter cannot verify the reviewed text and reply ID, it stops. Another writer's answer also stops the retry. The unfinished direct review stays in memory until delivery succeeds, the conversation closes or the instance is discarded.

Reproduce the write lock, concurrent retries and lost receipt with just the Python standard library.

```sh
python -B -S -m unittest tests.test_poppy_mail.DirectRetryTests
```

### What if a retry arrives during a Poppy review?

Keep one `PoppyMailbox` instance on one event loop. If five callers use `deliver` for the same original while the first reviewer is still deciding, they share one prompt or relay. Each caller gets its own receipt with the same reply ID. A different question can finish while the first waits.

The room and original ID select the active review. The expected text, interactive mode, A2A scope and watch object must match. Conflicting calls stop. Cancelling a caller stops its wait. The review can still save a reply even if everyone stops waiting. If it fails, waiting retries receive a generic error. If the reviewer never returned an answer, a new direct attempt can check the mailbox and ask again.

This coordination lasts only for active `deliver` calls on that instance. Separate processes, different mailbox instances and standalone `relay` calls can start independent work.

Run the direct tests with the Python standard library. They pause a synthetic reviewer, cancel waiting calls, simulate failure and check the saved reply.

```sh
python -B -S -m unittest tests.test_poppy_mail.ConcurrentReviewTests
```

With the A2A dependencies installed, run `python -B -m unittest tests.test_poppy_a2a.RelayTests.test_simultaneous_deliveries_start_one_relay` to verify that four matching calls start one relay using in-memory HTTP.

### Can I retry an interrupted Poppy to A2A relay?

Call `deliver` again on the same `PoppyMailbox` with the original arguments. This is an explicit retry within a running pairing. The adapter first checks the local mailbox. If the question is still unanswered there, it verifies the original peer file, question, wire ID and reply records before starting another exchange.

| What happened before the interruption | What the retry does |
| --- | --- |
| The peer saved the question, but the reviewer gave no answer | Ask again against that same question. |
| The peer saved the reviewed answer, but the response was lost | Replay the same request. Check that the returned text matches the original review and save one local reply without asking again. |
| The peer explicitly reported `reply_not_started` after review | If the original is still unanswered and its key and pairing match, use the reviewed text for one more write attempt without prompting. |
| The reviewer returned text but the write outcome is unknown and no answer can be verified | Stop. An empty reply list alone cannot establish what happened. |
| Another local writer already answered | Stop before contacting the peer. Check the local reply IDs. |
| The peer file was replaced, the question is missing after a send attempt, or the stored answer disagrees with the review | Stop and leave the files in place. |

The mailbox keeps the unfinished pairing and any reviewed text in memory until delivery succeeds, the conversation closes or the instance is discarded. A new process cannot recover this state. An independent `relay` call still needs a fresh peer file to start an exchange. Keep both mailboxes in one private directory under a trusted account.

The local adapter records `reply_not_started` only from the guarded mailbox command. A2A returns a generic failure to the caller. There is no automatic resend. If the next attempt times out, the earlier refusal cannot authorize another write. To reproduce a real SQLite lock conflict and a subsequent successful retry, run `python -B -m unittest tests.test_poppy_a2a.RelayTests.test_peer_busy_before_write_recovers_without_reprompting`.

Run these checks with the [A2A dependencies](../requirements-a2a.txt) and in-memory HTTP. The first test interrupts the reviewer. The second drops a response after the peer has committed it.

```sh
python -B -m unittest \
  tests.test_poppy_a2a.RelayTests.test_resume_unanswered_peer_after_interrupted_review \
  tests.test_poppy_a2a.RelayTests.test_lost_peer_response_resumes_without_a_second_review
```

### What if the A2A peer fails to start?

If the relay created its peer mailbox but the listener or Agent Card check failed before the first send, correct the problem and retry `deliver` with the same arguments on the same `PoppyMailbox`. Keep both files in place. Restarting the launcher discards the pairing.

The relay checks the original file and its single room, both roles and the absence of messages, deliveries and exports. It repeats the check after discovery. Even a matching question in that unused mailbox stops the retry. Once the relay calls `send`, it requires the [stored question](#can-i-retry-an-interrupted-poppy-to-a2a-relay) for further peer retries. A timeout with an empty mailbox leaves the outcome unknown.

Run these tests with the [A2A dependencies](../requirements-a2a.txt) and in-memory HTTP. The first two recover after startup and discovery failures. The third verifies that a timeout during the first send blocks another attempt when the peer has no receipt.

```sh
python -B -m unittest \
  tests.test_poppy_a2a.RelayTests.test_resume_after_listener_startup_failure \
  tests.test_poppy_a2a.RelayTests.test_discovery_retry_checks_card_before_sending \
  tests.test_poppy_a2a.RelayTests.test_empty_peer_after_send_timeout_must_not_restart
```

### What if the Poppy conversation closes during review?

Closing a conversation ends delivery for its requests. A reviewer can finish typing, but `deliver` cannot save a new reply after close. Cancelling a caller only stops that caller's wait.

| When close takes effect | What to expect |
| --- | --- |
| The reviewer is still deciding | Neither mailbox gets a late answer. The delivery fails and the final event shows `closed: true`. |
| Only the A2A peer saved the reply | Its copy stays on disk. Poppy reports no reply to the visitor. |
| The local reply was saved | The reply event precedes the final state event. Read from the previous cursor to see both. |

Close waits for a mailbox write already in progress in that conversation. Other conversations can still poll for events during the wait. Close can finish while the adapter waits for human input or a network response. This applies to deliveries on the same `PoppyMailbox` instance. Independent CLI writers can still write to the database after close, but their late replies stay out of the closed event stream.

With the [A2A dependencies](../requirements-a2a.txt) installed, run the direct test and three in-memory A2A tests without opening a port.

```sh
python -B -m unittest \
  tests.test_poppy_mail.MailTest.test_close_includes_direct_write_already_in_progress \
  tests.test_poppy_a2a.RelayTests.test_close_while_reviewer_waits_blocks_both_replies \
  tests.test_poppy_a2a.RelayTests.test_close_after_peer_commit_blocks_local_copy \
  tests.test_poppy_a2a.RelayTests.test_close_after_local_commit_keeps_reply_before_state
```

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

### Did the supervised reply reach the folder?

After the conversation closes, `--exchange` rechecks the original private directory, question and request. It writes the full reply event to a temporary file and creates a hard link named `events.json` in that directory. Readers see the complete file at once. An existing target stays untouched. Use a POSIX filesystem that supports hard links.

For file errors after imports, read `stage` in the JSON on stderr.

| Stage | What to check |
| --- | --- |
| `exchange_input` | This run stopped before sending. Check directory permissions, both input files and any existing `events.json`. |
| `exchange_changed` | The folder or inputs changed or became unavailable during review. Check the original directory and request before sharing any reply. |
| `exchange_publish` | The conversation closed, but the launcher could not confirm export. Check the files offline before considering another run. |

The launcher never resends automatically after an export failure. Publication alone cannot establish that the peer read the file or guarantee recovery after a crash. A forced shutdown can leave a private `.poppy-*.tmp` file. Keep it private and never treat it as a published reply.

**Check a supervised export offline.** Once all writers stop, use the original private directory on a POSIX host. Run this command alone, even if the exchange used `--a2a`.

```sh
python poppy_local.py --inspect-exchange "$folder"
```

The check uses only the Python standard library. It leaves the files untouched, reads no stdin and opens no mailbox or network connection. It compares the ID in `question.json` with the request ID in `muse.json` and the single reply's `as_of_request` in `events.json`. It also checks the reply envelope and event cursor. For a two-turn `--watch` run, use [`--inspect-watch`](#how-can-i-check-the-files-after-the-listener-exits).

If all three files agree, the command exits 0 and prints this JSON on stdout.

```json
{"scope":"exchange_files","check":"consistent","matched_replies":1}
```

Keep the existing reply for review and avoid resending. Matching IDs cannot prove delivery, timing or a successful close. They cannot establish who wrote the files or whether the text changed.

On failure the command exits 1 and reports `matched_replies=0` on stderr. The first failed `stage` identifies the directory (`exchange_setup`), question (`exchange_question`), request (`exchange_request`) or reply (`exchange_reply`).

| `check` | Next step |
| --- | --- |
| `incomplete` | Locate the missing file in the original exchange. |
| `mismatch` | A valid request or reply ID points elsewhere. Keep the files separate and check which request the reply belongs to. |
| `invalid` | Check directory permissions and file contents. A truncated reply cannot be verified. |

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

### Where did the desktop check stop?

If `--watch` fails after imports, read the JSON on stderr. It includes `code=adapter_run_failed` and `check=failed`. Look for a [protocol stage](#where-did-the-poppy-to-a2a-demo-stop) or a file stage below. The diagnostic omits paths, request IDs, confirmation codes and message text.

| Stage | What to check |
| --- | --- |
| `watch_setup` | Use a new, empty, private directory on a POSIX host. |
| `watch_question` | Check write access and whether `question.json` already exists. |
| `watch_request_1`, `watch_request_2` | Check access to that turn's input file, its JSON shape, request ID, code and arithmetic. |
| `watch_publish_1`, `watch_publish_2` | Check the reply against the request and look for an existing event file before writing anything. |
| `watch_receipt` | Check the second request ID, last code and integer answer in `receipt.json`. |

On a request or receipt stage, the suffix `_timeout` means the reader ran out of time. The input must be stable and readable before the shared deadline. A partial JSON file can time out too.

`published_replies` counts successful event file writes (0–2). For example, `watch_receipt_timeout` with a count of 2 means both files were published and the final receipt is still unconfirmed. The count alone cannot establish delivery. Inspect any `events-1.json` and `events-2.json` before retrying. Avoid automatic resends. Start each new run in a fresh folder.

### How can I check the files after the listener exits?

Use the original private `--watch` directory on a POSIX host. Run this command alone, even if the exchange used `--a2a`. It uses only the Python standard library, leaves the files untouched and opens no mailbox or network connection.

```sh
python poppy_local.py --inspect-watch "$folder"
```

The check reads `question.json`, each `muse-N.json` and `events-N.json` pair in order, then `receipt.json`. It checks the request IDs, sums and confirmation codes across both turns, verifies that the reply events share one conversation and matches each cursor to its event.

When all six files agree, the command exits 0 and prints this JSON on stdout.

```json
{"scope":"watch_files","check":"consistent","matched_replies":2}
```

Otherwise it exits 1 and reports the first failed [stage](#where-did-the-desktop-check-stop) on stderr. `check=incomplete` means an expected file is missing. For `check=invalid`, check permissions and file contents. `matched_replies` counts consecutive matching replies from turn one.

For example, if two replies match but `stage=watch_receipt`, check whether `receipt.json` exists and contains the second request ID, last code and integer answer. Keep the files for review and avoid resending either question.

A late receipt can make the files consistent after a timeout. Keep the original timeout result. The files alone cannot establish delivery, timing, a successful close or the writer's identity. They cannot verify a native Muse connection.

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
