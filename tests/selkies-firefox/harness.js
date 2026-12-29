// SPDX-License-Identifier: BSD-3-Clause
// Firefox stream harness (manual end to end; not part of ./run_tests.sh). No dependencies: Node 22 and a Firefox, driven over WebDriver BiDi.
//
//   tests/selkies-firefox/server.sh DIR &                      # a private Selkies server on DIR/s.sock
//   node tests/selkies-firefox/harness.js --sock DIR/s.sock --profile ~/snap/firefox/common/NAME [--secs 45] [--set encoder=h265enc,...]
//        [--stats 8] [--popout 0|1] [--out FILE.json] [--firefox /usr/bin/firefox] [--web DIR]
//
// --profile must be a NEW directory this run may fill (a snap Firefox only reads profiles under ~/snap/firefox/common). It serves selkies-web/
// the way Cockpit does (the package CSP, CORP same-origin), records every attach (binary message times and sizes, the text messages both ways,
// who closed) and every console line of the page, the frame and its workers, and prints one summary per attach.
"use strict";
const http = require("http"), net = require("net"), fs = require("fs"), path = require("path"), { spawn } = require("child_process");
const HERE = __dirname, ROOT = path.join(HERE, "..", "..");
const arg = (n, d) => { const i = process.argv.indexOf("--" + n); return i > 0 ? process.argv[i + 1] : d; };
const SOCK = arg("sock"), PROFILE = arg("profile"), SECS = Number(arg("secs", "45")), WEB = arg("web", path.join(ROOT, "selkies-web"));
if (!SOCK || !PROFILE) { console.error("usage: harness.js --sock S --profile DIR"); process.exit(2); }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const CSP = JSON.parse(fs.readFileSync(path.join(WEB, "manifest.json"), "utf8"))["content-security-policy"];
const TYPES = { ".js": "text/javascript", ".html": "text/html", ".css": "text/css", ".json": "application/json" };

function serve() {
    const srv = http.createServer((req, res) => {
        const p = new URL(req.url, "http://x").pathname, pre = "/cockpit/@localhost/guac-rdp-selkies/";
        const hdr = { "Cache-Control": "no-store" };
        let file = null;
        if (p === "/") file = path.join(HERE, "page.html");
        else if (p === "/selkies-client.js") file = path.join(ROOT, "selkies-client.js");
        else if (p.startsWith(pre)) {
            file = path.join(WEB, path.normalize("/" + p.slice(pre.length)));
            hdr["Content-Security-Policy"] = CSP; hdr["Cross-Origin-Resource-Policy"] = "same-origin";
        }
        if (!file || !fs.existsSync(file) || !fs.statSync(file).isFile()) { res.writeHead(404); res.end("no"); return; }
        hdr["Content-Type"] = TYPES[path.extname(file)] || "application/octet-stream";
        res.writeHead(200, hdr); fs.createReadStream(file).pipe(res);
    });
    srv.on("upgrade", (req, sock, head) => {                        // /ws<path>: the bytes go to the unix socket unchanged (no Origin header)
        if (!req.url.startsWith("/ws/")) { sock.destroy(); return; }
        const up = net.connect(SOCK, () => {
            let h = `GET ${req.url.slice(3)} HTTP/1.1\r\nHost: localhost\r\n`;
            for (const [k, v] of Object.entries(req.headers)) if (k !== "host" && k !== "origin") h += `${k}: ${v}\r\n`;
            up.write(h + "\r\n"); up.write(head); sock.pipe(up); up.pipe(sock);
        });
        up.on("error", () => sock.destroy()); sock.on("error", () => up.destroy());
    });
    return new Promise((r) => srv.listen(0, "127.0.0.1", () => r(srv)));
}

async function firefox() {
    fs.mkdirSync(PROFILE, { recursive: true });
    fs.writeFileSync(path.join(PROFILE, "user.js"), ["media.autoplay.default=0", "datareporting.policy.dataSubmissionEnabled=false", "app.update.disabledForTesting=true",
        "toolkit.telemetry.reportingpolicy.firstRun=false", "browser.shell.checkDefaultBrowser=false"]
        .map((l) => { const [k, v] = l.split("="); return `user_pref("${k}", ${v});`; }).join("\n") + "\n");
    const env = Object.assign({}, process.env, { MOZ_HEADLESS: "1" });
    delete env.DISPLAY; delete env.WAYLAND_DISPLAY;
    const p = spawn(arg("firefox", "/usr/bin/firefox"), ["--headless", "--no-remote", "--profile", PROFILE, "--remote-debugging-port", "0", "--window-size", "1854,1100", "about:blank"], { env, stdio: ["ignore", "pipe", "pipe"] });
    const url = await new Promise((resolve, reject) => {
        let text = "";
        const on = (d) => { text += d; const m = text.match(/WebDriver BiDi listening on (ws:\/\/\S+)/); if (m) resolve(m[1]); };
        p.stdout.on("data", on); p.stderr.on("data", on);
        p.on("exit", () => reject(new Error("firefox exited: " + text.slice(-2000))));
        setTimeout(() => reject(new Error("no BiDi endpoint: " + text.slice(-2000))), 40000);
    });
    const ws = new WebSocket(url + "/session"), waiting = new Map(), listeners = [];
    await new Promise((r, j) => { ws.onopen = r; ws.onerror = () => j(new Error("BiDi socket")); });
    let n = 0;
    ws.onmessage = (e) => { const m = JSON.parse(e.data); if (m.id !== undefined) { const w = waiting.get(m.id); waiting.delete(m.id); if (w) (m.type === "error" ? w[1](new Error(m.message)) : w[0](m.result)); } else listeners.forEach((f) => f(m)); };
    const call = (method, params) => new Promise((r, j) => { waiting.set(++n, [r, j]); ws.send(JSON.stringify({ id: n, method, params: params || {} })); });
    await call("session.new", { capabilities: {} });
    return { proc: p, call, on: (f) => listeners.push(f), async close() { try { await call("browser.close"); } catch (e) { /* gone */ } await sleep(500); try { p.kill(); } catch (e) { /* gone */ } } };
}

