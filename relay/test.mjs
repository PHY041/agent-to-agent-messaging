import test from "node:test";
import assert from "node:assert/strict";
import { randomBytes, createHash } from "node:crypto";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { relay, cleanup } from "./worker.mjs";
import { openDB } from "./db.mjs";

const token = (bytes = 32) => randomBytes(bytes).toString("base64url");
const hash = value => createHash("sha256").update(value).digest("hex");
const mail = () => ({ id: token(16), box: token(88) });
const DAY = 86400;

function setup(t, path = ":memory:") {
  const admin = token(), owner = token(), claim = token(), guest = token(), pair = token(16);
  const env = { DB: openDB(path), CREATE_HASH: hash(admin) };
  t.after(() => env.DB.close());
  const create = { owner_hash: hash(owner), claim_hash: hash(claim) };
  const accept = { guest_key: token(), proof: token(), guest_hash: hash(guest) };
  function request(op, secret, data, overrides) {
    const headers = { authorization: "Bearer " + secret, "content-type": "application/json" };
    return relay(new Request("https://relay.invalid/v1/" + op, {
      method: "POST", headers, body: JSON.stringify(["resolve", "rings"].includes(op) ? data ?? {} : { pair, ...data }), ...overrides,
    }), env);
  }
  async function call(op, secret, data, status = 200, overrides) {
    const res = await request(op, secret, data, overrides);
    assert.equal(res.status, status, op + " returned " + res.status + ", expected " + status);
    assert.equal(res.headers.get("cache-control"), "no-store");
    assert.equal(res.headers.has("access-control-allow-origin"), false);
    const body = await res.json();
    if (status !== 200) assert.deepEqual(body, { error: status === 503 ? "unavailable" : "rejected" });
    else if (!["status", "pull", "resolve", "rings"].includes(op)) assert.deepEqual(body, { ok: true });
    return body;
  }
  async function connect() {
    await call("create", admin, create);
    await call("accept", claim, accept);
  }
  return { env, admin, owner, claim, guest, pair, create, accept, request, call, connect };
}

test("administrator required, fixed pair lifetime and single winner under concurrent claims", async t => {
  const { env, admin, owner, claim, guest, create, accept, call, request } = setup(t);
  env.CREATE_HASH = undefined;
  await call("create", admin, create, 403);
  env.CREATE_HASH = hash(admin);
  await call("create", claim, create, 403);
  await call("create", admin, { ...create, owner_hash: hash(claim) }, 400);
  await call("create", admin, create);
  await call("create", admin, create);
  await call("create", admin, { ...create, owner_hash: hash(token()) }, 409);
  const pending = await call("status", owner);
  assert.deepEqual(pending, {
    active: false, proof: null, guest_key: null, expires: pending.expires,
    invite_expires: pending.expires - 29 * DAY,
  });
  assert.ok(Math.abs(pending.invite_expires - DAY - Date.now() / 1000) < 5);
  await call("status", claim, {}, 403);
  await call("send", owner, mail(), 409);
  await call("accept", token(), accept, 403);
  await call("accept", claim, { ...accept, guest_hash: hash(owner) }, 409);
  const second = token();
  const rival = { guest_hash: hash(second), proof: token(), guest_key: token() };
  const race = await Promise.all([request("accept", claim, accept), request("accept", claim, rival)]);
  assert.deepEqual(race.map(r => r.status).sort(), [200, 409]);
  const [winner, good, bad] = race[0].ok ? [accept, guest, second] : [rival, second, guest];
  await call("accept", claim, winner);
  for (const key of ["guest_key", "proof"]) await call("accept", claim, { ...winner, [key]: token() }, 409);
  const status = { ...pending, active: true, guest_key: winner.guest_key, proof: winner.proof };
  assert.deepEqual(await call("status", owner), status);
  assert.deepEqual(await call("status", good), status);
  await call("status", bad, {}, 403);
  await call("status", admin, {}, 403);
});

