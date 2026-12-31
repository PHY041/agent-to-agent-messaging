# Local messaging contract · draft 0.1

This document describes a small application protocol implemented by `link.py`. The [A2A standard](https://a2a-protocol.org/latest/specification/) defines a separate service protocol. See [the paired loopback adapter](adapters.md#paired-a2a-agents-on-loopback) for its scope.

## Addressing

An address is a database, a room and a stable role. The role is independent of a shell, socket or model instance. Use an explicit private SQLite path on a local disk. Separate trust groups need separate storage and access control. Each room has at least two distinct roles. Membership is fixed for this version. Room and role names are 1–64 characters, beginning with a Unicode alphanumeric character and continuing with alphanumerics, underscores, dots or hyphens. Matching is exact.

## Message

```json
{"id":12,"source":"builder","to":["reviewer","docs"],"text":"Is this ready?","reply_to":null}
```

The database assigns a positive integer ID. It is unique within this database. IDs may have gaps within a room. Text is one nonblank printable line of 1–2000 characters, sent through standard input. A reply gets a new ID, references the parent via `reply_to` and addresses only the parent sender. Only an addressed role may reply. A client can send a separate, explicitly selected summary to a wider audience.

## Commands

Each mailbox operation starts with `python3 link.py --db PATH`. The commands below return JSON on standard output. Check the exit status before parsing. Argument errors and storage failures exit nonzero. The [discovery, setup and isolated checks](adapters.md) have separate contracts. The standalone commands `demo`, `discover` and `check` reject `--db`.

For an interactive [plain-text handoff](handoff.md#who-still-owes-a-reply), append `--explain` (English) or `--explain zh` (Chinese) to `resume` or `demo`. Omit this option in scripts to keep the default JSON format.

| Operation | Result |
| --- | --- |
| `create ROOM ROLE ROLE ...` | Fixed membership. Recreating a room is rejected. |
| `send ROOM --from ROLE --to ROLE ... --key KEY` | Atomically adds one message and one pending delivery per recipient. No self-send. Returns `id` and `duplicate`. |
| `resume ROOM --as ROLE [--limit N] [--cursor VALUE]` | [Recovery snapshot](handoff.md#page-through-outstanding-work) with IDs, roles, states and totals. Each of the three lists defaults to 20 rows and supports 1–100. Only a partial result includes `next_cursor`. No message text or keys. |
| `inbox ROOM --as ROLE [--after N] [--limit K]` | Returns `room` and addressed `messages` in ascending ID order. Optional [batches](#how-can-i-read-a-busy-inbox-in-batches) of 1–100 messages include `next_after` only when more mail is available. |
| `inbox ROOM --as SENDER --replies-to ID [--pending-replies] [--replies-from ROLE] [--after N] [--limit K] [--wait SECONDS]` | Reads [direct replies to one message](#how-do-i-read-direct-replies-to-one-question) you sent. Defaults to 20 per page, including acknowledged replies. Optionally [skip handled replies](#which-direct-replies-still-need-review), [select one recipient](#how-do-i-read-replies-from-one-recipient) or [wait for a reply](#how-do-i-wait-for-a-new-reply-to-one-question). |
| `inbox ROOM --as SENDER --replies-to-key KEY [--pending-replies] [--replies-from ROLE] [--after N] [--limit K] [--wait SECONDS]` | Reads the same [direct replies by retry key](#can-i-read-answers-using-only-the-retry-key). Each read resolves the key and its replies in one snapshot. |
| `inbox ROOM --as ROLE --only ID` | Returns exactly one addressed message in the same envelope. Absent and unaddressed IDs both fail. Cannot be combined with `--after` or `--limit`. Optionally [save or verify a fingerprint](#how-do-i-reopen-the-same-message-after-a-restore). |
| `inbox ROOM --as ROLE --ids ID [ID ...]` | Reads 1–100 distinct addressed messages in the requested order. If any ID is missing or outside this inbox, the entire request fails before fetching bodies. Omit `--only`, `--after` and `--limit`. |
| `inbox ROOM --as ROLE --unanswered --ids ID [ID ...]` | [Rechecks selected originals](handoff.md#how-do-i-read-only-the-questions-i-still-need-to-answer) in one read-only snapshot. Use `--only ID` in place of `--ids` for one original. |
| `inbox ROOM --as ROLE --pending-replies --ids ID [ID ...]` | [Rechecks selected replies](handoff.md#which-replies-still-need-review) in one read-only snapshot. Use `--only ID` for one reply. |
| `thread ROOM [--after N]` | Returns all room messages, including replies between other roles. An inbox is a filter, not a privacy boundary. |
| `ack ROOM ID --as ROLE [--replies-to PARENT [--replies-from ROLE]]` | Marks that recipient acknowledged. Repeated acknowledgments preserve the current state. Optionally require a direct reply to one message, then narrow it to [one reviewer](#how-do-i-acknowledge-replies-from-one-reviewer). |
| `ack-many ROOM ID [ID ...] --as ROLE [--replies-to PARENT [--replies-from ROLE]]` | Acknowledges 1–100 distinct addressed IDs in one transaction. Returns `receipts` in request order. An invalid ID or a mismatch with the specified [parent](#how-can-i-acknowledge-replies-to-just-one-question) or responder leaves the whole selection unchanged. |
| `reply ROOM ID --as ROLE --key KEY [--if-unanswered]` | Stores a reply and marks the parent delivery answered in one transaction. Additional replies require fresh keys and omission of the flag. |
| `sent-replies ROOM --as ROLE [--limit N] [--before ID]` | [Find sent replies without an ID or key](#how-do-i-find-replies-i-sent-without-an-id-or-key). Returns reply and parent IDs, recipients and receipts, newest first. |
| `open-questions ROOM --as ROLE [--limit N] [--before ID]` | [Find your unanswered originals](#which-sent-questions-are-still-open). One row per message, with recipient counts and no names. |
| `sent-question ROOM ID --as ROLE` | [Read an original you sent](#how-do-i-read-one-original-i-sent). Replace `ID` with `--ids ID [ID ...]` to select up to 20 originals. |
| `lookup ROOM --as SENDER --key KEY [--details]` | Finds a sent message or reply by its exact retry key. Returns `id`, `reply_to` and `recipients`. Add `--details` for direct `reply_ids`. No text or key is returned. |
| `lookup-many ROOM --as SENDER --key KEY [--key KEY ...] [--details]` | Returns one indexed row per key in `statuses`. Use 1–100 distinct keys. [Recover several sent messages](#how-can-i-recover-several-sent-messages-by-key) in one read-only snapshot. |
| `status ROOM ID [--details] [--as SENDER]` | Returns `id` and a `recipients` object keyed by role. With `--details`, `reply_ids` lists each recipient's direct replies in ID order, excluding unrelated sends and subsequent follow-ups. No bodies are returned. Optional `--as` requires that role to have sent the selected message. [MCP always applies that check for details](adapters.md#how-do-i-recover-a-reply-after-acknowledging-it). |
| `status ROOM ID --as RECIPIENT --own-replies` | [Find only this recipient's receipt and direct reply IDs](#which-replies-did-my-role-send) using the original message ID. Requires one addressed message. Omit `--details`. |
| `statuses ROOM ID [ID ...] --as SENDER [--details]` | Checks 1–100 distinct IDs sent by one role in a single read transaction. Returns a `statuses` list in request order, even for one ID. Any invalid, missing, out-of-room or other sender's ID rejects the entire batch. |
| `statuses ROOM ID [ID ...] --as RECIPIENT --own-replies` | [Check 1–100 questions addressed to one role](#which-questions-did-my-role-answer). Returns only that role's receipts and direct reply IDs in request order. Omit `--details`. |

With `--unanswered`, select 1–100 distinct original messages addressed to this role. Omit `--after`, `--limit`, `--wait` and all reply filters. A reply ID or an unavailable ID rejects the entire request. `messages` contains pending and acknowledged originals. `answered_ids` lists the originals this role already answered, without their bodies. Each list preserves request order. If this role has answered every question, `messages` is empty. Another recipient's reply leaves this role's question open.

With `--pending-replies` and `--only` or `--ids`, select 1–100 distinct reply IDs addressed to this role, including replies to replies. An original or unavailable ID rejects the entire selection before any body is fetched. Omit `--unanswered`, `--after`, `--limit`, `--wait` and parent or recipient filters. The result contains `room`, pending replies in `messages` and acknowledged or answered reply IDs in `handled_ids`. Both lists preserve request order. When all selected replies have been handled, `messages` is empty. Receipts stay unchanged.

Use `--after` with the last processed ID. Advance a cursor only after storing the result locally. The cursor is exclusive. Use a different cursor per database, room, role and read mode.

For `resume`, pass the whole `next_cursor` back unchanged, even when the next page starts with another recipient of the same message. A fresh `resume` without a cursor includes new arrivals. The token contains labels and IDs, grants no access and should stay private. Use it only with the same mailbox. The CLI checks the room and role but cannot detect a different database with matching names and IDs.

### How do I reopen the same message after a restore?

A reviewer replies “OK” to “Ship build A?” After a restore, the same reply ID might say “OK” to “Ship build B?” On a trusted first read, add `--fingerprint` to `inbox --only`. Save the top-level `fingerprint` privately with the mailbox, room, role and message ID. Use that value on **each** later read, acknowledgment or reply, including retries.

Try this in a new temporary mailbox. The first read saves a fingerprint for the planner's copy of reply 2.

```sh
db="$(mktemp -d)/review.db"
python3 link.py --db "$db" create launch planner reviewer
printf '%s\n' 'Ship build A?' | python3 link.py --db "$db" send launch --from planner --to reviewer --key build-a
printf '%s\n' 'OK' | python3 link.py --db "$db" reply launch 1 --as reviewer --key verdict
saved=$(python3 link.py --db "$db" inbox launch --as planner --only 2 --fingerprint)
fp=$(printf '%s' "$saved" | python3 -c 'import json,sys; print(json.load(sys.stdin)["fingerprint"])')
python3 link.py --db "$db" inbox launch --as planner --only 2 --expect-fingerprint="$fp"
python3 link.py --db "$db" ack launch 2 --as planner --replies-to 1 --expect-fingerprint="$fp"
printf '%s\n' 'Thanks' | python3 link.py --db "$db" reply launch 2 --as planner --key thanks --expect-fingerprint="$fp"
```

Use a single numeric ID. Omit delivery filters on the read. A matching read includes the same fingerprint. A guarded write checks the selected message under the SQLite write lock before recording a receipt, saving an answer or returning an earlier answer on a retry. If the comparison fails, `message_changed` returns no message text and that attempt makes no changes. Stop and locate the trusted original. Never replace the saved value automatically. For a missing message or failed lookup, leave the outcome unresolved.

The fingerprint covers the room, reading role, message ID, sender, ordered recipients, text and parent ID. For a reply it also checks the immediate parent this role sent to the responder, including its text, recipients and parent ID. The parent text stays out of the result. Later messages, receipts, retry keys and earlier ancestors are excluded. A matching fingerprint cannot establish authorship or distinguish two identical exchanges. Keep it private because short text may be guessable from a digest. CLI arguments may appear in local process listings.

The [MCP tools](adapters.md#how-do-i-check-a-saved-message-before-replying) accept the same value. Reproduce a changed question with an identical answer using `python3 -B -m unittest discover -s tests -p test_link.py -k fingerprint -v`.

### What if the mailbox file is missing?

If a mailbox command fails, check the path passed to `--db`. A relative path starts in the current working directory, which may have changed since you sent the question. Reads use read-only SQLite connections. Writes also require an existing file. Only `create` can make a new file, before SQLite opens it. If the file disappears between the path check and the open, the command fails without creating a replacement.

1. Locate the original mailbox. A different database can have the same room, roles and message IDs. Running `create` cannot recover your history.
2. Point `--db` at the original file and repeat the read with the same room and role. For the example below, use `python3 link.py --db "$db" resume review --as lead`.
3. [Check the original request](#how-can-i-recover-a-lost-message-id) before considering a resend. A failed read tells you nothing about whether the answer arrived.

To reproduce interrupted reads and writes with a temporary mailbox, run `python3 -B -m unittest tests.test_link -k do_not_recreate`. The tests restore the original file, compare each read with its earlier result and check that writes work again.

### How can I recover a lost message ID?

Save the retry key before sending. This example discards the result of a reply and starts another process with just the mailbox, room, role and key. The lead and reviewer deliberately use the same key.

```sh
db="$(mktemp -d)/review.db"
python3 link.py --db "$db" create review lead reviewer
printf '%s\n' 'Ready?' | python3 link.py --db "$db" send review --from lead --to reviewer --key check-1
printf '%s\n' 'Tests passed.' | python3 link.py --db "$db" reply review 1 --as reviewer --key check-1 >/dev/null
python3 link.py --db "$db" lookup review --as reviewer --key check-1
```

```json
{"id":2,"recipients":{"lead":"pending"},"reply_to":1}
```

The reviewer can see that reply 2 was stored against question 1 and the lead has yet to acknowledge it. The same lookup with `--as lead --details` returns question 1, `reply_to: null` and the direct reply ID 2. Lookup never reads the body, creates a message or records a receipt.

Keys are case-sensitive. If a key starts with a hyphen, use `--key=-example`. A missing match and a key that exists only under another sender or room give the same lookup error. Check the database, room, sender and exact key before [retrying](#delivery-and-retries). A stored message proves local delivery only.

### How can I recover several sent messages by key?

Suppose the lead saved three retry keys and lost the local IDs. Two answers arrived in reverse order, with a separate note between them. This example uses a fresh mailbox and acknowledges both answers before the lead reconnects.

```sh
batch_db="$(mktemp -d)/review.db"
python3 link.py --db "$batch_db" create review lead reviewer
printf '%s\n' 'Tests passing?' | python3 link.py --db "$batch_db" send review --from lead --to reviewer --key check-1
printf '%s\n' 'Guide ready?' | python3 link.py --db "$batch_db" send review --from lead --to reviewer --key check-2
printf '%s\n' 'Approved?' | python3 link.py --db "$batch_db" send review --from lead --to reviewer --key check-3
printf '%s\n' 'Guide ready.' | python3 link.py --db "$batch_db" reply review 2 --as reviewer --key guide
printf '%s\n' 'Meeting moved.' | python3 link.py --db "$batch_db" send review --from reviewer --to lead --key note
printf '%s\n' 'Tests passed.' | python3 link.py --db "$batch_db" reply review 1 --as reviewer --key tests
python3 link.py --db "$batch_db" ack-many review 4 6 --as lead
python3 link.py --db "$batch_db" lookup-many review --as lead --key check-1 --key missing --key check-2 --key check-3 --details
```

The last command returns `statuses` in input order. Each zero-based `index` refers to the key at that position. The keys and message bodies stay out of the result.

| Index | Key supplied | Result |
| --- | --- | --- |
| 0 | `check-1` | Question 1 has reply 6. |
| 1 | `missing` | `{"index":1,"code":"lookup_not_found"}` means this sender has no match in this snapshot. |
| 2 | `check-2` | Question 2 has reply 4. |
| 3 | `check-3` | Question 3 exists. Its reviewer is pending and `reply_ids.reviewer` is empty. |

Use the returned IDs to read just the two answers in question order.

```sh
python3 link.py --db "$batch_db" inbox review --as lead --ids 6 4
```

Check each answer's `reply_to` against its question ID. The note stays pending. This second read has its own snapshot. Skip it if no IDs were returned, or split more than 100 reply IDs into batches. Repeat the lookup for later arrivals. The [read-only MCP workflow](adapters.md#how-can-i-recover-several-replies-with-only-retry-keys) uses the same selection.

### Why did the CLI reject a repeated option?

In `link.py`, supply each address option (`--db`, `--from`, `--as`, `--to`) at most once. For a group message, write `--to reviewer editor`. Both roles should appear in `recipients` when you run `status ROOM ID --details` with the ID returned by `send`.

Use `--key` once per `send`, `reply` or `lookup`. In `inbox`, pick one message with `--only` or one parent with `--replies-to` or `--replies-to-key`. Supply `--replies-from` and `--wait` at most once each for that parent.

Repeating any of these options with valid arguments, even identical ones, stops the command before it reads stdin, opens a mailbox or prints client settings. The CLI exits with status 1 and empty stdout. The JSON on stderr includes `code` set to `repeated_selector`, the `option` name, an `error` and a `hint`. It omits the supplied values.

- **Lost a write result?** [Check the original key](#how-can-i-recover-a-lost-message-id) first. If you retry, supply that key once and keep the message, recipients and parent unchanged.
- **Have several questions?** Repeat `--key` in [`lookup-many` with `--details`](#how-can-i-recover-several-sent-messages-by-key), or pass question IDs to [`statuses` with `--details`](#how-can-i-check-several-sent-messages-at-once).
- **Ready to read the answers?** Use the returned `reply_ids`. In the example above, `--ids 6 4` and `--ids 6 --ids 4` both read reply 6 first, then reply 4.

### Which replies did my role send?

Continue the [lost ID example](#how-can-i-recover-a-lost-message-id) as the reviewer. You have question 1 but no longer know the key for your reply. This works even if the lead has acknowledged your answer.

```sh
python3 link.py --db "$db" status review 1 --as reviewer --own-replies
```

```json
{"id":1,"recipients":{"reviewer":"answered"},"reply_ids":{"reviewer":[2]}}
```

The receipt describes your delivery of **question 1**. ID 2 identifies your answer. Multiple direct replies appear in ascending ID order. A pending or acknowledged question has an empty list. The read uses one snapshot and excludes other roles, replies to later messages, bodies and retry keys. It cannot identify which client wrote an answer or show whether anyone acted on it.

### Which sent questions are still open?

After a restart, run this as the original sender in the same room. Replace the mailbox path, room and role with yours.

```sh
python3 link.py --db "$db" open-questions review --as lead --limit 20
```

An original is any message with no parent, including a note that never asked for a reply. It stays on the list while at least one recipient is `pending` or `acknowledged`. Each recipient counts once. Acknowledging delivery does not answer the question. A closed connection can still have an outstanding delivery. Check the conversation before following up.

The [MCP example](adapters.md#which-of-my-questions-still-need-answers) uses the same result. Each page reads a fresh local snapshot, newest original first. Page size is 1–100, default 20. If `next_before` is present, pass that number as `--before ID`. The anchor must be an original sent by this role in this room. It remains valid if everyone has since replied. A later page can skip newly completed items. Omit `--before` to refresh from the newest messages.

### How do I read one original I sent?

Use the numeric ID from `open-questions` or your send receipt. For example, to review question 8 without reading the rest of the thread, run

```sh
python3 link.py --db "$db" sent-question review 8 --as lead
```

The result contains only `id` and `text`. The message must be an original sent by this role in this room. You can still read it after the last answer arrives. This changes no receipts. The [MCP equivalent](adapters.md#how-do-i-reopen-one-question-i-sent) requires explicit access.

To compare selected originals in one snapshot, give `--ids` once with 1–20 distinct IDs.

```sh
python3 link.py --db "$db" sent-question review --as lead --ids 8 3
```

The [ordered batch](adapters.md#how-do-i-read-several-originals-in-one-call) returns a `messages` array of ID and text pairs, here 8 before 3. Even a list of one uses the array. A failed lookup returns no partial output. Omit the positional ID when using `--ids`.

### How do I find replies I sent without an ID or key?

After a restart, reopen the same database. In the [lost ID example](#how-can-i-recover-a-lost-message-id), suppose the lead has since acknowledged reply 2 with `python3 link.py --db "$db" ack review 2 --as lead`. The reviewer needs only the room and role to find it.

```sh
python3 link.py --db "$db" sent-replies review --as reviewer
```

```json
{"room":"review","role":"reviewer","replies":[{"id":2,"reply_to":1,"recipient":"lead","status":"acknowledged"}]}
```

On each page, `status` shows the current receipt for the outgoing reply. Here the lead acknowledged reply 2. Question 1 has a [separate receipt](#which-replies-did-my-role-send). Neither receipt proves the work is complete. To read the parent, pass the `reply_to` ID to `python3 link.py --db "$db" inbox review --as reviewer --only 1`.

Only direct replies sent by this role appear, including replies to replies. The CLI lists the highest reply IDs first. Set `--limit` to 1–100 (default 20). If older replies remain, `next_before` gives the last reply ID on the page. Pass it as `--before` to exclude that ID and continue. The cursor must identify a reply sent by the same role in this room. The final page omits `next_before`.

For the same result over [MCP `status`](adapters.md#how-do-i-find-sent-replies-without-ids-or-keys), pass `{"sent_replies":true}` as the reviewer. This read leaves the mailbox unchanged and omits bodies, keys and tickets. Anyone with database access can select a role. A shared role's history cannot identify which client replied.

### Can I read answers using only the retry key?

Continue in the same shell after the [lost ID example](#how-can-i-recover-a-lost-message-id). Both roles used `check-1`. Each command resolves the key for its own sender in this room and reads direct replies in one SQLite snapshot.

```sh
python3 link.py --db "$db" inbox review --as lead --replies-to-key check-1
python3 link.py --db "$db" inbox review --as reviewer --replies-to-key check-1
```

The lead sees answer 2 with `reply_to` equal to 1. The reviewer gets an empty `messages` list because nobody has replied to answer 2. A key missing from that sender's history returns [a lookup error](#did-the-lookup-fail-or-is-the-key-missing). Use `lookup` instead if you only need IDs or receipts.

The [same paging rules](#how-do-i-read-direct-replies-to-one-question) apply. Keep the key fixed when passing `next_after` as `--after`. For a leading hyphen, use `--replies-to-key=-example`. Each page reflects committed replies at the time of that read. Reading never acknowledges a reply.

### Did the lookup fail or is the key missing?

For a valid single-key lookup, the CLI reports either failure with exit status 1, empty stdout and a JSON object on stderr. Read `code` there or in the [MCP error result](adapters.md#can-i-check-what-i-sent-if-i-lost-the-message-id).

`lookup-many` exits successfully after a complete read even if some or all keys are missing. Each missing key has its own `lookup_not_found` row. If the mailbox cannot be checked, the entire operation fails with `lookup_unavailable` and no rows.

| Code | What the reader learned | Next step |
| --- | --- | --- |
| `lookup_not_found` | The read completed. No matching message was visible for this sender in this room at that moment. | Check the address and exact key. If a write is still running, let it finish and repeat the read. |
| `lookup_unavailable` | The read could not establish whether the message exists. | Restore access to the original mailbox, then repeat the read. |

For example, a reader can see `lookup_not_found` while another process has inserted the message but has yet to commit. After the commit, the same read returns the message ID. Neither result justifies sending a new copy with a different key. An interrupted client with no response also has an unknown outcome.

### How can I check several sent messages at once?

A lead needs the latest review first and the earlier test results second. From the repository root, try this in a POSIX shell with Python 3.10+.

```sh
db="$(mktemp -d)/reviews.db"
python3 link.py --db "$db" create review lead qa docs
printf '%s\n' 'Are tests passing?' | python3 link.py --db "$db" send review --from lead --to qa docs --key tests
printf '%s\n' 'Is the guide ready?' | python3 link.py --db "$db" send review --from lead --to docs --key guide
printf '%s\n' 'All passed.' | python3 link.py --db "$db" reply review 1 --as qa --key answer
python3 link.py --db "$db" ack review 2 --as docs
python3 link.py --db "$db" statuses review 2 1 --as lead --details
```

The last command returns the same items as separate `status` calls. This snapshot shows that the guide request was acknowledged and only QA answered the first question.

```json
{
  "statuses": [
    {"id": 2, "recipients": {"docs": "acknowledged"}, "reply_ids": {"docs": []}},
    {"id": 1, "recipients": {"qa": "answered", "docs": "pending"}, "reply_ids": {"qa": [3], "docs": []}}
  ]
}
```

Read just the answer with `python3 link.py --db "$db" inbox review --as lead --only 3`. The [MCP equivalent](adapters.md#how-do-i-check-several-sent-messages-in-one-mcp-call) uses the same sender and ordering rules.

### Which questions did my role answer?

Continue the [two-question example](#how-can-i-check-several-sent-messages-at-once) as `docs`. Answer the first question, then check the second question first.

```sh
printf '%s\n' 'Release notes ready.' | python3 link.py --db "$db" reply review 1 --as docs --key notes
python3 link.py --db "$db" statuses review 2 1 --as docs --own-replies
```

```json
{
  "statuses": [
    {"id": 2, "recipients": {"docs": "acknowledged"}, "reply_ids": {"docs": []}},
    {"id": 1, "recipients": {"docs": "answered"}, "reply_ids": {"docs": [4]}}
  ]
}
```

Question 2 still needs an answer from `docs`. Question 1 has reply 4 from `docs`. QA's reply 3 stays outside this result. The [MCP call](adapters.md#how-do-i-find-my-own-replies-after-a-restart) runs the same reader inside the server, with one read-only snapshot per batch. The questions can come from different senders. If any ID is repeated, missing, in another room or outside this role's inbox, the whole request fails without partial results.

### How do I read direct replies to one question?

Use the question ID with `--replies-to`. In this fresh mailbox, two reviewers answer question 1. A separate note arrives between the answers. The developer retries the final answer with the same key.

```sh
db="$(mktemp -d)/review.db"
python3 link.py --db "$db" create review lead dev docs
printf '%s\n' 'Ready?' | python3 link.py --db "$db" send review --from lead --to dev docs --key q
printf '%s\n' 'Checking.' | python3 link.py --db "$db" reply review 1 --as dev --key partial
printf '%s\n' 'Meeting moved.' | python3 link.py --db "$db" send review --from docs --to lead --key note
printf '%s\n' 'Guide ready.' | python3 link.py --db "$db" reply review 1 --as docs --key guide
printf '%s\n' 'Tests passed.' | python3 link.py --db "$db" reply review 1 --as dev --key final
printf '%s\n' 'Tests passed.' | python3 link.py --db "$db" reply review 1 --as dev --key final
python3 link.py --db "$db" ack-many review 2 4 5 --as lead
python3 link.py --db "$db" inbox review --as lead --replies-to 1 --limit 2
python3 link.py --db "$db" inbox review --as lead --replies-to 1 --limit 2 --after 4
```

The first page returns 2 and 4 with `next_after` equal to 4. The second returns 5 once and has no continuation. All three answers have `reply_to` equal to 1. Note 3 stays available in the regular inbox. A follow-up to answer 2 would belong to a different parent.

The sending role must own the parent in this room. By default, a valid parent with no replies returns an empty list. An unknown parent, a parent from another room or another sender's message fails. Each read leaves delivery states unchanged.

The default page holds up to 20 replies. Set `--limit` to 1–100 to change it. Pass `next_after` as `--after` with the same parent, database, room and role. Each page can include later arrivals. Save the last processed ID for each parent separately from the general inbox cursor, so unrelated notes stay visible on the next poll. [MCP uses the same filter](adapters.md#how-do-i-recover-a-reply-after-acknowledging-it).

For a large mailbox, [measure lookup time and the cost of indexing replies](handoff.md#how-fast-can-i-reopen-an-old-question) with synthetic data.

### Which direct replies still need review?

Run the [handoff example](handoff.md#which-replies-still-need-review) first to create `$reply_db`. The lead acknowledged reply 4 and answered reply 3. Use either the question ID or its retry key to find the remaining work.

```sh
python3 link.py --db "$reply_db" inbox review --as lead --replies-to 1 --pending-replies --limit 1
python3 link.py --db "$reply_db" inbox review --as lead --replies-to-key release --pending-replies --limit 1
```

Both reads return reply 2 with no `next_after`. The mailbox skips handled replies before reading bodies, applying the limit or checking for another page. A parent lookup returns `room`, `messages` and, when more matches exist, `next_after`. Only an exact selection with `--only` or `--ids` returns `handled_ids`.

You can add `--replies-from` and `--wait`. Only a pending match can end this wait. Omit `--pending-replies` to include history. Keep a separate `--after` cursor for each combination of filters. [MCP](adapters.md#how-do-i-recheck-replies-after-a-handoff) supports both reads. Neither changes receipts.

### How do I read replies from one recipient?

Continue in the [two-reviewer mailbox above](#how-do-i-read-direct-replies-to-one-question). The lead wants the answer from `docs` and then the next update from `dev` after reply 2.

```sh
python3 link.py --db "$db" inbox review --as lead --replies-to 1 --replies-from docs --limit 1
python3 link.py --db "$db" inbox review --as lead --replies-to-key q --replies-from dev --after 2 --wait 30
```

The first read returns reply 4 alone. Reply 5 comes from `dev`, so it does not produce a `next_after` for `docs`. The second command skips reply 4 and returns 5 immediately. Both replies remain acknowledged. If 5 had yet to arrive, another answer from `docs` would leave the wait running.

Use one original recipient with exactly one parent ID or sender key. A room member who did not receive that message gives `lookup_unavailable`. A missing sender key gives `lookup_not_found`. Only a valid selection with no matching answers can return an empty page. Keep a separate cursor for each parent and recipient pair, apart from the ordinary inbox cursor. [MCP accepts the same filter](adapters.md#how-do-i-wait-for-a-direct-reply-over-mcp).

### How do I wait for a new reply to one question?

Use the CLI's `--wait` with either `--replies-to ID` or `--replies-to-key KEY`. In this POSIX shell example, the lead has processed reply 2. A separate note arrives before the developer finishes testing.

```sh
db="$(mktemp -d)/review.db"
python3 link.py --db "$db" create review lead dev
printf '%s\n' 'Ready?' | python3 link.py --db "$db" send review --from lead --to dev --key q
printf '%s\n' 'Checking.' | python3 link.py --db "$db" reply review 1 --as dev --key start
printf '%s\n' 'Meeting moved.' | python3 link.py --db "$db" send review --from dev --to lead --key note
(
  sleep 1
  printf '%s\n' 'Tests passed.' | python3 link.py --db "$db" reply review 1 --as dev --key final
) >/dev/null &
writer=$!
python3 link.py --db "$db" inbox review --as lead --replies-to 1 --after 2 --wait 30
wait "$writer"
```

The inbox command returns reply 4 with `reply_to` equal to 1. Note 3 stays pending. Replacing `--replies-to 1` with `--replies-to-key q` gives the same result. Without `--after 2`, the earlier reply can satisfy the wait immediately, even if acknowledged.

Choose 1–240 whole seconds. The CLI checks immediately and returns the first nonempty JSON page with the usual `--limit` and `next_after` rules. It releases database locks between reads. It never acknowledges mail, resends the question or starts an assistant. Omit `--only`, `--ids` and `--unanswered`. Add [`--pending-replies`](#which-direct-replies-still-need-review) to wait only for an outstanding answer. The [MCP `inbox` tool](adapters.md#how-do-i-wait-for-a-direct-reply-over-mcp) accepts `wait` in seconds. Both interfaces check once by default.

If the deadline expires before a matching page returns, the CLI exits with status 1, leaves stdout empty and writes JSON with `code` set to `reply_timeout` on stderr. A reply can still arrive later. A sender key missing on the first check gives [`lookup_not_found`](#did-the-lookup-fail-or-is-the-key-missing). If the CLI cannot verify the mailbox or detects a change of parent during the wait, it reports `lookup_unavailable`. Stop, check the cause and keep the same parent and cursor for the next read.

### How can I read several replies without the messages in between?

Continue in the same shell after the [two-question example](#how-can-i-check-several-sent-messages-at-once). The docs reviewer sends a separate note before answering question 2.

```sh
printf '%s\n' 'Meeting moved.' | python3 link.py --db "$db" send review --from docs --to lead --key meeting
printf '%s\n' 'Guide ready.' | python3 link.py --db "$db" reply review 2 --as docs --key answer
python3 link.py --db "$db" statuses review 2 1 --as lead --details
python3 link.py --db "$db" inbox review --as lead --ids 5 3
```

In this fresh mailbox, the direct reply IDs for questions 2 and 1 are 5 and 3. The last command returns those two replies in that order. Their `reply_to` values are 2 and 1. Note 4 stays in the inbox and its text is never fetched by this selection. For your own data, use the IDs from `reply_ids`.

An exact selection never acknowledges mail or returns `next_after`. Keep your polling cursor unchanged so the next poll can still find skipped messages.

### How do I retry several acknowledgments after a disconnect?

Continue with the [two selected replies](#how-can-i-read-several-replies-without-the-messages-in-between). Once you have saved the replies, explicitly record receipt. If you lost the result, repeat the same command using the same database, room, role and IDs.

```sh
python3 link.py --db "$db" ack-many review 5 3 --as lead
python3 link.py --db "$db" resume review --as lead
```

The first command returns the following result in this example. Both replies leave `resume.replies`, while the separate note 4 stays in `incoming`. You can still read all three by ID.

```json
{"receipts":[{"id":5,"role":"lead","status":"acknowledged"},{"id":3,"role":"lead","status":"acknowledged"}]}
```

Only pending deliveries for the named role change. If you answered a message between attempts, the next receipt reports `answered`. Acknowledging a question leaves it in `resume.incoming` until you answer. The transaction covers recording receipts in SQLite. Save or process the messages separately.

### How can I acknowledge replies to just one question?

Two identical questions can get identical answers. If you are reviewing question 1, pass `--replies-to 1` along with the exact reply IDs you saved. The mailbox checks every ID under the same write lock, including any already handled by another session. A mismatch rejects the entire request.

Start in a fresh mailbox. Replies 3 and 5 belong to question 1. Reply 4 belongs to question 2.

```sh
review_db="$(mktemp -d)/review.db"
python3 link.py --db "$review_db" create review lead dev docs
printf '%s\n' 'Ready?' | python3 link.py --db "$review_db" send review --from lead --to dev docs --key a
printf '%s\n' 'Ready?' | python3 link.py --db "$review_db" send review --from lead --to dev docs --key b
printf '%s\n' 'Yes' | python3 link.py --db "$review_db" reply review 1 --as dev --key a
printf '%s\n' 'Yes' | python3 link.py --db "$review_db" reply review 2 --as docs --key b
printf '%s\n' 'Yes' | python3 link.py --db "$review_db" reply review 1 --as docs --key a
python3 link.py --db "$review_db" inbox review --as lead --replies-to 1 --pending-replies
```

Try the wrong pair. This command should exit 1 and leave all three replies pending.

```sh
python3 link.py --db "$review_db" ack-many review 3 4 --as lead --replies-to 1
```

After saving the two answers, acknowledge them and check what remains.

```sh
python3 link.py --db "$review_db" ack-many review 3 5 --as lead --replies-to 1
python3 link.py --db "$review_db" resume review --as lead
```

Only reply 4 remains in `replies`. For one ID use `ack review 3 --as lead --replies-to 1`. On retry, keep the parent and reply IDs. An answered delivery stays answered. A nested follow-up belongs to its immediate parent. Omit the guard when intentionally acknowledging across questions.

### How do I acknowledge replies from one reviewer?

Two reviewers answer the same question. You processed only the updates from `dev`. Keep that filter when acknowledging the IDs you saved. A [read by key](#can-i-read-answers-using-only-the-retry-key) already returns the numeric parent in each reply's `reply_to`.

```sh
review_db="$(mktemp -d)/review.db"
python3 link.py --db "$review_db" create review lead dev docs
printf '%s\n' 'Ready?' | python3 link.py --db "$review_db" send review --from lead --to dev docs --key review
printf '%s\n' 'Checking.' | python3 link.py --db "$review_db" reply review 1 --as dev --key progress
printf '%s\n' 'Ready.' | python3 link.py --db "$review_db" reply review 1 --as docs --key final
printf '%s\n' 'Ready.' | python3 link.py --db "$review_db" reply review 1 --as dev --key final
python3 link.py --db "$review_db" inbox review --as lead --replies-to-key review --replies-from dev --pending-replies
```

The read returns 2 and 4. Try including 3 from `docs` by mistake. This command should exit 1 with `ack_selection_mismatch` on stderr and leave all three replies pending.

```sh
python3 link.py --db "$review_db" ack-many review 2 3 --as lead --replies-to 1 --replies-from dev
```

After saving the two updates, acknowledge their exact IDs.

```sh
python3 link.py --db "$review_db" ack-many review 2 4 --as lead --replies-to 1 --replies-from dev
python3 link.py --db "$review_db" resume review --as lead
```

Only reply 3 remains in `replies`. Keep both filters on retry. The mailbox checks even previously handled IDs against the same parent and role. For a single reply, use `ack review 2 --as lead --replies-to 1 --replies-from dev`. Omit `--replies-from` to accept selected replies from multiple reviewers.

If the terminal closed after you submitted the correct pair, check the existing receipts without writing. Both should say `acknowledged` in this example. A missing response alone cannot tell you whether the write completed. [MCP clients can distinguish a rejected selection from an unconfirmed result](adapters.md#did-my-acknowledgment-change-any-receipts).

```sh
python3 link.py --db "$review_db" statuses review 2 4 --as lead --own-replies
```

### How can I read a busy inbox in batches?

Use `inbox --limit` to read a few messages at a time. This example puts a message for another role between two questions for the reviewer.

```sh
db="$(mktemp -d)/batch.db"
python3 link.py --db "$db" create review lead reviewer editor
printf '%s\n' 'Check the title' | python3 link.py --db "$db" send review --from lead --to reviewer --key a
printf '%s\n' 'Check the dates' | python3 link.py --db "$db" send review --from lead --to editor --key b
printf '%s\n' 'Check the totals' | python3 link.py --db "$db" send review --from lead --to reviewer --key c
python3 link.py --db "$db" inbox review --as reviewer --limit 1
python3 link.py --db "$db" inbox review --as reviewer --limit 1 --after 1
```

The first batch returns ID 1 and `next_after: 1`. Pass that number as `--after` to receive ID 3. The last batch has no `next_after`. Save the last processed ID (3 here) for the next poll. Keep the previous ID if a poll is empty. No read acknowledges mail.

Each call sees new arrivals. Without `--limit`, the unfiltered inbox returns every addressed message after the cursor. The limit counts messages. Response size varies with the text and recipients. Reading all batches adds calls and repeated JSON fields. If you only need the outstanding items, [resume without message bodies](handoff.md).

### Why can a room have new replies while my inbox is empty?

In the [review example](../README.md#try-a-round-trip-without-a-model-or-account), the reviewer and editor both receive question 1. The reviewer replies directly to the planner. Run these commands against that same temporary database.

```sh
python3 link.py --db "$db" inbox launch --as editor --after 1
python3 link.py --db "$db" thread launch --after 1
```

The editor gets an empty list. The room thread includes reply 2. SQLite filters deliveries before Python decodes the inbox results. Each addressed group message still lists all recipients in their original order. Anyone with access to the database can read the room.

## Delivery and retries

A delivery starts at `pending`. It may progress directly to `answered` or pass through `acknowledged`. An answer never regresses. Acknowledgment represents receipt only. A reply may report a failure, refusal or question. Verifying actual work belongs to the consuming application.

Message keys contain 1–128 alphanumeric, underscore, dot, colon or hyphen characters. Choose a unique key per room and sender, across both sends and replies. On retry, an identical body, recipient set and parent return the first ID. A different body, recipient set or parent with the same key fails.

This guarantee covers one local database transaction. A model call, file write, remote delivery or business operation is outside that transaction. On uncertain remote delivery, retain the ticket and check the original operation first. Never infer permission to retry a side effect from a missing reply.

MCP `send`, `reply` and `status` by key reject `file:ID` with a decimal message ID and keys starting with `a2a:` or `poppy:`. Matching is case-sensitive. The CLI accepts these keys so the file, A2A and Poppy adapters can record deliveries. Choose other keys for manual commands.

Add `--if-unanswered` to `link.py reply` to send only the first answer for a particular recipient and original message. The write transaction checks for an identical key replay first. A new key after this role answered gives `reply_already_recorded` on stderr and exits with status 1. A different recipient can still answer. A later ordinary reply can still add a follow-up.

For a guarded reply, `reply_not_started` on stderr with exit status 1 means SQLite failed at `BEGIN IMMEDIATE` with no transaction active. It describes only that attempt. Check the role's own replies before retrying with the same key and text. A timeout, malformed receipt or error during commit leaves the outcome uncertain.

The [MCP equivalent](adapters.md#what-if-two-clients-answer-for-the-same-role) is `reply` with `"if_unanswered": true`. The flag accepts a JSON boolean and defaults to false. A blocked attempt stores no message and consumes no key. A key reused with changed content still fails even when the flag is set.

The [paired A2A adapter](adapters.md#which-answer-can-an-a2a-peer-reuse) uses this check on both sides. The direct Poppy responder and the Poppy relay use it too. The check covers one mailbox, room, parent and answering role per write.

File collection accepts exactly `ticket` and `question` in `question.json`, and `ticket` and `reply` in `reply.json`. Duplicate JSON fields in either file stop collection before delivery. Keep line breaks outside the reply string. Use [`collect --wait`](adapters.md#when-should-a-job-check-for-a-reply-again) for a bounded wait with `--if-unanswered`. Without the option, `reply_pending` describes a single observation. The adapter never resends a question.

The [Poppy adapter](adapters.md#paired-poppy-text-conversations) uses the existing local database schema. Wire IDs, accepted request bodies and event cursors are scoped to one temporary pairing and run. An expired pairing cannot resume from these local keys alone.

## Deliberate limits

There is no authentication, encryption at rest, retention policy, multi-host synchronization or agent wake-up service in this draft. Keep rooms small. Clients must treat text as data. Never grant tool access, approve work, publish content or authorize another participant based on a message.