function summarize(a, i, end) {
    const stop = a.closed === null ? end : a.closed;
    const video = a.msgs.filter((m) => m[1] === 3 || m[1] === 4);
    let gap = 0, gapAt = 0, last = a.open;
    for (const m of video.concat([[stop, 0, 0]])) { if (m[0] - last > gap) { gap = m[0] - last; gapAt = last - a.open; } last = m[0]; }
    const rtt = a.sent.filter((s) => /^REQUEST_KEYFRAME/.test(s[1])).length, acks = a.sent.filter((s) => /^CLIENT_FRAME_ACK/.test(s[1])).length;
    return { attach: i + 1, lived_s: (stop - a.open) / 1000, torn_down: a.closed !== null, by: a.by, video_msgs: video.length,
             video_kB: Math.round(video.reduce((s, m) => s + m[2], 0) / 1000), longest_gap_s: gap / 1000, gap_at_s: gapAt / 1000,
             keyframe_requests: rtt, acks };
}

async function main() {
    const srv = await serve(), ff = await firefox(), cons = [];
    let T0 = Date.now();
    try {
        await ff.call("session.subscribe", { events: ["log.entryAdded"] });
        ff.on((m) => { if (m.method === "log.entryAdded") cons.push([Date.now() - T0, m.params.level, String(m.params.text).slice(0, 600)]); });
        const ctx = (await ff.call("browsingContext.getTree", {})).contexts[0].context;
        const defaults = arg("set", "").split(",").filter(Boolean).map((kv) => kv.split("="));
        const url = `http://127.0.0.1:${srv.address().port}/?popout=${arg("popout", "1")}&defaults=${encodeURIComponent(JSON.stringify(defaults))}`;
        T0 = Date.now();
        await ff.call("browsingContext.navigate", { context: ctx, url, wait: "complete" });
        const inFrame = async (expr) => {
            const tree = (await ff.call("browsingContext.getTree", {})).contexts[0];
            const child = (tree.children || [])[0];
            if (!child) return null;
            const r = await ff.call("script.evaluate", { expression: expr, target: { context: child.context }, awaitPromise: true });
            return r.result && r.result.value;
        };
        const statsAt = Number(arg("stats", "0"));
        const extra = [];
        for (let s = 0; s < SECS; s++) {
            await sleep(1000);
            if (statsAt && s >= statsAt && (s - statsAt) % 5 === 0) await inFrame('window.postMessage({type:"statsOpen",open:true}, window.location.origin)').catch(() => {});
            if (arg("probe") && s % 5 === 4) extra.push([s + 1, await inFrame(arg("probe")).catch((e) => "ERR " + e.message)]);
        }
        const r = await ff.call("script.evaluate", { expression: "JSON.stringify([window.__rec, Math.round(performance.now())])", target: { context: ctx }, awaitPromise: false });
        const [rec, end] = JSON.parse(r.result.value);
        const sum = rec.attaches.map((a, i) => summarize(a, i, end));
        if (arg("out")) fs.writeFileSync(arg("out"), JSON.stringify({ sum, rec, cons, extra }));
        console.log(sum.map((x) => JSON.stringify(x)).join("\n"));
        const all = rec.attaches.flatMap((a) => a.msgs.filter((m) => m[1] === 3 || m[1] === 4).map((m) => m[0])).concat([end]);
        console.log("overall " + JSON.stringify({ attaches: rec.attaches.length, torn_down: rec.attaches.filter((a) => a.by === "client").length,
            longest_gap_s: all.reduce((g, t, i) => (i ? Math.max(g, t - all[i - 1]) : g), 0) / 1000 }));
        if (rec.notices.length) console.log("notices " + JSON.stringify(rec.notices));
        if (extra.length) console.log("probe " + JSON.stringify(extra));
        const seen = new Set();
        for (const c of cons) if (/decod|fallback|FATAL|encoder|Error|error|crash|Backpressure|HARNESS/i.test(c[2])) { const k = c[2].replace(/\d+/g, "#"); if (!seen.has(k)) { seen.add(k); console.log("  " + (c[0] / 1000).toFixed(2) + " " + c[1] + " " + c[2].slice(0, 260)); } }
    } finally { await ff.close(); srv.close(); }
    process.exit(0);
}
main().catch((e) => { console.error(e.stack || e); process.exit(1); });
