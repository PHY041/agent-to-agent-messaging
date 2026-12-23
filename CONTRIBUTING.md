# Contributing to Agent-to-Agent Messaging

Start with a small, reproducible exchange between two roles. For example, send
one question, close the recipient process, reconnect and reply twice with the
same key. The sender should see one reply with the original `reply_to` ID.
The [messaging contract](docs/protocol.md) describes the expected behavior.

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
