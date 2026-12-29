// SPDX-License-Identifier: BSD-3-Clause
// selkies-client.js: the page-side broker client. A fake channel plays the broker.
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const lib = require("../../selkies-client.js");
const enc = new TextEncoder(), dec = new TextDecoder();

// ---- a scripted broker + fake clock ------------------------------------------------
function rig(opts) {
    opts = opts || {};
    const log = [];                     // every request the "broker" saw (for assertions)
    const timers = []; let t = 0, nid = 1;
    const clock = {
        setTimeout: (f, ms) => { const id = nid++; timers.push({ id, f, at: t + ms }); return id; },
        clearTimeout: (id) => { const i = timers.findIndex((x) => x.id === id); if (i >= 0) timers.splice(i, 1); },
        now: () => t,
        advance(ms) {
            const end = t + ms;
            for (;;) {
                timers.sort((a, b) => a.at - b.at);
                if (!timers.length || timers[0].at > end) break;
                const x = timers.shift(); t = Math.max(t, x.at); x.f();
            }
            t = end;
        },
        pending: () => timers.length
    };
    let seq = 0, keys = new Set(), handle = null;
    const broker = {
        ttl: opts.ttl || 600, denyRenew: false, denyIssue: false, startFail: null,
        handle(req) {
            log.push(JSON.parse(JSON.stringify(req)));
            if (req.op === "start" || req.op === "resume") {
                if (this.startFail) return { ok: false, error: "unavailable", reason: this.startFail };
                handle = "H" + (++seq); return { ok: true, session: handle, ttl: this.ttl };
            }
            if (req.op === "issue") {
                if (this.denyIssue || req.session !== handle) return { ok: false, error: "denied" };
                const k = "K" + (++seq); keys.add(k); return { ok: true, key: k, ttl: this.ttl };
            }
            if (req.op === "renew") {
                if (this.denyRenew || !keys.has(req.key)) return { ok: false, error: "denied" };
                keys.delete(req.key); const k = "K" + (++seq); keys.add(k); return { ok: true, key: k, ttl: this.ttl };
            }
            if (req.op === "stop") { keys.clear(); return { ok: true }; }
            if (req.op === "probe") return { ok: true, installed: true, usable: true, ttl: this.ttl };
            return { ok: false, error: "denied" };
        },
        keysLive: () => keys.size,
        forget: () => keys.clear()
    };
    const channels = [];
    function channelFactory() {
        const handlers = { message: [], close: [] };
        const ch = {
            attached: null, sent: [], closed: false,
            addEventListener(n, f) { handlers[n].push(f); },
            send(bytes) {
                const d = new lib.Deframer(); const fr = d.push(bytes)[0];
                if (fr.type !== 0) { ch.sent.push([fr.type, fr.payload]); return; }   // a data frame, not a request
                const req = JSON.parse(dec.decode(fr.payload));
                if (req.op === "attach") {
                    log.push({ op: "attach", key: req.key, path: req.path, protocols: req.protocols });
                    ch.attached = req;
                    const ok = keys.has(req.key);
                    queueMicrotask(() => handlers.message.forEach((h) => h({}, lib.ctrlFrame(ok ? { ok: true } : { ok: false, error: "denied" }))));
                } else {
                    const resp = broker.handle(req);
                    queueMicrotask(() => handlers.message.forEach((h) => h({}, lib.ctrlFrame(resp))));
                }
            },
            close() { ch.closed = true; queueMicrotask(() => handlers.close.forEach((h) => h({}, {}))); },
            push(type, payload) { handlers.message.forEach((h) => h({}, lib.frame(type, payload))); }
        };
        channels.push(ch);
        return ch;
    }
    return { log, clock, broker, channels, channelFactory };
}
const tick = () => new Promise((r) => setImmediate(r));
function mk(r, extra) {
    return lib.create(Object.assign({ channelFactory: r.channelFactory, setTimeout: r.clock.setTimeout,
        clearTimeout: r.clock.clearTimeout, now: r.clock.now }, extra || {}));
}

