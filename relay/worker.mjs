// One claim capability, then a different bearer capability for each participant.
// The service only handles opaque ciphertext. The clients verify the peer proof.
const ID = /^[A-Za-z0-9_-]{21}[AQgw]$/;
const KEY = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/;
const HASH = /^[a-f0-9]{64}$/;
const NUMBER = /^[0-9]{24}$/;
const BOX = /^(?:[A-Za-z0-9_-]{4})*(?:[A-Za-z0-9_-][AQgw]|[A-Za-z0-9_-]{2}[AEIMQUYcgkosw048])?$/;
const fields = {
  create: { owner_hash: HASH, claim_hash: HASH },
  accept: { guest_hash: HASH, guest_key: KEY, proof: KEY },
  status: {}, send: { id: ID, box: BOX }, pull: {}, ack: { id: ID }, revoke: {},
  register: { number: NUMBER, key: KEY, line_hash: HASH },
  resolve: { number: NUMBER }, rings: {}, decline: {},
  dial: { number: NUMBER, owner_hash: HASH, claim_hash: HASH, box: BOX },
};
const DAY = 86400;
const MAX_BODY = 21504;

function json(status, data = { error: "rejected" }) {
  return Response.json(data, {
    status,
    headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" },
  });
}

async function digest(value) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
}

async function body(request, op) {
  const type = request.headers.get("content-type")?.split(";")[0].trim().toLowerCase();
  if (type !== "application/json" || !request.body ||
      Number(request.headers.get("content-length")) > MAX_BODY) return;
  // Limit chunked requests too, before allocating or parsing the full payload.
  const reader = request.body.getReader();
  const bytes = new Uint8Array(MAX_BODY);
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    if (size + value.length > MAX_BODY) {
      await reader.cancel();
      return;
    }
    bytes.set(value, size);
    size += value.length;
  }
  const data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes.subarray(0, size)));
  if (op === "dial" && data?.box?.length > 1024) return;
  const shape = op === "resolve" || op === "rings" ? fields[op] : { pair: ID, ...fields[op] };
  if (!data || typeof data !== "object" || Array.isArray(data) ||
      Object.keys(data).length !== Object.keys(shape).length) return;
  for (const [key, pattern] of Object.entries(shape)) {
    if (typeof data[key] !== "string" || !data[key] ||
        data[key].length > 20000 || !pattern.test(data[key])) return;
  }
  return data;
}

// Delivery is always time-limited by SQL. Run cleanup from a scheduled handler
// to also purge expired ciphertext during inactivity. Keep digests until pair
// expiry so a late retry cannot resurrect an acknowledged or expired message.
export async function cleanup(env) {
  await env.DB.batch([
    env.DB.prepare("UPDATE relay_pairs SET ring_box=NULL WHERE ring_box IS NOT NULL AND invite_expires<=unixepoch()"),
    env.DB.prepare("UPDATE relay_mail SET box=NULL WHERE expires<=unixepoch() AND box IS NOT NULL"),
    env.DB.prepare("DELETE FROM relay_pairs WHERE expires<=unixepoch()-604800"),
  ]);
}

const ok = () => json(200, { ok: true });

async function register(env, sql, d, hash) {
  const number = BigInt("0x" + await digest(d.key)).toString().padStart(78, "0").slice(0, 24);
  if (number !== d.number || d.line_hash === hash || d.line_hash === env.CREATE_HASH) return json(400);
  // NULL issuers are administrator grants. Other grants are unique per member
  // and never issued from a dial, to prevent chains of self-created lines.
  const issuer = hash === env.CREATE_HASH ? null : hash;
  const allowed = `? IS NULL OR EXISTS(
    SELECT 1 FROM relay_pairs WHERE pair=? AND (owner_hash=? OR guest_hash=?)
      AND caller IS NULL AND guest_hash IS NOT NULL AND revoked=0 AND expires>unixepoch())`;
  const auth = [issuer, d.pair, hash, hash];
  const [check, , saved] = await env.DB.batch([
    sql(`SELECT 1 WHERE ${allowed}`, ...auth),
    sql(`INSERT INTO relay_lines(number,key,line_hash,issuer_hash)
         SELECT ?,?,?,? WHERE ${allowed} ON CONFLICT DO NOTHING`,
        number, d.key, d.line_hash, issuer, ...auth),
    sql(`SELECT 1 FROM relay_lines WHERE number=? AND key=? AND line_hash=? AND issuer_hash IS ?`,
        number, d.key, d.line_hash, issuer),
  ]);
  if (!check.results.length) return json(403);
  return saved.results.length ? ok() : json(409);
}

