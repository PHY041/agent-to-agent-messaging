# Can an agent retry a reply after losing the confirmation?

A reviewer sends an answer and closes the terminal before saving the reply ID. The next session knows which question it was answering. Can it recover the answer without sending another copy?

Run this from the repository root with Python 3.10 or newer. It uses temporary SQLite mailboxes, synthetic text and the standard library. No setup, API key or network connection is needed.

```sh
python3 bench_recovery.py
```

## What changed when we retried?

Each run has eight reviewer roles and three lost confirmations **per policy**. These are three settings of the same local mailbox. The counts below held in each of five runs on macOS arm64 with Python 3.11.14 and SQLite 3.50.4.

| How the next session replies | Questions answered | Original IDs recovered | Extra replies | Median retry batch |
| --- | ---: | ---: | ---: | ---: |
| New key, ordinary reply | 8/8 | 0/3 | 3 | 43 ms |
| Reuse the original key | 8/8 | 3/3 | 0 | 43 ms |
| New key, `--if-unanswered` and lookup | 8/8 | 3/3 | 0 | 80 ms |

**Keep the original key when you can.** The same key and content return the earlier reply ID. A fresh key normally permits another answer, which is useful for a revision. When each reviewer should answer only once, use [`--if-unanswered`](protocol.md#delivery-and-retries) on every competing writer. If it reports `reply_already_recorded`, [look up that role's direct replies](protocol.md#which-questions-did-my-role-answer) before taking another action. The extra read costs another process launch here.

[Measured results](benchmark-results.json) · [Benchmark code](../bench_recovery.py) · [Assertions run by CI](../tests/test_bench_recovery.py) · [Report a reproduction](https://github.com/PHY041/agent-to-agent-messaging/issues/new?template=benchmark.yml)

### How to reproduce or challenge the result

1. Send eight identical questions, each addressed to a different reviewer. Start eight CLI processes to reply concurrently. Each answer identifies its reviewer.
2. Discard the successful command output for reviewers 1, 4 and 7. Read the sender's inbox independently. Verify all eight answers and match the five visible reply IDs to their reviewers and questions. The retrying processes receive no saved reply IDs.
3. Retry those three replies in fresh processes under the chosen policy. Match each returned ID to the reviewer's answer in the inbox. A new write must identify a new row. A replay or guarded lookup must identify the original row. Check every answer's sender, recipient, parent ID and text.
4. Repeat with a clean mailbox for each policy. The script exits nonzero on an unexpected outcome. The timer covers all three concurrent retries, process startup and any recovery reads. It excludes setup and the final audit. Speed varies by machine.

The choice of eight reviewers and three affected roles draws on [ProtocolBench's failure scenario](https://github.com/ulab-uiuc/AgentProtocols/blob/main/scenarios/fail_storm_recovery/configs/config_a2a.yaml). Here the writes finish and the confirmations are discarded. [ProtocolBench](https://arxiv.org/abs/2510.17149) exercises model-backed agents and repeated outages. This local experiment has no model, network outage or mid-write crash. Its numbers cannot be compared with the paper's scores.

### What if the run stops early?

An unfinished trial exits with status 1, leaves stdout empty and writes a single JSON report to stderr. For example, an initial reply from a role outside the room produces this report.

```json
{"code": "benchmark_failed", "policy": "fresh_key", "stage": "initial_reply", "reason": "unknown_role"}
```

Share only `policy`, `stage` and `reason` from the error in the [reproduction form](https://github.com/PHY041/agent-to-agent-messaging/issues/new?template=benchmark.yml). Keep paths, commands and raw logs private.

- `initial_reply` and `retry_reply` identify different attempts. `recover_status` means the read after a guarded retry failed.
- `receipt_mismatch` means a returned reply ID failed verification. For example, two reviewers could receive each other's IDs even when all eight answers arrived. The benchmark stops before retrying (`initial_audit`) or before printing scores (`final_audit`).
- `database_or_io` covers database format, access, I/O and ID errors. A lock is only one possible cause.
- `discarded_reply` means the test intentionally threw away stdout. If the command fails, `command_failed` leaves the write outcome unknown. The benchmark stops without repeating the failed command.

If all three trials finish but counts differ, the script still prints the full counts on stdout and exits with status 1. Report those counts so others can compare the policies.

## What did independent tools check?

The project ran these tools locally. The results cover the checks below only. They confer no certification or leaderboard rank. Separate computers still require [manual file exchange](adapters.md#how-do-i-exchange-a-review-between-two-computers).

### MCP Inspector over stdio

[Inspector](https://github.com/modelcontextprotocol/inspector/blob/main/docs/cli-smoke-testing.md) launched ten times. The check initializes a session, lists tools for two roles, sends a question, reads it, replies twice with the same key, fetches the answer by the question key, acknowledges it and checks the receipt from a fresh process. An unrelated note in the sender's inbox tests the filter. The only reply was **#3 to #1**, with zero extra copies.

To reproduce on macOS or Linux with Python 3.11 and Node.js 26.13.1, install the optional tools in an empty temporary directory. Run the commands from this checkout.

```sh
work="$(mktemp -d)"
python3.11 -m venv "$work/app"
"$work/app/bin/python" -m pip install -r requirements-mcp.txt
npm install --prefix "$work" --ignore-scripts --no-audit --no-fund @modelcontextprotocol/inspector@2.21.0
"$work/app/bin/python" check_inspector.py "$work/node_modules/.bin/mcp-inspector"
```

The [runner](../check_inspector.py) uses the installed CLI, disposable profiles and an isolated Python server. MCP SDK 1.30.0 negotiated protocol `2025-11-25`.

### A2A discovery and retries

**Agent Card discovery and caching.** Canlah Lab ran the upstream [discovery and structure](https://github.com/a2aproject/a2a-tck/blob/5e6f37c2d38eb3d7684686243c34d365c83df49b/tests/compatibility/agent_card/test_agent_card.py) and [HTTP caching](https://github.com/a2aproject/a2a-tck/blob/5e6f37c2d38eb3d7684686243c34d365c83df49b/tests/compatibility/agent_card/test_agent_card_caching.py) modules against Counter on loopback. The original [v1 release](https://github.com/PHY041/agent-to-agent-messaging/releases/tag/recovery-benchmark-v1) reported only the first module (six passed, one skipped).

| Same two modules | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| v1 with the expanded test selection | 7 | 2 | 2 |
| After adding the cache policy | 9 | 0 | 2 |

Both failures concerned the [recommended cache policy](https://a2a-protocol.org/latest/specification/#861-server-requirements). The peer now sends `Cache-Control: private, max-age=0, must-revalidate`. An ephemeral port can change owners, so clients must revalidate the card before reuse. A client that sends a matching `If-None-Match` receives HTTP 304 with an empty body. This still takes one request. The SDK already supported ETags. The policy only applies to the card, never to replies.

The two skips cover a custom binding that the peer does not declare and an optional Last-Modified header it omits. See [individual cases](benchmark-results.json) and [conditional GET tests](../tests/test_a2a_service.py). This result covers neither message delivery nor full protocol conformance.

For this optional check on macOS or Linux, use Python 3.11 for the peer, Python 3.15 for the pinned TCK and [uv](https://docs.astral.sh/uv/). The [runner](../check_agent_card.py) starts a temporary loopback listener, runs both modules and closes the peer. Only use a trusted TCK checkout.

```sh
work="$(mktemp -d)"
git clone https://github.com/a2aproject/a2a-tck.git "$work/tck"
git -C "$work/tck" checkout --detach 5e6f37c2d38eb3d7684686243c34d365c83df49b
uv venv --python 3.11 "$work/app"
uv pip install --python "$work/app/bin/python" -r requirements-a2a.txt
uv venv --python 3.15 "$work/tests"
uv pip install --python "$work/tests/bin/python" -r "$work/tck/pyproject.toml"
"$work/app/bin/python" check_agent_card.py "$work/tck" "$work/tests/bin/python"
```

**Retries.** With the same A2A app environment, run `"$work/app/bin/python" bench_a2a_replay.py`. The [in-process replay benchmark](adapters.md#how-can-i-measure-a-burst-of-a2a-retries) ran three separate batches. Each sent 24 copies of one request to a shared local mailbox. All 72 calls completed, with **one skill execution and one stored reply per batch**. The batches took 1,328, 1,269 and 1,277 ms. These are repeated requests, not 72 distinct tasks. For two independent processes on one machine, try `"$work/app/bin/python" a2a_local.py`.

## 在本机复测

从仓库根目录运行 `python3 bench_recovery.py`。每组 8 个复核角色中，3 个丢失了写入成功的确认。换新键直接重发，提问方会多收到 3 封回信。沿用原键，或使用 `--if-unanswered` 后查询原信，均找回 3 个原编号，额外回信为 0。新键允许有意追加第二条意见，是否只答一次由调用方决定。

即使 8 封回信全部送达，两位复核者也可能拿到彼此的编号。实验会用提问方的收件记录逐一核对首次可见的 5 个编号和重试返回的 3 个编号。新写入必须指向新增记录，恢复时必须指向该角色在原问题下的原回信。编号错配会报 `receipt_mismatch` 并停止计分。

这组实验只模拟确认丢失。Canlah Lab 用 A2A 官方工具检查发现、名片结构与缓存，9 项通过、2 项跳过，MCP Inspector 验证了本机工具调用。跨电脑仍需手工传递文件。欢迎[提交复测结果](https://github.com/PHY041/agent-to-agent-messaging/issues/new?template=benchmark.yml)，请只提供合成测试的数据。
