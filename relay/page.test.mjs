import assert from "node:assert/strict";
import { test } from "node:test";
import { runInNewContext } from "node:vm";
import { page } from "./page.mjs";

const origin = "https://relay.example";
const fragment = "#pair1." + [16, 32, 32].map((size, i) => Buffer.alloc(size, 253 - i).toString("base64url")).join(".");
const invitation = origin + "/join" + fragment;
const get = path => page(new Request(origin + path));

test("only serves GET for home and join and never reflects URLs", async () => {
  assert.equal(get("/").status, 200);
  assert.equal(get("/join/").status, 404);
  assert.equal(get("/v1/register").status, 404);
  assert.equal(page(new Request(invitation, { method: "POST" })).status, 404);
  const response = get("/join?source=sentinel" + fragment);
  assert.equal(response.status, 200);
  const html = await response.text();
  assert.ok(!html.includes("sentinel"));
  assert.ok(!html.includes(fragment));
  assert.match(html, /lang="zh-Hans"/);
  assert.match(html, /lang="en"/);
  assert.match(html, /requirements-peer\.txt/);
  assert.match(html, /peer\.py run --demo/);
  assert.match(html, /docs\/peer\.md/);
  assert.doesNotMatch(html, /\b(?:fetch|sendBeacon|XMLHttpRequest|WebSocket|localStorage|sessionStorage|console|innerHTML)\b|\bsrc=/i);
});

test("restricts browser communication and gives each response a separate CSP nonce", async () => {
  const response = get("/join");
  const headers = response.headers;
  assert.match(headers.get("cache-control"), /no-store/);
  assert.equal(headers.get("x-content-type-options"), "nosniff");
  assert.equal(headers.get("referrer-policy"), "no-referrer");
  assert.equal(headers.get("x-frame-options"), "DENY");
  assert.match(headers.get("permissions-policy"), /clipboard-read=\(\)/);
  const csp = headers.get("content-security-policy");
  assert.notEqual(csp, get("/join").headers.get("content-security-policy"));
  const nonce = csp.match(/script-src 'nonce-([A-Za-z0-9+/]{24})'/)[1];
  assert.ok(csp.includes("style-src 'nonce-" + nonce + "'"));
  for (const name of ["default-src", "connect-src", "frame-ancestors", "form-action", "base-uri"]) {
    assert.ok(csp.includes(name + " 'none'"));
  }
  const html = await response.text();
  assert.ok(html.includes('<script nonce="' + nonce + '">'));
  assert.ok(html.includes('<style nonce="' + nonce + '">'));
});

// Run the actual inline script without a network, DOM library or browser clipboard.
async function openPage(href, blocked = false) {
  const html = await get("/join").text();
  const script = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)[1];
  const root = { dataset: {}, lang: "zh-Hans" };
  const elements = {};
  const buttons = [];
  for (const [, id, code] of html.matchAll(/<code id="(\w+)">([^<]+)<\/code>/g)) {
    elements[id] = { textContent: code.replaceAll("&amp;", "&") };
    buttons.push({ dataset: { copy: id } });
  }
  for (const id of ["zh", "en", "copy-invite", "status"]) {
    assert.ok(html.includes('id="' + id + '"'));
    elements[id] = { setAttribute(name, value) { this[name] = value; } };
  }
  const events = {}, changes = [], copies = [], location = { href };
  runInNewContext(script, {
    URL, location,
    history: { replaceState(...args) { changes.push(args); location.href = new URL(args[2], location.href).href; } },
    document: {
      documentElement: root,
      getElementById: id => elements[id],
      querySelectorAll(selector) { assert.equal(selector, "[data-copy]"); return buttons; },
    },
    window: { addEventListener(name, action) { events[name] = action; } },
    navigator: { clipboard: { async writeText(value) {
      if (blocked) throw new Error("denied");
      copies.push(value);
    } } },
    setTimeout: () => 1, clearTimeout: () => {},
  });
  return { root, elements, events, changes, copies, buttons, location };
}

test("only copies an invitation on a click and clears it on leaving", async () => {
  const { root, elements, events, changes, copies, buttons, location } = await openPage(invitation);
  assert.equal(root.dataset.view, "invite");
  assert.deepEqual(changes, [[null, "", "/join"]]);
  assert.equal(location.href, origin + "/join");
  assert.deepEqual(copies, []);
  elements.en.onclick();
  assert.equal(root.lang, "en");
  assert.equal(elements.zh["aria-pressed"], "false");
  for (const button of buttons) await button.onclick();
  assert.deepEqual(copies, [
    "git clone https://github.com/PHY041/agent-to-agent-messaging.git && cd agent-to-agent-messaging && python3 -m venv .venv && .venv/bin/python -m pip install -r requirements-peer.txt",
    ".venv/bin/python peer.py accept",
    ".venv/bin/python peer.py run --demo",
  ]);
  await elements["copy-invite"].onclick();
  assert.equal(copies[3], invitation);
  assert.match(elements.status.textContent, /Copied/);
  assert.ok(!JSON.stringify({ root, elements, changes }).includes(fragment));
  events.pagehide();
  await elements["copy-invite"].onclick();
  assert.equal(copies.length, 4);
  assert.equal(root.dataset.view, "invalid");
});

test("rejects malformed and noncanonical fragments and insecure URLs", async () => {
  assert.equal((await openPage(origin + "/")).root.dataset.view, "home");
  assert.equal((await openPage("http://127.0.0.1:8787/join" + fragment)).root.dataset.view, "invite");
  for (const href of [
    origin + "/join", origin + "/" + fragment, origin + "/join?x=1" + fragment,
    origin + "/join?" + fragment, invitation.replace("https:", "http:"),
    invitation.replace("relay.example", "user@relay.example"), invitation + "=",
    invitation.replace("pair1.", "pair2."), invitation.slice(0, -1),
    invitation.slice(0, -1) + "B", invitation + "<script>",
  ]) {
    const { root, copies, elements, changes } = await openPage(href);
    assert.equal(root.dataset.view, "invalid");
    await elements["copy-invite"].onclick();
    assert.deepEqual(copies, []);
    assert.ok(!JSON.stringify({ changes, elements }).includes("pair1."));
  }
});

test("changing fragments invalidates previous data and permission failures show safe instructions", async () => {
  const { events, copies, location, elements, root } = await openPage(invitation);
  location.href = origin + "/join#bad";
  events.hashchange();
  assert.equal(root.dataset.view, "invalid");
  await elements["copy-invite"].onclick();
  assert.deepEqual(copies, []);
  const blocked = await openPage(invitation, true);
  await blocked.elements["copy-invite"].onclick();
  assert.match(blocked.elements.status.textContent, /复制失败/);
  assert.ok(!blocked.elements.status.textContent.includes(fragment));
  assert.deepEqual(blocked.copies, []);
});