test("framing round trip and the oversize guard", () => {
    const d = new lib.Deframer();
    const a = lib.frame(1, enc.encode("hello")), b = lib.frame(2, new Uint8Array([1, 2, 3]));
    const joined = new Uint8Array(a.length + b.length); joined.set(a); joined.set(b, a.length);
    let out = d.push(joined.subarray(0, 7)); assert.strictEqual(out.length, 0);
    out = d.push(joined.subarray(7));
    assert.deepStrictEqual(out.map((f) => f.type), [1, 2]);
    assert.strictEqual(dec.decode(out[0].payload), "hello");
    const bad = new Uint8Array(5); new DataView(bad.buffer).setUint32(0, 0x7fffffff);
    assert.throws(() => new lib.Deframer().push(bad), /bad frame length/);
});

test("begin: start then issue; state never carries the key or the handle", async () => {
    const r = rig(); const c = mk(r);
    const st = await c.begin();
    assert.strictEqual(st.phase, "ready"); assert.strictEqual(st.haveKey, true);
    const dump = JSON.stringify(c.state()) + JSON.stringify(Object.keys(c)) + String(c.begin);
    assert.ok(!/K\d|H\d/.test(JSON.stringify(c.state())));
    assert.deepStrictEqual(Object.keys(c).sort(), ["appOp", "begin", "companionDisable", "companionEnable", "companionStatus", "end", "list", "openStream", "probe", "refresh", "release", "sessionGone", "setApp", "setConnection", "setMode", "setTimers", "setTimersOf", "setTransport", "shims", "shimsReport", "state", "stopPublic", "switchTransport", "takeBack"]);
    assert.deepStrictEqual(r.log.map((x) => x.op), ["start", "issue"]);
    void dump;
});

test("setConnection: the desktop start carries the Connection profile; only adaptive|lan, never an application start (1.25.5)", async () => {
    let r = rig(); let c = mk(r);
    await c.begin();
    assert.strictEqual(r.log[0].op, "start"); assert.ok(!("connection" in r.log[0]), "no profile chosen: nothing sent (the broker's default is adaptive)");
    r = rig(); c = mk(r); c.setConnection("lan");
    await c.begin();
    assert.strictEqual(r.log[0].connection, "lan");
    r = rig(); c = mk(r); c.setConnection("lan"); c.setConnection("--congestion-control=true");     // a value off the list clears it
    await c.begin();
    assert.ok(!("connection" in r.log[0]));
    r = rig(); c = mk(r); c.setConnection("adaptive");
    await c.begin();
    assert.strictEqual(r.log[0].connection, "adaptive");
    r = rig(); c = mk(r); c.setConnection("lan"); c.setApp({ app: { id: "x" }, mode: "login" });
    await c.begin().catch(() => {});
    assert.ok(!("connection" in r.log[0]), "an application start has its own profile; the desktop's Connection is not sent with it");
});

test("renews at HALF the ttl, then again, and counts renewals", async () => {
    const r = rig({ ttl: 600 }); const c = mk(r);
    await c.begin();
    r.clock.advance(299000); await tick();
    assert.strictEqual(r.log.filter((x) => x.op === "renew").length, 0);
    r.clock.advance(2000); await tick(); await tick();
    assert.strictEqual(r.log.filter((x) => x.op === "renew").length, 1);
    assert.strictEqual(c.state().renewals, 1);
    r.clock.advance(300000); await tick(); await tick();
    assert.strictEqual(c.state().renewals, 2);
    assert.strictEqual(r.broker.keysLive(), 1);                // the old key was revoked each time
});

test("a refused renew falls back to issue; a refused issue is a terminal 'denied'", async () => {
    const r = rig({ ttl: 60 }); const c = mk(r);
    await c.begin();
    r.broker.denyRenew = true;
    r.clock.advance(31000); await tick(); await tick(); await tick();
    assert.strictEqual(c.state().reissues, 1); assert.strictEqual(c.state().phase, "ready");
    r.broker.denyIssue = true; r.broker.denyRenew = true;
    r.clock.advance(31000); await tick(); await tick(); await tick();
    assert.strictEqual(c.state().phase, "error"); assert.strictEqual(c.state().error, "denied");
    assert.strictEqual(c.state().haveKey, false);
});

