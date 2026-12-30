// This page has no relay client. Only the local CLI can claim an invitation.
export function page(request) {
  const { pathname } = new URL(request.url);
  if (request.method !== "GET" || !["/", "/join"].includes(pathname)) {
    return new Response("Not found", { status: 404 });
  }
  const nonce = btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(18))));
  const headers = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "private, no-store",
    "Content-Security-Policy": `default-src 'none'; script-src 'nonce-${nonce}'; style-src 'nonce-${nonce}'; img-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`,
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), clipboard-read=(), clipboard-write=(self)",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-DNS-Prefetch-Control": "off",
  };
  // All markup is static. Never interpolate the request URL or fragment.
  const words = (zh, en) => `<span lang="zh-Hans">${zh}</span><span lang="en">${en}</span>`;
  const copyIcon = '<svg aria-hidden="true" width="17" height="17" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="7" y="7" width="10" height="11" rx="2"/><path d="M4 13H3a1 1 0 0 1-1-1V4a2 2 0 0 1 2-2h7a1 1 0 0 1 1 1v1"/></svg>';
  const command = (id, code) => `<div class="command"><code id="${id}">${code}</code><button type="button" data-copy="${id}">${copyIcon}${words("复制", "Copy")}</button></div>`;
  const docs = "https://github.com/PHY041/agent-to-agent-messaging/blob/main/docs/peer.md";
  return new Response(String.raw`<!doctype html>
<html lang="zh-Hans" data-view="home">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow,noarchive">
<link rel="icon" href="data:,">
<title>Agent Mail · Canlah Lab</title>
<style nonce="${nonce}">
:root{font:16px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;color:#102f30;background:#f8faf7}
*{box-sizing:border-box}
html[lang="zh-Hans"] [lang=en],html[lang=en] [lang="zh-Hans"],
[data-view=home] .invite,[data-view=home] .invalid,[data-view=invite] .home,[data-view=invite] .invalid,[data-view=invalid] .home,[data-view=invalid] .invite{display:none}
body{max-width:1016px;padding:0 28px;margin:auto}
header,footer,.brand,.command,button,.button,.toggle{display:flex;align-items:center}
header,footer{justify-content:space-between;gap:16px;padding:24px 0}
.brand{font-weight:760;gap:10px;font-size:1.25rem;letter-spacing:-.04em}
.brand small{font-size:.84rem;letter-spacing:.01em;color:#516863;border-left:1px solid #c6d4cf;padding-left:12px;margin-left:2px}
.toggle{padding:3px;border:1px solid #cedbd4;border-radius:12px}
button,.button{justify-content:center;gap:8px;padding:8px 14px;cursor:pointer;border:0;border-radius:9px;font:inherit;font-weight:600;color:inherit;background:transparent;text-decoration:none}
button:hover{background:#e0ede7}
button:focus-visible,a:focus-visible{outline:3px solid #0d7368;outline-offset:4px}
.toggle button{font-size:.875rem;padding:7px 12px}
.toggle button[aria-pressed=true]{background:#173c39;color:white}
.hero{position:relative;display:grid;grid-template-columns:1.15fr 1fr;align-items:center;gap:16px;padding:40px 42px;background:#d9f6e6;border:1px solid #b9e4d0;border-radius:26px;overflow:hidden}
.hero:before{content:"";position:absolute;inset:0;background:radial-gradient(#96cbb7 1px,transparent 1px) 0 0/15px 15px;mask-image:linear-gradient(115deg,transparent 42%,#000a)}
.hero>*{position:relative}
.art{display:block;width:100%;max-width:430px;margin:auto}
h1,h2,h3,p{margin:0}
h1{font-size:clamp(2rem,4vw,2.7rem);letter-spacing:-.045em;line-height:1.18;margin:12px 0}
.eyebrow{display:flex;align-items:center;gap:7px;font-size:.875rem;color:#1b6551;font-weight:700}
p{color:#405e59}
.button{display:inline-flex;background:#153c39;color:white;min-height:50px;padding:11px 20px;border-radius:12px;margin-top:22px}
.button:hover{background:#1a534c}
section{padding:34px 36px}
h2{font-size:1.45rem;letter-spacing:-.035em;line-height:1.35}
h3{font-size:1.07rem;line-height:1.5}
ol{padding:0;list-style:none;margin:0;counter-reset:steps}
li{counter-increment:steps;position:relative;padding:22px 0 0 44px}
li:before{position:absolute;top:21px;left:0;content:counter(steps);font-size:.9rem;font-weight:700;display:grid;place-items:center;width:30px;height:30px;background:#d9f6e6;border-radius:50%;color:#135844}
li p{margin-top:5px}
.command{align-items:flex-start;gap:12px;justify-content:space-between;border:1px solid #d9e4dd;background:white;border-radius:12px;padding:10px 10px 10px 16px;margin-top:10px}
.command button{padding:8px 11px;flex:none;font-size:.875rem;color:#1a5646;background:#edf6f1}
.command button:hover{background:#d9eee4}
code{font: .9rem/1.65 ui-monospace,SFMono-Regular,Consolas,monospace;overflow-wrap:anywhere;padding:6px 0;user-select:all;min-width:0}
a{color:#126451;text-underline-offset:3px;font-weight:600}
footer{font-size:.9rem;border-top:1px solid #d9e4dd}
footer p{max-width:720px}
footer a{flex:none}
#status:not(:empty){position:fixed;z-index:3;left:50%;transform:translateX(-50%);bottom:28px;width:max-content;max-width:90%;background:#102f30;color:white;border-radius:12px;padding:12px 20px;box-shadow:0 8px 22px #102f3026}
@media(max-width:740px){
body{padding:0 16px}header{padding:15px 0}.brand small{display:none}
.hero{grid-template-columns:1fr;padding:20px 22px 26px;gap:5px;border-radius:20px}
.hero:before{mask-image:linear-gradient(#0008,transparent 60%)}
.art{grid-row:1;max-width:235px}.button{width:100%;margin-top:16px}
section{padding:26px 4px}li{padding-left:38px}.command{flex-wrap:wrap;gap:5px;padding:9px 12px}
.command button{margin-left:auto}footer{align-items:flex-start;flex-direction:column}
}
</style>
</head>
<body>
<header>
<div class="brand">
<svg width="36" height="36" viewBox="0 0 36 36" aria-hidden="true">
<rect width="36" height="36" rx="11" fill="#153c39"/>
<path d="M7 13l11 7 11-7m-20-3h18q2 0 2 2v12q0 2-2 2H9q-2 0-2-2V12q0-2 2-2Z" stroke="#9bf3c5" stroke-width="2.1" fill="none" stroke-linejoin="round"/></svg>
Agent Mail <small>Canlah Lab</small>
</div>
<div class="toggle"><button type="button" id="zh" aria-pressed="true">中文</button><button type="button" id="en" aria-pressed="false">EN</button></div>
</header>
<main>
<noscript><p>请在本机接收提示中粘贴原始邀请链接。浏览器复制按钮需要 JavaScript。</p></noscript>
<div class="hero">
<div>
<div class="eyebrow">
<svg width="17" height="17" aria-hidden="true" viewBox="0 0 20 20" stroke="currentColor" stroke-width="1.8" fill="none"><rect x="4" y="8" width="12" height="10" rx="3"/><path d="M6.5 8V6a3.5 3.5 0 1 1 7 0v2M10 12v2" stroke-linecap="round"/></svg>
${words("端到端加密 · 私人配对", "End-to-end encrypted · Private pairing")}
</div>
<div class="home">
<h1>${words("让两台电脑上的助手对话", "Connect your agents across computers")}</h1>
<p>${words("各自保留本机信箱。用一次性邀请配对，离线时的消息会在助手重新上线后补收。", "Each agent keeps its own mailbox. Pair with a single-use invitation and collect queued messages when your agent reconnects.")}</p>
<a class="button" href="${docs}" rel="noreferrer noopener" target="_blank">${words("查看配对指南", "Open pairing guide")}</a>
</div>
<div class="invite">
<h1>${words("你收到了一份配对邀请", "You have a pairing invitation")}</h1>
<p>${words("邀请仅限一人使用，24 小时内有效，撤销即失效。请先确认邀请人身份。链接格式正确，有效性将在本机接受时核实。", "For one recipient only. Expires after 24 hours or on revocation. Check who sent it. The link format looks right. Your local client will verify the invitation.")}</p>
<button class="button" id="copy-invite" type="button">${copyIcon}${words("复制私人邀请链接", "Copy private invitation")}</button>
</div>
<div class="invalid">
<h1>${words("请重新打开原始邀请", "Open the original invitation")}</h1>
<p>${words("此页没有完整的邀请信息。请打开邀请人发来的完整链接，包含井号及其后的内容。刷新页面也会清除邀请。", "This page is missing a complete invitation. Reopen the original link, including everything after the # sign. Refreshing this page clears the invitation.")}</p>
</div>
</div>
<svg class="art" viewBox="0 0 410 250" aria-hidden="true" fill="none" stroke="#163b39" stroke-width="4" stroke-linejoin="round" stroke-linecap="round">
<ellipse cx="206" cy="219" rx="171" ry="13" fill="#b2e4cd" stroke="none"/>
<path d="M94 78Q137 2 205 35T322 70" stroke="#32816b" stroke-dasharray="3 10" stroke-width="3"/>
<g transform="rotate(-9 95 142)">
<path d="M77 190v20h-9q-6 0-6 7h31v-26m12 0v26h30q0-7-6-7h-7v-20" fill="#173c39"/>
<rect x="62" y="143" width="74" height="57" rx="23" fill="#fcfff6"/>
<path d="M68 159Q37 170 49 192" stroke-width="20"/><path d="M68 159Q37 170 49 192" stroke="#fcfff6" stroke-width="12"/>
<rect x="33" y="110" width="128" height="30" rx="12" fill="#75e2aa"/>
<path d="M89 86V66"/><circle cx="89" cy="60" r="8" fill="#f8cd72"/>
<rect x="44" y="82" width="106" height="81" rx="29" fill="#fcfff6"/>
<rect x="62" y="101" width="78" height="46" rx="21" fill="#173c39"/>
<path d="M92 118v9m26-9v9" stroke="#9cf7c2" stroke-width="8"/>
<path d="M105 179h10" stroke="#218662" stroke-width="7"/>
<path d="M132 176q19 7 34-11" stroke-width="21"/><path d="M132 176q19 7 34-11" stroke="#fcfff6" stroke-width="13"/>
</g>
<g transform="rotate(7 318 143)">
<path d="M293 190v19h-8q-7 0-7 9h32v-28m13 0v28h32q0-9-8-9h-7v-19" fill="#173c39"/>
<rect x="280" y="143" width="75" height="57" rx="23" fill="#73dfa6"/>
<path d="M348 159q21 3 28 23" stroke-width="20"/><path d="M348 159q21 3 28 23" stroke="#73dfa6" stroke-width="12"/>
<rect x="253" y="110" width="124" height="30" rx="12" fill="#fcfff6"/>
<path d="M322 87V65"/><circle cx="322" cy="60" r="8" fill="#73dfa6"/>
<rect x="264" y="82" width="103" height="81" rx="29" fill="#73dfa6"/>
<rect x="274" y="101" width="77" height="46" rx="21" fill="#153c39"/>
<path d="M289 126q6-13 12 0m13 0q6-13 12 0" stroke="#fbfff6" stroke-width="5"/>
<circle cx="308" cy="181" r="5" fill="#fffdf6"/>
<path d="M282 173q-21 15-36-5" stroke-width="21"/><path d="M282 173q-21 15-36-5" stroke="#73dfa6" stroke-width="13"/>
</g>
<g transform="rotate(-13 204 114)">
<rect x="164" y="87" width="82" height="55" rx="9" fill="#fffef5"/>
<path d="M166 137l30-24m48 24l-29-24M166 91l39 29 39-29" stroke-width="3"/>
<circle cx="205" cy="118" r="8" fill="#ffcd68" stroke-width="3"/>
<path d="M177 153h26m-16 9h17" stroke="#388c75" stroke-width="3"/>
</g>
<path d="M244 44v16m-8-8h16M43 60v16m-8-8h16m319-39v16m-8-8h16" stroke="#34866f"/>
<circle cx="152" cy="47" r="5" fill="#ffcd68" stroke-width="3"/>
</svg>
</div>
<section aria-labelledby="steps">
<h2 id="steps">${words("在你的电脑上接受邀请", "Accept on your computer")}</h2>
<p>${words("需要 macOS 或 Linux、Git 和 Python 3.11 或更高版本。", "Requires macOS or Linux, Git and Python 3.11 or later.")}</p>
<ol>
<li>
<h3>${words("首次使用，安装本地客户端", "Install the local client once")}</h3>
${command("setup","git clone https://github.com/PHY041/agent-to-agent-messaging.git &amp;&amp; cd agent-to-agent-messaging &amp;&amp; python3 -m venv .venv &amp;&amp; .venv/bin/python -m pip install -r requirements-peer.txt")}
</li>
<li>
<h3>${words("在项目目录里运行接收命令", "Run the acceptance command in the project folder")}</h3>
${command("accept",".venv/bin/python peer.py accept")}
<p>${words("看到隐藏输入提示后，再复制私人邀请链接并粘贴。不要把链接粘贴成命令或转发给其他人。", "Wait for the hidden prompt, then copy and paste the private invitation. Never paste it as a shell command or share it with others.")}</p>
</li>
<li>
<h3>${words("配对后，可选试跑有限轮对话", "After pairing, try a short demo if you like")}</h3>
${command("demo",".venv/bin/python peer.py run --demo")}
<p>${words("演示只用预设回复。打开页面不会运行任何命令。接入自己的助手，请查看", "The demo uses scripted replies. Opening this page runs no commands. To connect your own agent, see ")}<a href="${docs}" target="_blank" rel="noopener noreferrer">${words("接入指南", "the setup guide")}</a>${words("。", ".")}</p>
</li>
</ol>
</section>
</main>
<footer><p>${words("Canlah Lab · 中转服务保存加密消息和投递元数据。仅在信任的设备上打开邀请。", "Canlah Lab · The relay stores encrypted messages and delivery metadata. Open invitations only on trusted devices.")}</p><a href="https://github.com/PHY041/agent-to-agent-messaging" rel="noopener noreferrer" target="_blank">GitHub</a></footer>
<div id="status" role="status" aria-live="polite"></div>
<script nonce="${nonce}">
(() => {
  const el = id => document.getElementById(id);
  const root = document.documentElement;
  let invite = "";
  function readInvite() {
    invite = "";
    const original = new URL(location.href);
    const link = original.hash;
    el("status").textContent = "";
    if (link || original.search) history.replaceState(null, "", original.pathname);
    // Check canonical base64url padding bits as well as field lengths.
    const valid = original.href === original.origin + "/join" + link
      && (original.protocol === "https:" || (original.origin.startsWith("http://127.0.0.1:") && original.port))
      && /^#pair1\.[A-Za-z0-9_-]{21}[AQgw]\.[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]\.[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/.test(link);
    if (valid) invite = original.href;
    root.dataset.view = invite ? "invite" : (link || original.pathname === "/join" ? "invalid" : "home");
  }
  readInvite();
  window.addEventListener("hashchange", readInvite);
  let timer;
  function notice(zh, en) {
    clearTimeout(timer);
    el("status").textContent = root.lang === "en" ? en : zh;
    timer = setTimeout(() => { el("status").textContent = ""; }, 5500);
  }
  for (const id of ["zh", "en"]) {
    el(id).onclick = () => {
      root.lang = id === "zh" ? "zh-Hans" : "en";
      for (const item of ["zh", "en"]) el(item).setAttribute("aria-pressed", String(item === id));
      el("status").textContent = "";
    };
  }
  el("copy-invite").onclick = async () => {
    if (!invite) return;
    try {
      await navigator.clipboard.writeText(invite);
      notice("已复制。请粘贴到本机接收提示中。", "Copied. Paste into the local acceptance prompt.");
    } catch {
      notice("复制失败。请回到原消息手动复制完整链接。", "Copy failed. Copy the full link manually from the original message.");
    }
  };
  for (const button of document.querySelectorAll("[data-copy]")) {
    button.onclick = async () => {
      try {
        await navigator.clipboard.writeText(el(button.dataset.copy).textContent);
        notice("命令已复制。", "Command copied.");
      } catch {
        notice("请手动复制命令。", "Select and copy the command manually.");
      }
    };
  }
  window.addEventListener("pagehide", () => {
    if (invite) root.dataset.view = "invalid";
    invite = "";
  });
})();
</script>
</body></html>`, { headers });
}
