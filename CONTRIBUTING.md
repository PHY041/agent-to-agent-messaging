# Contributing to Agent-to-Agent Messaging

Start with a small, reproducible exchange between two roles. For example, send
one question, close the recipient process, reconnect and reply twice with the
same key. The sender should see one reply with the original `reply_to` ID.
The [messaging contract](docs/protocol.md) describes the expected behavior.

## Check an unpacked source ZIP

Extract the ZIP into an empty directory. From the folder containing `link.py`, run this with Python 3.10 or later.

```sh
python -B -S -m unittest tests.test_handoff_demo
```

This works without Git or installed SDKs. It runs a disposable handoff, checks local guide links and verifies the MCP, A2A and Poppy requirements files.

To check for files from different versions, add `-v` after `unittest`. Look for two passing tests.

- `test_readme_handoffs_recover_the_acknowledged_reply` checks both README examples. Each sender retrieves reply 2 using question 1 after acknowledgment. A separate note stays out of the result.
- `test_reply_filter_diagnostic_matches_guide` compares the documented error example with the one this source generates. To test a live MCP session in a temporary room, follow the [separate SDK setup](docs/adapters.md#test-without-a-model).

If either test is missing, check that the ZIP includes the version you expected. Extract the full source into a new directory before retrying. Keep existing mailboxes and client settings separate.

## Run the tests

Use a fresh Python 3.11 virtual environment. From the repository root, run
the core tests first. Install the [optional dependencies](requirements-optional.txt)
to include MCP, A2A and Poppy, then rerun the suite.

```sh
python -B -m unittest discover -s tests -v
python -m pip install -r requirements-optional.txt
python -B -m unittest discover -s tests -v
```

Check the skipped tests. If you changed an adapter, confirm its tests actually
ran. The standard suite needs no model, account or listening port. Keep live
client checks and loopback demos [separate and opt-in](docs/adapters.md).

## Prepare a pull request

- Use synthetic messages and a temporary directory for every database and
  exchange. Give child processes a clean home and environment with
  [`isolated_env`](mail_check.py). Mock installation markers and remote peers.
- Add a regression test for the behavior you changed. For a new adapter,
  include a rejected request and a reconnect or retry case.
- Describe the expected and observed results, commands run and relevant skips.
  Update the contract or adapter guide if behavior changed. Keep local paths,
  account details, logs, chat history and generated settings out of the diff.

For a suspected vulnerability, follow [the private reporting guidance](SECURITY.md).
