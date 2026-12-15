// SPDX-License-Identifier: BSD-3-Clause
// Pop-out stream-delay harness (manual end-to-end; needs a running Selkies server and Playwright; not part of ./run_tests.sh).
//
//   node tests/selkies-popout/harness.js --sock /path/selkies.sock [--pw testpw] [--user edy] [--out DIR]
//
// It serves selkies-web/ the way Cockpit does (the package CSP from selkies-web/manifest.json, CORP same-origin), loads it in a sandboxed
// frame (harness.html plays selkies-ui.js showFrame) and bridges the frame's one WebSocket to the REAL server over its unix socket, so
// what the client sends and what the server answers are observed unmodified. Each scenario runs twice: "before" (no pop-out flag in the
// boot message = the in-page behaviour, identical to 1.22.1) and "after" (popout=1). It prints a JSON report.
//   env: PW_MODULE (playwright path)
"use strict";
const http = require("http"), net = require("net"), crypto = require("crypto"), fs = require("fs"), path = require("path");
const { chromium } = require(process.env.PW_MODULE || "playwright");
const ROOT = path.join(__dirname, "..", "..");
const arg = (n, d) => { const i = process.argv.indexOf("--" + n); return i > 0 ? process.argv[i + 1] : d; };
const SOCK = arg("sock"), PW = arg("pw", "testpw"), USER = arg("user", "edy"), OUT = arg("out", null);
if (!SOCK) { console.error("usage: harness.js --sock /path/selkies.sock"); process.exit(2); }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const CSP = JSON.parse(fs.readFileSync(path.join(ROOT, "selkies-web", "manifest.json"), "utf8"))["content-security-policy"];
const TYPES = { ".js": "text/javascript", ".html": "text/html", ".css": "text/css", ".json": "application/json" };

function serve() {
    const srv = http.createServer((req, res) => {
        const u = new URL(req.url, "http://x"), p = u.pathname, pre = "/cockpit/@localhost/guac-rdp-selkies/";
        let file = null, hdr = { "Cache-Control": "no-store" };
        if (p === "/") file = path.join(__dirname, "harness.html");
        else if (p === "/selkies-client.js") file = path.join(ROOT, "selkies-client.js");
        else if (p.startsWith(pre)) {
            const rel = path.normalize(p.slice(pre.length)).replace(/^(\.\.[/\\])+/, "");
            file = path.join(ROOT, "selkies-web", rel === "." ? "index.html" : rel);
            hdr["Content-Security-Policy"] = CSP; hdr["Cross-Origin-Resource-Policy"] = "same-origin"; hdr["X-Frame-Options"] = "sameorigin";
        }
        if (!file || !fs.existsSync(file) || !fs.statSync(file).isFile()) { res.writeHead(404); res.end("no"); return; }
        hdr["Content-Type"] = TYPES[path.extname(file)] || "application/octet-stream";
        res.writeHead(200, hdr); fs.createReadStream(file).pipe(res);
    });
    return new Promise((r) => srv.listen(0, "127.0.0.1", () => r(srv)));
}