async function lineRequest(env, sql, op, d, hash) {
  // Line records are immutable. No caller-supplied source number is trusted.
  const line = await sql("SELECT number FROM relay_lines WHERE line_hash=?", hash).first();
  if (!line) return json(403);
  const { number } = line;
  const pending = "guest_hash IS NULL AND revoked=0 AND invite_expires>unixepoch() AND expires>unixepoch()";
  if (op === "resolve") {
    const found = await sql("SELECT key FROM relay_lines WHERE number=?", d.number).first();
    return found ? json(200, found) : json(404);
  }
  if (op === "rings") {
    const calls = await sql(`SELECT p.pair,c.number,c.key,p.ring_box AS box
      FROM relay_pairs p JOIN relay_lines c ON p.caller=c.number
      WHERE p.callee=? AND ${pending} AND p.ring_box IS NOT NULL
      ORDER BY p.dialed,p.rowid LIMIT 20`, number).all();
    return json(200, { calls: calls.results });
  }
  if (op === "decline") {
    const [, result] = await env.DB.batch([
      sql(`UPDATE relay_pairs SET revoked=1,ring_box=NULL
           WHERE pair=? AND callee=? AND ${pending}`, d.pair, number),
      sql(`SELECT guest_hash,revoked FROM relay_pairs WHERE pair=? AND callee=?`, d.pair, number),
    ]);
    const row = result.results[0];
    if (!row) return json(403);
    if (row.guest_hash) return json(409);
    return row.revoked ? ok() : json(410);
  }
  if (d.number === number || new Set([hash, d.owner_hash, d.claim_hash]).size !== 3 ||
      d.owner_hash === env.CREATE_HASH || d.claim_hash === env.CREATE_HASH) return json(400);
  const fingerprint = await digest(d.box);
  const [target, , saved] = await env.DB.batch([
    sql("SELECT 1 FROM relay_lines WHERE number=?", d.number),
    sql(`INSERT INTO relay_pairs(pair,owner_hash,claim_hash,invite_expires,expires,
                                 caller,callee,dialed,ring_box,ring_digest)
         SELECT ?,?,?,unixepoch()+?,unixepoch()+?,?,number,unixepoch(),?,?
         FROM relay_lines WHERE number=?
           AND (SELECT count(*) FROM relay_pairs WHERE caller=? AND dialed>unixepoch()-?)<8
           AND (SELECT count(*) FROM relay_pairs WHERE callee=? AND ${pending})<20
         ON CONFLICT(pair) DO NOTHING`,
        d.pair, d.owner_hash, d.claim_hash, DAY, 30 * DAY, number, d.box, fingerprint, d.number,
        number, DAY, d.number),
    sql(`SELECT caller,callee,owner_hash,claim_hash,ring_digest,revoked,
                expires<=unixepoch() OR (guest_hash IS NULL AND invite_expires<=unixepoch()) AS expired
         FROM relay_pairs WHERE pair=?`, d.pair),
  ]);
  if (!target.results.length) return json(404);
  const row = saved.results[0];
  if (!row) return json(429);
  if (row.caller !== number || row.callee !== d.number || row.owner_hash !== d.owner_hash ||
      row.claim_hash !== d.claim_hash || row.ring_digest !== fingerprint) return json(409);
  return row.revoked || row.expired ? json(410) : ok();
}

