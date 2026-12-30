// Test transport only. Drive the real relay and SQLite adapter without a port.
// node relay/stdio.mjs path/to/test.db CREATE_HASH
import { createInterface } from "node:readline";
import { once } from "node:events";
import { openDB } from "./db.mjs";
import { relay } from "./worker.mjs";

const operations = new Set(["create", "accept", "status", "send", "pull", "ack", "revoke",
  "register", "resolve", "dial", "rings", "decline"]);
const rejected = { status: 400, body: { error: "rejected" } };

async function handle(line, env) {
  if (Buffer.byteLength(line) > 24 * 1024) return rejected;
  let input;
  try {
    input = JSON.parse(line);
  } catch {
    return rejected;
  }
  if (!input || !operations.has(input.op) || Object.keys(input).length !== 3) return rejected;
  const { op, token, data } = input;
  if (!data || typeof data !== "object" || Array.isArray(data)) return rejected;
  if (typeof token !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(token)) {
    return { status: 403, body: { error: "rejected" } };
  }
  const request = new Request("https://relay.invalid/v1/" + op, {
    method: "POST",
    headers: { authorization: "Bearer " + token, "content-type": "application/json" },
    body: JSON.stringify(data),
  });
  const response = await relay(request, env);
  return { status: response.status, body: await response.json() };
}

async function main() {
  const [path, hash] = process.argv.slice(2);
  if (process.argv.length !== 4 || !path || !/^[a-fA-F0-9]{64}$/.test(hash)) {
    process.exitCode = 2;
    return;
  }
  const env = { DB: openDB(path), CREATE_HASH: hash.toLowerCase() };
  try {
    const lines = createInterface({ input: process.stdin, crlfDelay: Infinity, terminal: false });
    for await (const line of lines) {
      const reply = await handle(line, env).catch(() => rejected);
      if (!process.stdout.write(JSON.stringify(reply) + "\n")) await once(process.stdout, "drain");
    }
  } finally {
    env.DB.close();
  }
}

// Do not print input, paths or credentials on I/O or database errors.
process.stdout.on("error", () => process.exit(1));
await main().catch(() => { process.exitCode = 1; });