// ---- a minimal WebSocket client over the server's unix socket ---------------------------------------------------------
function wsConnect(sock, onFrame, onClose) {
    const s = net.connect(sock), key = crypto.randomBytes(16).toString("base64");
    s.write(`GET /api/websockets HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: ${key}\r\nSec-WebSocket-Version: 13\r\n`
        + `Authorization: Basic ${Buffer.from(USER + ":" + PW).toString("base64")}\r\n\r\n`);
    let buf = Buffer.alloc(0), up = false, frag = null;
    function send(op, payload) {
        const mask = crypto.randomBytes(4), n = payload.length;
        const head = n < 126 ? Buffer.from([0x80 | op, 0x80 | n]) : n < 65536 ? Buffer.from([0x80 | op, 0x80 | 126, n >> 8, n & 255])
            : (() => { const h = Buffer.alloc(10); h[0] = 0x80 | op; h[1] = 0x80 | 127; h.writeBigUInt64BE(BigInt(n), 2); return h; })();
        const body = Buffer.from(payload); for (let i = 0; i < n; i++) body[i] ^= mask[i & 3];
        s.write(Buffer.concat([head, mask, body]));
    }
    function pump() {
        for (;;) {
            if (buf.length < 2) return;
            const fin = buf[0] & 128, op = buf[0] & 15; let len = buf[1] & 127, o = 2;
            if (len === 126) { if (buf.length < 4) return; len = buf.readUInt16BE(2); o = 4; }
            else if (len === 127) { if (buf.length < 10) return; len = Number(buf.readBigUInt64BE(2)); o = 10; }
            if (buf.length < o + len) return;
            const p = buf.subarray(o, o + len); buf = buf.subarray(o + len);
            if (op === 9) { send(10, p); continue; }
            if (op === 8) { s.end(); continue; }
            if (op === 0 || op === 1 || op === 2) {
                if (op !== 0) frag = { op, parts: [] };
                frag.parts.push(p);
                if (fin) { const all = Buffer.concat(frag.parts); onFrame(frag.op, all); frag = null; }
            }
        }
    }
    s.on("data", (d) => {
        buf = Buffer.concat([buf, d]);
        if (!up) { const i = buf.indexOf("\r\n\r\n"); if (i < 0) return; up = true; buf = buf.subarray(i + 4); }
        pump();
    });
    s.on("close", () => onClose()); s.on("error", () => onClose());
    return { sendText: (t) => send(1, Buffer.from(t)), sendBin: (b) => send(2, b), close: () => { try { s.destroy(); } catch (e) { /* gone */ } } };
}

// recorded in EVERY frame (the sandboxed one too) before its scripts run: the workers the client creates and what they do
const WORKER_HOOK = () => {
    if (window.parent === window) return;
    const Native = window.Worker; window.__workers = [];
    window.Worker = function (url, opts) {
        const w = new Native(url, opts), rec = { type: (opts && opts.type) || "classic", scheme: String(url).split(":")[0], messages: 0, errors: 0 };
        w.addEventListener("message", () => { rec.messages++; }); w.addEventListener("error", () => { rec.errors++; });
        window.__workers.push(rec); return w;
    };
};
async function run(srv, browser, label, query, scenario) {
    const port = srv.address().port, log = [], cons = [];
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, permissions: /clip=/.test(query) && !/perm=0/.test(query) ? ["clipboard-read", "clipboard-write"] : [] });
    await ctx.addInitScript(WORKER_HOOK);
    const page = await ctx.newPage();
    const T0 = Date.now(), conns = {};
    page.on("console", (m) => cons.push({ t: Date.now() - T0, text: m.text() }));
    page.on("pageerror", (e) => cons.push({ t: Date.now() - T0, text: "PAGEERROR " + e.message }));
    await page.exposeFunction("__hx", async (op, id, payload) => {
        if (op === "open") {
            // the server speaks first (MODE, settings): hold its frames until the frame's socket has been told it is open
            let ready = false; const held = [];
            const deliver = (kind, x) => page.evaluate(([i, k, d]) => window.__msg(i, k, d), [id, kind, x]).catch(() => {});
            conns[id] = wsConnect(SOCK, (fop, data) => {
                const kind = fop === 1 ? 1 : 2, x = fop === 1 ? data.toString() : data.toString("base64");
                if (fop === 1) log.push({ dir: "s2c", t: Date.now() - T0, text: x });
                if (ready) deliver(kind, x); else held.push([kind, x]);
            }, () => page.evaluate(([i]) => window.__closed(i, 1006, "gone"), [id]).catch(() => {}));
            await page.evaluate(([i]) => window.__opened(i), [id]).catch(() => {});
            ready = true; for (const [k, x] of held) await deliver(k, x);
        } else if (op === "send") {
            const k = payload.indexOf(":"), type = Number(payload.slice(0, k)), data = Buffer.from(payload.slice(k + 1), "base64");
            if (type === 1) { const t = data.toString(); log.push({ dir: "c2s", t: Date.now() - T0, text: t }); conns[id] && conns[id].sendText(t); }
            else conns[id] && conns[id].sendBin(data);
        } else if (op === "close" && conns[id]) conns[id].close();
    });
    await page.goto(`http://127.0.0.1:${port}/?${query}`);
    const frame = () => page.frames().find((f) => f !== page.mainFrame());
    await sleep(6000);
    const out = await scenario({ page, frame, log, cons, T0, sleep });
    for (const k of Object.keys(conns)) conns[k].close();
    await ctx.close();
    const c2s = (re) => log.filter((e) => e.dir === "c2s" && re.test(e.text)), s2c = (re) => log.filter((e) => e.dir === "s2c" && re.test(e.text));
    return Object.assign({ label, query }, out, {
        settings_updates: c2s(/^SETTINGS,/).length, settings_payloads: c2s(/^SETTINGS,/).map((e) => e.text.slice(0, 160)),
        pipeline_resetting: s2c(/PIPELINE_RESETTING/).length, stop_video: c2s(/^STOP_VIDEO/).length, start_video: c2s(/^START_VIDEO/).length,
        sanitized_log: cons.filter((c) => /sanitized by server rules/.test(c.text)).length,
        console_issues: cons.filter((c) => /Violation|Refused|Error detecting|Could not acquire|postMessage|Failed to|Executing inline|Content Security/i.test(c.text)).map((c) => c.text.slice(0, 200)),
        all_console: OUT ? cons : undefined, frames: OUT ? log.map((e) => e.dir + " " + e.t + " " + e.text.slice(0, 100)) : undefined
    });
}

