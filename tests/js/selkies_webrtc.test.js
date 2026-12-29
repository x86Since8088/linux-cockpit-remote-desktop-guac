// SPDX-License-Identifier: BSD-3-Clause
// The WebRTC transport (1.26.1): the shell's adapters, the page client's request shape and bridge rules, the fallback decision, the Session field.
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const lib = require("../../selkies-client.js");
const shell = require("../../selkies/selkies-shell.js");
const form = require("../../sessionform.js");
const ROOT = path.join(__dirname, "..", "..");
const read = (p) => fs.readFileSync(path.join(ROOT, p), "utf8");
const SCHEMA = JSON.parse(read("schema/session-types.json"));
const enc = new TextEncoder(), dec = new TextDecoder();

// ---- the shell ------------------------------------------------------------------------------------------------------------------------
test("shell: the status answer names the mode; WebSocket stays exactly as it was", () => {
    assert.deepStrictEqual(JSON.parse(shell.statusBodyFor("websocket")), { current_mode: "websockets", enable_dual_mode: false });
    assert.deepStrictEqual(JSON.parse(shell.statusBodyFor("webrtc")), { current_mode: "webrtc", enable_dual_mode: false });
    assert.strictEqual(shell.statusBodyFor(undefined), shell.STATUS_BODY);
});

test("shell: /api/turn is answered locally with NO ICE server, and only for this document", () => {
    const t = JSON.parse(shell.TURN_BODY);
    assert.deepStrictEqual(t.iceServers, []); assert.strictEqual(t.iceTransportPolicy, "all");
    assert.ok(!/stun|turn:|google|cloudflare|openrelay/i.test(shell.TURN_BODY));
    const doc = "https://h.example:9090/cockpit/@localhost/guac-rdp-selkies/index.html";
    assert.ok(shell.isTurnRequest("https://h.example:9090/cockpit/@localhost/guac-rdp-selkies/api/turn", doc));
    assert.ok(shell.isTurnRequest("api/turn", doc), "relative to the document's directory it is the same host: still ours");
    assert.ok(!shell.isTurnRequest("https://turn.example/api/turn", doc), "another host is not ours");
    assert.ok(!shell.isTurnRequest("https://h.example:9090/api/turnx", doc));
});

test("shell: whatever configuration the client builds, the connection has no ICE server and is never relay-only", () => {
    const c = shell.sanitizeRtcConfig({ iceServers: [{ urls: ["stun:stun.l.google.com:19302"] }, { urls: "turn:openrelay.metered.ca:80", username: "x", credential: "y" }],
                                        iceTransportPolicy: "relay", bundlePolicy: "max-bundle", certificates: [1] });
    assert.deepStrictEqual(c, { bundlePolicy: "max-bundle", certificates: [1], iceServers: [], iceTransportPolicy: "all" });
    for (const bad of [undefined, null, 5, "x", []]) assert.deepStrictEqual(shell.sanitizeRtcConfig(bad), { iceServers: [], iceTransportPolicy: "all" });
});

test("shell: which WebSocket path is the shell's own depends on the transport", () => {
    assert.strictEqual(shell.wsPathKind("/x/api/websockets", "websocket"), "ws");
    assert.strictEqual(shell.wsPathKind("/x/api/webrtc/signaling/", "websocket"), null);
    assert.strictEqual(shell.wsPathKind("/x/api/webrtc/signaling/", "webrtc"), "signal");
    assert.strictEqual(shell.wsPathKind("/x/api/webrtc/signaling", "webrtc"), "signal");
    assert.strictEqual(shell.wsPathKind("/x/api/websockets", "webrtc"), null, "a WebRTC desktop opens no media WebSocket");
    assert.strictEqual(shell.SIGNAL_PATH, "/api/webrtc/signaling/");
});