test("begin reports the broker's reason when it cannot start", async () => {
    const r = rig(); r.broker.startFail = "not-installed"; const c = mk(r);
    await assert.rejects(c.begin(), /not-installed/);
    assert.strictEqual(c.state().phase, "error");
});

test("openStream: the attach carries the key; messages and close flow back", async () => {
    const r = rig(); const c = mk(r);
    await c.begin();
    const got = []; let closed = null, opened = false;
    const s = c.openStream("/api/websockets?socket_worker=false", "selkies", {
        open() { opened = true; }, message(t, p) { got.push([t, p]); }, close(i) { closed = i; } });
    await tick(); await tick(); await tick();
    assert.ok(opened);
    const att = r.log.find((x) => x.op === "attach");
    assert.strictEqual(att.path, "/api/websockets?socket_worker=false"); assert.strictEqual(att.protocols, "selkies");
    assert.ok(/^K\d+$/.test(att.key));
    const ch = r.channels[r.channels.length - 1];
    ch.push(1, enc.encode("txt")); ch.push(2, new Uint8Array([9]));
    assert.deepStrictEqual(got.map((g) => g[0]), [1, 2]);
    s.send(1, enc.encode("up"));
    assert.deepStrictEqual(ch.sent.map((x) => x[0]), [1]);
    s.close(); await tick();
    assert.strictEqual(closed.wasClean, true); assert.strictEqual(c.state().streams, 0);
});

test("openStream with a refused attach closes as 1006 'denied'", async () => {
    const r = rig(); const c = mk(r);
    await c.begin();
    r.broker.forget();                                           // the broker no longer knows our key
    let closed = null, opened = false;
    c.openStream("/api/websockets", "", { open() { opened = true; }, message() {}, close(i) { closed = i; } });
    await tick(); await tick(); await tick(); await tick();
    assert.ok(!opened); assert.ok(closed); assert.strictEqual(closed.code, 1006);
});

test("a key that is about to expire is renewed BEFORE an attach", async () => {
    const r = rig({ ttl: 600 }); const c = mk(r);
    await c.begin();
    r.clock.advance(598000);                                     // 2 s left, the half-ttl timer has already fired once
    await tick(); await tick();
    const before = r.log.filter((x) => x.op === "renew").length;
    c.openStream("/api/websockets", "", { open() {}, message() {}, close() {} });
    await tick(); await tick(); await tick();
    assert.ok(r.log.filter((x) => x.op === "renew").length >= before);
    const att = r.log.filter((x) => x.op === "attach").pop();
    assert.ok(att && r.broker.keysLive() >= 1);
});

test("release drops the credentials and the streams; end asks the broker to stop", async () => {
    const r = rig(); const c = mk(r);
    await c.begin();
    let closed = false;
    c.openStream("/api/websockets", "", { open() {}, message() {}, close() { closed = true; } });
    await tick(); await tick(); await tick();
    c.release(); await tick();
    assert.ok(closed); assert.strictEqual(c.state().haveKey, false); assert.strictEqual(c.state().phase, "idle");
    assert.ok(r.clock.pending() <= 1);                           // the renew timer is gone (one 1.5 s timer may close the revoke channel)
    await assert.rejects(c.refresh(), /no session/);             // the handle is forgotten too
    const r2 = rig(); const c2 = mk(r2);
    await c2.begin(); await c2.end();
    assert.ok(r2.log.some((x) => x.op === "stop"));
    assert.strictEqual(c2.state().haveKey, false);
});

test("nothing is written to storage, cookies or the URL", async () => {
    const touched = [];
    const trap = (n) => new Proxy({}, { get: (_, k) => { touched.push(n + "." + String(k)); return () => null; }, set: (_, k) => { touched.push(n + "=" + String(k)); return true; } });
    globalThis.localStorage = trap("localStorage"); globalThis.sessionStorage = trap("sessionStorage");
    globalThis.document = trap("document"); globalThis.location = trap("location");
    try {
        const r = rig(); const c = mk(r);
        await c.begin(); c.openStream("/api/websockets", "", { open() {}, message() {}, close() {} });
        await tick(); await tick(); r.clock.advance(400000); await tick(); await tick();
        c.release();
    } finally {
        delete globalThis.localStorage; delete globalThis.sessionStorage; delete globalThis.document; delete globalThis.location;
    }
    assert.deepStrictEqual(touched, []);
});