const hideShow = (hiddenMs) => async (ctx) => {
    const f = ctx.frame();
    const set = (h) => f.evaluate((hide) => {
        if (!window.__vis) {
            window.__vis = false;
            Object.defineProperty(document, "hidden", { configurable: true, get: () => window.__vis });
            Object.defineProperty(document, "visibilityState", { configurable: true, get: () => (window.__vis ? "hidden" : "visible") });
        }
        window.__vis = hide; document.dispatchEvent(new Event("visibilitychange"));
    }, h);
    const base = { stop: ctx.log.filter((e) => e.dir === "c2s" && /^STOP_VIDEO/.test(e.text)).length };
    const r0 = ctx.log.filter((e) => /PIPELINE_RESETTING/.test(e.text)).length, n0 = ctx.log.length;
    await set(true); await ctx.sleep(hiddenMs); await set(false); await ctx.sleep(4000);
    const after = ctx.log.slice(n0);
    return { hide_show: { hidden_ms: hiddenMs, stop: after.filter((e) => e.dir === "c2s" && /^STOP_VIDEO/.test(e.text)).length, start: after.filter((e) => e.dir === "c2s" && /^START_VIDEO/.test(e.text)).length,
                          resets: after.filter((e) => /PIPELINE_RESETTING/.test(e.text)).length, base_resets: r0, base_stop: base.stop } };
};

const probes = async (ctx) => {
    const f = ctx.frame();
    const r = await f.evaluate(async () => {
        const pp = document.permissionsPolicy || document.featurePolicy, o = {};
        o.wake_allowed = pp && pp.allowsFeature ? pp.allowsFeature("screen-wake-lock") : null;
        o.focus_allowed = pp && pp.allowsFeature ? pp.allowsFeature("focus-without-user-activation") : null;
        try { const x = await fetch(location.pathname.replace(/[^/]*$/, "") + "api/status"); o.status = x.status + " " + JSON.stringify(await x.json()); } catch (e) { o.status = "ERR " + e.message; }
        o.mode = window.__SELKIES_STREAMING_MODE__; o.dual = window.__SELKIES_DUAL_MODE__;
        return o;
    });
    return { probes: r };
};