async function dispatch(env, op, d, hash) {
  const { pair, id } = d;
  const sql = (query, ...values) => env.DB.prepare(query).bind(...values);
  if (op === "register") return register(env, sql, d, hash);
  if (["resolve", "rings", "decline", "dial"].includes(op)) return lineRequest(env, sql, op, d, hash);
  if (op === "create") {
    if (env.CREATE_HASH !== hash) return json(403);
    if (new Set([hash, d.owner_hash, d.claim_hash]).size !== 3) return json(400);
    await cleanup(env);
    const [, found] = await env.DB.batch([
      sql(`INSERT INTO relay_pairs(pair,owner_hash,claim_hash,invite_expires,expires)
           VALUES(?,?,?,unixepoch()+?,unixepoch()+?) ON CONFLICT(pair) DO NOTHING`,
          pair, d.owner_hash, d.claim_hash, DAY, 30 * DAY),
      sql(`SELECT revoked, invite_expires<=unixepoch() AS expired FROM relay_pairs
           WHERE pair=? AND owner_hash=? AND claim_hash=? AND caller IS NULL`, pair, d.owner_hash, d.claim_hash),
    ]);
    const row = found.results[0];
    if (!row) return json(409);
    return row.revoked || row.expired ? json(410) : ok();
  }
  if (op === "accept") {
    if (d.guest_hash === hash || d.guest_hash === env.CREATE_HASH) return json(400);
    const [, check] = await env.DB.batch([
      sql(`UPDATE relay_pairs SET guest_hash=?,guest_key=?,proof=?,ring_box=NULL
           WHERE pair=? AND claim_hash=? AND guest_hash IS NULL AND owner_hash<>?
             AND revoked=0 AND invite_expires>unixepoch() AND expires>unixepoch()`,
          d.guest_hash, d.guest_key, d.proof, pair, hash, d.guest_hash),
      sql(`SELECT guest_hash,guest_key,proof,revoked,
             expires<=unixepoch() OR (guest_hash IS NULL AND invite_expires<=unixepoch()) AS expired
           FROM relay_pairs WHERE pair=? AND claim_hash=?`, pair, hash),
    ]);
    const row = check.results[0];
    if (!row) return json(403);
    if (row.revoked || row.expired) return json(410);
    return row.guest_hash === d.guest_hash && row.guest_key === d.guest_key &&
           row.proof === d.proof ? ok() : json(409);
  }

  // D1 batch statements execute as one transaction. Check membership inside
  // each mutation so concurrent revocation, quotas and retries cannot race.
  const member = "pair=? AND (owner_hash=? OR guest_hash=?)";
  const who = [pair, hash, hash];
  const live = member + " AND revoked=0 AND guest_hash IS NOT NULL AND expires>unixepoch()";
  const auth = sql(`SELECT guest_key,proof,invite_expires,expires,revoked,
                      owner_hash=? AS owner,unixepoch() AS now
                    FROM relay_pairs WHERE ${member}`, hash, ...who);
  const ops = [auth];
  let fingerprint;
  if (op === "revoke") {
    ops.push(
      sql(`UPDATE relay_pairs SET revoked=1,guest_key=NULL,proof=NULL,ring_box=NULL WHERE ${member}`, ...who),
      sql(`DELETE FROM relay_mail WHERE pair=? AND EXISTS
           (SELECT 1 FROM relay_pairs WHERE ${member} AND revoked=1)`, pair, ...who),
    );
  } else if (op === "send") {
    fingerprint = await digest(d.box);
    // Recipient 0 is the owner and recipient 1 the guest.
    ops.push(
      sql(`INSERT INTO relay_mail(pair,recipient,id,digest,box,expires)
           SELECT pair,(owner_hash=?) AS recipient,?,?,?,min(expires,unixepoch()+?)
           FROM relay_pairs AS p WHERE ${live}
             AND (SELECT count(*) FROM relay_mail WHERE pair=p.pair)<4096
             AND (SELECT count(*) FROM relay_mail WHERE pair=p.pair
                  AND recipient=(p.owner_hash=?) AND box IS NOT NULL AND expires>unixepoch())<256
           ON CONFLICT(pair,id) DO NOTHING`,
          hash, id, fingerprint, d.box, 7 * DAY, ...who, hash),
      sql(`SELECT digest,recipient,acked,expires<=unixepoch() AS expired
           FROM relay_mail WHERE pair=? AND id=?`, pair, id),
    );
  } else if (op === "pull") {
    ops.push(sql(`SELECT id,box FROM relay_mail WHERE pair=? AND box IS NOT NULL
          AND expires>unixepoch() AND recipient=(SELECT guest_hash=? FROM relay_pairs WHERE ${live})
          ORDER BY seq LIMIT 10`, pair, hash, ...who));
  } else if (op === "ack") {
    const addressed = `pair=? AND id=? AND recipient=(SELECT guest_hash=? FROM relay_pairs WHERE ${live})`;
    ops.push(
      sql(`UPDATE relay_mail SET box=NULL,acked=1 WHERE ${addressed}
           AND acked=0 AND expires>unixepoch()`, pair, id, hash, ...who),
      sql(`SELECT acked FROM relay_mail WHERE ${addressed}`, pair, id, hash, ...who),
    );
  }

  const [check, result, saved] = await env.DB.batch(ops);
  const row = check.results[0];
  if (!row) return json(403);
  if (op === "revoke") return ok();
  const { guest_key, proof, invite_expires, expires, now } = row;
  if (row.revoked || expires <= now || (!guest_key && invite_expires <= now)) return json(410);
  if (op === "status") return json(200, { active: !!guest_key, guest_key, proof, invite_expires, expires });
  if (!guest_key) return json(409);
  if (op === "pull") return json(200, { messages: result.results });
  const mail = saved.results[0];
  if (op === "ack") return !mail ? json(403) : mail.acked ? ok() : json(410);
  if (!mail) return json(429);
  if (mail.recipient !== row.owner || mail.digest !== fingerprint) return json(409);
  if (mail.expired && !mail.acked) return json(410);
  return ok();
}

export async function relay(request, env) {
  const url = new URL(request.url);
  const op = url.pathname.slice(4);
  if (!url.pathname.startsWith("/v1/") || !Object.hasOwn(fields, op) || url.search) return json(404);
  if (request.method !== "POST") return json(405);
  const token = request.headers.get("authorization")?.match(/^Bearer (\S+)$/i)?.[1];
  if (!token || !KEY.test(token)) return json(403);
  const data = await body(request, op).catch(() => null);
  if (!data) return json(400);
  try {
    return await dispatch(env, op, data, await digest(token));
  } catch {
    // Never return an internal SQL diagnostic or expose a capability in an error.
    return json(503, { error: "unavailable" });
  }
}
