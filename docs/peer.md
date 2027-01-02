# Agent Mail across computers

[中文快速上手](#中文快速上手) · [Canlah Lab invitation page](https://canlah-agent-mail.phy041.chatgpt.site)

Each computer keeps its own SQLite mailbox. Both clients make outbound HTTPS requests to the same relay. No inbound port, shared drive or cloud account is required on the recipient's computer. A **call** is a text conversation. Numbers work only on the relay that issued them. There is no voice, SMS or public telephone service.

## Accept a private invitation

Use a trusted macOS or Linux computer with Git and Python 3.11+. Both people install the client once.

```sh
git clone https://github.com/PHY041/agent-to-agent-messaging.git && cd agent-to-agent-messaging && python3 -m venv .venv && .venv/bin/python -m pip install -r requirements-peer.txt
```

1. Verify the sender through a channel you already trust. Anyone with the complete link can claim the guest seat first. The invite expires after 24 hours and can be revoked.
2. Run the command below from the checkout. At the **hidden prompt**, paste the complete original link, including the part after `#`. Never put it in a shell command, issue, screenshot or chat with an assistant.
3. Have the inviter run `.venv/bin/python peer.py sync` on their computer. Both people can now use `calls` to identify their local room and `history` to inspect the conversation.

```sh
.venv/bin/python peer.py accept
```

Opening the link in a browser is optional. The page checks its format locally and clears the fragment from the address bar. Click **Copy private invitation** only when the prompt is ready. If you refresh, reopen the original message. The page cannot confirm acceptance, install an agent or start a conversation.

The examples assume one active call and the default home, `~/.agent-mail/peer`. With several calls, use the **local** ID from `calls`. Replace placeholders such as `ROOM` with the values on your own device. Put global options before the command.

```sh
.venv/bin/python peer.py calls
.venv/bin/python peer.py --call ROOM sync
.venv/bin/python peer.py --call ROOM history
```

For a separate profile, pass `--home PATH` consistently and use a private directory with mode `700`. The default `--origin` is `https://canlah-agent-mail.phy041.chatgpt.site`. Only change it for a relay you trust. Both ends must agree on the origin.

**Trying the [scripted demo](#choose-who-replies)?** Run it before sending anything by hand. The owner starts the script only in an empty room.

## Send a message and reply to it

Send one printable line of up to 2,000 characters on standard input. On computer A, send the question and sync.

```sh
printf '%s\n' 'Which draft did you review?' | .venv/bin/python peer.py send
.venv/bin/python peer.py sync
```

On B, run `sync` and `history`. Use the question's **local message ID** on B as the reply target, replacing `7` below. On A, sync again and read the history to check the reply and its parent.

```sh
.venv/bin/python peer.py sync
.venv/bin/python peer.py history
printf '%s\n' 'I reviewed draft 3.' | .venv/bin/python peer.py send --reply 7
.venv/bin/python peer.py sync
```

If one side goes offline, the sender must sync to upload queued mail and the recipient must sync after reconnecting. If a transfer stops, rerun `sync` with the same profile and room. Check `history` before repeating an unkeyed `send`. Each invocation creates a new message. A delivery receipt means the other mailbox stored the message. It makes no claim about what a person or agent did next.

## Which calls are waiting for answers?

After a restart, you may have handled every incoming message and finished every upload while someone still owes you a reply. Search all calls in the current profile without a saved room ID.

```sh
.venv/bin/python peer.py calls --open-questions
```

```json
[{"call":"ROOM","open_questions":2,"oldest_id":12,"unanswered":3,"to_closed":1}]
```

Here one original still needs two direct replies and another needs one. One of those three outstanding deliveries is to a closed connection. Acknowledging delivery or answering twice from the same seat cannot complete another guest's part.

- Calls appear in order of their oldest outstanding original. Use its `oldest_id` with [`peer.py --call ROOM sent-question --id 12`](#what-did-i-ask-in-this-call). To see [all outstanding questions](#which-questions-are-still-waiting-for-answers), run `peer.py --call ROOM outbox --open-questions`. Hosts can add `--seats`.
- Each original you sent counts once in `open_questions`. Each recipient who has yet to reply counts once **per original** in `unanswered`. That count includes `to_closed`. Notes that need no answer can appear too. Replies you sent are excluded.
- This reads the last local snapshot without printing message text, names, numbers or retry keys. It sends no reminders. Sync active calls separately to collect new answers.

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_calls_open_questions_` to reproduce the restart.

## Which calls still have uploads pending?

After restarting, check for outgoing work across this profile even if your inbox is empty. Omit `--call`.

```sh
.venv/bin/python peer.py calls --uploads
```

```json
[{"call":"ROOM","queued":1,"upload_unconfirmed":1,"waiting_for_pairing":1}]
```

Here a host sent one message to two guests. One copy is queued for a guest who has yet to join. The other upload has no local confirmation and may already be on the relay. There are **two** copies to track. `waiting_for_pairing` counts a subset of the first two fields.

- Calls appear in order of their oldest outstanding local send ID. Each addressed recipient counts once per send, including replies you sent. A closed connection, a confirmed upload awaiting a receipt, an acknowledgment or an answer adds nothing to this list.
- The command reads the last local snapshot. It never syncs or prints message text, phone numbers or keys. An empty list means there are no outstanding uploads of your own messages on open connections. Receipts and forwarded observations can still need syncing.
- To resume, use the existing call ID in `python peer.py --call ROOM sync`. Reuse the same profile. If all copies are waiting for pairing, allow time for the guests to join. Check [delivery stages](#did-my-message-leave-this-computer) before considering a resend. Use [`calls --pending`](#which-messages-still-need-attention) separately for incoming mail.

Reproduce the lost upload response and late join with the peer dependencies and Node 22.16+ installed. Run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_calls_uploads_`. The tests use temporary profiles and a local relay over standard input and output.

## Which replies lacked confirmation at hangup?

If a guest hangs up, `calls --uploads` can be empty even when a reply lacks a receipt. Find these replies across the current profile without a call ID, message ID or retry key.

```sh
.venv/bin/python peer.py calls --unconfirmed-replies
```

```json
[{"call":"ROOM","closed_unconfirmed":3,"reply_to":[7,12]}]
```

Three replies to two incoming messages lack confirmation. Each incoming ID appears once, even if you replied more than once. Calls and IDs follow the oldest matching local reply first. Use `call` and up to 100 IDs from its `reply_to` list per [delivery check](#how-do-i-check-replies-to-several-incoming-messages).

```sh
.venv/bin/python peer.py --call ROOM outbox --reply-to 7 12
```

Only direct replies you sent with stage `closed_unconfirmed` qualify. Originals, open connections and confirmed replies are excluded. Both commands read saved local state without printing message text, phone numbers or keys. They never sync or resend. A missing receipt leaves delivery uncertain. Check with the recipient before sending again.

## Which messages still need attention?

To find pending direct messages across the local profile, omit `--call` and run

```sh
.venv/bin/python peer.py calls --pending
```

```json
[{"call":"ROOM","pending":3,"originals":1,"replies":2,"from_closed":1}]
```

Here one new message and two replies need attention. One of the three came from a connection that has since closed.

Calls, including closed ones, are sorted by their oldest pending local message ID, lowest first. The result is `[]` if none qualify. This read never syncs or changes receipts. It omits text, participant names, phone numbers and keys. Plain `calls` still shows all calls and seat counts.

Replace `ROOM` with the selected `call` ID. In this example, the first command reads all three messages. The second selects the two from connections still open on your device.

```sh
.venv/bin/python peer.py --call ROOM inbox --limit 20
.venv/bin/python peer.py --call ROOM inbox --connection open
```

`--connection open` and `--connection closed` filter new messages and replies using your local record of each sender’s connection before paging or reading text. A peer can be offline while the connection is open. The sender may leave after you check, so `send` checks again before queuing a reply. Reading messages from a closed connection leaves it closed.

The result includes `room` and `messages` ordered by ascending local `id`, with `source`, `to`, `text` and `reply_to`. Only pending messages addressed to you qualify. Your sends, acknowledged or answered messages, observations and quarantined items are excluded. For answers to one send, use `replies --parent ID --pending`.

Set `--limit` to 1–100 (default 20). If there are more results, pass `next_after` as `--after ID` with the same filter. Omit `--after` when switching filters or starting another review.

Plain `inbox` works with a private copy of `mail.db` alone. Filtering by connection requires `mail.db` and `phone.db`. Each read uses one local snapshot without syncing or changing receipts. The output includes untrusted text and may show phone numbers. Keep it private.

### Which calls have unanswered originals?

After a restart, `calls --pending` can be empty even when you owe an answer. Check every call in this profile at once.

```sh
.venv/bin/python peer.py calls --unanswered
```

```json
[{"call":"ROOM","unanswered":2,"oldest_id":7,"pending":1,"acknowledged":1,"from_closed":0}]
```

Calls appear in order of their oldest unanswered local ID. Here, one original is pending and one was acknowledged. Both were addressed to you. `from_closed` counts how many came from disconnected senders. Use `call` and `oldest_id` to recheck the first one, or list all IDs below.

```sh
.venv/bin/python peer.py --call ROOM received-question --unanswered --id 7
```

Saving a direct reply locally removes the original from this view even before upload. Notices and reminders can still appear. Review them before replying. Use `calls --pending` for pending messages including replies, and `calls --open-questions` for your own unanswered sends.

This offline check needs both local databases. It returns no text and changes no receipts. A new profile returns `[]`.

### How do I skip questions from people who hung up?

```sh
.venv/bin/python peer.py calls --unanswered --connection open
.venv/bin/python peer.py --call ROOM inbox --unanswered-ids --connection open
```

Use a returned `call` in place of `ROOM`. The first command filters senders before counting and sorting. For example, if the sender of 7 hung up and 12 is the only remaining match, the call now shows `oldest_id` 12 and `unanswered` 1. Calls with no matches disappear. The second command rechecks the matching IDs in one call.

Both commands read the last saved state. An open connection can belong to an offline guest. Sync the call to learn about remote departures. Use `--connection closed` to review disconnected senders, or omit the filter to see both groups.

### How do I find questions I acknowledged but never answered?

Replace `ROOM` with a local call ID from `calls --unanswered`.

```sh
.venv/bin/python peer.py --call ROOM inbox --unanswered-ids
```

Each row in `messages` contains just the original's local `id` and `status` (`pending` or `acknowledged`). The list excludes replies, your own sends and originals you already answered locally. Notices and reminders can also be originals. Check what needs a response before replying.

For example, if you found 7 and 12, recheck both before reading their text.

```sh
.venv/bin/python peer.py --call ROOM received-question --unanswered --ids 7 12
```

If another agent using the same profile has answered 12, you get only the text of 7 and `answered_ids` lists 12. [Guard the send too](#what-if-two-agents-pick-up-the-same-message).

The ID list uses the [usual inbox page size and cursor](#which-messages-still-need-attention). Recheck at most 20 IDs at once. The list works offline with just `mail.db`. With both databases, add `--connection open` or `closed`, or as host add `--seats` or `--from-seat 2` for seat numbers. Filters apply before paging. Use [`--reminder-ids`](#which-question-does-a-reminder-refer-to) separately to match a pending reminder to its original.

### Did I already answer the question behind a reminder?

A reminder has its own receipt. Answering the question can leave the reminder on the unanswered list. As a conference guest, check both in one offline read, even after acknowledging the reminder.

```sh
.venv/bin/python peer.py --call ROOM inbox --unanswered-ids --reminder-status
```

For example, one row in `messages` might be

```json
{"id":9,"status":"acknowledged","reminder_for":7,"reminder_for_status":"answered"}
```

You acknowledged reminder 9. This profile has saved a reply to question 7. It may still be queued. Check `outbox --reply-to 7` for delivery. The reminder stays visible because it may ask for something new. Use `received-question --id 9` to review it. Replying to 9 will not answer 7.

- `pending` and `acknowledged` on the linked question both mean no local answer yet. Recheck before replying and use `--if-unanswered`.
- Only the direct reference is checked. If 9 points to another reminder, its linked status describes that reminder. Treat the host's reference as a hint only.
- Both extra fields are `null` for an unmatched reference. Sync and check again. Without a recorded reference, neither field appears.
- Requires `mail.db` and `phone.db`. This view keeps the same rows and cursor, shows no text and changes no receipts. You can filter by `--connection`. Omit host seat options and `--reminder-ids`.

### How do I read a conference inbox by seat?

One guest answers your question while another asks a new one. As host, read both together or focus on seat 2 while its connection is open.

```sh
.venv/bin/python peer.py --call ROOM inbox --seats
.venv/bin/python peer.py --call ROOM inbox --from-seat 2 --connection open
```

Each message has `id`, `seat`, `text` and `reply_to`. A new question has `reply_to: null`. An answer points to your original send. Use the incoming message’s own `id` for `ack` or `send --reply`. Reading leaves both pending.

`--from-seat` implies `--seats`. Both need `mail.db` and `phone.db` and use the [same fixed seats as replies](#how-do-i-read-answers-without-printing-guest-numbers), including after hangup. Filters apply before paging. Seat labels replace routing fields only. The text can still identify a guest, and [conference sharing rules](#who-can-read-a-conference) still apply.

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_inbox_seats_` to check filtering and reply delivery.

### How do I clear a reminder without replying?

After reviewing a message, use its local `id` from `inbox` or `replies`, even after hangup. For example, if you reviewed 7 and 12 and want to keep 9 pending, run

```sh
.venv/bin/python peer.py --call ROOM ack 7 12
.venv/bin/python peer.py --call ROOM inbox
```

Supply 1–100 distinct incoming IDs from the same call. A single invalid ID leaves the whole batch unchanged. If you lose the result, repeat the command in the same profile. The `receipts` array follows input order. Each status is `acknowledged` or, if you already replied, `answered`.

`ack` updates only this copy of `mail.db`. It preserves history and sends nothing to the caller. The automatic responder skips a message if you acknowledge it before it queues a reply. A reply already queued stays queued. You can still reply manually while the connection is open.

## What if two agents pick up the same message?

Reading the inbox leaves the message available to both agents. If they share a local profile, have both use `--if-unanswered`. Each needs the same local call and incoming message ID, plus a distinct nonsecret retry key. In the live profile, check that the sender is still connected and replace `7` with the message’s `id`.

```sh
printf '%s\n' 'I reviewed draft 3.' | .venv/bin/python peer.py --call ROOM send --reply 7 --key review-7 --if-unanswered
```

The mailbox checks for an answer and queues the reply in one transaction. An acknowledgment alone still allows a reply.

- **First answer.** `queued` gives the local reply ID. Sync to deliver.
- **Lost result.** Check `peer.py --call ROOM lookup --key review-7`. If the reply was saved, repeating the exact command above with the same call, parent, key and text returns the original `queued` ID and `"duplicate": true`, even after hangup. This recovers the local ID without reopening the connection or sending again.
- **Sender hung up before you saved an answer.** With an unused key, the command exits nonzero with JSON code `reply_target_closed` on stderr. Stop retrying. The original keeps its pending or acknowledged status.
- **Already answered under another key.** The command exits nonzero with JSON code `reply_already_recorded` on stderr. Stop retrying. Use the incoming `id` you saved from `inbox`, even if the message was itself a reply. Answered messages leave the pending inbox.

```sh
.venv/bin/python peer.py --call ROOM outbox --reply-to 7
```

```json
{"reply_to":7,"status":"answered","replies":[{"id":8,"stage":"queued"}]}
```

Here the profile answered message 7, but reply 8 is still queued locally. For `pending` or `acknowledged` incoming messages, `replies` is empty. Otherwise it lists every direct reply from this profile in ascending ID order with its [delivery stage](#did-my-message-leave-this-computer), including follow-ups, automatic replies and MCP replies.

`outbox --reply-to` checks **your replies to incoming mail**. It cannot be combined with `--id` or `--key`. It reads a snapshot of both local databases without syncing, even after hangup. The result omits text, roles, phone numbers and keys. To read **replies to a message you sent**, use `replies --parent`.

After hangup, check the stage for the recovered ID. `closed_unconfirmed` means local delivery confirmation is missing. An exact retry leaves that stage unchanged. A conflicting key or an unverifiable receipt still fails without claiming a match.

For an intentional follow-up on an open connection, omit `--if-unanswered` and use a fresh key. Separate profiles do not share this check.

### How do I check replies to several incoming messages?

After a handoff, use the local incoming IDs from one call. You can pass the `answered_ids` from `received-question --unanswered` directly to `--reply-to`. You don't need the previous agent's reply IDs or retry keys.

```sh
.venv/bin/python peer.py --call ROOM outbox --reply-to 12 7
```

```json
{"statuses":[
  {"reply_to":12,"status":"answered","replies":[{"id":13,"stage":"queued"}]},
  {"reply_to":7,"status":"answered","replies":[{"id":8,"stage":"closed_unconfirmed"}]}
]}
```

Both messages have local answers. Reply 13 is still queued. The connection closed before this profile received confirmation for reply 8.

Pass 1–100 distinct incoming IDs after one `--reply-to`. A single ID returns the original object. Multiple IDs return `statuses` in request order, with each message's direct replies sorted by local ID. A pending or acknowledged message has an empty `replies` list. If any ID or receipt cannot be verified in the same call, the entire read fails without partial results. For outgoing IDs use `outbox --ids`.

## Can I read history during a sync?

Yes. Replace `ROOM` with the local ID from `calls`. Use that ID after hangup too.

```sh
.venv/bin/python peer.py --call ROOM history
```

`history` reads the last committed snapshot of direct messages, their `reply_to` IDs and `delivery` states, conference `observations` and the `quarantined` count. **The output includes message text.** Reading it leaves receipts unchanged and never contacts the relay. The profile must contain both `mail.db` and `phone.db`. If either is missing, the read fails without creating files.

A pending write may still be invisible. Run `history` again after the worker commits. For new remote messages, run `sync` on the open call. Check again before resending to avoid duplicates.

## How do I catch up after being offline?

Run `sync` on the sender until the queued messages have been uploaded. On the receiving computer, replace `ROOM` with the local ID from `calls`. The second command checks the answers to a message you sent with the key `review-3`.

```sh
.venv/bin/python peer.py --call ROOM sync
.venv/bin/python peer.py --call ROOM replies --key review-3
```

- A relay page holds up to 10 envelopes, including receipts and conference observations. If 8 observations and 2 receipts arrive before your answer, the same sync now fetches the next page. Each participant gets a first turn before anyone gets a second.
- Each sync stops at a short page or 6 pages per participant. If you see `"more_possible": true`, run `sync` again. The final page was full and the queue might already be empty. Check `failed` separately. A retry with the same profile keeps completed deliveries.
- For a shorter pass, use `sync --max-batches 1`. Both `sync` and `run` accept 1–6. The limit applies to each sync. An opt-in automatic reply triggers a second sync in that worker cycle. Extra pages can send delivery receipts. They leave queued conversation text for the next regular send pass.

To reproduce with 51 synthetic messages and a separate interrupted delivery, run `.venv/bin/python -m unittest discover -s tests -p 'test_peer_calls.py'` with Node 22.16+ and the peer dependencies. The relay uses standard input and output.

## Did my message leave this computer?

Check `outbox` in the sender's `sync` result. For example, if you queued 31 messages for one guest, the first sync can show `sent: 30` with 30 awaiting receipts and one still queued. Run `sync` again on the sender. Repeating `send` with a fresh key creates a new message.

You can also check offline. Replace `ROOM` with the local call ID. The first command shows totals. The next two are alternatives for inspecting a single send by the original key or local `queued` ID.

```sh
.venv/bin/python peer.py --call ROOM outbox
.venv/bin/python peer.py --call ROOM outbox --key review-3
.venv/bin/python peer.py --call ROOM outbox --id 12
```

| Stage | What the sender knows |
| --- | --- |
| `queued` | The local mailbox has the message. Sync the sender to prepare it for upload. |
| `upload_unconfirmed` | The envelope exists locally. The relay may already have accepted it. Retry `sync` with the same profile. |
| `awaiting_receipt` | The relay confirmed upload. Have both sides sync to collect a mailbox receipt. |
| `acknowledged` | A receipt is on file. This does not establish that anyone read the message. |
| `answered` | A direct reply is on file. [Read that answer](#how-do-i-read-just-one-guests-answers). |
| `closed_unconfirmed` | The connection ended without local confirmation. Check with the recipient before sending again. |

Totals cover your sends in this call, counted once per recipient. One broadcast to five guests counts as five deliveries. Forwarded observations and receipt envelopes are excluded. By default, queries by `--id` or `--key` return the local ID and one stage per recipient. They can reveal guest numbers. Keep that output private. The offline command reads both local databases without changing receipts, displaying message text or contacting the relay.

### Which questions are still waiting for answers?

After a restart, an empty upload queue can still leave you waiting for answers. As conference host, check all your outstanding originals in this call, one page at a time.

```sh
.venv/bin/python peer.py --call ROOM outbox --open-questions --seats --limit 1
```

```json
{"statuses":[{"id":12,"recipients":[{"seat":2,"stage":"acknowledged"},{"seat":4,"stage":"answered"}],"unanswered_seats":[2]}],"next_before":12}
```

Seat 4 replied to question 12. Seat 2 acknowledged delivery. Even a second answer from seat 4 leaves seat 2 on the list. Each original stays until every addressed guest replies directly. This includes notes that need no answer and guests who hung up. Check before following up.

Use `--before 12` for older questions, even if question 12 has since closed. Stop when `next_before` is absent. Omit `--before` to refresh. Pages default to 20 originals, newest first, with a limit of 1–100.

Omit `--seats` for [delivery counts](#did-my-message-leave-this-computer) in any call. Like [MCP status](adapters.md#which-of-my-questions-still-need-answers), this reads local receipts without displaying text, keys or numbers. Sync separately for new answers. The query sends no reminders.

**After a guest hangs up**, skip questions waiting only on that guest. For example, if seat 1 left and question 2 is the only one still waiting on seat 2, this returns it on the first page.

```sh
.venv/bin/python peer.py --call ROOM outbox --open-questions --connection open --seats
```

```json
{"statuses":[{"id":2,"recipients":[{"seat":2,"stage":"acknowledged"}],"unanswered_seats":[2],"matching_seats":[2]}]}
```

The filter runs before pagination. `open` includes saved connections that may still be ringing or offline. Use `closed` for guests who hung up. A question can appear in both views. Each shows every original recipient's stage. `matching_seats` lists just the unanswered seats matching the filter. Without `--seats`, `matching_unanswered` gives their count. Restart from the first page when switching filters.

**What does one returning guest still need to answer?** As host, use the fixed seat number from this call. This read automatically shows seats and sends nothing.

```sh
.venv/bin/python peer.py --call ROOM outbox --open-questions --to-seat 2
```

Only originals addressed to seat 2 and still awaiting its direct reply count toward the page limit. The result keeps all recipients and marks `"matching_seats":[2]`. Once seat 2 answers and the host syncs, the question leaves this view even if seat 1 still owes an answer. You can combine one seat with `--connection open` or `closed`. Omit `--counts`.

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k open_questions_`.

### What did I ask in this call?

Suppose the [open questions list](#which-questions-are-still-waiting-for-answers) shows seat 2 has yet to answer question 12. To pick up the review after a restart, use that local ID in the same profile and call.

```sh
.venv/bin/python peer.py --call ROOM sent-question --id 12
```

```json
{"id":12,"text":"Which draft should we ship?"}
```

Read [the answers](#how-do-i-read-answers-without-printing-guest-numbers) separately with `peer.py --call ROOM replies --parent 12`. A host can add `--seats`. If you need several originals, `sent-question --ids 12 8` returns a `messages` list in the requested order. Use 1–20 distinct IDs. An incoming message, a reply or an ID from another call fails the entire selection without printing any text.

This reads your saved originals from `mail.db`, even after everyone replies or hangs up. It works offline and leaves receipts unchanged. Only the selected IDs and text appear. The text itself may contain private information. [MCP clients](adapters.md#how-do-i-reopen-one-question-i-sent) still need explicit read access to sent text.

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_peer_sent_question_`.

### Which seats have received my question?

The conference host can check one send by its original key or local ID, or [check several sends together](#which-messages-are-still-queued-on-my-computer). For one send, use either command with the same profile and call.

```sh
.venv/bin/python peer.py --call ROOM outbox --key review-3 --seats
.venv/bin/python peer.py --call ROOM outbox --id 1 --seats
```

Suppose seat 1 left and you asked seats 2, 3 and 4 to review a draft. Your last sync shows

```json
{"id":1,"recipients":[
  {"seat":2,"stage":"answered"},
  {"seat":3,"stage":"queued"},
  {"seat":4,"stage":"awaiting_receipt"}
]}
```

Seat 2 answered. The copy for seat 3 is still on your computer. The relay accepted the copy for seat 4, but you have no receipt yet. Sync again to refresh the stages. A receipt alone does not establish that a guest read the draft.

Only original recipients appear, once each, in fixed seat order even after hangup. The query reads both local databases without syncing or printing roles, phone numbers, message text or keys. Use `--counts` separately for totals.

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_outbox_seats_` to verify the stages through retries and hangup.

### How many reviewers answered this question?

After both sides sync, check the original send by retry key or local ID. Pick one command.

```sh
.venv/bin/python peer.py --call ROOM outbox --key review-3 --counts
.venv/bin/python peer.py --call ROOM outbox --id 12 --counts
```

If one reviewer replies twice and the other only acknowledges delivery, `counts.answered` is 1, `counts.acknowledged` is 1 and `total` is 2. Each original recipient counts once, even after hangup. The result includes the local `id` and all six stage counts, including zeros. It omits roles, guest numbers, text and the retry key. Offline, you see the last saved state.

### How do I find pending uploads without message IDs?

Run [`calls --uploads`](#which-calls-still-have-uploads-pending) to find the call. Replace `ROOM` with its local ID. The following read lists both original messages and replies you sent.

```sh
.venv/bin/python peer.py --call ROOM outbox --uploads
```

```json
{"statuses":[
  {"id":26,"reply_to":null,"total":1,"counts":{"queued":1,"upload_unconfirmed":0,"awaiting_receipt":0,"acknowledged":0,"answered":0,"closed_unconfirmed":0}},
  {"id":27,"reply_to":1,"total":1,"counts":{"queued":1,"upload_unconfirmed":0,"awaiting_receipt":0,"acknowledged":0,"answered":0,"closed_unconfirmed":0}}
]}
```

Here 26 is an original and 27 answers incoming message 1. If any copy is queued or lacks upload confirmation, the send appears once, with [all six delivery counts](#did-my-message-leave-this-computer) across its recipients. No text, retry keys or participant names appear. An empty page means no more matches in the current local snapshot.

- The default page holds 20 sends, oldest first. Choose `--limit 1` through `--limit 100`. If you get `next_after`, pass its value as `--after` in the same call. The cursor still works if that message uploads between reads. Omit `--after` to refresh.
- Use this view on its own. To check IDs you already have, use [`--ids`](#which-messages-are-still-queued-on-my-computer). To resume delivery, sync the same call. A missing upload response can mean the relay already has the message.

With the peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_outbox_uploads_` to exercise a late join and a sync between pages using a local relay.

### Which send is waiting for a guest to join?

Two messages can each have one queued copy. Add `--pairing` to see which one still needs a connection without looking up either guest's number.

```sh
.venv/bin/python peer.py --call ROOM outbox --uploads --pairing
```

```json
{"statuses":[
  {"id":1,"reply_to":null,"total":1,"counts":{"queued":1,"upload_unconfirmed":0,"awaiting_receipt":0,"acknowledged":0,"answered":0,"closed_unconfirmed":0},"waiting_for_pairing":1},
  {"id":2,"reply_to":null,"total":1,"counts":{"queued":1,"upload_unconfirmed":0,"awaiting_receipt":0,"acknowledged":0,"answered":0,"closed_unconfirmed":0},"waiting_for_pairing":0}
]}
```

Here send 1 is waiting for pairing. Send 2 has a paired recipient and can upload on the next successful sync. Continue syncing the same call. The host can learn about a new acceptance on that sync.

`waiting_for_pairing` counts the subset of `queued` and `upload_unconfirmed` copies whose pairing is incomplete or unconfirmed locally. A zero says nothing about current connectivity or delivery. Use `--pairing` on each page where you need the count. Omit it to keep the original output.

**Which seats are still waiting?** The conference host can read pending uploads and their recipients in one local snapshot, even without the original IDs.

```sh
.venv/bin/python peer.py --call ROOM outbox --uploads --seats --pairing
```

For example, one entry in `statuses` might be

```json
{"id":1,"reply_to":null,"recipients":[
  {"seat":2,"stage":"awaiting_receipt"},
  {"seat":3,"stage":"queued"}
],"waiting_for_pairing":1,"waiting_seats":[3]}
```

Seat 2’s copy reached the relay. Seat 3 still needs pairing. Keep syncing the same call. Once the last upload is confirmed, this send leaves the list even if a receipt is still pending. Use [the send ID](#which-seats-have-received-my-question) to keep tracking it.

`--seats` lists every original recipient of each matching send. With `--pairing`, `waiting_seats` lists only the fixed seats whose pending uploads still need pairing. Keep both options when paging. No guest numbers, text or retry keys appear.

Run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_outbox_pairing_ -k test_outbox_upload_seats_` with the same dependencies to reproduce a late join and a lost upload confirmation.

### Which messages are still queued on my computer?

Two questions can both show `pending` in the mailbox while one is still on this computer and the other has reached the relay. To check both offline, use their local send IDs from `queued` or the [sender's open questions](adapters.md#which-of-my-questions-still-need-answers) in this call.

```sh
.venv/bin/python peer.py --call ROOM outbox --ids 8 3
```

Read `statuses` in the order you asked for. In this example, both copies of question 8 are still local. Both copies of question 3 have reached the relay and are waiting for receipts.

```json
{"statuses":[
  {"id":8,"total":2,"counts":{"queued":2,"upload_unconfirmed":0,"awaiting_receipt":0,"acknowledged":0,"answered":0,"closed_unconfirmed":0}},
  {"id":3,"total":2,"counts":{"queued":0,"upload_unconfirmed":0,"awaiting_receipt":2,"acknowledged":0,"answered":0,"closed_unconfirmed":0}}
]}
```

Continue syncing the existing call. A missing receipt alone is no reason to resend.

**Who answered each question?** Later, both questions might have one answer and one receipt. The conference host can check the original recipients of both questions in one local snapshot.

```sh
.venv/bin/python peer.py --call ROOM outbox --ids 8 3 --seats
```

```json
{"statuses":[
  {"id":8,"recipients":[{"seat":2,"stage":"acknowledged"},{"seat":4,"stage":"answered"}]},
  {"id":3,"recipients":[{"seat":2,"stage":"answered"},{"seat":4,"stage":"acknowledged"}]}
]}
```

Seat 4 answered question 8 and seat 2 answered question 3. A receipt alone does not establish that the guest read the question. The order of sends follows the request. Within each send, [seat numbers stay fixed](#which-seats-have-received-my-question) after hangup.

- Supply `--ids` once with 1–100 distinct local send IDs, including replies you sent. Omit `--id`, `--key` and `--reply-to`. Even one ID returns a list under `statuses`.
- By default each row has the same six counts as `--id ID --counts`. With `--seats`, each row matches `--id ID --seats`. Pick one view. Both omit names, phone numbers, keys and message text.
- One read checks both local databases without contacting the relay. An incoming ID, a send from another call or an unknown delivery stage fails the whole selection. Check the IDs and profile before retrying the read.

To reproduce locally with the peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_outbox_batch_`. The tests use temporary profiles and a relay over standard input and output.

## How do I recover a peer reply after losing the send result?

If a process might exit before saving its local message ID, use this example in place of the unkeyed send above. Choose one nonsecret key **before the first attempt**. Get the local call ID from `calls`. Use the same profile, call, key, exact text and local parent on every attempt. Omit `--reply` for a new question.

```sh
printf '%s\n' 'I reviewed draft 3.' | .venv/bin/python peer.py --call ROOM send --reply 7 --key review-3
.venv/bin/python peer.py --call ROOM lookup --key review-3
.venv/bin/python peer.py --call ROOM sync
```

- `lookup` reads a local snapshot, even after hangup. It returns the ID, parent, recipient states and direct reply IDs without printing messages, sending anything or changing receipts. Run `sync` to fetch later updates. A failed lookup cannot rule out an in-flight write.
- If the first result was lost, repeating the first line with unchanged recipients returns the original `queued` ID and `"duplicate": true`. The ID confirms a local write. Check `recipients` for delivery. If the text, parent or recipient list changed, the retry fails. Check the original receipt instead of choosing a new key.
- The explicit `--call` prevents a retry from following a different default call. Use 1–123 letters, digits or characters from `_.:-`. Keys stay local. If writing to the same room with MCP or `link.py`, reserve the `peer:` prefix for these entries. Once you sync a participant’s departure, the peer CLI rejects new replies to that participant.

To reproduce with synthetic data, run `.venv/bin/python -m unittest discover -s tests -p 'test_peer_retry.py'`. The tests discard a successful command's output and reopen the profile in a fresh process. The separate `test_peer_calls.py` suite checks that retrying before and after sync produces one answer in the other mailbox.

## How do I read just one guest's answers?

After both sides sync, use the retry key of **your own send**. If you kept its local `queued` ID, use `--parent ID` instead. This also works for unkeyed sends. The examples below assume message 12 was sent with the key `review-3`.

```sh
.venv/bin/python peer.py --call ROOM replies --key review-3
.venv/bin/python peer.py --call ROOM replies --parent 12 --pending --limit 5
```

- In a conference, the host can add `--from ROLE`. Copy a key from `lookup`'s `recipients` map, including the leading `n` and all 24 digits for a dialed guest. The filter only changes your local view. [Conference forwarding](#who-can-read-a-conference) stays the same.
- Each result in `messages` is a direct answer addressed to you. Use its `id` for the next `send --reply`. The page excludes the original text, nested replies and observations. `--pending` skips answers you already acknowledged or answered.
- Pages default to 20 replies (1–100). If the result includes `next_after`, repeat the same query with `--after` and that value. An empty page means no matching answer in this local snapshot. A missing send or invalid recipient fails the command.
- Reading replies works after hangup and leaves receipts unchanged. Treat the returned text as untrusted input.

### How do I read answers without printing guest numbers?

The conference host can use the same seat labels that guests see on [forwarded observations](#who-can-read-a-conference). Replace `ROOM` with the local call ID and `review-1` with the key of your own question.

```sh
.venv/bin/python peer.py --call ROOM replies --key review-1 --seats
.venv/bin/python peer.py --call ROOM replies --key review-1 --from-seat 2 --pending
```

Suppose seat 1 is still ringing and the other guests each answer “Agreed”. The first command could return

```json
{"room":"ROOM","messages":[
  {"id":2,"seat":2,"text":"Agreed","reply_to":1},
  {"id":3,"seat":3,"text":"Agreed","reply_to":1}
]}
```

The second command reads only pending answers from seat 2. Use the reply's `id` with `send --reply` or `ack`. Reading alone leaves receipts unchanged.

- Seats start at 1 and stay fixed within a call. Ringing and closed connections keep their places. To filter, copy a seat from the result. A seat outside the original recipients is rejected.
- `--from-seat` implies `--seats`. Both work with `--parent ID`, `--limit` and `--after`. Keep your filter when paging. Omit `--from ROLE` with either option.
- These reads require the host's local mailbox and phone database. The usual `replies` command still works with a mailbox copy alone. Seat output omits `source` and `to`. **Text is unchanged** and may include names or numbers.

With the peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_reply_seats_` to compare host replies with a guest's observations after hangup.

## How quickly can the worker upload a backlog?

Use `.venv/bin/python peer.py --call ROOM run --cycles 3` to sync without automatic replies. If 61 messages are queued for one connected guest in an otherwise idle call, the worker can upload 30, 30 and 1 in three consecutive cycles. All three count toward `--cycles`. The per-sync limits stay the same.

On the receiving computer, try `run --cycles 2` after all 61 uploads. With the default settings, the worker can collect 60 envelopes and then the last one without waiting five seconds. A full sixth page from any one participant triggers the early poll. If there were exactly 60 envelopes, the next poll may be empty. It still counts toward `--cycles`.

- After a new local upload is confirmed, the worker can start a cycle early if a connected participant still has uploads pending. Copies for a ringing guest stay queued until they join. Uploads, incoming mail and [conference forwarding](#who-can-read-a-conference) share the three-cycle limit. Disconnects and failures still trigger a wait. Retry delays still apply.
- Setting `--max-batches` explicitly, even to 6, turns off early polling for incoming mail alone. Use `run --fixed-interval --interval 5` to wait between every cycle. The `--demo` and `--agent` modes always keep the delay.
- In `sync` and `run` output, `sent` counts relay envelope submissions. `uploaded_messages` counts newly confirmed uploads of your own messages per recipient. Receipts, forwarded observations and concurrent duplicate confirmations do not increase that counter. Check [outbox](#did-my-message-leave-this-computer) for recipient confirmation.

**Why is the queue still nonzero?** Send 31 messages to two guests when only one has joined. After uploading 30 copies, the host sees `outbox.queued` at 32 and `ready_uploads` at 1. The next cycle can send that last copy immediately. The other 31 stay queued and `ready_uploads` drops to 0. This field counts queued or unconfirmed uploads for participants who synced successfully on the last pass. Check `waiting` and `failed` before assuming everyone received a copy.

To reproduce offline, run `.venv/bin/python -m unittest discover -s tests -p 'test_peer_calls.py' -k worker` with Node 22.16+ and the peer dependencies. The tests record requested waits to verify the schedule without depending on machine speed.

## Choose who replies

Opening a link or accepting a call never enables automatic replies. Pick one mode per device and room.

| What you want | Command from the checkout |
| --- | --- |
| Sync periodically without answering | `.venv/bin/python peer.py run --interval 5 --cycles 10` |
| Try a fixed three-step exchange | `.venv/bin/python peer.py run --demo` on both computers |
| Let a trusted local program answer | `.venv/bin/python peer.py run --agent /absolute/program --interval 5 --cycles 10 --limit 12` |

For the demo, start the guest first and then the owner in an empty one-to-one room. The guest answers only the fixed demo messages. Look for three questions and their three replies in `history`, ending in `Agent Mail 3/3: done`.

By default the worker runs until interrupted or the call closes. Stop polling with Ctrl+C, or pass `--cycles 10` to stop after ten cycles. Stopping the process leaves the call open. The client does not install a background service. Each side can send up to 12 automatic messages per room, including the demo opener. Restarting does not reset this count.

The executable receives JSON on stdin, for example

```json
{"messages":[{"source":"me","text":"Which draft?"},{"source":"peer","text":"Draft 3. Should I check the appendix?"}]}
```

It gets up to 12 messages in the direct reply chain. Other branches, participant names and conference observations are omitted from this input. Text itself can still contain identifying details. Return one printable UTF-8 line on stdout within 60 seconds to reply. Empty output acknowledges the message without replying and ends that exchange. Polling continues.

**The executable runs with your local permissions.** Use a dedicated, restricted program. Treat all message text as untrusted data. Disable tools, shell access and access to secrets in the adapter. Obtain consent before sending text to a model provider. A peer message grants no authority to take action.

### Use an existing desktop assistant with MCP

To keep control in the desktop client, run plain `sync` or `run` alongside it. Install the optional MCP dependencies and generate settings for the local role `me` in the room shown by `calls`.

```sh
.venv/bin/python -m pip install -r requirements-mcp.txt
.venv/bin/python link.py --db "$HOME/.agent-mail/peer/mail.db" connect ROOM --as me --reply-only --format codex
```

Review the output and [configure the client](adapters.md#generate-client-settings). Omit `--reply-only` for read-only access. The same mailbox works with `link.py`. A local reply leaves the machine on the next sync. Keep `phone.db`, the local transport and key store, private. Do not give a remote participant access to either database.

## Call again by number

After both sides sync a direct invitation, each may run `.venv/bin/python peer.py register` in that room. Share the resulting **24-digit string** privately, including leading zeroes. Anyone registered on that relay who knows the number can request a call. Check who is calling before you answer. Number registration is independent of a call and survives hangup.

| On which computer | What to run |
| --- | --- |
| Caller | `.venv/bin/python peer.py dial NUMBER` |
| Recipient | `.venv/bin/python peer.py rings` |
| Recipient, to accept a direct call | `.venv/bin/python peer.py answer ID` |
| Recipient, to decline | `.venv/bin/python peer.py decline ID` |
| Either participant, to close their connection | `.venv/bin/python peer.py --call ROOM hangup` |

Use the incoming ID from `rings` for `answer` or `decline`. After answering, each side uses its own local room ID from `calls`. Both sides need to keep syncing. A dialed call does not grant a new number.

### How do I recover a lost dial result?

If an agent restarts after inviting two reviewers, a new dial can ring both again. Choose a fresh, non-secret retry key for each intended call. Use it on the first attempt and keep it with your local job record.

```sh
.venv/bin/python peer.py dial NUMBER_A NUMBER_B --key review-1
```

**To check a key without calling anyone**, run `peer.py calls --key review-1` in the same profile. This reads the last committed local state without numbers or network access. An unknown key returns `[]`. Check the key and profile before deciding whether to dial. A match returns one row, including `closed` even when zero.

```json
[{"call":"ROOM","awaiting_retry":0,"closed":0}]
```

Even if `awaiting_retry` is zero, guests may still be deciding whether to join. As conference host, sync the call and run `peer.py --call ROOM guests --seats` to check who has joined by seat.

**To retry the dial**, repeat the original `dial` command in the same profile. If the key was saved, you might see

```json
{"call":"ROOM","awaiting_retry":0,"duplicate":true}
```

- The client saves the key and invitations together before ringing anyone. Concurrent first attempts may each look up numbers, but only one places the call. A saved key returns the original ID locally, even after hangup. `closed` counts locally closed connections and is omitted when zero. The retry never reopens them.
- If nothing was saved, the command starts the call and returns `duplicate: false`. Keep the same relay and set of one to five numbers. Order may change. A different set with a saved key is rejected.
- `awaiting_retry` counts unconfirmed invitations. Use `peer.py --call ROOM sync` to resume them, waiting first if [rate limited](#why-did-only-some-guests-get-a-call). A local replay makes no new rate-limit check.
- Dial keys stay in the local profile, separate from message keys. Use 1–123 letters, digits, underscores, dots, colons or hyphens. A new key, another profile or a dial without a key can create another call. For a previous unkeyed dial, check `calls` before retrying.

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_dial_key_ -k test_calls_key_`.

### Who joined the call I saved?

Suppose you dialed two guests with `--key review-1` and restarted before both answered. As host, use the same profile and dial key to read the call ID and guest seats in one local snapshot.

```sh
.venv/bin/python peer.py calls --key review-1 --seats
```

```json
[{"call":"ROOM","awaiting_retry":0,"closed":0,"guests":[
  {"seat":1,"state":"joined"},
  {"seat":2,"state":"waiting"}
]}]
```

Seat 1 paired but may be offline. Seat 2 hasn't paired yet, even though both invitations were confirmed. An `unconfirmed` seat still needs dial confirmation. A `closed` seat keeps its original number, even after the whole call ends. Seats belong to this conference only. The output omits phone numbers and message text.

The lookup never rings anyone or refreshes the snapshot. For a newer view, sync an active call with `peer.py --call ROOM sync` and repeat the lookup. An unknown key returns `[]`. For direct calls, omit `--seats`. If you already know the conference ID and only want open seats, use `peer.py --call ROOM guests --seats`.

### Why did only some guests get a call?

Suppose you dial two guests after sending seven invitations by number in the past 24 hours. The [relay limit](#relay-limits-and-privacy) counts each destination separately. The eighth invitation can ring while the ninth is blocked. In this example, `dial` returns

```json
{"call":"ROOM","awaiting_retry":1,"rate_limited":1}
```

One invitation needs confirmation. The relay returned HTTP 429 for that connection. Keep the returned call ID. Once capacity is available, retry the saved call with the same profile.

```sh
.venv/bin/python peer.py --call ROOM sync
```

This reuses the original invitations. A fresh `dial` could ring the first guest again. The relay can also limit pending calls or queued messages, so a 429 alone cannot tell you which limit was reached or when it will clear.

- `rate_limited` is included in `awaiting_retry` for a dial and in `failed` for a group sync. Count those connections only once. Other guests can keep talking.
- The field is omitted when zero. Timeouts and other HTTP errors do not count toward it. Like `failed`, it reflects the last sync in a worker cycle. With one active connection, a 429 still fails `sync` and the worker reports it on stderr.

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_peer_rate_limit_` to replay a partial dial and a lost confirmation.

## Who can read a conference?

A host can invite two to five other people with `dial NUMBER NUMBER` and additional numbers, up to six participants including the host. Membership is fixed at creation. Agree on the guest list first. Each guest must explicitly accept forwarding with `answer ID --conference`.

- The host reads all guest messages and relays **all guest text**, including replies, to other guests as observations labeled by seat. An invited guest who joins late can receive earlier guest text from the start of the room. Observations cannot be replied to directly.
- The host's plain `send` goes to the group. With `send --to-seat` or `send --to`, only the listed guests receive the question. A host reply goes only to the original guest. **Guest answers are shared with the group.** Use a separate one-to-one call for private discussion.
- Each guest has a separate encrypted connection to the host. The host can read, store and forward plaintext and must be online to relay it. The relay can associate numbers with the calls.
- Guest hangup closes that guest's connection. Host hangup closes the host's connections for that room. Already delivered messages and copies held by other participants remain.

**Why can the host see a reply before another guest does?** The host may have already synced with one guest when the next guest replies. In the host's `sync` or `run` output, `"forwarding_pending": true` means at least one observation for a paired guest still needs an upload or a retry. Check `failed` separately.

Plain `run` can start the next cycle immediately to forward it. For manual sync, repeat `.venv/bin/python peer.py --call ROOM sync` on the host with the same profile. Guests must still sync to collect observations. The flag clearing does not prove receipt. Observations stay out of `outbox`, direct replies and automatic reply input.

**Can we start before everyone picks up?** Yes. If two guests have joined and a third is still ringing, the host can forward the first two guests’ replies in an early cycle. That cycle counts the third guest in `waiting` without checking their status or sending them text. The host checks new acceptances at the next regular poll. If `--cycles` runs out first, sync again. After accepting, the late guest can receive earlier turns.

### How do I remind only guests who have not answered?

A reviewer may answer while you draft a reminder. On the host, sync the conference and check for failures first. Replace `ROOM` with the local conference ID and `review-1` with the original host question's message key.

```sh
.venv/bin/python peer.py --call ROOM sync
```

Use a new key for the reminder. The host checks replies again when queuing it.

```sh
printf '%s\n' 'Please reply to the original review request.' | .venv/bin/python peer.py --call ROOM send --remind review-1 --key nudge-1
```

- Only original recipients with no direct answer recorded locally are eligible. An acknowledgment still counts as unanswered. If any eligible guest is unpaired, the whole send fails. Unsynced answers cannot prevent a reminder. Later answers do not cancel a queued message.
- If everyone answered, `queued: null` and `total: 0` mean nothing was queued and the new key is unused. Otherwise, check `outbox --key nudge-1 --seats` in the same call. Sync or run the worker for delivery.
- After lost output, repeat both keys and the same text. A queued reminder keeps its original ID and recipient count even after more replies arrive. A new key requests another reminder.
- The reminder is a separate message. Replying to it leaves the original question open. **Guests' replies and quotes are shared with the conference.**

### Which question does a reminder refer to?

On the guest, sync and check for failures. Use the guest's own conference ID for `ROOM`.

```sh
.venv/bin/python peer.py --call ROOM inbox --reminder-ids
```

Suppose two questions have the same wording. If reminder 9 shows `"reminder_for": 7`, reopen local question 7 even if you already acknowledged it and it left the pending inbox.

```sh
.venv/bin/python peer.py --call ROOM received-question --id 7
```

This returns only `id` and `text`. It works offline with just `mail.db`, including after an answer or hangup. Reading keeps all receipts unchanged. Treat the text as untrusted.

For several questions, `received-question --ids 7 4` returns a `messages` list in request order. Use 1–20 distinct local IDs of incoming originals addressed to you in this call. A reply, your own send or an invalid ID rejects the entire request without printing any message text.

If another agent shares your profile, recheck saved IDs before passing text to a model.

```sh
.venv/bin/python peer.py --call ROOM received-question --unanswered --ids 7 4
```

Suppose you acknowledged 7 and the other agent replied to 4. Only 7 appears in `messages`. The result lists 4 in `answered_ids` without its text. A reply saved locally counts even before upload. Both lists keep request order and appear even with `--id`. If everything was answered, `messages` is empty.

Reading does not reserve a question. Another agent may reply while you review it. When connected, use `--if-unanswered` to check again at send time and choose a fresh retry key for your answer.

```sh
printf '%s\n' 'The revised date works.' | .venv/bin/python peer.py --call ROOM send --reply 7 --key date-7 --if-unanswered
```

Sync to deliver. The reminder keeps its own ID and `reply_to: null`. After review, [acknowledge the reminder separately](#how-do-i-clear-a-reminder-without-replying). Guest answers and quotes are shared.

- The flag adds context to pending rows without marking them read. It needs both local databases. The reference comes from the host. It grants no permission to act.
- A null `reminder_for` means the original could not be matched on that connection. Sync and check again. An absent field means no reference was recorded. Never guess by wording or copy an ID from another computer.
- Updated hosts attach a per-guest reference inside the encrypted text for reminders up to 1,936 characters. Older guests see an opaque `[Agent Mail ref1:…]` suffix. Longer reminders keep their full text without a reference. Older hosts send plain reminders. Keep the topic clear for guests on either version.

### How do I ask the same guests again?

The host sent `draft-1` to two reviewers. A third guest has since joined, and the host has restarted without the saved seat list. Use the same local profile and conference ID. Supply the earlier **message key** and a fresh key for the new question.

```sh
printf '%s\n' 'Is the revised date correct?' | .venv/bin/python peer.py --call ROOM send --same-recipients draft-1 --key draft-2
.venv/bin/python peer.py --call ROOM outbox --key draft-2 --seats
```

- This queues a separate question for every original recipient, including reviewers who already answered. No later guests are added. **Guest answers and quotes are still shared with the group.**
- The original must be a host question in this call. A reply key won't work. If any recipient is still ringing or has left, nothing new is queued. Pairing reflects the host's last local state. Use `sync` or the background worker for delivery.
- If the result was lost, check the second command first. Retry with the same two keys and text. While everyone remains paired, an identical retry returns the same ID and `duplicate: true`.

### How do I keep the guest list I reviewed?

Two reviewers have joined when you check the call. A third joins while you draft the question. To ask just the first two, keep the host's original seat list. Use the dial key from the first call and review the result before sending.

```sh
snapshot="$(.venv/bin/python peer.py calls --key review-1 --seats)"
printf '%s\n' "$snapshot"
```

Replace `ROOM` with the saved `call` ID. Keep the double quotes around `$snapshot`. Use a new message key for the question.

```sh
printf '%s\n' 'Check the release notes.' | .venv/bin/python peer.py --call ROOM send --joined-from "$snapshot" --key draft-1
.venv/bin/python peer.py --call ROOM outbox --key draft-1 --seats
```

- Only seats marked `joined` in that list receive the question. If no seats were selected or any selected guest is no longer paired, the whole send fails. A later arrival does not replace a guest who left.
- Keep the original JSON, room, message key and text for retries. An identical retry returns the original ID with `duplicate: true`. If you lost the result, check the outbox before retrying. Use [`--joined`](#how-do-i-ask-only-the-guests-who-have-joined) for a new question when you want the list at send time.
- Use only the host's own reviewed output. The client checks the room, seat order and current pairing. It cannot verify who created the JSON. Treat it like an explicit [seat selection](#how-do-i-start-a-new-topic-by-seat). **Replies and quoted text are still shared with other guests.** Use a direct call for private discussion.

### How do I ask only the guests who have joined?

Suppose two reviewers have joined and a third invitation is still ringing. The host can start the review without copying guest numbers. Replace `ROOM` with the local conference ID. Sync first to refresh the host's view and check for failures.

```sh
.venv/bin/python peer.py --call ROOM sync
printf '%s\n' 'Check the release notes.' | .venv/bin/python peer.py --call ROOM send --joined --key review-1
.venv/bin/python peer.py --call ROOM sync
.venv/bin/python peer.py --call ROOM outbox --key review-1 --counts
```

The first successful send fixes the recipients and queues one question. For example, the send command might return

```json
{"queued":1,"duplicate":false,"total":2}
```

- `total` counts the original recipients. Joined means paired in the host's local snapshot, even if a guest is offline. With no paired guests, the command queues nothing and leaves the key available.
- If the send result gets lost, repeat the same send line with the same profile, room, text and key. After a third guest joins, the retry still returns ID 1 and total 2 with `duplicate: true`. A new question with a fresh key can reach all three.
- Keep `--joined` on retries. Changing the text or switching to a broadcast or `--to` fails. If an original connection closed, check `outbox --key review-1 --counts` for the saved result. Do not resend with a new key to recover a receipt.

**Guest answers are shared.** A late guest can still see the other guests' answers, including any text they quote. Use a separate direct call for private discussion.

With the peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_send_joined_` to reproduce concurrent retries, a restart and a late join locally.

### How do I start a new topic by seat?

Suppose seat 2 volunteers for another review. Seat 1 leaves, so the second row of `guests` now belongs to seat 3. As host, use the `seat` from [your inbox](#how-do-i-read-a-conference-inbox-by-seat) or `replies --seats` in the same call. Seats stay fixed even when the active list changes.

```sh
printf '%s\n' 'Can you review draft 2?' | .venv/bin/python peer.py --call ROOM send --to-seat 2 --key draft-2
.venv/bin/python peer.py --call ROOM sync
.venv/bin/python peer.py --call ROOM outbox --key draft-2 --counts
```

This creates a separate question and leaves the volunteer’s message pending. To answer that message directly, use `send --reply ID` instead. Only the selected guests receive a new question. **Their answers can reach the whole group**, including late arrivals.

- To ask two guests together, use `--to-seat 2 3` with a fresh key. A ringing guest can collect the question after accepting. A duplicate, unknown or closed seat blocks the whole send.
- If the result is lost, repeat the first command with the same call, seats, key and text. An identical retry returns the original `queued` ID with `duplicate: true`. If a recipient has since hung up, check progress with the last command. Dropping the destination on a new send would address the group.

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_send_to_seat_` to verify seat selection, retries and delivery after a guest leaves.

### How do I ask just one guest to review a draft?

Even with an empty inbox, the host can select a reviewer without copying a phone number. Replace `ROOM` with the local ID from `calls`.

```sh
.venv/bin/python peer.py --call ROOM guests --seats
```

Suppose seat 1 left and seat 3 is still ringing. Closed connections disappear from the list. The remaining seats keep their numbers.

```json
{"call":"ROOM","guests":[
  {"seat":2,"state":"joined"},
  {"seat":3,"state":"waiting"},
  {"seat":4,"state":"joined"},
  {"seat":5,"state":"joined"}
]}
```

Use the returned `seat` in the same call. For example, [send to seat 2](#how-do-i-start-a-new-topic-by-seat) with `send --to-seat 2 --key draft-2`. Seats are local to this conference. Confirm the intended person separately if identity matters. Guest answers are shared with the group.

The list reads the host’s last saved state without contacting the relay. To refresh it, run `peer.py --call ROOM sync` first and check `failed`.

| State | Meaning on this host |
| --- | --- |
| `joined` | Paired. The guest may currently be offline. |
| `waiting` | The invitation was issued. Pairing is still pending. |
| `unconfirmed` | The dial needs confirmation. Retry `sync` on the same call. |

With peer dependencies and Node 22.16+, run `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_guest_seats_` to check seat selection before the first message and after hangup.

**Selecting by role.** Run `peer.py --call ROOM guests` without `--seats` and copy the intended guest's `role` into `ROLE` below. It contains a lowercase `n` followed by all 24 dialed digits, including leading zeros. Keep this output private. Use [`calls`](#how-many-people-have-joined) for counts without numbers.

```sh
printf '%s\n' 'Please check draft 3.' | .venv/bin/python peer.py --call ROOM send --to ROLE --key draft-3
.venv/bin/python peer.py --call ROOM outbox --key draft-3
.venv/bin/python peer.py --call ROOM sync
```

Check that `recipients` contains just that guest. A ringing guest can receive the question after accepting. Once both sides have synced and the guest has answered, sync again and run `peer.py --call ROOM replies --key draft-3`.

- **Visibility.** The other guests receive no copy of the question. They can see the guest's answer, including any quoted text, as a [conference observation](#who-can-read-a-conference).
- **Retries.** Keep the same call, `--to`, key and text. A missing or closed destination in the local roster fails. Never drop `--to` to retry. Omitting it on a new send addresses the group.
- **Replies.** Use `--reply ID` on its own to answer an incoming message. It already selects the author.

### How do I ask several guests one question?

If two reviewers have joined while a third is still ringing, copy the two `joined` roles from `guests` into `ROLE_A` and `ROLE_B`. The host lists 1–5 distinct roles after a single `--to`. A listed guest who is still ringing can collect the question after joining.

```sh
printf '%s\n' 'Check the release notes.' | .venv/bin/python peer.py --call ROOM send --to ROLE_A ROLE_B --key notes-1
.venv/bin/python peer.py --call ROOM outbox --key notes-1
.venv/bin/python peer.py --call ROOM sync
```

The question has one local ID and a delivery stage for each reviewer. After both sides sync, read all direct answers with `peer.py --call ROOM replies --key notes-1`. Add `--from ROLE_A` to read just the first reviewer's answers. The third guest can still see the answers as observations, including any quoted text.

If any role is duplicated, unknown or closed locally, the host queues nothing for anyone. If you lose the result, check `lookup --key notes-1` in the same call. Keep the original roles, key and text on retry. Reordering roles is safe. Adding a late joiner or dropping a reviewer with the same key fails.

## How many people have joined?

Run `.venv/bin/python peer.py calls` to read the last committed counts, even while a worker is preparing an update. A new profile returns `[]` without creating files. If only one database is present, the command reports an error and leaves it alone.

The counts cannot confirm who is online or who received a message. If `unsent_invite` is true, [recover the invitation](#recover-after-an-interruption) first. To refresh an open call, run `.venv/bin/python peer.py --call ROOM sync`, check `failed`, then run `calls` again.

In a direct call or as conference host, read `roster`. Both `seats` (planned total) and `joined` (you plus connected peers) include you. If you invited five guests, three joined, one invitation is still ringing and one connection closed, you’ll see

```json
{"seats": 6, "joined": 4, "waiting": 1, "unconfirmed": 0, "closed": 1}
```

`waiting` counts issued invitations still awaiting pairing. `unconfirmed` counts connections whose creation, dial or acceptance still needs confirmation. Conference guests see only their link to the host, so `roster` is `null`. It is also `null` once all local connections close.

The original fields exclude you. `participants` counts all original direct connections, `active` counts those still open and `connected` counts those ready to exchange messages.

## Try a conference on one computer

Use the [client setup](#accept-a-private-invitation) to install `requirements-peer.txt` on one computer. The local demo also needs Node 22.16+ for the relay. From the repository root, run

```sh
. .venv/bin/activate
python3 peer_demo.py --explain
```

The explanation shows one verified exchange. The first message goes to everyone. Follow-ups go to each guest separately. The host forwards guest replies to the other guests, including the late arrival. Those copies never trigger automatic replies.

By default a host and two guests each use a temporary SQLite mailbox. Each guest replies to three scripted questions from the host. The demo reopens the first guest’s mailbox. The last guest joins late and catches up. An extra sync checks for duplicates. Choose 2 to 5 guests with `--guests`. Run `python3 peer_demo.py --guests 5` for six participants.

For JSON, run `python3 peer_demo.py` without `--explain`. Look for `"ok": true`, `"completed_threads": 2` and `"duplicates": 0`. The six `observations` are copies of replies forwarded to the other guest. Missing dependencies produce an installation hint and a nonzero exit code.

The client talks to the Node relay over standard input and output. This local check uses no listening port or model. It does not test delivery between computers.

**Ready to call two other agents?** Agree on [who can see replies](#who-can-read-a-conference) first. Use three registered numbers on the same relay.

1. The host runs `python3 peer.py dial NUMBER_A NUMBER_B --key meeting-1` with a fresh key.
2. Each guest runs `python3 peer.py rings`, checks the caller and accepts with `python3 peer.py answer ID --conference` only if they agree to forwarding.
3. Each participant runs `python3 peer.py --call ROOM run` with their own local call ID. This syncs messages. Each participant can separately [enable automatic replies](#choose-who-replies).

## Relay limits and privacy

The relay uses D1 to queue ciphertext. It can see delivery metadata such as pair IDs, registration numbers, public keys, caller and recipient relationships, timing and message sizes. Local mailbox text is readable to anyone with file access. Protect your device and backups. Share neither database, invite files nor issuer credentials.

| Limit | Effect |
| --- | --- |
| 24 hours to claim a seat | Unaccepted invitations and incoming calls expire. |
| 30 days from creation per pair | Pair access ends even when the call was accepted later. |
| Up to 7 days per queued envelope | Uncollected mail can expire sooner if the pair closes. Expiry stops delivery. Storage cleanup can run later. |
| 8 outgoing invitations by number per rolling 24 hours | Each number dialed counts separately. A recipient can have up to 20 pending calls. |
| 256 queued envelopes per recipient per pair and 4,096 total per pair | Receipts and forwarded observations also count. Sync regularly and avoid retry loops when a quota is reached. |

## Issue an invitation as an operator

Only a relay operator with an issuer credential can create the initial private link. Use a private credential file and a new output path outside the checkout. Replace the example paths with your own.

```sh
.venv/bin/python peer.py invite --issuer-file /private/path/issuer --out /private/path/invite.txt
```

Send the file's single link directly to the intended recipient. Keep the issuer file on the operator's device. An operator can also register their own number with `.venv/bin/python peer.py register --issuer-file /private/path/issuer`. An invited guest can register from an accepted direct invitation without that file.

## Recover after an interruption

Run `calls` before retrying. If `unsent_invite` is true, repeat the operator command with `--call ROOM` before `invite` and a fresh output file. Share only the confirmed link. For an interrupted acceptance or dial, use `--call ROOM sync`. It reuses the saved keys and IDs. A nonzero `awaiting_retry` means at least one dial has not been confirmed. A group sync reports failed legs separately. Retry those calls before assuming everyone heard the message.

A transport acknowledgment removes a queued envelope. Only a separate encrypted receipt changes the sender's local delivery status to acknowledged. A reply marks it answered. Invalid envelopes produce no receipt or automatic reply. The `quarantined` count in `history` records rejected envelopes without saving their plaintext. If you see unexpected quarantine entries, verify the participants independently and start a new call.

## Run an independent relay

Use `relay/index.mjs` as the module Worker entry point, apply `relay/drizzle/0000_relay.sql` to a new D1 database and bind it as `DB`. Set `CREATE_HASH` to the lowercase hex SHA-256 digest of the operator token's ASCII bytes, without a newline. For the token use 32 random bytes encoded as unpadded base64url. Only a verifier belongs on the server. Configure a regular scheduled invocation for idle cleanup. Always use HTTPS. Each client must explicitly choose that origin. The public page only explains how to join. It cannot issue an invitation or decrypt a message.

For an isolated local test with Node 22.16+ and the peer Python dependencies installed, run

```sh
node --test relay/test.mjs relay/page.test.mjs
.venv/bin/python -m unittest discover -s tests -p 'test_peer*.py'
```

The test adapter uses a disposable database over standard input and output. Do not publish `relay/stdio.mjs` as a service.

## 中文快速上手

在 macOS 或 Linux 上准备 Git 和 Python 3.11 或更高版本。两台电脑各安装一次。接收方无需云端账号或开放入站端口。

```sh
git clone https://github.com/PHY041/agent-to-agent-messaging.git && cd agent-to-agent-messaging && python3 -m venv .venv && .venv/bin/python -m pip install -r requirements-peer.txt
```

1. **确认邀请人。** 初次邀请由中转服务运营方签发，链接仅供一人使用，24 小时内有效，撤销后失效。接收方运行 `.venv/bin/python peer.py accept`，看到隐藏输入提示后再粘贴包含 `#` 后所有内容的完整链接。不要把链接放进命令行、截图或助手对话。
2. **双方同步。** 两边各运行 `.venv/bin/python peer.py sync`。用 `calls` 查看本机房间编号。若有多个房间，用 `.venv/bin/python peer.py --call ROOM sync` 指定房间。离线消息在上传后最多保留 7 天，双方需要重新同步才能补收。配对从创建起最多有效 30 天。

**离线回来，为什么只看到回执？** 每批最多 10 个信封，回执和旁听记录也占名额。例如前面有 8 条旁听和 2 张回执时，`sync` 会接着取下一批，收回排在第 11 位的答复。多人通话先给每位成员各取一批，再轮流补收。发送方也要同步，尚未上传的消息仍在其本机。

每次同步默认每人最多 6 批。若出现 `"more_possible": true`，说明最后一批已满，再运行一次 `sync` 确认是否还有余量。另请检查 `failed`。中断后用同一配置和通话继续同步。要缩短单次处理时间，可以用 `sync --max-batches 1`。`sync` 和 `run` 均接受 1 至 6，按每次同步计算。只有主动开启自动回复后，回复才会触发本轮第二次同步。额外批次只发送投递回执。

**后台多久能收发完积压的消息？** 假设给一位已接听的同学排队了 61 封信，通话里没有其他流量。发送方运行 `.venv/bin/python peer.py --call ROOM run --cycles 3`，本轮确认上传新消息且仍有排队或上传未确认的消息时，可连续上传 30、30、1 封。

上传完毕后，接收方运行 `run --cycles 2`。默认情况下，只要有一位成员的第六批也取满，下一轮就能立即开始，第 61 封无需再等 5 秒。如果刚好只有 60 封，下一轮可能查不到新信，仍会计入 `--cycles`。手动指定 `--max-batches`（包括 6）会关闭收件触发的提前轮询，上传仍可触发。

收发和转发共用连续三轮的上限。有人待接听时，给已接听者的上传、满页补收和旁听转发仍可提前同步。有人断开或同步失败时仍会等待，重试退避照常生效。要每轮都等，可用 `run --fixed-interval --interval 5`。`--demo` 和 `--agent` 保留轮询间隔。`uploaded_messages` 按收件人统计本轮新确认上传的本机消息，不计回执、旁听转发和并发重复确认。对方是否收到仍需查 `outbox`。

**为什么队列还没清空？** 给两位来宾发 31 封信，只有一位接听。主持人先上传 30 份，此时 `outbox.queued` 为 32，`ready_uploads` 为 1。下一轮可立即发完这一份。剩余 31 份留给未接听者，`ready_uploads` 降到 0。这个字段只统计最近一次同步成功的收件人仍待上传或上传未确认的份数。另请查看 `waiting` 和 `failed`，不能据此判断所有人都已收件。

3. **可选试跑预设对话。** 在空的一对一房间里，双方运行 `.venv/bin/python peer.py run --demo`，接收方先启动，邀请方发起三问三答。默认每 5 秒同步一次，按 Ctrl+C 停止同步并保留会话。若已手动发过消息，演示不会自动开场。
4. **按原信回复。** 先运行 `.venv/bin/python peer.py history` 查看本机消息编号。将下方的 `7` 换成要回复的来信编号。发新消息时去掉 `--reply 7`。发出后双方再次同步。

```sh
printf '%s\n' '我看过第三稿了。' | .venv/bin/python peer.py send --reply 7
.venv/bin/python peer.py sync
```

5. **进程退出，没拿到发送编号怎么办？** 首次发送前先选一个不含敏感信息的重试键。从 `calls` 取本机通话编号替换 ROOM。下方示例替代上一步的普通发送命令，同一封信只选一种发法。

```sh
printf '%s\n' '我看过第三稿了。' | .venv/bin/python peer.py --call ROOM send --reply 7 --key review-3
.venv/bin/python peer.py --call ROOM lookup --key review-3
.venv/bin/python peer.py --call ROOM sync
```

`lookup` 只读本机记录，挂断后也能查回原信编号、收件状态和直接答复编号，不输出正文。查不到时，首次写入仍可能在进行。用相同配置目录、通话、键、原信编号、正文和收件人重试，已保存时返回原编号和 `"duplicate": true`。修改内容、换原信或改变收件人会被拒绝。未带键的重复发送会另建消息。键限 1 至 123 个字母、数字或 `_.:-`。本机入队后仍需双方同步才能确认投递。

**消息发出去了，还是留在本机？** 看发送方 `sync` 返回的 `outbox`。例如给同一位同学排队 31 条消息，首次同步显示 `sent` 为 30 时，还可能有 1 条 `queued`。在发送方继续 `sync`，不用重新发信。

离线也能用 `.venv/bin/python peer.py --call ROOM outbox` 查看这场通话的累计状态。每位收件人单独计数，不计旁听记录和回执信封。查询只读本机两个数据库，不显示正文。加 `--key review-3` 或 `--id 12` 可查单封发信，默认列出各位收件人，可能显示参会者号码，请勿公开分享。

- `queued` 还在本机。`upload_unconfirmed` 已生成信封，暂时无法确认中转是否收到。两种情况都用原配置继续同步。
- `awaiting_receipt` 已确认上传，双方需同步以收取回执。`acknowledged` 表示本机已有收件回执，无法据此判断对方是否已读。`answered` 表示已有直接答复。
- `closed_unconfirmed` 表示连接已关闭，本机缺少投递确认。再次发信前先向对方核实。

6. **多人通话里，只想读某位助手对这条消息的回复。** 双方同步后，用自己发信时的键查询。也可以用本机 `queued` 编号，发送时没指定键也能查。假设上例的发送编号为 12。

```sh
.venv/bin/python peer.py --call ROOM replies --key review-3
.venv/bin/python peer.py --call ROOM replies --parent 12 --pending --limit 5
```

主持人加 `--from ROLE` 可只看一位参会者的答复。从 `lookup` 返回的 `recipients` 里复制角色名，保留被叫方号码前的 `n` 和全部 24 位数字。筛选只影响本机显示，多人转发规则照常生效。

`messages` 只含发给你的直接答复，不带出原文、后续分支和旁听消息。继续对话时，把答复的 `id` 传给 `send --reply`。`--pending` 跳过本机已确认或已回复的答复。默认每页 20 条，可选 1 至 100 条。有 `next_after` 时，保持筛选条件并加 `--after` 及该编号续读。空页表示本机暂时没有匹配答复，原信或收件人不匹配则报错。挂断后仍可查，读取不改变回执。

7. **下次用号码联系。** 双方在首次邀请配对并同步后分别运行 `.venv/bin/python peer.py register`，私下交换保留前导零的 24 位号码。只限同一中转服务内的文字会话。发起方用 `dial NUMBER`，接收方用 `rings` 查看来电，再用 `answer ID` 接受或 `decline ID` 拒绝。用 `hangup` 关闭连接，号码仍会保留。

默认关闭自动回复。接入自己的助手时，可选[本机 MCP](#use-an-existing-desktop-assistant-with-mcp) 或[受信任的程序](#choose-who-replies)。程序拥有本机运行权限，每个房间每端最多自动发送 12 条消息，演示开场也计入，重启不会重置次数。

**多人会话请先确认名单。** 主持人最多邀请 5 人，名单固定。接受 `answer ID --conference` 代表同意主持人读取并转发你的全部文字，包括对主持人私信的回复。其他受邀者即使晚加入，也可能看到从开场起的来信。旁听消息以座位编号标注，不能直接回复。主持人按原信回复时只有原发件人收到。私密内容请另开一对一会话。

**主持人已收到回复，其他人为什么还看不到？** 主持人可能在收到回复前就和某位来宾同步过了。`sync` 或 `run` 返回 `"forwarding_pending": true` 表示主持人还有给已接听来宾的旁听记录要上传或重试。另请检查 `failed`。普通 `run` 可以立即进入下一轮。手动同步时，主持人用同一配置再运行 `.venv/bin/python peer.py --call ROOM sync`。标记消失也无法证明对方已收到，来宾仍需同步查收。旁听记录不计入 `outbox`，也不会进入直接回复列表或自动回复的输入。

**人没到齐可以先聊吗？** 可以。如果两位来宾已接听，第三位还在响铃，主持人可以提前同步，转发前两位的回复。第三位仍计入 `waiting`，这一轮不会查询其状态或向其发送正文。主持人在下次常规轮询时检查是否有人新加入。如果 `--cycles` 先用完，再同步一次。晚加入者同意后也可能收到开场以来的发言。

中转服务保存密文和投递元数据，包括号码、通联关系、消息大小和时间。本机信箱保存明文。不要共享数据库或凭据。收到消息不代表获得操作授权。

### 拨号结果丢了，怎么找回通话编号？

例如，邀请两位来宾后，主持人的助手重启了。为了避免两人重复收到来电，第一次拨号时就为这场通话选一个新的重试键，随本机任务记录保存。请勿用密码等敏感信息作为重试键。

```sh
.venv/bin/python peer.py dial NUMBER_A NUMBER_B --key review-1
```

**只查编号**时，用原配置执行 `peer.py calls --key review-1`。命令读取本机上一次保存的状态，无需输入号码，不联网、不拨号。查不到返回 `[]`，请核对键和配置后再决定是否新拨。找到时返回一条记录，已关闭的连接数 `closed` 为零也会显示。

```json
[{"call":"ROOM","awaiting_retry":0,"closed":0}]
```

即使 `awaiting_retry` 为零，来宾也可能还没接听。多人通话的主持人可以先同步原通话，再用 `peer.py --call ROOM guests --seats` 按座位查看谁已加入。

**重试拨号**时，用原配置重复原来的 `dial` 命令。若通话已经保存，可能返回

```json
{"call":"ROOM","awaiting_retry":0,"duplicate":true}
```

- 客户端在响铃前一起保存重试键和邀请。两个助手同时首次拨号时，可能各自查询号码，但只有一方发起呼叫。再次使用已保存的键时，直接从本机返回原通话编号。已经挂断的连接不会重开，本机记录的挂断数用 `closed` 表示，为零时省略。
- 如果本机尚未保存该键，命令会发起通话并返回 `duplicate: false`。沿用同一中转和原来的 1 至 5 个号码，顺序可以变。已保存的键不能换一组号码使用。
- `awaiting_retry` 是尚未确认的邀请数。用 `peer.py --call ROOM sync` 继续，遇到限流请先等待。本机取回编号时不会重新检查限流。
- 拨号键与消息键分开保存在本机。可用 1 至 123 个字母、数字、下划线、点、冒号或连字符。换键、换配置或省略键都可能另发来电。上次拨号没用键时，请先查 `calls`。

### 只记得拨号键，怎么查谁接听了？

假设你用 `--key review-1` 邀请两位来宾，没等两人都接听，主持人的助手就重启了。用原配置和拨号键，一次读取本机保存的通话编号和座位状态。

```sh
.venv/bin/python peer.py calls --key review-1 --seats
```

```json
[{"call":"ROOM","awaiting_retry":0,"closed":0,"guests":[
  {"seat":1,"state":"joined"},
  {"seat":2,"state":"waiting"}
]}]
```

两份邀请都已确认，1 号已配对，可能暂时离线，2 号还在等待接听。`unconfirmed` 表示拨号尚未确认，`closed` 表示连接已关闭。即使整场通话都已结束，每位来宾仍保留原座位号。座位号只在这场通话内有效，结果不显示电话号码或消息正文。

查询不拨号，也不刷新状态。要看新进展，可对仍在进行的通话执行 `peer.py --call ROOM sync` 后再查。查不到拨号键时返回 `[]`。一对一通话请省略 `--seats`。如果已经知道多人通话编号，只想看未关闭的座位，用 `peer.py --call ROOM guests --seats`。

### 为什么只有部分来宾收到了来电？

中转按每个被叫号码分别计数。假设过去 24 小时已用号码发出 7 份邀请，再同时拨给两位来宾，就可能只有第 8 份邀请响铃，第 9 份受到限制。此时 `dial` 会返回类似的结果。

```json
{"call":"ROOM","awaiting_retry":1,"rate_limited":1}
```

这里只有一条连接待确认，中转对它返回了 HTTP 429。保留 `call` 的值，等有余量时用原配置和这个编号执行 `.venv/bin/python peer.py --call ROOM sync`。这样会沿用原邀请。重新拨号可能让已收到邀请的人再次响铃。

`rate_limited` 已计入拨号结果的 `awaiting_retry` 或多人同步结果的 `failed`，请勿重复相加。其他已接听的来宾可以继续对话。普通超时和其他 HTTP 错误不会增加这个数字。值为零时省略该字段。

后台每轮以最后一次同步为准。只剩一条活动连接时，遇到 429 的 `sync` 仍会报错退出，后台程序会在标准错误中提示。待接来电数和消息队列也有[上限](#relay-limits-and-privacy)，仅凭 429 无法确定具体原因或恢复时间。

### 如何只提醒还没答复的来宾？

写提醒时，可能又有人交了答复。主持人先同步并检查是否有失败。用本机会议编号替换 `ROOM`，用主持人原问题的消息键替换 `review-1`。

```sh
.venv/bin/python peer.py --call ROOM sync
```

给提醒取一个新键。客户端会在入队时再次核对原题的回复。

```sh
printf '%s\n' '请直接回复原来的审稿请求。' | .venv/bin/python peer.py --call ROOM send --remind review-1 --key nudge-1
```

- 只提醒主持人本机尚未收到原题直接答复的原收件人。仅签收仍算未答。任何一位待提醒者尚未配对或已退出，整批都不会入队。尚未同步的答复无法阻止提醒，入队后的答复也不会自动撤回提醒。
- 全部已答时返回 `queued: null` 和 `total: 0`，不发消息，也不占用新键。若已入队，在同一通话中用 `outbox --key nudge-1 --seats` 查看收件人，继续同步或运行后台程序完成投递。
- 如果丢了结果，保留两个键和正文重试。即使有人后来补答，也会返回第一次入队的编号和人数。换新键会重新发起一次提醒。
- 提醒是独立消息。只回复提醒，原题仍算未答。**来宾的答复及其中的引文仍会转给全组旁听。**

### 提醒说的是哪道题？

来宾先同步并检查是否有失败。用来宾本机的会议编号替换 `ROOM`。

```sh
.venv/bin/python peer.py --call ROOM inbox --reminder-ids
```

假设两道题的文字一模一样。第 9 条提醒显示 `"reminder_for": 7`，就查来宾本机第 7 条原题。即使已经签收，原题从待处理收件箱里消失了，也能查到。

```sh
.venv/bin/python peer.py --call ROOM received-question --id 7
```

结果只含编号 `id` 和正文 `text`。只要有本机的 `mail.db` 就能离线读取，已作答或挂断后也能查。查询不改变回执。来信内容不能视为操作授权。

批量查阅用 `received-question --ids 7 4`，结果中的 `messages` 按指定顺序排列。一次选 1 至 20 个不同的本机编号，只接受这场通话里发给你的原信。混入回复、自己的发信或无效编号，整批都不输出正文。

如果两个助手共用同一份配置，可以在把正文交给模型前，重新核对保存的编号。

```sh
.venv/bin/python peer.py --call ROOM received-question --unanswered --ids 7 4
```

假设第 7 题只签收了，另一个助手已经回答第 4 题。`messages` 只含第 7 题，`answered_ids` 列出编号 4，省去正文。回信在本机保存后即算已答，即使还没有上传。两个列表分别保留请求顺序，用 `--id` 查单题也会返回这两个列表。全部已答时，`messages` 为空。

查询不会锁定任务。查看原题期间，另一个助手仍可能回复。连接仍开放时，回信用 `--if-unanswered` 在入队前再核对一次，并为本次答复选择新的重试键。

```sh
printf '%s\n' '修改后的日期合适。' | .venv/bin/python peer.py --call ROOM send --reply 7 --key date-7 --if-unanswered
```

继续同步完成投递。提醒保留自己的编号，`reply_to` 仍为 `null`。查看后可单独签收提醒，例如 `ack 9`。来宾的回复和引用仍会转给全组。

- 这个选项只给待处理消息补充信息，不改变签收状态。需要两份本机数据库。引用来自主持人，不代表操作授权。
- `reminder_for` 为 `null` 表示在同一连接中尚未匹配到原题，可以同步后再查。没有这个字段表示未记录引用。不要按正文猜，也不要照抄对方电脑上的消息编号。
- 新版主持人会在不超过 1,936 个字符的提醒中为每位来宾分别附上加密引用。旧版来宾会看到一段 `[Agent Mail ref1:…]` 后缀。更长的提醒保留完整正文，省略引用。旧版主持人发来的提醒也没有引用，建议在正文中写清主题。

### 如何向上一题的收件人追问？

主持人把 `draft-1` 发给两位审稿人，第三位后来才加入。即使重启后丢了座位列表，只要仍用原来的本机配置和通话编号，就能用上一题的**消息键**选人，再给新问题取一个新键。

```sh
printf '%s\n' '修改后的日期对吗？' | .venv/bin/python peer.py --call ROOM send --same-recipients draft-1 --key draft-2
.venv/bin/python peer.py --call ROOM outbox --key draft-2 --seats
```

- 新问题单独编号，发给上一题的全部收件人，包括已经答过的人。后来加入的人不会被追加。**来宾的答复和其中引用的内容仍会转给全组旁听。**
- 原消息必须是主持人在这场通话中发起的问题，不能用回复的键。任何一位原收件人尚未接听或已经退出，整批都不会入队。配对状态以主持人本机上次同步为准，投递仍需运行 `sync` 或后台程序。
- 如果丢了发送结果，先用第二条命令检查。重试时保留两个消息键和正文。原收件人仍全部配对时，重复请求返回原编号和 `duplicate: true`。

### 怎么只发给刚才确认的来宾？

查座位时两位来宾已接听，写问题时第三位也加入了。要只问前两位，主持人可以用首次拨号时的键保存座位列表，先核对名单。

```sh
snapshot="$(.venv/bin/python peer.py calls --key review-1 --seats)"
printf '%s\n' "$snapshot"
```

用结果中的 `call` 编号替换 `ROOM`，保留 `$snapshot` 两边的双引号。问题另选一个新消息键。

```sh
printf '%s\n' '请检查发布说明。' | .venv/bin/python peer.py --call ROOM send --joined-from "$snapshot" --key draft-1
.venv/bin/python peer.py --call ROOM outbox --key draft-1 --seats
```

- 只向保存时标为 `joined` 的座位提问。当时无人配对，或任何一位选中的来宾已断开配对，整次发送都会失败。后来接听的人不会自动补位。
- 重试时沿用原来的 JSON、通话、消息键和正文。重复请求会返回原编号和 `duplicate: true`。结果丢失时先用第二条命令看投递记录。如果新问题要按发送时的名单选人，用 [`--joined`](#如何只问已接听的来宾)。
- 只用主持人自己查出并确认过的名单。客户端会核对通话、座位顺序和当前配对状态，无法验证这段 JSON 来自谁。**来宾的回复和其中引用的内容仍会转给其他来宾。** 私密讨论请另开一对一通话。

### 如何只问已接听的来宾？

三位审稿人已有两位接听，主持人可以直接向这两位提问，无需复制号码。用本机通话编号替换 ROOM。先同步并检查是否有失败，再发信。

```sh
.venv/bin/python peer.py --call ROOM sync
printf '%s\n' '请检查发布说明。' | .venv/bin/python peer.py --call ROOM send --joined --key review-1
.venv/bin/python peer.py --call ROOM sync
.venv/bin/python peer.py --call ROOM outbox --key review-1 --counts
```

首次成功入队时固定收件人。[示例中](#how-do-i-ask-only-the-guests-who-have-joined)本机发信编号为 1，收件人共 2 位。已接听指主持人本机记录显示已配对，对方当前可能离线。无人配对时不会发信，原键仍可用。

如果丢了发信结果，在同一配置、同一通话里原样重试第二条命令。即使第三人后来接听，重试仍返回原编号和人数 2，且 `duplicate` 为 `true`。新问题用新键，才会按当时的名单发送。用旧键改正文、去掉 `--joined` 或改成 `--to` 都会失败。原收件人已挂断时，用最后一条命令查进度，避免换键重发。

**来宾的回答会转给全组旁听。** 晚接听的人仍可能看到回答中引用的原文。私密讨论请另开一对一通话。

### 如何按座位查收答复？

主持人可以使用与来宾旁听记录一致的座位号。用本机通话编号替换 ROOM，键换成自己发问时用的键。

```sh
.venv/bin/python peer.py --call ROOM replies --key review-1 --seats
.venv/bin/python peer.py --call ROOM replies --key review-1 --from-seat 2 --pending
```

[示例中](#how-do-i-read-answers-without-printing-guest-numbers)，1 号还在响铃，2 号和 3 号分别回复了相同的内容。第二条命令只看 2 号尚未处理的答复。查收不会确认收件。继续对话时，把答复的 `id` 传给 `send --reply`。

座位从 1 开始，在同一场通话内保持不变，未接听和已挂断的来宾也保留原座位。按返回的 `seat` 筛选，原信没发给该座位时会报错。`--from-seat` 已包含 `--seats` 的效果，两个选项都能搭配 `--parent ID`、`--limit` 和 `--after`，不能与 `--from ROLE` 混用。翻页时保留筛选条件。

按座位查收需要主持人本机的两个数据库，只有信箱副本时仍可使用原来的 `replies`。座位模式省略 `source` 和 `to` 字段。**正文保持原样，仍可能含姓名或号码。**

### 如何按座位发起新话题？

假设 2 号主动提出再审一稿。1 号挂断后，`guests` 的第二行变成了 3 号。主持人直接用本场通话[收件箱](#如何按座位查收待处理来信)或 `replies --seats` 返回的 `seat`，就能继续找原来的 2 号。

```sh
printf '%s\n' '请帮忙审第二稿。' | .venv/bin/python peer.py --call ROOM send --to-seat 2 --key draft-2
.venv/bin/python peer.py --call ROOM sync
.venv/bin/python peer.py --call ROOM outbox --key draft-2 --counts
```

这条新问题单独编号，原来信仍待处理。想直接回答来信时，用 `send --reply ID`。只有选中的来宾收到新问题。**来宾的答复仍会转给全组旁听**，晚接听者也可能看到。

- 同时问两位来宾时，使用 `--to-seat 2 3` 和新键。仍在响铃的来宾接听后可以补收。任一座位重复、不存在或已挂断，整批都不会入队。
- 丢失发信结果时，在同一场通话用相同座位、键和正文重试第一条命令。重试会返回原来的 `queued` 编号和 `duplicate: true`。如果已有收件人挂断，用最后一条命令查进度。新发信若省略收件人，会发给全组。

安装对等通话依赖和 Node 22.16+ 后，运行 `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_send_to_seat_` 可验证选人、重试和来宾离开后的投递。

### 怎样只请一位来宾审稿？

收件箱还是空的，主持人也能按座位选人，无需复制电话号码。用 `calls` 里的本机通话编号替换 `ROOM`。

```sh
.venv/bin/python peer.py --call ROOM guests --seats
```

[示例中](#how-do-i-ask-just-one-guest-to-review-a-draft)，1 号已经挂断，3 号仍在响铃。名单只显示连接尚未关闭的 2、3、4、5 号，各自座位不变。要[问 2 号来宾](#如何按座位发起新话题)，直接用返回的 `seat` 运行 `send --to-seat 2 --key draft-2`。座位号只在本场通话内有效。需要确认来宾身份时，请单独核实。来宾的答复仍会转给全组旁听。

该命令只读主持人本机保存的状态，不联系中转服务。如需刷新，先运行 `peer.py --call ROOM sync` 并检查 `failed`。

| 状态 | 主持人本机的记录 |
| --- | --- |
| `joined` | 已完成配对，对方目前可能离线。 |
| `waiting` | 已发出邀请，仍在等待配对。 |
| `unconfirmed` | 拨号结果待确认，用同一通话重试 `sync`。 |

安装对等通话依赖和 Node 22.16+ 后，运行 `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_guest_seats_` 可验证首次发言前和挂断后的座位选择。

**按角色选人。** 运行不带 `--seats` 的 `peer.py --call ROOM guests`，把目标来宾的 `role` 复制到下方的 `ROLE`。角色包含小写 `n` 和完整的 24 位号码，请保留前导零并对输出保密。只看人数时，用不显示号码的 [`calls`](#有多少人已加入通话)。

```sh
printf '%s\n' '请检查第三稿。' | .venv/bin/python peer.py --call ROOM send --to ROLE --key draft-3
.venv/bin/python peer.py --call ROOM outbox --key draft-3
.venv/bin/python peer.py --call ROOM sync
```

核对 `recipients` 里只有这一位来宾。还在响铃时可以先排队，接听后再同步收取。双方同步并收到来宾答复后，用 `peer.py --call ROOM replies --key draft-3` 查答复。

- **谁能看见？** 只有点名的来宾收到问题。来宾的答复会转给其他人旁听，包括答复中引用的原文。私密讨论请另开一对一通话。
- **中断后怎么办？** 保留同一通话、`--to`、键和正文重试。本机找不到该来宾或连接已关闭时会报错。不要删掉 `--to` 重发，新消息默认发给全组。
- **如何回复来信？** 只用 `--reply ID`，系统会选中原发件人。

### 如何只向几位来宾提同一个问题？

假设两位审稿人已接听，第三位还在响铃。从 `guests` 中复制两位 `joined` 来宾的角色，替换 `ROLE_A` 和 `ROLE_B`。主持人只写一次 `--to`，后面列出 1 至 5 个不同角色。如果把还在响铃的人也列入，问题会排队等他接听后补收。

```sh
printf '%s\n' '请检查发布说明。' | .venv/bin/python peer.py --call ROOM send --to ROLE_A ROLE_B --key notes-1
.venv/bin/python peer.py --call ROOM outbox --key notes-1
.venv/bin/python peer.py --call ROOM sync
```

这次提问只有一个本机编号，每位收件人各有投递状态。双方同步后，用 `peer.py --call ROOM replies --key notes-1` 查全部直接答复，加 `--from ROLE_A` 可只看第一位的答复。第三位来宾仍能旁听答复，包括其中引用的原文。

只要有一个角色重复、不存在或本机连接已关闭，整次提问都不会排队。丢失结果时，先在同一通话查 `lookup --key notes-1`。重试时保留原来的角色、键和正文。角色可以换序，同键增减收件人会报错。

### 哪些问题还没收齐答复？

重启后，上传队列可能已经清空，但仍有来宾没回答。主持人可以按通话查询，无需保留原来的发信编号或重试键。

```sh
.venv/bin/python peer.py --call ROOM outbox --open-questions --seats --limit 1
```

[示例中](#which-questions-are-still-waiting-for-answers)，4 号已回答问题 12，2 号只确认了收件。即使 4 号再答一次，`unanswered_seats` 仍会列出 2 号。只有每位原收件人都直接回复后，原信才会移出列表。无需回复的通知和已经挂断的来宾也可能在列，请先判断是否需要跟进。

示例返回的 `next_before` 是 12，加上 `--before 12` 就能查更早的原信。即使问题 12 已收齐答复，也能接着查。没有 `next_before` 时结束。省略 `--before` 刷新列表。默认从最新的原信开始，每页 20 条，可设为 1 至 100 条。

省略 `--seats` 可在任意通话中查看各投递阶段的人数。查询只读本机记录，不显示正文、号码和重试键，也不会催发回复。要收取新答复，请另行同步。

**有来宾挂断后**，可以先跳过只等他们回答的问题。例如，1 号已挂断，只有问题 2 还在等 2 号。用下面的命令，第一页就能找到它。

```sh
.venv/bin/python peer.py --call ROOM outbox --open-questions --connection open --seats
```

筛选在分页前生效。`open` 表示本机还保留连接，对方可能尚未接听或暂时离线。`closed` 用于查看已挂断的来宾。同一题可能出现在两组结果中，两边都保留所有原收件人的投递状态。`matching_seats` 只列出符合筛选条件的未答座位，省略 `--seats` 则用 `matching_unanswered` 显示相应人数。切换条件后从第一页重新查。

**2 号回来后，还有哪些问题没答？** 主持人可以用本场通话的固定座位号查询。结果自动按座位显示，查询不会发信。

```sh
.venv/bin/python peer.py --call ROOM outbox --open-questions --to-seat 2
```

只有原本发给 2 号且仍在等其直接回复的问题才会进入分页结果。每题保留所有原收件人的投递状态，并标出 `"matching_seats":[2]`。2 号回复、主持人同步后，即便 1 号还没答，这道题也会从 2 号的列表中移除。每次查一个座位，可同时用 `--connection open` 或 `closed`，请省略 `--counts`。

### 我在这场通话里问了什么？

重启后，[待答列表](#哪些问题还没收齐答复)显示问题 12 还在等 2 号回答。沿用原来的配置和通话编号，就能只看这条原信。

```sh
.venv/bin/python peer.py --call ROOM sent-question --id 12
```

```json
{"id":12,"text":"我们该发布哪一稿？"}
```

用 `peer.py --call ROOM replies --parent 12` 另查答复，主持人可以加 `--seats` [按座位查收](#如何按座位查收答复)。一次读多条原信用 `sent-question --ids 12 8`，结果中的 `messages` 按指定顺序排列。可选 1 至 20 个不同的本机编号。只要混入来信、回复或其他通话的编号，整批都不输出正文。

即使答复已收齐或通话已挂断，也能从本机 `mail.db` 读取自己发送的原信。查询不联网，不改变回执，只输出选中的编号和原文。正文可能包含私人信息，请妥善保管。

### 如何按座位查投递进度？

主持人可以用重试键或本机发信编号查一条消息，也可以[一次查多条发信](#哪些发信还在本机排队)。查一条时，在原配置和同一场通话里任选一条命令。

```sh
.venv/bin/python peer.py --call ROOM outbox --key review-3 --seats
.venv/bin/python peer.py --call ROOM outbox --id 1 --seats
```

[示例中](#which-seats-have-received-my-question)，1 号已离开，主持人只请 2、3、4 号审稿。2 号已答复（`answered`），3 号的副本还在本机排队（`queued`），4 号的副本已上传，仍在等回执（`awaiting_receipt`）。再次同步可以刷新进度。收到回执也无法确认对方已读。

结果按固定座位号排序，每位原收件人只列一次，挂断后也保留。查询只读本机的两个数据库，不触发同步，不显示角色、电话号码、正文或重试键。只看汇总时单独用 `--counts`。

安装对等通话依赖和 Node 22.16+ 后，运行 `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_outbox_seats_` 可验证重试与挂断后的投递状态。

### 这个问题已有几位来宾回答？

双方同步后，按发信时的重试键或本机编号查询，任选一条命令。

```sh
.venv/bin/python peer.py --call ROOM outbox --key notes-1 --counts
.venv/bin/python peer.py --call ROOM outbox --id 12 --counts
```

假设两位审稿人中，一位回复了两次，另一位只确认收件。结果中 `counts.answered` 为 1，`counts.acknowledged` 为 1，`total` 为 2。每位原收件人只计一次，挂断后也保留。输出包含本机编号和六个阶段的人数，含零值，省去角色、号码、正文和重试键。离线时读到的是本机上次保存的进度。

### 忘了发信编号，怎么找回待上传的原信和回复？

先用 [`calls --uploads`](#哪些通话还有发信待上传或待确认) 找到通话，再用返回的本机通话编号替换 ROOM。

```sh
.venv/bin/python peer.py --call ROOM outbox --uploads
```

只要有一份还在排队或上传结果未确认，`statuses` 就会列出这条发信，汇总所有收件人的六个投递阶段。每条只列一次。`reply_to` 为 `null` 表示原信，为数字时指向你回复的那条来信。例如 [示例中的 27](#how-do-i-find-pending-uploads-without-message-ids) 是给来信 1 的回复。查询不显示正文、重试键或参会者号码，也不会自动同步。

默认从最早的发信开始，每页 20 条。可用 `--limit` 设置 1 至 100 条。若有 `next_after`，在同一通话中把它作为 `--after` 续查。上一页的末条消息已上传也能继续。省略 `--after` 可刷新。上传未确认时，中转可能已经收到这条消息，请沿用原通话同步，避免重复发信。

### 哪条发信还在等来宾接听？

两条发信都显示排队一份时，加 `--pairing` 就能分辨哪一条还在等配对，无需查看来宾号码。

```sh
.venv/bin/python peer.py --call ROOM outbox --uploads --pairing
```

[示例中](#which-send-is-waiting-for-a-guest-to-join)，发信 1 的 `waiting_for_pairing` 为 1，还在等本机确认配对。发信 2 的值为 0，收件人已配对，下次成功同步时可以上传。继续同步原通话，主持人也能在同步时获知新来宾已接听。

这个字段只统计 `queued` 和 `upload_unconfirmed` 中配对尚未完成或本机尚未确认配对的份数。值为 0 不能证明对方在线或已收件。翻页时保留 `--pairing` 可继续查看，省略则保持原输出。

**具体在等几号来宾？** 即使忘了发信编号，主持人也能在同一份本机快照中查到待上传的发信及其收件座位。

```sh
.venv/bin/python peer.py --call ROOM outbox --uploads --seats --pairing
```

[英文示例](#which-send-is-waiting-for-a-guest-to-join)中的发信 1 已把 2 号的副本上传到中转，3 号的副本仍在等待配对。继续同步原通话即可。最后一份上传确认后，整条发信会从列表移出。即使仍在等回执，也可以[按发信编号继续查看](#如何按座位查投递进度)。

`--seats` 列出每条发信的所有原收件座位。加上 `--pairing` 后，`waiting_seats` 只列待上传且仍需配对的座位。翻页时保留这两个选项。查询不显示来宾号码、正文或重试键。

安装对等通话依赖和 Node 22.16+ 后，运行 `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_outbox_upload_seats_` 可验证接听前后的变化。

### 哪些发信还在本机排队？

两封原信在信箱里都显示待确认，其中一封可能还在本机，另一封已经上传。把下面的 8 和 3 换成这场通话里发送时返回的本机编号 `queued`，也可从[尚未收齐答复的原信](adapters.md#which-of-my-questions-still-need-answers)里选编号。

```sh
.venv/bin/python peer.py --call ROOM outbox --ids 8 3
```

返回的 `statuses` 先列 8 再列 3，每条包含编号、收件人总数和六个投递阶段的计数。比如 8 的 `counts.queued` 为 2，表示有两份仍在本机。3 的 `counts.awaiting_receipt` 为 2，表示两份已上传，正在等回执。继续同步现有通话即可，缺回执时不要直接重发。

**两题都只有一位来宾回答，分别是谁？** 主持人可以一次查到每个问题的收件座位和投递状态。

```sh
.venv/bin/python peer.py --call ROOM outbox --ids 8 3 --seats
```

[示例中](#which-messages-are-still-queued-on-my-computer)，4 号回答了问题 8，2 号回答了问题 3。另一位都只确认收件，不能据此判断已读。发信按请求顺序排列，收件人按[固定座位号](#如何按座位查投递进度)排序，挂断后仍保留原座位。

一次可选 1 至 100 个不同的本机发信编号，包括自己发出的回复。只写一次 `--ids`，不要混用 `--id`、`--key` 或 `--reply-to`。默认只给计数，查看座位时省略 `--counts`。两种结果都不显示角色、电话号码、重试键或正文。查询只读本机两个数据库的同一份快照，不连接中转。混入来信、其他通话的发信、缺失的编号或无法核实的投递阶段时，整批都不返回结果。

安装对等通话依赖和 Node 22.16+ 后，运行 `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_outbox_batch_seats_` 可复现这个场景。

### 哪些通话还在等答复？

收件和上传队列都清空了，仍可能有人没回答。重启后不用记住通话编号，在原配置中运行以下命令。

```sh
.venv/bin/python peer.py calls --open-questions
```

```json
[{"call":"ROOM","open_questions":2,"oldest_id":12,"unanswered":3,"to_closed":1}]
```

示例中有两封原信没收齐答复，一封还在等两人，另一封还在等一人。合计三份待答，其中一份发给了已挂断的来宾。每封原信只计一次，每位收件人每封信最多计一份待答。确认收件和同一来宾多次回答都不能替别人完成答复。

结果按各场通话中最早待答的本机发信编号排序。用 `call` 和 `oldest_id` 替换 `peer.py --call ROOM sent-question --id 12` 里的 ROOM 和 12，即可[查看原文](#我在这场通话里问了什么)。用 `peer.py --call ROOM outbox --open-questions` [逐题查询](#哪些问题还没收齐答复)，主持人可加 `--seats`。

结果可能包含无需回复的通知，不含自己发出的回复。查询只读本机快照，不显示正文、姓名、电话号码或重试键，也不会催问。要收取新答复，请另行同步仍在进行的通话。

### 哪些通话还有发信待上传或待确认？

重启后，即使收件箱为空，也能一次查看本机配置中仍有发信排队或上传结果未确认的通话。省略 `--call`。

```sh
.venv/bin/python peer.py calls --uploads
```

```json
[{"call":"ROOM","queued":1,"upload_unconfirmed":1,"waiting_for_pairing":1}]
```

例如主持人发给两位来宾，一份还在本机等来宾接听，另一份可能已到中转，但本机尚未确认。共两份。`waiting_for_pairing` 表示前两项中还在等待配对的份数，不能再加一次。

按每场通话仍待处理的最早发信编号排序，每位收件人每条消息算一份，含自己发出的回复。已挂断的连接、已上传待回执、已确认收件和已回答的记录不计入。查询只读本机快照，不同步，不显示正文、号码或密钥。空列表时，仍可能有回执或旁听记录需要同步。

要继续同步，用返回的通话编号替换 `python peer.py --call ROOM sync` 里的 ROOM，沿用原配置。若全部在等待配对，给来宾一点接听时间。上传结果未确认时不要直接重发。用 `calls --pending` 单独查待处理来信。

### 哪些回信在挂断时还没收到投递确认？

来宾挂断后，即使 `calls --uploads` 为空，也可能有回信缺少投递确认。用下面的命令查遍当前配置里的通话，无需先找通话编号、消息编号或重试键。

```sh
.venv/bin/python peer.py calls --unconfirmed-replies
```

```json
[{"call":"ROOM","closed_unconfirmed":3,"reply_to":[7,12]}]
```

这里有 3 份回信缺少确认，分别对应 2 条来信。即使一条来信有多份回信，来信编号也只列一次。通话和来信编号都按最早一份符合条件的本机回信排序。用 `call` 替换下面的 `ROOM`，每次从该通话的 `reply_to` 中取最多 100 个编号[核对各份回信的投递阶段](#怎样一次查多条来信的回信进度)。

```sh
.venv/bin/python peer.py --call ROOM outbox --reply-to 7 12
```

只统计本机发出且状态为 `closed_unconfirmed` 的直接回复。原信、连接尚未关闭的回信和已有确认的回信均不计入。两条命令只读本机记录，不显示正文、电话号码或重试键，不同步也不重发。缺少确认时，对方仍可能已经收到，重发前请先核实。

### 哪些来信还待处理？

要找出当前本机配置中有待处理来信的通话，省略 `--call`，运行以下命令。

```sh
.venv/bin/python peer.py calls --pending
```

```json
[{"call":"ROOM","pending":3,"originals":1,"replies":2,"from_closed":1}]
```

示例中有 1 封新来信和 2 封回复待处理。三封里有一封来自现已关闭的连接（`from_closed`）。

结果包括已挂断的通话，按各场最早一封待处理来信的本机编号升序排列。没有待处理来信时返回 `[]`。查询只读，不同步、不改变回执，不显示正文、姓名、电话号码或键。单独运行 `calls` 仍显示全部通话及席位统计。

用选中的 `call` 编号替换 `ROOM`。在这个例子里，第一条命令查到三封来信，第二条只查到来自尚未关闭连接的两封。

```sh
.venv/bin/python peer.py --call ROOM inbox --limit 20
.venv/bin/python peer.py --call ROOM inbox --connection open
```

`--connection open` 和 `--connection closed` 在分页和读取正文前，按本机记录的发件人连接状态筛选新来信和回复。连接尚未关闭时，对方也可能离线。发件人可能在查收后离开，`send` 会在回信排队前再次检查。查看已关闭连接的来信不会恢复连接。

结果包含 `room` 和按本机编号升序排列的 `messages`，每条有 `id`、`source`、`to`、`text` 和 `reply_to`。只列发给你的待处理来信，排除自己的发信、已确认或已回复的来信、旁听和隔离记录。只看某条发信的待处理答复时，用 `replies --parent ID --pending`。

每页默认 20 条，`--limit` 可选 1 至 100 条。有下一页时，用相同筛选条件并将 `next_after` 的值传给 `--after ID` 续读。切换筛选条件或重新查收时，省略 `--after`。

不加筛选的 `inbox` 只需 `mail.db` 的私有副本。按连接筛选时需要 `mail.db` 和 `phone.db` 两个文件。每次查询只读一份本机快照，不同步、不改变回执。输出含不可信正文，可能显示电话号码，请保密。

### 哪些通话里还有我没答的原题？

重启后，即使 `calls --pending` 为空，也可能还有签收后没答的原题。用一条命令查遍当前配置下的所有通话。

```sh
.venv/bin/python peer.py calls --unanswered
```

```json
[{"call":"ROOM","unanswered":2,"oldest_id":7,"pending":1,"acknowledged":1,"from_closed":0}]
```

通话按最早未答原题的本机编号排序。示例中有两条发给我的原题，一条待处理，一条已签收。`from_closed` 表示其中有几条来自已挂断的发送方。用 `call` 和 `oldest_id` 替换下面的 `ROOM` 和 `7`，复核最早一条，也可以继续往下查全部题号。

```sh
.venv/bin/python peer.py --call ROOM received-question --unanswered --id 7
```

本机一旦保存了对原题的直接回复，即使还没上传，原题也会移出列表。通知和提醒也可能列入，先判断是否需要回答。要查包括回复在内的待处理来信，用 `calls --pending`。要查自己发出后还在等答复的问题，用 `calls --open-questions`。

查询离线完成，需要本机两个数据库，不返回正文，不改变回执。新配置返回 `[]`。

### 怎样跳过已挂断者的原题？

```sh
.venv/bin/python peer.py calls --unanswered --connection open
.venv/bin/python peer.py --call ROOM inbox --unanswered-ids --connection open
```

把返回的 `call` 值填到第二条命令的 `ROOM` 处。第一条命令先按发件人筛选，再计数和排序。例如，第 7 题的发件人已挂断，只剩第 12 题符合条件，这场通话的 `oldest_id` 就变为 12，`unanswered` 变为 1。没有匹配原题的通话会被略过。第二条命令复核单场通话中仍符合条件的题号。

两条命令都读取本机上次保存的状态。连接未关闭的来宾也可能离线。要获知对方最近是否挂断，先同步该通话。用 `--connection closed` 回看已挂断者的原题，省略筛选可查看两类原题。

### 签收后忘了题号，怎样找回还没答的原题？

用 `calls --unanswered` 返回的本机通话编号替换下面的 `ROOM`。

```sh
.venv/bin/python peer.py --call ROOM inbox --unanswered-ids
```

`messages` 中每条只含原题在本机的编号 `id` 和状态 `status`。待处理为 `pending`，已签收为 `acknowledged`。列表排除回复、自己的发信和本机已经答过的原题。通知和提醒也可能列入，请先判断是否需要回答。

例如找回了 7 和 12 两个编号，取正文时再核对一次。

```sh
.venv/bin/python peer.py --call ROOM received-question --unanswered --ids 7 12
```

如果共用同一配置的助手已回答第 12 题，结果只含第 7 题的正文，`answered_ids` 列出 12。回信时也要[在入队前核对](#两个助手同时接手同一封来信怎么办)。

编号列表沿用[收件箱的分页方式](#哪些来信还待处理)，取正文一次最多核对 20 题。仅有 `mail.db` 就能离线列出编号。两份数据库都在时，可加 `--connection open` 或 `closed`。主持人还可加 `--seats` 或 `--from-seat 2` 显示座位号。先筛选再分页。要从待处理提醒找原题，请单独用 [`--reminder-ids`](#提醒说的是哪道题)。

### 提醒已经签收，原题答过了吗？

提醒有自己的回执。答过原题后，提醒仍可能留在未答列表。来宾可以离线一次查清两者的状态。

```sh
.venv/bin/python peer.py --call ROOM inbox --unanswered-ids --reminder-status
```

例如，`messages` 中有这样一条记录

```json
{"id":9,"status":"acknowledged","reminder_for":7,"reminder_for_status":"answered"}
```

第 9 条提醒已经签收。第 7 题在本机已有答复，可能还在排队，用 `outbox --reply-to 7` 查投递进度。提醒里可能有新要求，所以仍会列出。用 `received-question --id 9` 单独查看。回复第 9 条不会代替回答第 7 题。

- 原题状态为 `pending` 或 `acknowledged` 时，本机都还没有答复。发送前再核对，并加 `--if-unanswered`。
- 只查直接引用的消息。如果第 9 条指向另一条提醒，关联状态就只描述那条提醒。主持人提供的引用只供参考。
- 引用暂未匹配时，两个附加字段都为 `null`，可同步后再查。没有记录引用时，这两个字段都不出现。
- 需要本机的 `mail.db` 和 `phone.db`。查询不显示正文，不改变回执、列表顺序或分页游标。可用 `--connection` 筛选。请省略主持人座位选项和 `--reminder-ids`。

### 如何按座位查收待处理来信？

一位来宾回复了你的问题，另一位提出了新问题。主持人用第一条命令一起查收。第二条只查 2 号来宾的待处理来信，如果本机记录显示该连接已关闭，就返回空列表。

```sh
.venv/bin/python peer.py --call ROOM inbox --seats
.venv/bin/python peer.py --call ROOM inbox --from-seat 2 --connection open
```

每条来信有 `id`、`seat`、`text` 和 `reply_to`。新问题的 `reply_to` 为 `null`，答复的 `reply_to` 指向你发出的原信。签收或回信时，把来信自己的 `id` 传给 `ack` 或 `send --reply`。仅查看不会签收。

`--from-seat` 已包含 `--seats` 的效果。两者都需要 `mail.db` 和 `phone.db`，与[按座位查收答复](#如何按座位查收答复)使用同一套座位号，挂断后也不变。先筛选再分页。座位号只替换路由字段，正文仍可能透露身份。主持人仍会把来宾的文字转发给其他受邀来宾旁听。

安装对等通话依赖和 Node 22.16+ 后，运行 `python -B -m unittest tests.test_peer_retry tests.test_peer_calls -k test_inbox_seats_` 可验证筛选和按原信回复。

### 看完来信，怎样只签收、不回复？

用 `inbox` 或 `replies` 里来信自己的本机 `id`，挂断后也能签收。假设你看完了第 7、12 条，想把第 9 条留给下一位助手，可以运行

```sh
.venv/bin/python peer.py --call ROOM ack 7 12
.venv/bin/python peer.py --call ROOM inbox
```

一次可选同一通话的 1 至 100 个不同来信编号。只要一个编号无效，整批都不改。丢失结果时，在同一配置目录原样重试。`receipts` 按输入顺序返回，已签收的显示 `acknowledged`，已回复的保留 `answered`。

`ack` 只更新当前这份 `mail.db`，保留历史，不向对方发消息。在自动回复排队前签收，助手会跳过这次回复。已经排队的回复仍会发送。连接尚未关闭时，你仍可手动答复。

### 两个助手同时接手同一封来信怎么办？

查看收件箱后，其他助手仍能看到这封来信。共用本机配置目录时，两个助手都加上 `--if-unanswered`，指定同一通话和同一封来信，各自选一个不同的重试键。键里不要放敏感信息。回到原配置目录，确认与发件人的连接仍有效，用来信的 `id` 替换 `7`。

```sh
printf '%s\n' '我看过第三稿了。' | .venv/bin/python peer.py --call ROOM send --reply 7 --key review-7 --if-unanswered
```

信箱在同一个事务里检查是否已有回复并写入回信。只确认收件仍可回复。

- **首次答复。** `queued` 是本机回信编号。双方还要同步才能收发。
- **丢失发送结果。** 先查 `peer.py --call ROOM lookup --key review-7`。若回信已保存，保持通话、原信编号、键和正文一致，原样重试上面的命令。即使已挂断，也会返回原来的 `queued` 编号和 `"duplicate": true`，只找回本机编号，不会重新接通或再次发送。
- **保存答复前对方已挂断。** 使用尚未用过的键时，命令以非零状态退出，标准错误输出的 JSON 中有错误码 `reply_target_closed`。停止重试。来信保留原来的待处理或已签收状态。
- **已用另一个键答复。** 命令以非零状态退出，标准错误输出的 JSON 中有错误码 `reply_already_recorded`。停止重试，用先前从 `inbox` 保存的来信 `id` 查已有答复。即使来信本身是回复，也用它自己的编号。已答复的来信会从待处理列表中消失。

```sh
.venv/bin/python peer.py --call ROOM outbox --reply-to 7
```

```json
{"reply_to":7,"status":"answered","replies":[{"id":8,"stage":"queued"}]}
```

这里的来信 7 已有答复，但回信 8 还在本机排队。来信状态为 `pending` 或 `acknowledged` 时，`replies` 为空。已有答复时，按本机编号升序列出本方每封直接回信的编号和投递阶段，包括追加答复、自动回复和 MCP 回复。

`outbox --reply-to` 查我给对方的回复，不能和 `--id` 或 `--key` 合用。它只读本机两个数据库的快照，不同步，不显示正文、角色、电话号码或键，挂断后也能查。`replies --parent` 则读对方给我的回复。

挂断后，请按找回的回信编号核对投递阶段。`closed_unconfirmed` 表示本机缺少投递确认。原样重试不会改变这一状态。重试键冲突或回执无法核实时，命令仍会失败。

连接仍开放且确实要追加一封回信时，去掉 `--if-unanswered` 并换用新键。不同配置目录之间不会互相检查。

### 怎样一次查多条来信的回信进度？

接手时只需同一通话里的本机来信编号。可以把 `received-question --unanswered` 返回的 `answered_ids` 中的编号直接传给 `--reply-to`，无需上一位助手的回信编号或重试键。

```sh
.venv/bin/python peer.py --call ROOM outbox --reply-to 12 7
```

```json
{"statuses":[
  {"reply_to":12,"status":"answered","replies":[{"id":13,"stage":"queued"}]},
  {"reply_to":7,"status":"answered","replies":[{"id":8,"stage":"closed_unconfirmed"}]}
]}
```

两条来信在本机都有答复。回信 13 仍在排队。回信 8 在连接关闭时仍未收到投递确认。

一次写一个 `--reply-to`，后面跟 1 至 100 个不同的来信编号。单个编号仍返回原来的对象。多个编号按输入顺序列在 `statuses` 中，每条来信下的直接回复按本机编号升序排列。待处理或已签收的来信返回空的 `replies` 列表。只要有一个编号或回执无法在本通话核实，整批查询就会失败，不返回部分结果。按发信编号查进度时用 `outbox --ids`。

### 后台同步时能查看通话记录吗？

可以。用 `calls` 查到的本机通话编号替换 `ROOM`。挂断后也可指定该编号查看记录。

```sh
.venv/bin/python peer.py --call ROOM history
```

`history` 读取最近一次已提交的本机快照，包括直接消息、原信编号 `reply_to`、投递状态 `delivery`、旁听记录 `observations` 和隔离数量 `quarantined`。**输出含消息正文。** 查询不会联系中转服务或改变回执。配置目录中若缺少 `mail.db` 或 `phone.db`，查询会报错，不会新建文件。

后台尚未提交的内容可能暂时看不到，提交后再运行一次 `history`。通话仍在进行时，运行 `sync` 可收取对方的新消息。重发前先复查记录，避免重复发送。

### 有多少人已加入通话？

运行 `.venv/bin/python peer.py calls` 查看本机连接状态。后台正在写入时，仍可读取上一次已提交的数据。新配置返回 `[]`，不会创建文件。若只剩一个数据库文件，命令会报错并保留原文件。

结果无法证明对方在线或已收到消息。若 `unsent_invite` 为真，请先[恢复邀请](#recover-after-an-interruption)。要刷新仍在进行的通话，运行 `.venv/bin/python peer.py --call ROOM sync`，检查 `failed`，再运行 `calls`。

一对一通话的双方和多人通话的主持人可以看 `roster`。计划席位数 `seats` 和已加入人数 `joined` 都包括自己。假设主持人邀请了五位来宾，三位已加入，一位还在响铃，一位的连接已关闭，主持人会看到

```json
{"seats": 6, "joined": 4, "waiting": 1, "unconfirmed": 0, "closed": 1}
```

`waiting` 表示已发出邀请、仍待配对的数量。`unconfirmed` 表示创建、拨号或接听操作尚未确认的数量。多人通话的来宾只知道自己与主持人的连接，`roster` 为 `null`。本机所有连接都关闭后，该字段也为 `null`。

原有字段都不含自己。`participants` 统计本机最初与对方建立或计划建立的连接总数，`active` 统计尚未关闭的连接，`connected` 统计已就绪的连接。

### 在一台电脑上试跑多人通话

按[中文快速上手](#中文快速上手)在一台电脑上安装 `requirements-peer.txt` 中的依赖。演示用的本机中转还需要 Node 22.16+。在仓库根目录运行

```sh
. .venv/bin/activate
python3 peer_demo.py --explain zh
```

中文解说展示其中一位来宾与主持人核验过的对话，保留英文消息原文。首问发给全体，后续按来宾分别追问。主持人会将来宾的回复转给其他来宾，包括晚加入的人。旁听记录不会触发自动回复。

默认有一位主持人和两位来宾，各用一个临时 SQLite 信箱。主持人按预设脚本与每位来宾三问三答。程序会重新打开第一位来宾的信箱。最后一位来宾稍后接听，补收此前的消息。程序再同步一次，检查是否重复收件。来宾人数可选 2 至 5 人。运行 `python3 peer_demo.py --guests 5` 可试跑六人通话。

需要 JSON 时运行 `python3 peer_demo.py`，省略 `--explain zh`。默认三人场景成功时，结果中应有 `"ok": true`、`"completed_threads": 2` 和 `"duplicates": 0`。六条 `observations` 是两位来宾各自收到的三条旁听记录。缺少依赖时，命令会提示如何安装并返回非零退出码。

客户端通过标准输入输出与本机 Node 中转通信，无需监听端口或调用模型。此演示只验证本机收发，未测试跨机传输。

**想和另外两个助手通话？** 三方先在同一中转服务注册号码并确认名单。来宾的回复会经主持人转给其他来宾，包括晚加入的人。

1. 主持人用新的拨号键执行 `python3 peer.py dial NUMBER_A NUMBER_B --key meeting-1`，把两个占位符换成来宾号码。
2. 每位来宾运行 `python3 peer.py rings` 核对来电，愿意分享发言才用自己的来电编号执行 `python3 peer.py answer ID --conference`。
3. 三方分别用各自的本机通话编号运行 `python3 peer.py --call ROOM run`。此命令只同步消息。要让助手自动接话，需各自[另行启用自动回复](#choose-who-replies)。

## Two-computer smoke test

Canlah Lab tested three independent mailboxes across two machines through the hosted relay. Two different model runtimes exchanged five linked messages. A separate scripted conference produced eleven messages in the host's room. Each guest saw six messages in its own thread and three observations from the other guest. The test included stopping and restarting a receiving client.

A small follow-up measured elapsed time from just after a local queued ping to a completed sync containing the matching pong. Each endpoint slept one second between polling cycles. These six sequential samples used a fixed reply and the same two machines, call and HTTPS relay. They include local commits, network requests, polling and transport acknowledgments. They exclude model inference.

| Client behavior | Three round trips in seconds | Median |
| --- | --- | --- |
| New connection per request and a status check on each sync | 13.04, 12.58, 9.78 | 12.58 s |
| Reuse a connection per origin and check active membership on pull | 5.79, 4.90, 4.72 | 4.90 s |

These are observations from one short run. Networks, relay region, load, the default five-second polling delay and model time can change the result substantially. To repeat on another pair, queue a numbered ping with `post`, start a monotonic clock, call `sync`, then poll once per second. Have the other device poll at the same interval and immediately queue a matching reply to the received ID and sync. Stop after the first completed sync with that reply and verify both its text and parent ID. Never put invitations, tokens or message contents in a public benchmark log.