// a server -> client clipboard message makes the client start its clipboard Web Worker (lazily, on first use)
const clipboard = async (ctx) => {
    const f = ctx.frame();
    await ctx.page.evaluate(() => window.__msg(1, 1, "clipboard," + btoa("hello from the host")));
    await ctx.sleep(2500);
    const workers = await f.evaluate(() => window.__workers);
    return { clipboard: { workers, initialized: ctx.cons.filter((c) => /Clipboard Web Worker initialized/.test(c.text)).length,
                          refused: ctx.cons.filter((c) => /cross-origin redirects|Content-Security-Policy refuses workers|refused the clipboard worker/.test(c.text)).map((c) => c.text.slice(0, 160)),
                          clipboard_logs: ctx.cons.filter((c) => /lipboard/.test(c.text)).map((c) => c.text.slice(0, 160)) } };
};

// ---- text clipboard round trip (remote <-> local), selkies/0016 -------------------------------------------------------
// X-side helper: tests/selkies-popout/xclip_gtk.py on the session's own display (GDK_BACKEND=x11, DISPLAY = --display, XAUTHORITY from the env).
const { spawnSync, spawn } = require("child_process");
const xenv = () => Object.assign({}, process.env, { GDK_BACKEND: "x11", DISPLAY: arg("display", process.env.SELKIES_DISPLAY || ":5") });
const xset = (text, ms) => {
    const p = spawn("python3", [path.join(__dirname, "xclip_gtk.py"), "set", "-", String(ms || 4000)], { env: xenv(), stdio: ["pipe", "ignore", "ignore"] });
    p.stdin.end(text); return p;
};
const xget = () => spawnSync("python3", [path.join(__dirname, "xclip_gtk.py"), "get"], { env: xenv(), timeout: 8000, maxBuffer: 16 << 20 }).stdout.toString();
const setLocal = async (ctx, t) => { await ctx.page.evaluate((x) => navigator.clipboard.writeText(x), t); await ctx.sleep(500); };   // 500 ms: past the paste gate's "fresh" window
const readLocal = (top) => top.evaluate(() => navigator.clipboard.readText().catch((e) => "ERR " + e.name));
const sent = (ctx, re, from) => ctx.log.slice(from || 0).filter((e) => e.dir === "c2s" && re.test(e.text));
// the server's text clipboard messages are set on the X side by a throwaway owner process; the page then gets them via the real socket
async function remoteToLocal(ctx, text) {
    const p = xset(text, 3500); await ctx.sleep(1800); p.kill();
    return readLocal(ctx.page);
}
async function focusStream(ctx) { await ctx.page.mouse.click(600, 400); await ctx.sleep(400); }
const keyOrder = (ctx, from, key) => {       // index of the first `cw,`/`cws,` and of the first key event for `key` (a keysym) after `from`
    const l = ctx.log.slice(from).filter((e) => e.dir === "c2s");
    const w = l.findIndex((e) => /^cw[s,]/.test(e.text)), k = l.findIndex((e) => new RegExp("^kd," + key + "$").test(e.text));
    return { cw_index: w, key_index: k, cw_before_key: w >= 0 && k >= 0 && w < k, cw_to_key_ms: w >= 0 && k >= 0 ? l[k].t - l[w].t : null };
};
const SECRET_A = "round-trip A \u00e9\u4e2d\ud83d\ude00 ", SECRET_B = "local B \u00fc\u00df ";
const NOCLIP = "fullscreen; autoplay; screen-wake-lock";      // the iframe allow= without clipboard-read/-write: the frame itself can never touch the clipboard
const clipRoundtrip = async (ctx) => {
    const top = ctx.page, out = {};
    await top.bringToFront(); await focusStream(ctx);
    // remote -> local
    const a = SECRET_A + Date.now();
    out.remote_to_local = { ok: (await remoteToLocal(ctx, a)) === a };
    // local -> remote by Ctrl+V
    await focusStream(ctx);
    const b = SECRET_B + Date.now();
    await setLocal(ctx, b);
    let n0 = ctx.log.length; const t0 = Date.now();
    await top.keyboard.press("Control+V"); await ctx.sleep(1200);
    out.ctrl_v = Object.assign({ remote_has_it: xget() === b, cw_sent: sent(ctx, /^cw,/, n0).length, key_events: sent(ctx, /^k[du],/, n0).map((e) => e.text) }, keyOrder(ctx, n0, "(86|118)"));
    // the same text again: nothing is sent twice, the keystroke still goes through
    n0 = ctx.log.length; await top.keyboard.press("Control+V"); await ctx.sleep(800);
    out.ctrl_v_again = { cw_sent: sent(ctx, /^cw[s,]/, n0).length, key_events: sent(ctx, /^kd,/, n0).length };
    // Shift+Insert
    const c = "shift-insert C " + Date.now();
    await setLocal(ctx, c);
    n0 = ctx.log.length; await top.keyboard.press("Shift+Insert"); await ctx.sleep(1000);
    out.shift_insert = Object.assign({ remote_has_it: xget() === c }, keyOrder(ctx, n0, 65379));
    // a text over the chunk size, both ways (600 KB of 2-byte characters + ASCII)
    const big = ("\u00e9abcdefg".repeat(60000)).slice(0, 600000) + Date.now();
    await setLocal(ctx, big);
    n0 = ctx.log.length; await top.keyboard.press("Control+V"); await ctx.sleep(2500);
    out.big_local_to_remote = { ok: xget() === big, chunked: sent(ctx, /^cws,/, n0).length === 1 && sent(ctx, /^cwe,/, n0).length === 1 };
    const big2 = "R".repeat(500000) + "\u4e2d" + Date.now();
    out.big_remote_to_local = { ok: (await remoteToLocal(ctx, big2)) === big2 };
    // over the cap (1 MiB): not forwarded either way
    const huge = "H".repeat(1100000);
    await setLocal(ctx, "before-huge");
    const keep = await remoteToLocal(ctx, huge);
    out.huge_remote_to_local_dropped = keep === "before-huge";
    await setLocal(ctx, huge);
    n0 = ctx.log.length; await top.keyboard.press("Control+V"); await ctx.sleep(1000);
    out.huge_local_to_remote_dropped = sent(ctx, /^cw[sd,]/, n0).length === 0;
    // never in a log line
    const secrets = [SECRET_A, SECRET_B, "shift-insert C", "RRRRRRRR"];
    out.console_leaks = ctx.cons.filter((x) => secrets.some((s) => x.text.indexOf(s) >= 0)).length;
    out.console_clip = ctx.cons.filter((x) => /lipboard|aste/.test(x.text)).map((x) => x.text.slice(0, 160));
    out.states = await top.evaluate(() => window.__clipStates);
    out.s2c_clip = ctx.log.filter((e) => e.dir === "s2c" && /^clipboard/.test(e.text)).reduce((m, e) => { const k = e.text.split(",")[0]; m[k] = (m[k] || 0) + 1; return m; }, {});
    return { clip_roundtrip: out };
};
const clipOff = async (ctx) => {          // clip=0: the Clipboard setting is off; nothing moves; then switched on live
    const top = ctx.page, out = {};
    await top.bringToFront();
    await setLocal(ctx, "untouched-local");
    const a = "off-remote " + Date.now();
    out.remote_to_local_blocked = (await remoteToLocal(ctx, a)) === "untouched-local";
    await focusStream(ctx);
    await setLocal(ctx, "off-local " + Date.now());
    const n0 = ctx.log.length; await top.keyboard.press("Control+V"); await ctx.sleep(800);
    out.local_to_remote_blocked = sent(ctx, /^cw[sd,]/, n0).length === 0 && sent(ctx, /^kd,(86|118)$/, n0).length === 1;
    out.states_off = await top.evaluate(() => window.__clipStates.slice());
    await top.evaluate(() => window.__setClip(true)); await ctx.sleep(300);
    const b = "now-on " + Date.now();
    out.after_switch_on = (await remoteToLocal(ctx, b)) === b;
    out.states_on = await top.evaluate(() => window.__clipStates.slice());
    return { clip_off: out };
};
const clipDenied = async (ctx) => {       // the browser refuses clipboard-read: the page says so; the keystroke still goes through
    const top = ctx.page, out = {};
    await top.bringToFront(); await focusStream(ctx);
    const n0 = ctx.log.length; const t0 = Date.now();
    await top.keyboard.press("Control+V"); await ctx.sleep(1500);
    out.states = await top.evaluate(() => window.__clipStates.slice());
    out.cw_sent = sent(ctx, /^cw[sd,]/, n0).length;
    out.key_delivered = sent(ctx, /^kd,(86|118)$/, n0).length === 1;
    return { clip_denied: out };
};
const clipPending = async (ctx) => {      // a write while the page is not focused waits for focus
    const top = ctx.page, out = {};
    await top.bringToFront();
    await top.evaluate(() => navigator.clipboard.writeText("old-local"));
    await top.evaluate(() => { window.__realHasFocus = document.hasFocus.bind(document); document.hasFocus = () => false; });
    const a = "pending " + Date.now();
    out.while_unfocused = await remoteToLocal(ctx, a);
    await top.evaluate(() => { document.hasFocus = window.__realHasFocus; window.dispatchEvent(new Event("focus")); });
    await ctx.sleep(500);
    out.after_focus_ok = (await readLocal(top)) === a;
    return { clip_pending: out };
};