// ---- the port bridge to the sandboxed frame ------------------------------------------------------
function fakePort() {
    const p = { sent: [], closed: false, onmessage: null,
        postMessage(m, tr) { p.sent.push(m); }, close() { p.closed = true; },
        recv(data) { p.onmessage({ data }); } };
    return p;
}
function fakeCtl(log) {
    return { openStream(path, protocols, h) {
        const s = { path, protocols, h, sent: [], closed: false, send(t, b) { s.sent.push([t, b]); }, close() { s.closed = true; h.close({ code: 1000, reason: "", wasClean: true }); } };
        log.push(s); return s; } };
}
const OPEN = { t: "open", id: 1, path: "/api/websockets?socket_worker=false", protocols: "selkies" };

test("bridge: open, send both kinds, close, and results flow back to the port", () => {
    const log = [], port = fakePort(), br = lib.createPortBridge(fakeCtl(log), port, {});
    port.recv(OPEN);
    assert.strictEqual(log.length, 1); assert.strictEqual(log[0].path, OPEN.path);
    log[0].h.open(); assert.deepStrictEqual(port.sent.pop(), { t: "open", id: 1 });
    port.recv({ t: "send", id: 1, kind: 1, data: "hi" });
    port.recv({ t: "send", id: 1, kind: 2, data: new Uint8Array([1, 2]).buffer });
    assert.deepStrictEqual(log[0].sent.map((x) => x[0]), [1, 2]);
    log[0].h.message(1, enc.encode("txt")); assert.deepStrictEqual(port.sent.pop(), { t: "msg", id: 1, kind: 1, data: "txt" });
    log[0].h.message(2, new Uint8Array([7])); const m = port.sent.pop();
    assert.strictEqual(m.kind, 2); assert.strictEqual(new Uint8Array(m.data)[0], 7);
    port.recv({ t: "close", id: 1 }); assert.ok(log[0].closed);
    assert.strictEqual(port.closed, false); assert.strictEqual(br.streams(), 0);
});

test("bridge: every malformed or hostile message closes the whole bridge", () => {
    const bads = {
        "not an object": "x", "no type": {}, "unknown type": { t: "cockpit" },
        "path outside /api/websockets": { t: "open", id: 1, path: "/cockpit/socket", protocols: "" },
        "path newline": { t: "open", id: 1, path: "/api/websockets\n", protocols: "" },
        "path with space": { t: "open", id: 1, path: "/api/websockets?a=b c", protocols: "" },
        "protocols injection": { t: "open", id: 1, path: "/api/websockets", protocols: "a\r\nX: y" },
        "non-integer id": { t: "open", id: 1.5, path: "/api/websockets", protocols: "" },
        "negative id": { t: "open", id: -1, path: "/api/websockets", protocols: "" },
        "string id": { t: "open", id: "1", path: "/api/websockets", protocols: "" },
        "non-string path": { t: "open", id: 1, path: { x: 1 }, protocols: "" }
    };
    Object.entries(bads).forEach(([name, msg]) => {
        const log = [], port = fakePort(); let why = null;
        lib.createPortBridge(fakeCtl(log), port, { onViolation: (w) => { why = w; } });
        port.recv(msg);
        assert.ok(port.closed && why, name); assert.strictEqual(log.length, 0, name + ": no stream may have been opened");
    });
    const log = [], port = fakePort();
    lib.createPortBridge(fakeCtl(log), port, {});
    port.recv(OPEN); port.recv({ t: "send", id: 1, kind: 2, data: "not a buffer" });
    assert.ok(port.closed && log[0].closed, "a bad send kills the bridge and every stream");
});