test("redelivery after a process restart, recipient-only ack and stable replay IDs", async t => {
  const dir = mkdtempSync(join(tmpdir(), "relay-test-"));
  const path = join(dir, "mail.sqlite");
  const { env, connect, call, owner, guest, claim } = setup(t, path);
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  await connect();
  const message = mail();
  const { id } = message;
  await call("send", owner, message);
  await call("send", owner, message);
  await call("send", owner, { ...message, box: token() }, 409);
  await call("send", guest, message, 409);
  await call("ack", owner, { id }, 403);
  await call("pull", guest, { pair: token(16) }, 403);
  await call("pull", claim, {}, 403);
  assert.deepEqual(await call("pull", owner), { messages: [] });
  assert.deepEqual(await call("pull", guest), { messages: [message] });
  env.DB.close();
  env.DB = openDB(path);
  assert.deepEqual(await call("pull", guest), { messages: [message] });
  await call("ack", guest, { id });
  await call("ack", guest, { id });
  await call("send", owner, message);
  await call("send", owner, { id, box: token() }, 409);
  assert.deepEqual(await call("pull", guest), { messages: [] });
  assert.equal(await env.DB.prepare("SELECT count(*) AS n FROM relay_mail WHERE box IS NOT NULL").first("n"), 0);
  const reply = mail();
  await call("send", guest, reply);
  assert.deepEqual(await call("pull", owner), { messages: [reply] });
  await call("ack", owner, { id: reply.id });
  assert.deepEqual(await call("pull", owner), { messages: [] });
});

test("FIFO pages and atomic queue limits per side, bounded lifetime IDs per pair", async t => {
  const { env, owner, guest, call, request, connect } = setup(t);
  await connect();
  const queue = Array.from({ length: 255 }, mail);
  for (const m of queue) await call("send", owner, m);
  const race = await Promise.all([request("send", owner, mail()), request("send", owner, mail())]);
  assert.deepEqual(race.map(r => r.status).sort(), [200, 429]);
  await call("send", owner, queue[0]);
  await call("send", owner, mail(), 429);
  await call("send", guest, mail());
  assert.deepEqual(await call("pull", guest), { messages: queue.slice(0, 10) });
  await call("ack", guest, { id: queue[0].id });
  assert.deepEqual(await call("pull", guest), { messages: queue.slice(1, 11) });
  await call("send", owner, mail());
  await env.DB.prepare(`INSERT INTO relay_mail(pair,recipient,id,digest,expires,acked)
    WITH RECURSIVE nums(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM nums WHERE i<4096-258)
    SELECT pair,0,i,'stub',expires,1 FROM relay_pairs,nums`).run();
  await call("send", guest, mail(), 429);
  await call("send", owner, queue[0]);
});

test("offline retention, expiry and cleanup also apply without acknowledging", async t => {
  const { env, owner, guest, claim, accept, call, connect } = setup(t);
  await connect();
  const m = mail();
  await call("send", guest, m);
  const expiry = await env.DB.prepare("SELECT expires FROM relay_mail").first("expires");
  assert.ok(Math.abs(expiry - 7 * DAY - Date.now() / 1000) < 5);
  await env.DB.prepare("UPDATE relay_pairs SET invite_expires=unixepoch()").run();
  await call("accept", claim, accept);
  await call("accept", claim, { ...accept, proof: token() }, 409);
  await call("status", guest);
  await env.DB.prepare("UPDATE relay_mail SET expires=unixepoch()").run();
  assert.deepEqual(await call("pull", owner), { messages: [] });
  await call("ack", owner, { id: m.id }, 410);
  await call("send", guest, m, 410);
  await cleanup(env);
  assert.equal(await env.DB.prepare("SELECT box IS NULL AS cleared FROM relay_mail").first("cleared"), 1);
  await call("send", guest, m, 410);
  await env.DB.prepare("UPDATE relay_pairs SET expires=unixepoch()-604801").run();
  await call("accept", claim, accept, 410);
  await call("status", owner, {}, 410);
  await call("send", guest, mail(), 410);
  await cleanup(env);
  assert.equal(await env.DB.prepare("SELECT count(*) AS n FROM relay_mail").first("n"), 0);
});

test("expired invitation cannot be used or extended", async t => {
  const { env, owner, admin, claim, create, accept, call } = setup(t);
  await call("create", admin, create);
  await env.DB.prepare("UPDATE relay_pairs SET invite_expires=unixepoch()").run();
  await call("accept", claim, accept, 410);
  await call("create", admin, create, 410);
  await call("status", owner, {}, 410);
});

