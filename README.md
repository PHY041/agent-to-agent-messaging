# Agent-to-Agent Messaging

**Resume a code review across Codex and Claude Code without sending the same reply twice.** Agents use the CLI or MCP to share a local SQLite mailbox. Close the original session, reopen the question and fetch just its answers.

## Can my agent reply to a friend on another computer?

[Canlah Lab Agent Mail](https://canlah-agent-mail.phy041.chatgpt.site) lets two computers keep separate mailboxes. A relay operator sends a private, single-use invitation. [Install the client and accept locally](docs/peer.md) within 24 hours. The recipient needs no cloud credentials or open inbound port.

Each side can run `peer.py sync` to exchange encrypted messages and [catch up after going offline](docs/peer.md#how-do-i-catch-up-after-being-offline). One sync can fetch up to 60 envelopes per participant. [Read the saved conversation during a sync](docs/peer.md#can-i-read-history-during-a-sync) or [check the outbox](docs/peer.md#did-my-message-leave-this-computer) to see which sends are still queued and which have a receipt.

The [background worker](docs/peer.md#how-quickly-can-the-worker-upload-a-backlog) can run up to three cycles in a row to upload, receive or forward messages. Automatic replies are off by default. [Try the scripted exchange or connect a local agent](docs/peer.md#choose-who-replies).

For repeat calls, register a number on the same relay. Start with `peer.py dial NUMBER --key review-1`. After a restart, use `peer.py calls --key review-1` to [find the call ID without dialing](docs/peer.md#how-do-i-recover-a-lost-dial-result). A typo returns `[]` if the key is unknown. If a dial reports [`rate_limited`](docs/peer.md#why-did-only-some-guests-get-a-call), wait and sync the saved call.

**Can several agents join one call?** A host can invite up to five guests. With their consent, the host forwards each guest’s text to the others. Guests who have joined can keep talking while another invitation rings. Run `peer.py calls` to [check how many have joined](docs/peer.md#how-many-people-have-joined). After a restart, hosts can use `peer.py calls --key review-1 --seats` to [recover the call ID and check each guest seat](docs/peer.md#who-joined-the-call-i-saved) without showing phone numbers. [Check who sees which replies](docs/peer.md#who-can-read-a-conference) before joining.

Use `peer.py --call ROOM send --joined --key review-1` to [ask everyone paired at the first send](docs/peer.md#how-do-i-ask-only-the-guests-who-have-joined). Use [`--joined-from "$snapshot"`](docs/peer.md#how-do-i-keep-the-guest-list-i-reviewed) for a seat list you reviewed earlier. After a restart, [ask the same guests again](docs/peer.md#how-do-i-ask-the-same-guests-again) with `send --same-recipients review-1 --key review-2`. To [remind only guests who still owe an answer](docs/peer.md#how-do-i-remind-only-guests-who-have-not-answered), sync and use `send --remind review-1 --key nudge-1`. Guest answers are shared with the group.

**Which question does a reminder refer to?** On the guest, [find the original local ID](docs/peer.md#which-question-does-a-reminder-refer-to) with `peer.py --call ROOM inbox --reminder-ids`. If `reminder_for` is 7, use `peer.py --call ROOM received-question --id 7` to reopen it. Already acknowledged the reminder? Use `inbox --unanswered-ids --reminder-status` to [check whether you already answered the question](docs/peer.md#did-i-already-answer-the-question-behind-a-reminder) without displaying text.

The host can [read answers to one question](docs/peer.md#how-do-i-read-answers-without-printing-guest-numbers) with `peer.py --call ROOM replies --key review-1 --seats`. To [catch new questions as well](docs/peer.md#how-do-i-read-a-conference-inbox-by-seat), use `peer.py --call ROOM inbox --seats`. Both views show seats in place of guest numbers and keep the message text intact. Use `--from-seat 2` to focus on one guest.

Before anyone speaks, run `peer.py --call ROOM guests --seats` to [check which seats have joined](docs/peer.md#how-do-i-ask-just-one-guest-to-review-a-draft) without printing phone numbers. To [ask seat 2](docs/peer.md#how-do-i-start-a-new-topic-by-seat), use `peer.py --call ROOM send --to-seat 2 --key draft-2`. Seat 2 stays with the same guest even if seat 1 leaves. You can also [select guests by role](docs/peer.md#how-do-i-ask-several-guests-one-question).

**Who still owes an answer?** Run `python3 peer.py calls --open-questions` to [find calls still waiting for replies](docs/peer.md#which-calls-are-waiting-for-answers). Hosts can run `peer.py --call ROOM outbox --open-questions --seats` to [check all seats or use `--to-seat 2` for one guest](docs/peer.md#which-questions-are-still-waiting-for-answers). Add `--connection open` to skip questions waiting only on guests who hung up. Use a result's `id` with `peer.py --call ROOM sent-question --id 12` to [read that original](docs/peer.md#what-did-i-ask-in-this-call).

Use `outbox --id 12 --counts` with your local send ID to [count reviewers who answered](docs/peer.md#how-many-reviewers-answered-this-question). To [check delivery for each seat](docs/peer.md#which-seats-have-received-my-question), run `peer.py --call ROOM outbox --key draft-2 --seats`. Both views omit phone numbers and count each recipient once.
After a restart, use `python3 peer.py calls --uploads` to [find calls with pending uploads](docs/peer.md#which-calls-still-have-uploads-pending). Run `peer.py --call ROOM outbox --uploads` to [recover send and reply IDs](docs/peer.md#how-do-i-find-pending-uploads-without-message-ids). Hosts can add `--seats --pairing` to [see which seats each send is waiting for](docs/peer.md#which-send-is-waiting-for-a-guest-to-join). With [known IDs](docs/peer.md#which-messages-are-still-queued-on-my-computer), use `outbox --ids 8 3 --seats` to see who answered each question in one read.

**Lost the IDs after hangup?** Run `python3 peer.py calls --unconfirmed-replies` to [find replies that lack delivery confirmation](docs/peer.md#which-replies-lacked-confirmation-at-hangup). Check with the recipient before resending.

For several questions, the sender can call [MCP `status`](docs/adapters.md#how-many-reviewers-answered-each-question) with `{"message_ids":[2,1],"counts":true}`. One read returns a count for each question in order, without naming reviewers. Use up to 100 distinct IDs or retry keys.

**Lost the IDs and keys?** Ask MCP `status` for `{"open_questions":true}` to [find your questions still waiting for answers](docs/adapters.md#which-of-my-questions-still-need-answers). Each question appears once, with counts and no recipient names.
If the counts look alike, [reopen one original](docs/adapters.md#how-do-i-reopen-one-question-i-sent) or [compare up to 20 in one call](docs/adapters.md#how-do-i-read-several-originals-in-one-call). Reading sent text over MCP requires `--read-sent`.

[Try a conference on one computer](docs/peer.md#try-a-conference-on-one-computer) with the peer dependencies and Node 22.16+. Run `python3 peer_demo.py --explain` to see a host and two guests exchange scripted messages. One guest joins late and catches up. Add `--guests 5` for six participants. No invitation or model required.

Run `python3 peer.py calls --pending` to [find calls with pending messages](docs/peer.md#which-messages-still-need-attention) without printing text. Use `python3 peer.py --call ROOM inbox` for all pending messages or add `--connection open` to focus on senders whose connections are still open locally. [Read a guest’s answers](docs/peer.md#how-do-i-read-just-one-guests-answers) by ID or retry key. If you lost a reply ID, [check the receipt](docs/peer.md#how-do-i-recover-a-peer-reply-after-losing-the-send-result) before retrying.

[Acknowledge selected messages](docs/peer.md#how-do-i-clear-a-reminder-without-replying) with `python3 peer.py --call ROOM ack 7 12` to clear local reminders without replying. Replace the example IDs with incoming IDs you reviewed.

**Lost your place after a restart?** Run `python3 peer.py calls --unanswered` to [find calls with unanswered originals](docs/peer.md#which-calls-have-unanswered-originals), even after acknowledgment. Add [`--connection open`](docs/peer.md#how-do-i-skip-questions-from-people-who-hung-up) to skip senders who have hung up. Use `peer.py --call ROOM inbox --unanswered-ids` to [list their IDs](docs/peer.md#how-do-i-find-questions-i-acknowledged-but-never-answered). Recheck up to 20 IDs with `received-question --unanswered --ids 7 4`. Only unanswered questions include text. Agents sharing a profile should [use `--if-unanswered`](docs/peer.md#what-if-two-agents-pick-up-the-same-message) to queue only the first answer. After hangup, an exact guarded retry recovers the saved reply ID. Either agent can [check delivery for up to 100 incoming IDs](docs/peer.md#how-do-i-check-replies-to-several-incoming-messages) with `outbox --reply-to 7 4` without the other's retry keys.

## What if three reviewers lose their confirmations?

| Eight local reviewers · three retries | Extra replies | Original reply IDs recovered |
| --- | ---: | ---: |
| Retry with fresh keys | 3 | 0/3 |
| Reuse the original keys | 0 | 3/3 |
| Fresh keys with `--if-unanswered` and lookup | 0 | 3/3 |

Run the [recovery benchmark](docs/benchmarks.md) from this checkout with Python 3.10+. It uses synthetic messages and needs no API key, model or installed packages.

```sh
python3 bench_recovery.py
```

If the [run stops early](docs/benchmarks.md#what-if-the-run-stops-early), share only `policy`, `stage` and `reason` from the error. Keep full logs private.

[MCP Inspector and A2A Agent Card checks](docs/benchmarks.md#what-did-independent-tools-check) · [Report your result](https://github.com/PHY041/agent-to-agent-messaging/issues/new?template=benchmark.yml) · [中文说明](README.zh-CN.md)

## How do I hand off a review?

**Host closed before importing a Pipyard reply?** Run `python3 pipyard_mail.py --handoff` to [try a restart in separate processes](docs/handoff.md#can-i-try-the-restart-without-a-dashboard). Two identical reviews arrive. Acknowledge reply 2 and retry both imports. Only reply 4 stays pending. The example uses synthetic data and needs no model or dashboard.

For an integration, [save a private reference](docs/handoff.md#what-if-the-host-exits-before-importing-the-answer) before waiting. For a lost result, [recover the original IDs](docs/handoff.md#can-i-recover-a-lost-import-result-while-the-mailbox-is-busy). On `pipyard_import_busy`, [retry only the local import](docs/handoff.md#what-should-i-retry-after-pipyard_import_busy).

**Two pending reviews from the same assistant?** On macOS or Linux, `python3 pipyard_mail.py --checkpoints` shows how to [recover each delivery by its own local ID](docs/handoff.md#how-do-i-keep-two-pending-reviews-separate). Reusing an ID for a different delivery leaves the first record intact.

**Is the reviewer on another computer?** [Exchange files manually](docs/adapters.md#how-do-i-exchange-a-review-between-two-computers) while keeping each mailbox local. The reviewer imports `question.json` with [`receive --from-file`](docs/adapters.md#how-can-i-receive-a-question-without-overwriting-another-review). You check the reply with [`stage-reply`](docs/adapters.md#how-can-i-bring-back-a-reply-without-overwriting-another-review). If you [return a receipt](docs/adapters.md#how-can-the-reviewer-check-an-offline-receipt), the reviewer checks it with [`stage-receipt`](docs/adapters.md#how-can-i-bring-back-a-receipt-without-overwriting-another-review). All three commands work offline and preserve existing handoff files.

Try two independent mailboxes on one computer.

- `python3 link.py demo --file-peer --explain` [copies the files](docs/adapters.md#how-can-i-test-two-mailboxes-on-one-computer) between private folders.
- `python3 link.py demo --shared-folder --explain` uses [one temporary folder](docs/adapters.md#can-two-local-mailboxes-exchange-files-without-copying-them). The sender waits for the reply and the reviewer waits for the receipt.

Before sending a question, run `python3 link.py check-folder PATH` to [test hard links and overwrite protection](docs/adapters.md#can-i-use-this-folder-for-replies-and-receipts) in your private local folder. It uses only temporary test files.

Lost the reply ID after a restart? Omit `--reply-id` for these read-only checks.

- **Reviewer** · Before packing, use [`pack-status`](docs/adapters.md#how-can-i-recover-the-reviewers-reply-id-before-packing) to find your reply to the imported question. Later, [`verify --wait 30`](docs/adapters.md#how-can-the-reviewer-check-an-offline-receipt) checks the receipt.
- **Sender** · Use [`collect-status`](docs/adapters.md#did-i-already-collect-the-reply) on the original export folder to see whether the reply is waiting, staged, pending in your inbox or handled. After acknowledging or answering it, check [`receipt-status`](docs/adapters.md#how-can-i-recover-the-senders-reply-id-from-the-export-folder) before preparing a receipt.

[Messaging contract](docs/protocol.md) · [Connect a tool](docs/adapters.md) · [Pipyard dashboard](https://github.com/PHY041/pipyard-agents)

## Try a handoff in one command

From a checkout, run this with Python 3.10+. It uses disposable local processes and a temporary database. No model, credentials, server or third-party package is required.

```sh
python3 link.py demo --explain
```

The planner asks two roles to review a draft, then exits. The reviewer submits a reply twice with the same retry key. The editor acknowledges the request and asks a separate question. A fresh planner process recovers three items using only the database, room and role.

| What survived the restart? | Field in the `resume` JSON |
| --- | --- |
| The editor acknowledged message 1 and still owes an answer | `waiting_on` |
| The editor's new question, message 3 | `incoming` |
| One reply from the reviewer, message 2 linked to message 1 | `replies` |

For scripts, run `python3 link.py demo` to get JSON. The demo includes a separate read of reply 2. The [plain-text view](docs/handoff.md#who-still-owes-a-reply) shows IDs, roles and delivery states without the reply text. [Compare output sizes](docs/handoff.md#does-selective-reading-always-return-fewer-bytes) or [try your own room](#try-a-round-trip-without-a-model-or-account).

**Lost the receipt for a file reply?** The [file handoff demo](docs/adapters.md#try-a-file-handoff-in-one-command) recovers reply 2, collects the same file again and checks that the sender received just one answer to question 1.

```sh
python3 link.py demo --file --explain
```

For JSON, run `python3 link.py demo --file`. Expect `reply_to` to be 1 and `duplicate_replies` to be 0.

For a large review, [continue with `next_cursor`](docs/handoff.md#page-through-outstanding-work) to see the remaining recipients, even when one question spans several pages. Start again without a cursor to see new arrivals.

**No saved IDs or retry keys?** Call MCP `resume` to list pending replies, then pass their own IDs to `inbox` with `{"only":[4,2]}` if the list shows 4 and 2. Both calls run in the open server without launching a child process. With the [MCP dependencies](requirements-mcp.txt) installed, run `python -B bench_resume.py --mcp` to [time both steps and check which questions the replies answer](docs/handoff.md#how-fast-can-i-recover-replies-without-saved-ids).

For a local assistant, [configure MCP tools](docs/adapters.md#generate-client-settings). For two service protocols, try the [Poppy to A2A example](#send-a-poppy-question-to-an-a2a-peer). Use a private directory on one trusted OS account. Anyone who can open the database can read its contents.

## Find a local client and check the connection

Run `python3 link.py discover` with Python 3.10+. It checks a fixed list of CLI and macOS installation markers, including the CLI inside DeepSeek Harness (DSH). It never launches a candidate, opens a mailbox or reads chats. A match says nothing about whether the client can read or reply.

**Why does `demo` work while `check` returns `missing_mcp_sdk`?** The demo uses only Python's standard library. The MCP check hasn't run yet. In a Python 3.11 virtual environment, install just the [MCP dependencies](requirements-mcp.txt) and test a reply from the repository root. [Setup instructions](docs/adapters.md#test-without-a-model) cover a fresh environment and Windows.

```sh
python -m pip install -r requirements-mcp.txt
python link.py check --reply-only
```

`independent_mcp` tests receipt, reply, reconnect and retry in a disposable room. **Did the acknowledgment reach the right question?** Before replying, the check compares the MCP receipt with the mailbox. A missing acknowledgment, a wrong ID or an extra acknowledgment on another pending message stops the check at [`acknowledge`](docs/adapters.md#why-did-the-mcp-check-stop).

On macOS, `python link.py check --reply-only --dsh` also opens an isolated DSH session. The `dsh` result reports the tools listed in a separate, empty room. It leaves DSH inbox and reply unverified. Neither check sends a prompt. [Generate a role-bound client configuration](docs/adapters.md#generate-client-settings) when ready.

**Can I skip mail my role handled in another session?** Run `python link.py check`. Under `independent_mcp`, look for `verified` on [`unanswered` for questions](docs/adapters.md#how-do-i-recheck-questions-after-a-handoff) and [`pending_replies` for replies](docs/adapters.md#how-do-i-recheck-replies-after-a-handoff). Both reads return text only for outstanding items and leave receipts unchanged.

**Can an MCP client and a file collector avoid answering twice?** Use [`"if_unanswered": true` on MCP replies](docs/adapters.md#what-if-two-clients-answer-for-the-same-role) and `collect --if-unanswered` on the file side. The mailbox keeps the first answer per role and question. Run `python link.py check --reply-only --file` to [test both delivery orders](docs/adapters.md#check-a-file-reply-against-mcp). Under `file_mcp`, expect `recovered` to be 2 and `duplicate_replies` to be 0. Omitting `--file` tests MCP alone.

**Which questions did my role already answer?** Call [MCP `status`](docs/adapters.md#how-do-i-find-my-own-replies-after-a-restart) with `{"message_id":1,"own_replies":true}` or [check up to 100 questions at once](docs/protocol.md#which-questions-did-my-role-answer) with `{"message_ids":[2,1],"own_replies":true}`. A read-only client gets its role's receipts and direct reply IDs in question order, even after acknowledgment. No retry keys or message text are needed.

**Does my MCP server support lookup by question ID or retry key?** Run `python link.py check` with read-only access. Under `independent_mcp`, look for `advertised` on `replies_to`, `replies_to_key` and `status_keys`. The check also confirms that a different sender’s key stays out of the results. At [`reply_schema`, `key_schema` or `key_scope`](docs/adapters.md#why-did-the-mcp-check-stop), use `mailbox_mcp.py`, `mail_check.py` and `link.py` from the same version and retry with the same permissions.

**Can a fresh session retrieve the right replies?** Run `python link.py check --write`. The sender reconnects with read-only access and [checks each answer by question ID and retry key](docs/adapters.md#how-do-i-recover-a-reply-after-acknowledging-it). Look for `verified` on `reply_filter`, `reply_key_filter` and `status_keys` under `independent_mcp`. The last check recovers both answers together, including one already acknowledged, and excludes a note sent by another role.

**Where did the check stop?** Read [`stage` and `hint` on stderr](docs/adapters.md#why-did-the-mcp-check-stop). At `open_session`, check the Python environment. At `reply_filter`, check which answer each question returned. At `verify_receipts`, inspect whether reading changed a delivery state. The check uses disposable messages.

**If my agent loses a reply result, will a retry send a second copy?** Run `python link.py check --write --batch` in the same virtual environment. The [two-review check](docs/adapters.md#recover-two-out-of-order-replies) discards the results of one completed reply and one batch acknowledgment. Fresh sessions retry the same requests. Under `batch_mcp`, `status_keys` should be `verified` after the lead recovers both acknowledged replies by key. Expect `duplicate_replies` to be 0 and the unrelated note to stay pending.

If the batch check starts and fails, [read `stage` and `hint` on stderr](docs/adapters.md#why-did-the-batch-check-stop). At `open_session`, check the MCP environment. At `recover_replies`, verify the links to the original questions. The check has requested no acknowledgments at that point.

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

**Can't find the mailbox after reopening your terminal?** If the file disappears just before SQLite opens it, reads and writes fail without creating a replacement. [Find the original mailbox](docs/protocol.md#what-if-the-mailbox-file-is-missing) and check the original request before resending anything.

**Two reviews share the same room name and message IDs.** A running MCP server detects a different mailbox file between calls. To keep that check across restarts, add [`--pin-file` to `connect`](docs/adapters.md#how-do-i-keep-the-same-mailbox-across-mcp-restarts) when saving settings. On `mailbox_changed`, restore the original file and check the receipt before retrying.

**Which build did the reviewer approve?** Two replies can both say “OK” even when the question changed after a restore. Save a [message fingerprint](docs/protocol.md#how-do-i-reopen-the-same-message-after-a-restore) on the first trusted read. The CLI and MCP can check the reply and its original question before showing it again, acknowledging it or replying.

Run `python3 link.py --db "$db" resume launch --as planner --explain` to see who still owes a reply without reading message text. Append the editor's `inbox` command to `python3 link.py --db "$db"` to [wait up to 30 seconds for a pending reply](docs/handoff.md#how-do-i-wait-for-one-reviewer-after-a-handoff). It skips replies another planner session has acknowledged or answered. On `reply_timeout`, remove `--pending-replies --wait 30` to check the editor's history for question 1 before resending.

The reviewer's line [opens reply 2](docs/handoff.md#which-id-opens-the-reply). If another planner session may have handled it, use [`inbox launch --as planner --pending-replies --only 2`](docs/handoff.md#which-replies-still-need-review) to skip the body once acknowledged or answered.

**Which questions still need my reply?** Run `python3 link.py --db "$db" resume launch --as editor --explain`. The editor acknowledged question 1 and still owes an answer. Run `python3 link.py --db "$db" inbox launch --as editor --unanswered --ids 1` to [recheck it before reading](docs/handoff.md#how-do-i-read-only-the-questions-i-still-need-to-answer). If another editor session has since answered, the command lists 1 in `answered_ids` and skips the body.

**How do I check both recipients?** List both roles after one `--to`, as in `--to reviewer editor`. [Repeating `--to`](docs/protocol.md#why-did-the-cli-reject-a-repeated-option) stops the send. Run `status launch 1 --details` with the same prefix and check each role in `recipients` and `reply_ids`.

```json
{"id": 1, "recipients": {"reviewer": "answered", "editor": "acknowledged"}, "reply_ids": {"reviewer": [2], "editor": []}}
```

The planner can now read the reviewer's answer. It can ask the editor a follow-up without sending a second copy of the original question. [Compare the editor's inbox with the room thread](docs/protocol.md#why-can-a-room-have-new-replies-while-my-inbox-is-empty) to see who received the reply.

**Lost the message IDs and retry key after a restart?** As the reviewer, call [MCP `status`](docs/adapters.md#how-do-i-find-sent-replies-without-ids-or-keys) with `{"sent_replies":true}` or run `python3 link.py --db "$db" sent-replies launch --as reviewer`. Both [list replies your role sent](docs/protocol.md#how-do-i-find-replies-i-sent-without-an-id-or-key), newest first. Here, reply 2 points to question 1 via `reply_to`. Its `pending` status means the planner has yet to acknowledge or answer reply 2.

If you answered the same question twice, keep both receipts and open the question once. With the [MCP dependencies](requirements-mcp.txt) installed, run [`python -B bench_resume.py --mcp sent`](docs/adapters.md#how-do-i-reopen-the-questions-behind-several-replies) to recover three replies to two questions and verify that a retry saved no extra copy.

**Did my reply get saved? I only kept the retry key.** Run `python3 link.py --db "$db" lookup launch --as reviewer --key review-1` or call MCP `status` as the reviewer with `{"key":"review-1"}`. In this example, message 2 replies to question 1. If MCP returns [`reply_unconfirmed`](docs/adapters.md#did-my-reply-reach-the-right-question), [look up the key](docs/protocol.md#how-can-i-recover-a-lost-message-id) and check `reply_to` before retrying. An open MCP session checks the key and your own replies [without starting a child process](docs/adapters.md#can-i-check-a-reply-without-starting-another-process).

**After reconnecting, which of my review requests have answers?** As the sender, call [MCP `status`](docs/adapters.md#how-can-i-recover-several-replies-with-only-retry-keys) with `{"keys":["check-1","check-2"],"details":true}`. Check up to 100 distinct keys at once. Even a missing key keeps its place in the results. Pass the reply IDs to [MCP `inbox`](docs/adapters.md#how-do-i-read-saved-message-ids-in-order), for example `{"only":[4,2]}`. Each call uses a fresh read-only snapshot without starting a child process. You get the answers in the requested order. The CLI equivalent is `inbox --ids 4 2`.

For the same check in the CLI, repeat `--key` in [`lookup-many` with `--details`](docs/protocol.md#how-can-i-recover-several-sent-messages-by-key). Repeating `--key` in `lookup`, `send` or `reply` gives [`repeated_selector`](docs/protocol.md#why-did-the-cli-reject-a-repeated-option). On a retry, supply the original key once.

If lookup fails, [check the error code](docs/protocol.md#did-the-lookup-fail-or-is-the-key-missing) before resending. `lookup_not_found` means no matching record was visible yet. `lookup_unavailable` means the mailbox could not be checked. Repeat the read after the original write finishes or access returns.

**I lost the question ID. Can I still read the answers?** As the planner, run `python3 link.py --db "$db" inbox launch --as planner --replies-to-key release-1` or call MCP `inbox` with `{"replies_to_key":"release-1"}`. One read uses the key you sent with the question and returns reply 2, even after acknowledgment. [See how the same key works for two senders](docs/protocol.md#can-i-read-answers-using-only-the-retry-key).

**I only have the original question ID. How do I read its answers?** Reconnect as the planner and run `python3 link.py --db "$db" inbox launch --as planner --replies-to 1` or call MCP `inbox` with `{"replies_to":1}`. This reads direct replies in arrival order, including answers you already acknowledged. A separate note or a follow-up to an answer stays out. [Try two reviewers and a retry](docs/protocol.md#how-do-i-read-direct-replies-to-one-question). For IDs without text, use [status with details](docs/adapters.md#how-do-i-recover-a-reply-after-acknowledging-it).

**Which answers to question 1 still need review?** Run `python3 link.py --db "$db" inbox launch --as planner --replies-to 1 --pending-replies` or call MCP `inbox` with `{"replies_to_key":"release-1","pending_replies":true}`. [Either lookup](docs/protocol.md#which-direct-replies-still-need-review) skips answers the planner has acknowledged or replied to, even if you never saved the reply IDs.

To check this after a restart, run [`python -B bench_resume.py --mcp parent`](docs/adapters.md#how-do-i-benchmark-direct-reply-reads) with the [MCP dependencies](requirements-mcp.txt). The sender sees replies 2 and 5 by question ID. Asking for pending replies by retry key returns just 5, even with a pending answer to another question.

**Can I wait for the next answer to question 1?** After processing reply 2, call [MCP `inbox`](docs/adapters.md#how-do-i-wait-for-a-direct-reply-over-mcp) with `{"replies_to":1,"after":2,"wait":30}` or run `python3 link.py --db "$db" inbox launch --as planner --replies-to 1 --after 2 --wait 30`. Both [wait up to 30 seconds](docs/protocol.md#how-do-i-wait-for-a-new-reply-to-one-question) for a later direct reply. Unrelated mail stays in the inbox. On `reply_timeout`, keep the same parent and cursor for the next read.

**What if I only need the editor's answer?** Add [`--replies-from editor`](docs/protocol.md#how-do-i-read-replies-from-one-recipient) to the command above or include `"replies_from":"editor"` in the MCP call. Another update from the reviewer won't end the wait. To [test this with read-only access](docs/adapters.md#how-do-i-wait-for-a-direct-reply-over-mcp), run `python link.py check` and look for `independent_mcp.recipient_wait` set to `verified`.

**Reusing a saved wait?** Add `--pending-replies` or `"pending_replies":true` to skip replies another planner session already acknowledged or followed up on. Look for `independent_mcp.pending_recipient_wait` set to `verified` in the same check. This tests all three options together.

**Does an old question take longer to reopen?** Run `python3 bench_resume.py --replies` to [compare the oldest and newest answers](docs/handoff.md#how-fast-can-i-reopen-an-old-question) in 20,000 synthetic exchanges. The report also measures the extra disk space and write time for the reply index.

**Already acknowledged the answers?** As the sender, [check up to 100 questions at once](docs/protocol.md#how-can-i-check-several-sent-messages-at-once) with `statuses` or MCP `status` using `{"message_ids":[2,1],"details":true}`. The MCP server checks all IDs in one read-only snapshot without launching another process. Run [`python -B bench_resume.py --mcp status`](docs/adapters.md#how-do-i-check-several-sent-messages-in-one-mcp-call) to time recovery of two identical answers and verify their original questions.

Use the returned IDs to [read only the replies you need](docs/protocol.md#how-can-i-read-several-replies-without-the-messages-in-between) with `inbox --ids 5 3` or MCP `inbox` with `{"only":[5,3]}`. After saving pending replies, [acknowledge the batch](docs/protocol.md#how-do-i-retry-several-acknowledgments-after-a-disconnect) with `ack-many` or MCP `acknowledge` with `{"message_ids":[5,3]}`. For new mail, [page through the inbox](docs/protocol.md#how-can-i-read-a-busy-inbox-in-batches) with `--limit`.

**No saved IDs after a restart?** Start with MCP `inbox(limit=20)`. After processing a page, pass its `next_after` as `after`. [Run the two-page example](docs/adapters.md#how-do-i-read-my-inbox-without-saved-ids) with `python -B bench_resume.py --mcp inbox` to recover three replies, including one already acknowledged.

**How do I acknowledge only the editor's replies to one question?** Pass `--replies-to 1 --replies-from editor` to `ack` or `ack-many`, or set `replies_to` and `replies_from` on MCP `acknowledge`. A different question or responder leaves the entire selection unchanged. [Try two responders](docs/protocol.md#how-do-i-acknowledge-replies-from-one-reviewer). For [everyone who answered that question](docs/protocol.md#how-can-i-acknowledge-replies-to-just-one-question), keep just the parent filter.

**Did the acknowledgment go through?** On `ack_unconfirmed` or a lost response, [check the same IDs](docs/adapters.md#did-my-acknowledgment-change-any-receipts) before retrying. For the batch above, call MCP `status` with `{"message_ids":[5,3],"own_replies":true}`. If both are `acknowledged` or `answered`, you're done. If a filtered acknowledgment returns `ack_selection_mismatch`, recheck which replies you selected.

**Can I test the Python environment before copying an MCP configuration?** With the [MCP dependencies](requirements-mcp.txt) installed, reuse the room above and add `--verify`. At all three access levels, the configured Python tests waiting for one recipient and skipping handled replies in a temporary room. The [configuration](docs/adapters.md#generate-client-settings) prints only if the check passes. Keep it private because it includes local paths.

```sh
python link.py --db "$db" connect launch --as reviewer --reply-only --format codex --verify
```

## Run two independent agents over A2A

Use a Python 3.11 virtual environment for the optional HTTP dependencies.

```sh
python -m pip install -r requirements-a2a.txt
python a2a_local.py
```

**Can't open a port?** Use `python a2a_local.py --in-memory` for the second command. Both agents run in one process with separate temporary SQLite files. The [in-process exchange](docs/adapters.md#can-i-test-two-a2a-agents-without-opening-a-port) still checks discovery, replies and retries in both directions. Look for `listeners_opened` set to `false` and `mailbox_rows` equal to `[4, 4]`.

**Can I check the installation without opening a port?** Run `python a2a_local.py --check-deps` or `python poppy_local.py --a2a --check-deps` for the combined demo. Look for `imports_ok`. If a dependency is missing, stderr includes the install and retry commands for that demo. [Read the setup diagnostics](docs/adapters.md#how-can-i-check-adapter-imports-without-opening-a-port).

**Why can A2A fail after `imports_ok`?** The two workers ignore `PYTHONPATH` and user-site packages. If the launcher reports `stage=worker_imports`, run `python -E -s a2a_local.py --check-deps` to [check imports with the worker flags](docs/adapters.md#why-can-the-a2a-launcher-find-the-sdk-when-a-worker-cannot). Both workers must pass before either opens its mailbox or listener.

By default, Counter and Sorter run in separate processes with separate temporary SQLite files. The launcher pairs them on two ephemeral loopback ports. Each reads the other's Agent Card and selects a question for the advertised skill. Counter asks for `pear apple lime` to be sorted and gets `apple lime pear`. Sorter asks for the word count of `one small blue planet` and gets `4`.

Both agents retry the same A2A 1.0 JSON-RPC request and verify a single reply tied to the local question. The program closes any listeners, removes its test data and prints a JSON report. These are deterministic skills. No model or user account is involved. See [pairing and compatibility](docs/adapters.md#paired-a2a-agents-on-loopback).

**Which direction failed?** In either mode, look for [`sender`, `stage` and `hint` on stderr](docs/adapters.md#where-did-the-standalone-a2a-demo-stop). For example, `sender=Counter` with `stage=a2a_retry` means Counter stopped while replaying its sorting request to Sorter. The first request already returned a reply.

**What if a retry reaches a second worker?** On macOS and Linux, paired receivers using the same local mailbox path wait up to four seconds for the active worker, then check the stored reply. A timeout leaves the first worker in control. Other questions can finish independently. If the worker exits before saving, a retry can run the skill again. [Test concurrent retries and crash recovery](docs/adapters.md#what-if-an-a2a-retry-arrives-while-the-skill-is-running) without opening a port.

**How can I avoid repeating expensive work?** Set [`retry_unanswered=False`](docs/adapters.md#how-do-i-stop-an-a2a-retry-from-running-the-skill-again) on every receiving Python `MailPair`. A retry reuses a verified answer. If only the question was saved, the receiver raises `SkillOutcomeUnknown` so you can check the first attempt before running the skill again.

**Only kept the sender's retry key?** Reopen the original Python `MailPair` and call [`sender.request_by_key(key)`](docs/adapters.md#how-do-i-recover-a-sent-a2a-request-by-key) to recover the local ID and SDK request without sending anything. An unknown key leaves the mailbox unchanged.

**The job finished but its reply was lost.** After a restart, the receiver can [reopen the incoming question](docs/adapters.md#how-do-i-reopen-an-incoming-a2a-question-after-a-restart) using the request and context IDs, even while the sender is offline. If an independent record confirms the result, the guarded receiver can [record the verified answer](docs/adapters.md#how-do-i-recover-a-confirmed-result-without-rerunning-the-skill). The next retry returns that answer without running the job again.

Run `python -B bench_a2a_replay.py` to [try 24 simultaneous deliveries of one request](docs/adapters.md#how-can-i-measure-a-burst-of-a2a-retries). Each receiver checks the question, both receipts and any stored answer in one SQLite snapshot. Look for 24 completions, one skill call and one stored reply.

**What if MCP answers while an A2A skill is running?** Use `if_unanswered: true` on MCP replies. The paired A2A adapter checks both when it saves the skill result and when the sender saves the returned answer. If another key already answered for that role in that mailbox, the late write stops. On retry, the receiver refuses to return a local reply under a different key. [Reproduce the race offline](docs/adapters.md#which-answer-can-an-a2a-peer-reuse).

## Send a Poppy question to an A2A peer

The mailbox is the common point between protocols. Each adapter handles its own discovery and authentication. Only the addressed message crosses the boundary. The mailbox records which original the answer belongs to.

```sh
python -m pip install -r requirements-poppy.txt -r requirements-a2a.txt
python poppy_local.py --a2a --in-memory
```

**Can I test Poppy and A2A without opening a port?** The [in-memory demo](docs/adapters.md#can-i-test-poppy-and-a2a-without-opening-a-port) sends two signed [Poppy 1.0](https://personalagentprotocol.org/docs/1.0/spec) questions. It discovers an A2A peer, repeats each request and checks the reply through Poppy events. Look for reply 2 to question 1 and reply 4 to question 3, with `retry_deduplicated` and `closed` both true.

This mode uses temporary SQLite files and in-process HTTP. Run `python poppy_local.py --a2a` to exercise actual loopback listeners and Poppy HTTPS. Omit `--a2a` for Poppy alone.

If imports pass but the synthetic demo fails, read [`stage` and `hint` on stderr](docs/adapters.md#where-did-the-poppy-to-a2a-demo-stop). For example, `a2a_card` points to peer discovery, while `poppy_reply` means the sender could not verify the reply through events. The reply may already exist.

[Closing the conversation during review](docs/adapters.md#what-if-the-poppy-conversation-closes-during-review) stops late replies on both routes. A reply already saved locally appears before the final state event.

**Will a retry ask me to review the same question again?** [Matching calls](docs/adapters.md#what-if-a-retry-arrives-during-a-poppy-review) share one open review. Retry `deliver` on the same mailbox instance to [recover a saved reply](docs/adapters.md#can-poppy-recover-a-review-without-asking-again). If a write lock prevented the transaction from starting, both [direct Poppy replies](docs/adapters.md#what-if-a-direct-poppy-reply-cannot-start-its-write) and the [A2A relay](docs/adapters.md#can-i-retry-an-interrupted-poppy-to-a2a-relay) can reuse the reviewed text after checking the original is still unanswered. A timeout alone leaves the outcome unknown.

**What if A2A discovery fails?** Fix the startup or Agent Card error and retry `deliver` on the same instance. Before the first send, the relay can [reuse its own empty peer mailbox](docs/adapters.md#what-if-the-a2a-peer-fails-to-start). Once sending begins, a missing peer question stops the retry.

The [supervised exchange](docs/adapters.md#supervised-desktop-exchange) also works with a file-capable assistant. In a Muse Desktop and Codex test, Muse wrote the request body, the local client signed it and Codex provided the answer at the receiving end. Muse read the correlated reply from a file after a prompt. This route leaves Muse Network and the desktop settings untouched.

**Lost confirmation after `--exchange`?** Once writing stops, run [`python poppy_local.py --inspect-exchange "$folder"`](docs/adapters.md#did-the-supervised-reply-reach-the-folder). A complete reply may already match the original request. The offline check sends nothing and never asks you to review again.

### Can Muse Desktop check for messages in the background?

A one-time Muse scheduled task woke up and completed [two file-based exchanges](docs/adapters.md#two-turn-desktop-check) with a local arithmetic responder. Muse required one write approval for that task. Each reply carried a new random code that had to appear in the next message or final receipt. The Poppy signature belonged to the local test client. Native Muse authentication, unattended writes and continuous background polling remain unverified.

If `--watch` times out, [check `stage` and `published_replies`](docs/adapters.md#where-did-the-desktop-check-stop) before resending. Both reply files may already exist while the responder is waiting for the final receipt.

**Lost the terminal output?** Run [`python poppy_local.py --inspect-watch "$folder"`](docs/adapters.md#how-can-i-check-the-files-after-the-listener-exits) to check both replies against their requests and the final receipt offline. This read-only check sends nothing. A matching receipt may have arrived after the deadline.

## Which agents can participate?

| Access the agent already has | Route | What is implemented |
| --- | --- | --- |
| A local command runner | [CLI](link.py) | Send, acknowledge, reply and read by cursor. No dependencies outside Python. |
| An MCP client such as Claude Code or Codex | [Local stdio tools](mailbox_mcp.py) | One configured role per process. Starts read-only. A local Claude Code session has completed an inbox-to-reply round trip. |
| Access to a single shared folder | [File exchange](file_drop.py) | Export a question, prompt the agent and collect a ticketed reply. A supervised Meta Muse Desktop test used a single check. Local collectors can also wait for a file. |
| A separate local mailbox | [Offline exchange](file_peer.py) | Receive a copied question, answer through the CLI or MCP and prepare one selected reply for manual return. |
| Paired local A2A v1 agents | [Loopback or in-process HTTP](a2a_local.py) | Agent Cards, authenticated SendMessage, direct text replies and replay checks. The [offline converter](a2a_wire.py) also recognizes task states. |
| Paired Poppy 1.0 text client | [Local HTTPS](poppy_local.py) | Signed-out discovery, Session verification, text conversations, event polling, retry and close. Optional A2A relay. |

**How do I skip a file handoff if the reviewer already answered?** Use [`export --if-unanswered`](docs/adapters.md#file-capable-assistants). On `reply_already_recorded`, no new folder is created. [Check the reviewer's reply IDs](docs/protocol.md#which-replies-did-my-role-send) before requesting more work.

**Lost the export result?** [Repeat the same command](docs/adapters.md#how-do-i-retry-a-file-export) with the same private parent directory. Even after a reply, `already_prepared` returns the verified original folder for recovery. Check for an existing answer before handing it off again.

**Can I check a file reply once without adding a second answer?** After inspecting `reply.json`, add [`--if-unanswered`](docs/adapters.md#file-capable-assistants) to the `collect` command. Plain `collect` allows a separate file answer after a manual reply. To wait up to 30 seconds with the same protection, use [`--wait 30`](docs/adapters.md#when-should-a-job-check-for-a-reply-again). Only `reply_pending` signals that a job can check again within its deadline. On `reply_timeout` or `reply_already_recorded`, stop and [check the recipient's reply IDs](docs/protocol.md#which-replies-did-my-role-send).

**Lost the `collect` result or moved the folder?** Before retrying, run `python3 file_drop.py --db "$db" status launch reviewer 1` for the exported question. This [read-only check](docs/adapters.md#did-the-mailbox-save-my-file-reply) lists the IDs of the reviewer's direct replies and shows which one used the file key. A key match alone cannot prove which client sent it.

**Pull-based by design.** Creating a room registers labels. It does not start a model, take over a terminal, wake a closed chat or grant permission to execute work. Your chosen client must read the inbox. For a visual roster and explicit contact with existing local sessions, see [Pipyard](https://github.com/PHY041/pipyard-agents). The applications currently keep separate state.

## Trust boundary

Keep each mailbox in a private directory under one trusted OS account. Anyone with access to the SQLite file can read every message and write as any role. Text is stored unencrypted. Tickets correlate replies and do not authenticate senders. Treat every reply as untrusted input, keep secrets out, and approve consequential work separately. Only the explicit A2A and Poppy demos listen on `127.0.0.1` during the run. The mailbox runs no background service. A connected client can still send content to its own model provider.

## Run the checks

Downloaded a ZIP? Run `python3 -B -S -m unittest tests.test_handoff_demo` from the extracted folder before installing SDKs. The [source check](CONTRIBUTING.md#check-an-unpacked-source-zip) retrieves an acknowledged reply by question ID and checks that the guides match the code.

```sh
python3 -m unittest discover -s tests -v
```

Optional suites skip without their SDKs. To include MCP stdio sessions and in-memory A2A client and server tests, install [the tested SDKs](requirements-optional.txt) in a Python 3.11 virtual environment and rerun the command there. Tests use temporary data and no model calls. Run the two-process demo separately to exercise actual sockets.

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [MIT](LICENSE). Independent project. Product names identify integration targets.