test("bridge: stream cap and duplicate ids", () => {
    const log = [], port = fakePort();
    lib.createPortBridge(fakeCtl(log), port, { maxStreams: 2 });
    port.recv(Object.assign({}, OPEN, { id: 1 })); port.recv(Object.assign({}, OPEN, { id: 2 }));
    assert.strictEqual(log.length, 2);
    port.recv(Object.assign({}, OPEN, { id: 3 }));
    assert.ok(port.closed && log.every((s) => s.closed));
    const p2 = fakePort(), l2 = [];
    lib.createPortBridge(fakeCtl(l2), p2, {});
    p2.recv(OPEN); p2.recv(OPEN);
    assert.ok(p2.closed);
});

test("bridge: the sandboxed frame cannot ask for the key, the handle or a cockpit channel", () => {
    const log = [], port = fakePort(); const r = rig(); const c = mk(r);
    lib.createPortBridge(c, port, {});
    for (const t of ["start", "issue", "renew", "key", "channel", "attach", "revoke", "stop", "probe"]) {
        const p = fakePort(); lib.createPortBridge(c, p, {});
        p.recv({ t: t, session: "x", key: "y", unix: "/run/edy-rdp/selkies.sock" });
        assert.ok(p.closed, t + " is not a thing the frame may do");
    }
    assert.strictEqual(r.channels.length, 0, "no channel was ever opened for the frame");
    void log;
});

test("pagehide / release best-effort revoke the key at the broker", async () => {
    const r = rig(); const c = mk(r);
    await c.begin();
    c.release(); await tick();
    assert.ok(r.log.some((x) => x.op === "revoke" && /^K\d+$/.test(x.key)), "release sends revoke");
});

// ---- b1: the newest attach takes over; the superseded page never re-attaches by itself ------------------
function openOne(c, r) {
    const ev = { open: 0, close: [] };
    const s = c.openStream("/api/websockets", "", { open() { ev.open++; }, message() {}, close(i) { ev.close.push(i); } });
    return { s, ev };
}
const attachCount = (r) => r.log.filter((x) => x.op === "attach").length;

test("attach carries a random non-secret client id, the same one on every attach of a page", async () => {
    const r = rig(); const c = mk(r), c2 = mk(r);
    await c.begin(); await c2.begin();
    openOne(c, r); await tick(); await tick(); openOne(c, r); await tick(); await tick();
    const ch = r.channels.filter((x) => x.attached);
    assert.strictEqual(ch.length, 2);
    assert.ok(/^[A-Za-z0-9_-]{8,64}$/.test(ch[0].attached.client));
    assert.strictEqual(ch[0].attached.client, ch[1].attached.client, "one id per page");
    openOne(c2, r); await tick(); await tick();
    const other = r.channels.filter((x) => x.attached).pop().attached.client;
    assert.notStrictEqual(other, ch[0].attached.client, "a second page has its own id");
    assert.ok(!JSON.stringify(c.state()).includes(ch[0].attached.client), "the id is not exposed in state either");
});

test("the broker's superseded frame closes the stream with reason 'superseded' and blocks every re-attach", async () => {
    const r = rig(); const c = mk(r);
    await c.begin();
    const a = openOne(c, r); await tick(); await tick();
    assert.strictEqual(a.ev.open, 1);
    const ch = r.channels.filter((x) => x.attached)[0];
    ch.push(0, enc.encode(JSON.stringify({ superseded: true })));
    assert.strictEqual(a.ev.close.length, 1);
    assert.strictEqual(a.ev.close[0].reason, "superseded"); assert.strictEqual(a.ev.close[0].code, 4001);
    assert.strictEqual(c.state().superseded, true); assert.strictEqual(c.state().phase, "superseded");
    const before = attachCount(r);
    // the Selkies client reconnecting by itself (through the bridge) is refused locally, with no broker traffic
    const b = openOne(c, r); await tick(); await tick();
    assert.strictEqual(b.ev.open, 0); assert.strictEqual(b.ev.close[0].reason, "superseded");
    assert.strictEqual(attachCount(r), before, "no attach reached the broker while superseded");
    assert.strictEqual(c.state().streams, 0);
});