(async () => {
    const srv = await serve();
    const browser = await chromium.launch({ args: ["--autoplay-policy=no-user-gesture-required"] });
    const report = [];
    const wide = "clipboard-read; clipboard-write; fullscreen; autoplay; screen-wake-lock; focus-without-user-activation";
    const only = arg("only", "");
    const jobs = [
        ["connect", "before", "popout=0", async () => ({})],
        ["connect", "after", "popout=1&hp=10&allow=" + encodeURIComponent(wide), async () => ({})],
        ["quick-hide-show", "before", "popout=0", hideShow(1500)],
        ["quick-hide-show", "after", "popout=1&hp=10&allow=" + encodeURIComponent(wide), hideShow(1500)],
        ["long-hide-show", "after", "popout=1&hp=3&allow=" + encodeURIComponent(wide), hideShow(5000)],
        ["clipboard", "before", "popout=0", clipboard],
        ["clipboard", "after", "popout=1&hp=10", clipboard],
        ["clip-roundtrip", "after", "popout=1&hp=10&clip=1&allow=" + encodeURIComponent(NOCLIP), clipRoundtrip],
        ["clip-off", "after", "popout=1&hp=10&clip=0&allow=" + encodeURIComponent(NOCLIP), clipOff],
        ["clip-denied", "after", "popout=1&hp=10&clip=1&perm=0&allow=" + encodeURIComponent(NOCLIP), clipDenied],
        ["clip-pending", "after", "popout=1&hp=10&clip=1&allow=" + encodeURIComponent(NOCLIP), clipPending],
        ["probes", "before", "popout=0", probes],
        ["probes", "after", "popout=1&hp=10&allow=" + encodeURIComponent(wide), probes]
    ];
    const repeat = Number(arg("repeat", "1"));
    for (const [name, label, query, sc] of jobs) {
        if (only && only !== name) continue;
        const runs = [];
        for (let i = 0; i < (name === "connect" ? repeat : 1); i++) {
            try { runs.push(await run(srv, browser, name + "/" + label, query, sc)); }
            catch (e) { runs.push({ label: name + "/" + label, error: String(e && e.stack || e) }); }
        }
        report.push(runs[0]);
        if (runs.length > 1) report.push({ label: name + "/" + label + " (all " + runs.length + " runs)", settings_updates: runs.map((r) => r.settings_updates),
            pipeline_resetting: runs.map((r) => r.pipeline_resetting), sanitized_log: runs.map((r) => r.sanitized_log) });
    }
    await browser.close(); srv.close();
    const text = JSON.stringify(report, null, 1);
    if (OUT) { fs.mkdirSync(OUT, { recursive: true }); fs.writeFileSync(path.join(OUT, "report.json"), text); }
    console.log(text);
    process.exit(0);
})();