function guardHarness(transport) {
    const src = read("selkies/selkies-shell.js");
    const a = src.indexOf("// ---- 2b. RTCPeerConnection"), b = src.indexOf("})();", a) + 5;
    const code = src.slice(a, b);
    const made = [], sent = [], defined = {};
    class Native { constructor(c, k) { this.cfg = c; this.listeners = {}; made.push(this); this.connectionState = "connecting"; this.iceConnectionState = "checking"; }
        addEventListener(n, f) { (this.listeners[n] = this.listeners[n] || []).push(f); }
        setConfiguration(c) { this.cfg = c; }
        static generateCertificate() { return Promise.resolve({}); } }
    const win = { RTCPeerConnection: Native };
    const cfg = { transport };
    class DOMException extends Error { constructor(m, n) { super(m); this.name = n; } }
    new Function("window", "cfg", "send", "sanitizeRtcConfig", "defineAll", "DOMException", code)(win, cfg, (m) => sent.push(m), shell.sanitizeRtcConfig, (n, v) => { defined[n] = v; }, DOMException);
    return { Guard: defined.RTCPeerConnection, defined, made, sent, Native };
}

test("shell: a WebSocket desktop cannot create a peer connection", () => {
    const h = guardHarness("websocket");
    assert.ok(h.Guard && h.defined.webkitRTCPeerConnection === h.Guard);
    assert.throws(() => new h.Guard({ iceServers: [{ urls: "stun:x" }] }), (e) => e.name === "NotSupportedError");
    assert.strictEqual(h.made.length, 0, "the native constructor was never reached");
});

test("shell: a WebRTC desktop gets a connection with no ICE server, its states reported, and setConfiguration cannot add one", () => {
    const h = guardHarness("webrtc");
    const pc = new h.Guard({ iceServers: [{ urls: "stun:stun.l.google.com:19302" }], iceTransportPolicy: "relay" });
    assert.deepStrictEqual(h.made[0].cfg, { iceServers: [], iceTransportPolicy: "all" });
    pc.connectionState = "connected"; pc.iceConnectionState = "completed";
    pc.listeners.connectionstatechange.forEach((f) => f());
    assert.deepStrictEqual(h.sent.pop(), { t: "rtc", state: "connected", ice: "completed" });
    pc.setConfiguration({ iceServers: [{ urls: "turn:t.example" }] });
    assert.deepStrictEqual(pc.cfg.iceServers, []);
    assert.ok(typeof h.Guard.generateCertificate === "function");
});

test("shell: the boot message selects the transport; only the literal \"webrtc\" does", () => {
    const src = read("selkies/selkies-shell.js");
    assert.ok(src.includes('if (m.transport === "webrtc") cfg.transport = "webrtc";'));
    assert.ok(src.includes('(cfg.popout || cfg.transport === "webrtc") && isStatusRequest'));
    assert.ok(src.includes('cfg.transport === "webrtc" && isTurnRequest'));
    assert.ok(src.includes('(cfg.transport === "webrtc" ? SIGNAL_PATH : "/api/websockets")'));
    assert.ok(!/stun:[a-z]|turn:[a-z]/i.test(src.replace(/\/\/.*$/gm, "")), "no STUN or TURN server URL in the shell's code");
});

test("shell: mute covers an audio/video element created or played AFTER the user muted, and unmute reaches it", () => {
    const m = shell.createMuter(); const t = shell.createMediaTracker(() => m.muted());
    const early = { muted: false }; t.remember(early);
    m.set(true); t.apply(true);
    assert.strictEqual(early.muted, true);
    const late = { muted: false };                        // a WebRTC track attached to an element made later (never in the document)
    t.remember(late);
    assert.strictEqual(late.muted, true, "muted at once, because mute is on");
    m.set(false); t.apply(false);
    assert.deepStrictEqual([early.muted, late.muted], [false, false], "unmute reaches the detached one too");
    for (let i = 0; i < 200; i++) t.remember({ muted: false });
    assert.ok(t.count() <= 64, "bounded");
    const src = read("selkies/selkies-shell.js");
    assert.ok(src.includes("HTMLMediaElement.prototype.play = function () { media.remember(this)") && src.includes("new MutationObserver"));
});