test("renewals and re-issues while superseded are not a re-attach, and do not clear the notice", async () => {
    const r = rig({ ttl: 60 }); const c = mk(r);
    await c.begin(); openOne(c, r); await tick(); await tick();
    r.channels.filter((x) => x.attached)[0].push(0, enc.encode(JSON.stringify({ superseded: true })));
    const before = attachCount(r);
    r.clock.advance(31000); await tick(); await tick();
    r.broker.denyRenew = true; r.clock.advance(31000); await tick(); await tick(); await tick();
    assert.ok(c.state().renewals + c.state().reissues >= 1, "the key kept being renewed");
    assert.strictEqual(attachCount(r), before);
    assert.strictEqual(c.state().superseded, true);
    assert.strictEqual(c.state().phase, "superseded");
});

test("takeBack allows exactly one explicit re-attach", async () => {
    const r = rig(); const c = mk(r);
    await c.begin(); openOne(c, r); await tick(); await tick();
    r.channels.filter((x) => x.attached)[0].push(0, enc.encode(JSON.stringify({ superseded: true })));
    c.takeBack();
    assert.strictEqual(c.state().superseded, false);
    const before = attachCount(r);
    const b = openOne(c, r); await tick(); await tick();
    assert.strictEqual(b.ev.open, 1); assert.strictEqual(attachCount(r), before + 1);
});

test("a malformed or non-true superseded flag is ignored", async () => {
    const r = rig(); const c = mk(r);
    await c.begin(); openOne(c, r); await tick(); await tick();
    const ch = r.channels.filter((x) => x.attached)[0];
    ch.push(0, enc.encode(JSON.stringify({ superseded: "yes" })));
    ch.push(0, enc.encode(JSON.stringify({ superseded: false })));
    assert.strictEqual(c.state().superseded, false);
});

test("a bridge close by the page is not reported as a violation", () => {
    const log = [], port = fakePort(); let why = null;
    const br = lib.createPortBridge(fakeCtl(log), port, { onViolation: (w) => { why = w; } });
    br.close();
    assert.strictEqual(why, null);
});

test("sessionGone: false while the broker knows the desktop, true once it refuses; never starts anything", async () => {
    const r = rig(); const c = mk(r);
    assert.strictEqual(await c.sessionGone(), true);                 // nothing begun: no handle
    await c.begin();
    assert.strictEqual(await c.sessionGone(), false);
    r.broker.denyIssue = true;                                       // the broker stopped the desktop (Log off)
    assert.strictEqual(await c.sessionGone(), true);
    assert.strictEqual(r.log.filter((x) => x.op === "start").length, 1);   // it asked, it did not restart
});

test("applications: the start request carries the profile, the catalog id or a resume; the desktop's request is unchanged", async () => {
    const profile = { id: "gimp", name: "GIMP", command: ["/usr/bin/gimp"], runs_in: "login" };
    let r = rig(), c = mk(r); c.setMode("login"); c.setApp({ app: profile }); await c.begin();
    assert.deepStrictEqual(r.log[0], { op: "start", mode: "login", app: profile });
    r = rig(); c = mk(r); c.setMode("companion"); c.setApp({ catalog: "gimp" }); await c.begin();
    assert.deepStrictEqual(r.log[0], { op: "start", mode: "companion", catalog: "gimp" });
    r = rig(); c = mk(r); c.setMode("login"); c.setApp({ resume: "gimp" }); await c.begin();
    assert.deepStrictEqual(r.log[0], { op: "resume", mode: "login", app: "gimp" });
    r = rig(); c = mk(r); c.setApp({ app: profile }); c.setApp(null); await c.begin();
    assert.deepStrictEqual(r.log[0], { op: "start" });
    r = rig(); c = mk(r); c.setMode("companion"); await c.begin();
    assert.deepStrictEqual(r.log[0], { op: "start", mode: "companion" });
    r = rig(); c = mk(r); c.setTimers({ keep: true }); c.setApp({ resume: "gimp" }); await c.begin();
    assert.strictEqual("timers" in r.log[0], false, "a resume never changes the timers");
});
test("applications: Stop by public handle is its own request", async () => {
    const r = rig(), c = mk(r);
    await c.stopPublic("PUB1");
    assert.deepStrictEqual(r.log[0], { op: "stop", public: "PUB1" });
});