test("revoke clears both directions even when racing a send", async t => {
  const { env, owner, guest, claim, call, request, accept, connect } = setup(t);
  await connect();
  await call("send", owner, mail());
  await call("send", guest, mail());
  await call("revoke", claim, {}, 403);
  const [sent] = await Promise.all([request("send", owner, mail()), call("revoke", guest)]);
  assert.ok([410, 200].includes(sent.status));
  await call("revoke", guest);
  await call("accept", claim, accept, 410);
  for (const user of [owner, guest]) {
    await call("status", user, {}, 410);
    await call("send", user, mail(), 410);
    await call("pull", user, {}, 410);
  }
  assert.equal(await env.DB.prepare("SELECT count(*) AS n FROM relay_mail").first("n"), 0);
});

test("rejects malformed, oversize and noncanonical data, redacts internal errors", async t => {
  const { env, owner, call, connect } = setup(t);
  await connect();
  const m = mail();
  await call("status", owner, {}, 405, { method: "GET", body: null });
  await call("constructor", owner, {}, 404);
  await call("status?secret=redacted", owner, {}, 404);
  await call("status", owner, {}, 400, { body: "[]" });
  await call("status", owner, {}, 400, { body: "{" });
  await call("status", owner, {}, 400, { body: " ".repeat(22000) });
  await call("status", owner, {}, 400, { headers: { authorization: "Bearer " + owner } });
  await call("status", owner + "=", {}, 403);
  await call("status", owner.slice(0, -1) + "B", {}, 403);
  for (const box of [null, [], "", "A", "AB", "abc=", "ab+c", token(15001)]) {
    await call("send", owner, { ...m, box }, 400);
  }
  await call("send", owner, { ...m, id: m.id.slice(0, -1) + "B" }, 400);
  await call("send", owner, { ...m, plaintext: "reject" }, 400);
  await call("send", owner, { ...m, box: token(15000) });
  await assert.rejects(env.DB.batch([
    env.DB.prepare("DELETE FROM relay_mail"), env.DB.prepare("SELECT * FROM missing_table"),
  ]));
  assert.equal(await env.DB.prepare("SELECT count(*) AS n FROM relay_mail").first("n"), 1);
  env.DB.batch = async () => { throw new Error("sensitive details"); };
  await call("status", owner, {}, 503);
});

function newLine() {
  const key = token(), secret = token();
  const number = BigInt("0x" + hash(key)).toString().padStart(78, "0").slice(0, 24);
  return { secret, data: { number, key, line_hash: hash(secret) } };
}

function dial(target) {
  const claim = token(), owner = token();
  return { claim, owner, data: {
    number: target.data.number, pair: token(16), box: token(100),
    owner_hash: hash(owner), claim_hash: hash(claim),
  } };
}

test("fixed, non-overwritable line number per active member, admin grants, no public resolution", async t => {
  const { call, admin, create, accept, claim, owner, guest } = setup(t);
  let a = newLine();
  while (!a.data.number.startsWith("0")) a = newLine();
  const b = newLine();
  await call("create", admin, create);
  await call("register", owner, a.data, 403);
  await call("accept", claim, accept);
  await call("register", owner, { ...a.data, number: b.data.number }, 400);
  await call("register", owner, { ...a.data, number: Number(a.data.number) }, 400);
  await call("register", owner, a.data);
  await call("register", owner, a.data);
  await call("register", owner, b.data, 409);
  await call("register", admin, { ...a.data, line_hash: hash(token()) }, 409);
  await call("register", guest, { ...b.data, line_hash: a.data.line_hash }, 409);
  await call("register", guest, b.data);
  await call("resolve", owner, { number: a.data.number }, 403);
  await call("resolve", b.secret, { number: newLine().data.number }, 404);
  await call("resolve", b.secret, { number: a.data.number.slice(1) }, 400);
  assert.deepEqual(await call("resolve", b.secret, { number: a.data.number }), { key: a.data.key });
  await call("register", admin, { ...newLine().data, pair: token(16) });
  await call("register", admin, { ...newLine().data, pair: token(16) });
});

