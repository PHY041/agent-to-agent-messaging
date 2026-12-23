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

| Operation | Result |
| --- | --- |
| `create ROOM ROLE ROLE ...` | Fixed membership. Recreating a room is rejected. |
| `send ROOM --from ROLE --to ROLE ... --key KEY` | Atomically adds one message and one pending delivery per recipient. No self-send. Returns `id` and `duplicate`. |
| `resume ROOM --as ROLE [--limit N]` | [Recovery snapshot](handoff.md) with IDs, roles, states and totals. Each of the three lists defaults to 20 rows and supports 1–100. No message text or keys. |
| `inbox ROOM --as ROLE [--after N]` | Returns `room` and addressed `messages` in ascending ID order. Reading has no side effects. |
| `inbox ROOM --as ROLE --only ID` | Returns exactly one addressed message in the same envelope. Absent and unaddressed IDs both fail. Mutually exclusive with `--after`. |
| `thread ROOM [--after N]` | Returns all room messages, including replies between other roles. An inbox is a filter, not a privacy boundary. |
| `ack ROOM ID --as ROLE` | Marks that recipient acknowledged. Repeated acknowledgments preserve the current state. |
| `reply ROOM ID --as ROLE --key KEY` | Stores a reply and marks the parent delivery answered in one transaction. Additional replies require fresh keys. |
| `status ROOM ID [--details]` | Returns `id` and a `recipients` object keyed by role. With `--details`, `reply_ids` lists each recipient's direct replies in ID order, excluding unrelated sends and subsequent follow-ups. No bodies are returned. |

Use `--after` with the last processed ID. Advance a cursor only after storing the result locally. The cursor is exclusive. Use a different cursor per database, room, role and read mode.

## Delivery and retries

A delivery starts at `pending`. It may progress directly to `answered` or pass through `acknowledged`. An answer never regresses. Acknowledgment represents receipt only. A reply may report a failure, refusal or question. Verifying actual work belongs to the consuming application.

Message keys contain 1–128 alphanumeric, underscore, dot, colon or hyphen characters. Choose a unique key per room and sender, across both sends and replies. On retry, an identical body, recipient set and parent return the first ID. A different body, recipient set or parent with the same key fails.

This guarantee covers one local database transaction. A model call, file write, remote delivery or business operation is outside that transaction. On uncertain remote delivery, retain the ticket and check the original operation first. Never infer permission to retry a side effect from a missing reply.

The MCP `send` and `reply` tools reject `file:ID` with a decimal message ID and keys starting with `a2a:` or `poppy:`. Matching is case-sensitive. The CLI accepts these keys so the file, A2A and Poppy adapters can record deliveries. Choose other keys for manual commands.

File collection accepts exactly `ticket` and `question` in `question.json`, and `ticket` and `reply` in `reply.json`. Duplicate JSON fields in either file stop collection before delivery. Keep line breaks outside the reply string.

The [Poppy adapter](adapters.md#paired-poppy-text-conversations) uses the existing local database schema. Wire IDs, accepted request bodies and event cursors are scoped to one temporary pairing and run. An expired pairing cannot resume from these local keys alone.

## Deliberate limits

There is no authentication, encryption at rest, retention policy, pagination limit, multi-host synchronization or agent wake-up service in this draft. Keep rooms small. Clients must treat text as data. Never grant tool access, approve work, publish content or authorize another participant based on a message.