const b64 = (t) => Buffer.from(t, "utf8").toString("base64");
test("shell: the session's JSON clipboard messages (WebRTC data channel) reach the SAME assembler and cap as the WebSocket ones", () => {
    const a = shell.createClipAssembler(); const feed = (o) => { const w = shell.rtcClipToWs(JSON.stringify(o)); return w === null ? null : a.feed(w); };
    assert.strictEqual(feed({ type: "clipboard-msg", data: { content: b64("Grüße ÄÖü"), is_binary_data: false, mime_type: "text/plain", total_size: 13 } }), "Grüße ÄÖü");
    const big = "x".repeat(1000) + "é";                                    // chunked: start, data..., end; a chunk need not end on a base64 boundary
    const raw = Buffer.from(big, "utf8"); const cut = 333;
    assert.strictEqual(feed({ type: "clipboard-msg-start", data: { is_binary_data: false, mime_type: "text/plain", total_size: raw.length } }), null);
    for (let i = 0; i < raw.length; i += cut) assert.strictEqual(feed({ type: "clipboard-msg-data", data: { content: raw.subarray(i, i + cut).toString("base64") } }), null);
    assert.strictEqual(feed({ type: "clipboard-msg-end", data: {} }), big);
    // the size cap: a transfer that announces more than CLIP_MAX is dropped whole, and so is one that outgrows it
    assert.strictEqual(feed({ type: "clipboard-msg-start", data: { mime_type: "text/plain", total_size: shell.CLIP_MAX + 1 } }), null);
    assert.strictEqual(feed({ type: "clipboard-msg-data", data: { content: b64("zz") } }), null);
    assert.strictEqual(feed({ type: "clipboard-msg-end", data: {} }), null, "refused: nothing delivered");
    assert.strictEqual(feed({ type: "clipboard-msg", data: { content: "A".repeat(shell.CLIP_MAX * 2 + 8), mime_type: "text/plain" } }), null, "an oversized single message is dropped");
    // not clipboard text: images, other types, junk
    for (const m of [{ type: "clipboard-msg", data: { content: b64("png"), is_binary_data: true, mime_type: "image/png" } }, { type: "clipboard-msg-start", data: { mime_type: "image/png", total_size: 10 } },
                     { type: "cursor", data: {} }, { type: 5 }, { data: {} }, null, 7])
        assert.strictEqual(feed(m), null, JSON.stringify(m));
    assert.strictEqual(shell.rtcClipToWs("not json"), null); assert.strictEqual(shell.rtcClipToWs("[1]"), null);
    assert.strictEqual(shell.rtcClipToWs(JSON.stringify({ type: "clipboard-msg-start", data: { mime_type: "text/html", total_size: 5 } })), "clipboard_start,x,-1", "other mime: refused by the assembler");
});

