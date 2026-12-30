# Security policy

## Report a vulnerability privately

If this repository offers **Report a vulnerability** under **Security**, use
[GitHub's private reporting form](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately).
If that option is unavailable, ask a maintainer for a private contact method.
Keep any public request limited to that question. Leave vulnerability details,
reproduction steps and patches out of public issues and pull requests.

In the private report, include the affected commit, component, expected
behavior, observed impact and a minimal reproduction with synthetic data.
Omit credentials, signing keys, real messages, private paths and database files.

## Trust boundaries

- **Local mailbox.** Use a private directory under one trusted OS account.
  SQLite stores plaintext. A program with read access can see all rooms.
  A program with write access can impersonate any role. MCP permissions apply
  only to calls through that server.
- **Messages and files.** Treat all content as untrusted input. File tickets
  correlate replies. They provide no proof of identity. Acknowledgments and
  replies grant no permission to run commands or act on someone's behalf.
  A connected client may forward content to its model provider.
- **Optional cross-computer calls.** An invitation authorizes whoever
  redeems it first. A line identifies a key on one relay. Verify the person
  independently. Both devices keep local secrets and plaintext. The relay
  sees routing metadata and can delay or discard envelopes. Conference
  hosts see and redistribute guest text. Keep the operator credential and
  invitation files outside the checkout. Use a trusted, tool-free responder.
  See the [call guide](docs/peer.md) for consent and retention limits.
- **Network demos.** The paired A2A and Poppy examples use temporary loopback
  listeners and synthetic identities. Keep them local. Do not expose them
  through a public address, tunnel or reverse proxy.

Please report unexpected behavior across these boundaries, such as discovery
executing a detected program or a reply reaching an unrelated recipient.