test("pending dial is private, retry safe and needs consent, accepted calls cannot create lines", async t => {
  const { env, call, admin, accept } = setup(t);
  const a = newLine(), b = newLine(), c = newLine();
  for (const user of [a, b, c]) await call("register", admin, user.data);
  const invite = dial(b);
  invite.data.box = token(768);
  const { pair, box } = invite.data;
  assert.equal(box.length, 1024);
  await call("dial", a.secret, { ...invite.data, box: token(769) }, 400);
  await call("dial", a.secret, dial(a).data, 400);
  await call("dial", token(), invite.data, 403);
  await call("dial", a.secret, dial(newLine()).data, 404);
  await call("dial", a.secret, invite.data);
  await call("dial", a.secret, invite.data);
  await call("dial", c.secret, invite.data, 409);
  await call("dial", a.secret, { ...invite.data, box: token() }, 409);
  await call("dial", a.secret, { ...invite.data, number: c.data.number }, 409);
  const expected = { calls: [{ pair, box, number: a.data.number, key: a.data.key }] };
  assert.deepEqual(await call("rings", b.secret), expected);
  assert.deepEqual(await call("rings", b.secret), expected);
  for (const other of [a, c]) {
    assert.deepEqual(await call("rings", other.secret), { calls: [] });
    await call("decline", other.secret, { pair }, 403);
  }
  await call("send", invite.owner, { pair, ...mail() }, 409);
  await call("accept", b.secret, { pair, ...accept }, 403);
  await call("accept", invite.claim, { pair, ...accept });
  await call("dial", a.secret, invite.data);
  await call("decline", b.secret, { pair }, 409);
  assert.deepEqual(await call("rings", b.secret), { calls: [] });
  assert.equal(await env.DB.prepare("SELECT ring_box IS NULL AS cleared FROM relay_pairs").first("cleared"), 1);
  await call("register", invite.owner, { pair, ...newLine().data }, 403);
  await env.DB.prepare("UPDATE relay_pairs SET invite_expires=unixepoch()").run();
  await call("accept", invite.claim, { pair, ...accept });
  await call("dial", a.secret, invite.data);
  await call("dial", a.secret, { ...invite.data, box: token() }, 409);
  assert.deepEqual(await call("rings", b.secret), { calls: [] });
  await call("send", invite.owner, { pair, ...mail() });
  await env.DB.prepare("UPDATE relay_pairs SET expires=unixepoch()").run();
  await call("dial", a.secret, invite.data, 410);
  await call("accept", invite.claim, { pair, ...accept }, 410);
});

test("decline is final, unanswered invitations expire and are physically purged", async t => {
  const { env, admin, accept, call } = setup(t);
  const a = newLine(), b = newLine();
  await call("register", admin, a.data);
  await call("register", admin, b.data);
  const first = dial(b), second = dial(b);
  const { pair } = first.data;
  await call("dial", a.secret, first.data);
  await call("decline", b.secret, { pair });
  await call("decline", b.secret, { pair });
  await call("dial", a.secret, first.data, 410);
  await call("accept", first.claim, { ...accept, pair }, 410);
  await call("dial", a.secret, second.data);
  await env.DB.prepare("UPDATE relay_pairs SET invite_expires=unixepoch()").run();
  assert.deepEqual(await call("rings", b.secret), { calls: [] });
  await call("accept", second.claim, { ...accept, pair: second.data.pair }, 410);
  await call("dial", a.secret, second.data, 410);
  await cleanup(env);
  assert.equal(await env.DB.prepare("SELECT count(ring_box) AS n FROM relay_pairs").first("n"), 0);
});

test("rolling 24-hour dial quota and 20 pending calls per destination", async t => {
  const { env, admin, request, call } = setup(t);
  const target = newLine();
  const sources = [newLine(), newLine(), newLine()];
  for (const s of [target, ...sources]) await call("register", admin, s.data);
  for (const s of sources.slice(0, 2)) {
    const retry = dial(target);
    await call("dial", s.secret, retry.data);
    for (let i = 1; i < 8; i++) await call("dial", s.secret, dial(target).data);
    await call("dial", s.secret, retry.data);
    await call("dial", s.secret, dial(target).data, 429);
  }
  const last = sources[2].secret;
  for (let i = 0; i < 3; i++) await call("dial", last, dial(target).data);
  const race = await Promise.all([request("dial", last, dial(target).data), request("dial", last, dial(target).data)]);
  assert.deepEqual(race.map(r => r.status).sort(), [200, 429]);
  const { calls } = await call("rings", target.secret);
  assert.equal(calls.length, 20);
  await call("decline", target.secret, { pair: calls[0].pair });
  await call("dial", sources[0].secret, dial(target).data, 429);
  await env.DB.prepare("UPDATE relay_pairs SET dialed=unixepoch()-86400").run();
  await call("dial", sources[0].secret, dial(target).data);
});