test("shell: the WebRTC clipboard hook obeys the Clipboard setting, logs nothing, and sends over the data channel", () => {
    const src = read("selkies/selkies-shell.js");
    const a = src.indexOf("function hookChannel"), b = src.indexOf("(function () {\n        var Native = window.RTCPeerConnection;");
    const hook = src.slice(a, b);
    assert.ok(hook.includes("if (!(cfg.popout && cfg.clip)) return;"), "off = nothing leaves the frame");
    assert.ok(!/console\./.test(hook) && !/console\./.test(src.slice(src.indexOf("function rtcClipToWs"), src.indexOf("// Paste intent"))), "clipboard contents are never logged");
    const os = src.slice(src.indexOf("function openSocket()"), src.indexOf("// The session gzips a text message"));
    assert.ok(/cfg\.transport === "webrtc"\) \{\s*for \(i = 0; i < dataChannels\.length/.test(os) && os.indexOf("dataChannels") < os.indexOf("sockets[k]"),
              "a WebRTC desktop's commands go over the data channel, NEVER to the signalling WebSocket (it is the only open one)");
    assert.ok(/if \(clipGz > 0\) clipChain = clipChain\.then\(function \(\) \{ clipFeed\(w\); \}\)/.test(hook), "a plain message behind compressed chunks waits for them (start/data.../end order)");
    assert.ok(/u8\[0\] !== 0x1f \|\| u8\[1\] !== 0x8b/.test(src), "the session's compressed messages are bare gzip");
    assert.ok(src.includes('pc.addEventListener("datachannel", function (ev) { hookChannel(ev.channel); });'));
});

// ---- the page client ------------------------------------------------------------------------------------------------------------------
function rig(host) {
    const log = [], chans = [];
    let seq = 0, handle = null, keys = new Set();
    const broker = { reply: { transport: "webrtc" } };
    function chFactory() {
        const hs = { message: [], close: [] };
        const ch = { sent: [], addEventListener(n, f) { hs[n].push(f); }, close() {},
            send(bytes) {
                const fr = new lib.Deframer().push(bytes)[0];
                const req = JSON.parse(dec.decode(fr.payload)); log.push(req);
                let resp;
                if (req.op === "start" || req.op === "resume") { handle = "H" + (++seq); resp = Object.assign({ ok: true, session: handle, public: "a".repeat(16), ttl: 600 }, broker.reply); }
                else if (req.op === "issue") { const k = "K" + (++seq); keys.add(k); resp = { ok: true, key: k, ttl: 600 }; }
                else if (req.op === "attach") { ch.attached = req; resp = { ok: true }; }
                else resp = { ok: true, webrtc: { available: true } };
                queueMicrotask(() => hs.message.forEach((h) => h({}, lib.ctrlFrame(resp))));
            } };
        chans.push(ch); return ch;
    }
    globalThis.location = { hostname: host };                // selkies-client.js reads the page's address from its global
    return { log, chans, broker, c: lib.create({ channelFactory: chFactory, setTimeout: () => 0, clearTimeout() {}, now: () => 0 }) };
}

test("client: the start request carries the transport and the host HINT only for a WebRTC start", async () => {
    let r = rig("192.168.2.14");
    await r.c.begin();
    assert.ok(!("transport" in r.log[0]) && !("host" in r.log[0]), "nothing chosen: nothing sent (the broker's default is WebSocket)");
    r = rig("192.168.2.14"); r.c.setTransport("webrtc");
    await r.c.begin();
    assert.strictEqual(r.log[0].transport, "webrtc"); assert.strictEqual(r.log[0].host, "192.168.2.14");
    r = rig("192.168.2.14"); r.c.setTransport("websocket");
    await r.c.begin();
    assert.strictEqual(r.log[0].transport, "websocket"); assert.ok(!("host" in r.log[0]), "a WebSocket start has no use for the address");
    r = rig("edt1.os1.skarke.net"); r.c.setTransport("webrtc");
    await r.c.begin();
    assert.strictEqual(r.log[0].transport, "webrtc"); assert.ok(!("host" in r.log[0]), "a host NAME is never sent as an address hint");
    r = rig("192.168.2.14"); r.c.setTransport("webrtc"); r.c.setTransport("udp; id");
    await r.c.begin();
    assert.ok(!("transport" in r.log[0]), "a value off the list clears it");
    r = rig("192.168.2.14"); r.c.setTransport("webrtc"); r.c.setApp({ app: { id: "x" }, mode: "login" });
    await r.c.begin().catch(() => {});
    assert.ok(!("transport" in r.log[0]), "an application start is WebSocket only");
});

test("client: the reply says what the desktop RUNS, and what was wanted when it differs", async () => {
    let r = rig("192.168.2.14"); r.c.setTransport("webrtc");
    await r.c.begin();
    assert.strictEqual(r.c.state().transport, "webrtc"); assert.strictEqual(r.c.state().transportWanted, null);
    r = rig("192.168.2.14"); r.broker.reply = { transport: "websocket", transport_wanted: "webrtc" }; r.c.setTransport("webrtc");
    await r.c.begin();
    assert.strictEqual(r.c.state().transport, "websocket"); assert.strictEqual(r.c.state().transportWanted, "webrtc");
    r = rig("192.168.2.14"); r.broker.reply = { transport: "evil" };
    await r.c.begin();
    assert.strictEqual(r.c.state().transport, "websocket", "anything but the literal webrtc is WebSocket");
});

test("client: probe and attach carry the page's address as a hint, only as an IPv4 literal", async () => {
    let r = rig("192.168.2.14");
    await r.c.probe(); assert.strictEqual(r.log[0].host, "192.168.2.14");
    r = rig("edt1.example.com");
    await r.c.probe(); assert.ok(!("host" in r.log[0]));
    r = rig("192.168.2.14"); r.c.setTransport("webrtc");
    await r.c.begin();
    r.c.openStream("/api/webrtc/signaling/?x=1", "", { open() {}, message() {}, close() {} });
    for (let i = 0; i < 6; i++) await new Promise((x) => setImmediate(x));
    const att = r.chans.find((c) => c.attached).attached;
    assert.strictEqual(att.path, "/api/webrtc/signaling/?x=1"); assert.strictEqual(att.host, "192.168.2.14");
    r = rig("192.168.2.14");
    await r.c.begin();
    r.c.openStream("/api/websockets", "selkies", { open() {}, message() {}, close() {} });
    for (let i = 0; i < 6; i++) await new Promise((x) => setImmediate(x));
    assert.ok(!("host" in r.chans.find((c) => c.attached).attached), "a media WebSocket attach carries no address");
});

test("client: the switch request names the session's public id, nothing else", async () => {
    const r = rig("192.168.2.14"); r.c.setTransport("webrtc");
    await assert.rejects(r.c.switchTransport(), /no session/);
    await r.c.begin();
    await r.c.switchTransport();
    assert.deepStrictEqual(r.log.pop(), { op: "switch-transport", public: "a".repeat(16) });
});

function fakePort() { const p = { sent: [], closed: false, postMessage(m) { p.sent.push(m); }, close() { p.closed = true; }, recv(m) { p.onmessage({ data: m }); } }; return p; }
const ctl0 = { openStream(path, protocols, h) { return { send() {}, close() { h.close({ code: 1000 }); } }; } };

test("bridge: the signalling path is allowed, other /api paths are not", () => {
    for (const ok of ["/api/webrtc/signaling/", "/api/webrtc/signaling/?a=b", "/api/websockets?x=1"]) {
        const port = fakePort(); lib.createPortBridge(ctl0, port, {}); port.recv({ t: "open", id: 1, path: ok, protocols: "" });
        assert.ok(!port.closed, ok);
    }
    for (const bad of ["/api/webrtc/signaling", "/api/webrtc/signaling/x", "/api/webrtc/", "/api/turn", "/api/switch", "/api/status", "/api/webrtc/signaling/\n"]) {
        const port = fakePort(); lib.createPortBridge(ctl0, port, {}); port.recv({ t: "open", id: 1, path: bad, protocols: "" });
        assert.ok(port.closed, bad);
    }
});

test("bridge: rtc state reports are fixed words only; anything else closes the bridge", () => {
    const seen = [];
    let port = fakePort(); lib.createPortBridge(ctl0, port, { onRtc: (s, i) => seen.push([s, i]) });
    port.recv({ t: "rtc", state: "connected", ice: "completed" }); port.recv({ t: "rtc", state: "failed", ice: "failed" });
    assert.deepStrictEqual(seen, [["connected", "completed"], ["failed", "failed"]]); assert.ok(!port.closed);
    for (const bad of [{ t: "rtc" }, { t: "rtc", state: "x".repeat(10), ice: "new" }, { t: "rtc", state: 5, ice: "new" }, { t: "rtc", state: "connected", ice: { a: 1 } },
                       { t: "rtc", state: "__proto__", ice: "new" }, { t: "rtc", state: "constructor", ice: "new" }]) {
        port = fakePort(); let why = null; lib.createPortBridge(ctl0, port, { onViolation: (w) => { why = w; } });
        port.recv(bad); assert.ok(port.closed && why, JSON.stringify(bad));
    }
});

// ---- the fallback decision ------------------------------------------------------------------------------------------------------------
function watchRig() {
    const timers = []; let n = 1, fails = [], ups = 0;
    const w = lib.createRtcWatch({ setT: (f, ms) => { const id = n++; timers.push({ id, f, ms }); return id; }, clrT: (id) => { const i = timers.findIndex((t) => t.id === id); if (i >= 0) timers.splice(i, 1); },
        timeoutMs: 8000, lostMs: 10000, onFail: (w2) => fails.push(w2), onUp: () => ups++ });
    return { w, timers, fails, ups: () => ups, fire() { const t = timers.shift(); t.f(); } };
}

test("fallback: connected in time is silent; no connection in time says so once", () => {
    let r = watchRig(); r.w.start(); r.w.state("connecting", "checking"); r.w.state("connected", "connected");
    assert.strictEqual(r.ups(), 1); assert.strictEqual(r.timers.length, 0); assert.deepStrictEqual(r.fails, []);
    r = watchRig(); r.w.start(); assert.strictEqual(r.timers[0].ms, 8000); r.fire();
    assert.deepStrictEqual(r.fails, ["timeout"]);
    r.w.start(); r.fire(); assert.deepStrictEqual(r.fails, ["timeout", "timeout"], "a new start may fail again");
});

test("fallback: failed ICE, two closed signalling streams, and a connection lost after it was up", () => {
    let r = watchRig(); r.w.start(); r.w.state("failed", "failed"); r.w.state("failed", "failed");
    assert.deepStrictEqual(r.fails, ["failed"], "once");
    r = watchRig(); r.w.closed(); assert.deepStrictEqual(r.fails, []); r.w.closed(); assert.deepStrictEqual(r.fails, ["signalling"]);
    r = watchRig(); r.w.start(); r.w.state("connected", "connected"); r.w.closed(); r.w.closed(); assert.deepStrictEqual(r.fails, [], "a connected session's stream closing is a reconnect, not a failure");
    r.w.state("disconnected", "disconnected"); assert.strictEqual(r.timers.length, 1); r.w.state("connected", "connected"); assert.strictEqual(r.timers.length, 0, "recovered in time");
    r.w.state("disconnected", "disconnected"); r.fire(); assert.deepStrictEqual(r.fails, ["lost"]);
    r = watchRig(); r.w.start(); r.w.state("connected", "connected"); r.w.state("failed", "failed"); assert.deepStrictEqual(r.fails, ["lost"]);
});

test("fallback: it only decides; it has no way to end, switch or close anything", () => {
    const src = read("selkies-client.js");
    const a = src.indexOf("function createRtcWatch"), b = src.indexOf("var api = {", a);
    const body = src.slice(a, b);
    assert.ok(!/rpc\(|\.end\(|\.close\(|switchTransport|stop/.test(body.replace(/clrT\(|stop: function/g, "")), "pure: no broker call inside the watcher");
});

// ---- the page: wiring, never a silent kill ----------------------------------------------------------------------------------------------
test("page: the Transport reaches the start request, the boot message and the fallback; nothing ends the desktop without an explicit yes", () => {
    const ui = read("selkies-ui.js");
    assert.ok(ui.includes("ctl.setTransport(env.transport ? env.transport() : null)"));
    assert.ok(ui.includes('if (ctl.state().transport === "webrtc") bootMsg = Object.assign({}, bootMsg, { transport: "webrtc" });'));
    assert.ok(ui.includes("onRtc: function (st, ice) { rtcWatch.state(st, ice); }"));
    assert.ok(ui.includes("ctl.switchTransport()"));
    const sw = ui.slice(ui.indexOf("function switchToWebSocket"), ui.indexOf("function onStreamOpen"));
    assert.ok(/if \(global\.confirm\(msg\)\)\s*\{\s*intentional = true;\s*ctl\.end\(\)/.test(sw), "ctl.end() only after the user confirmed");
    assert.strictEqual((sw.match(/ctl\.end\(/g) || []).length, 1);
    const g = read("guac-rdp.js");
    assert.ok(/key: "tr",\s+id: "opt-transport",\s+kind: "select"/.test(g), "URL control tr=");
    assert.ok(g.includes('transport: function () { var e = $("opt-transport")'));
    for (const k of ["why", "failed", "button", "switching", "cannotSwitch", "kept"]) assert.ok(SCHEMA["x-rtc"][k], k);
    for (const k of ["timeout", "failed", "signalling", "lost"]) assert.ok(SCHEMA["x-rtc"].why[k], k);
    assert.ok(/nothing has been closed/.test(SCHEMA["x-rtc"].failed));
});

// ---- the Session field -----------------------------------------------------------------------------------------------------------------
const SEL = { "selkies.installed": true, "selkies.usable": true, "selkies.why": "", "selkies.whyShort": "" };
function ev(target, streaming, extra) {
    const facts = Object.assign({ admin: false, active: false, "companion.name": "me-selkies", "companion.mapped": false }, SEL, extra || {});
    const state = { target, streaming, authmode: "auto", companion: false, host: "", port: "3389", user: "", pass: "", resolution: "window", scale: "fit",
                    clipboard: false, audio: false, xmouse: true, trace: false };
    return form.evaluate(SCHEMA, state, facts, {});
}

test("Session field transport: Selkies desktop only, WebSocket default, WebRTC enabled only when the broker says it is available, and the reason is shown", () => {
    assert.deepStrictEqual(SCHEMA.properties.transport.enum, ["websocket", "webrtc"]);
    assert.strictEqual(SCHEMA.properties.transport.default, "websocket");
    assert.strictEqual(SCHEMA["x-fields"].transport.id, "opt-transport");
    assert.deepStrictEqual(Object.keys(SCHEMA["x-fields"].transport.optionLabels), SCHEMA.properties.transport.enum);
    const f = (t, s, x) => ev(t, s, x).fields.transport;
    assert.strictEqual(f("isolated", "selkies").visible, true);
    assert.strictEqual(f("isolated", "guac").visible, false);
    assert.strictEqual(f("console", "guac").visible, false);
    assert.strictEqual(ev("isolated", "selkies", { "selkies.installed": false, "selkies.usable": false }).fields.transport.visible, false);
    const down = f("isolated", "selkies", { "webrtc.available": false, "webrtc.why": "this page was not opened on one of this host's own addresses" });
    const dopt = down.options.find((o) => o.value === "webrtc");
    assert.strictEqual(dopt.disabled, true); assert.ok(/not opened on one of this host/.test(dopt.reason));
    assert.ok(/WebRTC is not available here: this page was not opened/.test(down.note), down.note);
    assert.strictEqual(down.value, "websocket");
    const up = f("isolated", "selkies", { "webrtc.available": true, "webrtc.why": "" });
    assert.strictEqual(up.options.find((o) => o.value === "webrtc").disabled, false);
    assert.ok(/UDP/.test(up.note));
    const html = read("index.html");
    const opts = [...html.match(/<select id="opt-transport">([\s\S]*?)<\/select>/)[1].matchAll(/<option value="([a-z]+)"[^>]*>([^<]*)</g)].map((m) => [m[1], m[2]]);
    assert.deepStrictEqual(opts.map((o) => o[0]), SCHEMA.properties.transport.enum, "index.html offers exactly the schema values");
    opts.forEach((o) => assert.strictEqual(o[1], SCHEMA["x-fields"].transport.optionLabels[o[0]]));
    assert.ok(html.includes('id="transportwrap"') && html.includes('id="transportnote"'));
});

test("Session field: choosing WebRTC says the no-input timer does not apply to it", () => {
  const facts = Object.assign({ admin: false, active: false, "companion.name": "me-selkies", "companion.mapped": false }, SEL, { "webrtc.available": true, "webrtc.why": "" });
  const state = (tr) => ({ target: "isolated", streaming: "selkies", authmode: "auto", companion: false, host: "", port: "3389", user: "", pass: "", resolution: "window", scale: "fit",
                           clipboard: false, audio: false, xmouse: true, trace: false, transport: tr });
  assert.ok(/no-input timer does not apply to a WebRTC desktop/.test(form.evaluate(SCHEMA, state("webrtc"), facts, {}).fields.transport.note));
  assert.ok(!/no-input timer/.test(form.evaluate(SCHEMA, state("websocket"), facts, {}).fields.transport.note));
});

test("Session field: a WebRTC pick falls back to WebSocket while WebRTC is unavailable (the select can never carry a disabled value)", () => {
    const m = ev("isolated", "selkies", { "webrtc.available": false, "webrtc.why": "x" });
    const state = { target: "isolated", streaming: "selkies", authmode: "auto", companion: false, host: "", port: "3389", user: "", pass: "", resolution: "window", scale: "fit",
                    clipboard: false, audio: false, xmouse: true, trace: false, transport: "webrtc" };
    const facts = Object.assign({ admin: false, active: false, "companion.name": "me-selkies", "companion.mapped": false }, SEL, { "webrtc.available": false, "webrtc.why": "x" });
    assert.strictEqual(form.evaluate(SCHEMA, state, facts, {}).fields.transport.value, "websocket");
    void m;
});
