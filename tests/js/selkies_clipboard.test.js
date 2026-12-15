// SPDX-License-Identifier: BSD-3-Clause
// The pop-out clipboard bridge (1.24.0, patch selkies/0016): the shell's pure helpers (message assembly, set messages, the paste hold) and the
// page side (selkies-client.js createClipboardSync + the port bridge's clip messages). The behaviour against a real server and browser is
// tests/selkies-popout/harness.js (clip-* scenarios).
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const shell = require("../../selkies/selkies-shell.js");
const lib = require("../../selkies-client.js");
const b64 = (t) => Buffer.from(t, "utf8").toString("base64");

test("createClipAssembler: single message, chunked message, other mime and bad data are ignored", () => {
    const a = shell.createClipAssembler();
    assert.strictEqual(a.feed("clipboard," + b64("héllo 中")), "héllo 中");
    assert.strictEqual(a.feed("clipboard,"), null, "an empty clipboard is not a text");
    assert.strictEqual(a.feed("clipboard_reply,cr"), null);
    assert.strictEqual(a.feed("not a clipboard message"), null);
    const text = "xé".repeat(5000), bytes = Buffer.from(text, "utf8");
    assert.strictEqual(a.feed("clipboard_start,text/plain," + bytes.length), null);
    // chunk boundaries need not fall on a base64 quantum: each chunk is decoded on its own
    for (let o = 0; o < bytes.length; o += 1001) assert.strictEqual(a.feed("clipboard_data," + bytes.subarray(o, o + 1001).toString("base64")), null);
    assert.strictEqual(a.feed("clipboard_finish"), text);
    assert.strictEqual(a.feed("clipboard_start,image/png,10"), null);
    a.feed("clipboard_data," + b64("0123456789")); assert.strictEqual(a.feed("clipboard_finish"), null, "images stay with the client");
    assert.strictEqual(a.feed("clipboard_start,text/plain," + (shell.CLIP_MAX + 1)), null);
    assert.strictEqual(a.feed("clipboard_finish"), null, "over the cap");
    a.feed("clipboard_start,text/plain,3"); a.feed("clipboard_data,@@@@"); assert.strictEqual(a.feed("clipboard_finish"), null, "bad base64");
    a.feed("clipboard_start,text/plain,2"); a.feed("clipboard_data," + Buffer.from([0xff, 0xfe]).toString("base64")); assert.strictEqual(a.feed("clipboard_finish"), null, "not UTF-8");
});

test("clipSetMessages: cw for small texts, cws/cwd/cwe from 192 KiB, nothing for empty or over 1 MiB", () => {
    assert.deepStrictEqual(shell.clipSetMessages("aé", 7), ["cw," + b64("aé")]);
    assert.deepStrictEqual(shell.clipSetMessages("", 7), []);
    assert.deepStrictEqual(shell.clipSetMessages("x".repeat(shell.CLIP_MAX + 1), 7), []);
    const big = "yé".repeat(150000), m = shell.clipSetMessages(big, 42), raw = Buffer.from(big, "utf8");
    assert.ok(m[0] === "cws,42," + raw.length && m[m.length - 1] === "cwe,42" && m.length >= 4);
    const back = Buffer.concat(m.slice(1, -1).map((x) => { assert.ok(x.startsWith("cwd,42,")); return Buffer.from(x.slice(7), "base64"); }));
    assert.strictEqual(back.toString("utf8"), big);
    assert.ok(m.slice(1, -2).every((x) => Buffer.from(x.slice(7), "base64").length === 192 * 1024), "full chunks are a multiple of 3 bytes: no padding mid-stream");
    assert.strictEqual(shell.clipSetMessages("x".repeat(shell.CLIP_MAX), 1).length > 1, true, "exactly at the cap is still sent");
});

test("isPasteKey: Ctrl/Cmd+V and Shift+Insert, never with Alt, never a keyup", () => {
    const k = (o) => Object.assign({ type: "keydown", code: "", ctrlKey: false, metaKey: false, shiftKey: false, altKey: false }, o);
    assert.ok(shell.isPasteKey(k({ code: "KeyV", ctrlKey: true })));
    assert.ok(shell.isPasteKey(k({ code: "KeyV", metaKey: true })));
    assert.ok(shell.isPasteKey(k({ code: "KeyV", ctrlKey: true, shiftKey: true })));
    assert.ok(shell.isPasteKey(k({ code: "Insert", shiftKey: true })));
    assert.ok(!shell.isPasteKey(k({ code: "KeyV" })));
    assert.ok(!shell.isPasteKey(k({ code: "KeyV", ctrlKey: true, altKey: true })));
    assert.ok(!shell.isPasteKey(k({ code: "Insert" })));
    assert.ok(!shell.isPasteKey(k({ code: "Insert", shiftKey: true, ctrlKey: true })));
    assert.ok(!shell.isPasteKey(k({ code: "KeyC", ctrlKey: true })));
    assert.ok(!shell.isPasteKey(k({ type: "keyup", code: "KeyV", ctrlKey: true })));
});

function gate(extra) {
    let t = 0, nid = 1; const timers = [], replayed = []; let resolveReq = null, requests = 0;
    const o = Object.assign({
        request: () => { requests++; return new Promise((r) => { resolveReq = r; }); },
        now: () => t, setTimer: (f, ms) => { const id = nid++; timers.push({ id, f, at: t + ms }); return id; },
        clearTimer: (id) => { const i = timers.findIndex((x) => x.id === id); if (i >= 0) timers.splice(i, 1); },
        replay: (ev) => replayed.push(ev.n), maxMs: 400, freshMs: 300
    }, extra);
    return { g: shell.createPasteGate(o), replayed, advance(ms) { t += ms; timers.sort((a, b) => a.at - b.at); while (timers.length && timers[0].at <= t) timers.shift().f(); },
             done() { resolveReq(); return new Promise((r) => setImmediate(r)); }, requests: () => requests };
}
const paste = (n) => ({ n, type: "keydown", code: "KeyV", ctrlKey: true });
const other = (n, type, code) => ({ n, type: type || "keydown", code: code || "KeyA" });

test("createPasteGate: a paste key is held with the keys behind it, replayed in order once the clipboard has reached the session", async () => {
    const r = gate();
    assert.strictEqual(r.g.key(other(1)), false, "an ordinary key is never held");
    assert.strictEqual(r.g.key(paste(2)), true);
    assert.strictEqual(r.g.key(other(3, "keyup", "KeyV")), true, "held while the paste is held");
    assert.strictEqual(r.g.key(other(4, "keyup", "ControlLeft")), true);
    assert.deepStrictEqual(r.replayed, []);
    await r.done();
    assert.deepStrictEqual(r.replayed, [2, 3, 4]);
    assert.strictEqual(r.g.holding(), false);
    assert.strictEqual(r.g.key(other(5)), false);
});

test("createPasteGate: the hold ends at maxMs when the page never answers; a failed request releases at once", async () => {
    const r = gate();
    r.g.key(paste(1)); r.advance(399); assert.deepStrictEqual(r.replayed, []);
    r.advance(2); assert.deepStrictEqual(r.replayed, [1]);
    const f = gate({ request: () => Promise.reject(new Error("x")) });
    f.g.key(paste(9)); await new Promise((x) => setImmediate(x)); assert.deepStrictEqual(f.replayed, [9]);
});

test("createPasteGate: a prefetch (Ctrl pressed, window focus) is waited for; a fresh answer lets the paste straight through", async () => {
    const r = gate();
    r.g.prefetch(); assert.strictEqual(r.requests(), 1);
    assert.strictEqual(r.g.key(paste(1)), true, "the running request is waited for, not repeated");
    assert.strictEqual(r.requests(), 1);
    await r.done(); assert.deepStrictEqual(r.replayed, [1]);
    r.advance(100);
    assert.strictEqual(r.g.key(paste(2)), false, "answered 100 ms ago: not asked again");
    r.advance(300);
    assert.strictEqual(r.g.key(paste(3)), true, "stale: asked again");
    assert.strictEqual(r.requests(), 2);
});

// ---- page side ---------------------------------------------------------------------------------------------------------
function page(opts) {
    opts = opts || {};
    const posted = [], states = []; let t = 1e6, local = opts.local === undefined ? "" : opts.local, focus = opts.focus !== false, enabled = opts.enabled !== false;
    const nav = { writes: [], async readText() { if (opts.readErr) { const e = new Error("no"); e.name = opts.readErr; throw e; } return local; },
                  async writeText(x) { if (opts.writeErr) { const e = new Error("no"); e.name = opts.writeErr; throw e; } this.writes.push(x); local = x; } };
    const sync = lib.createClipboardSync({ enabled: () => enabled, nav: opts.nonav ? null : nav, hasFocus: () => focus, post: (m) => posted.push(m), onState: (s) => states.push(s), now: () => t });
    sync.refresh();
    return { sync, nav, posted, states, setFocus: (f) => { focus = f; }, setEnabled: (e) => { enabled = e; sync.refresh(); }, setLocal: (x) => { local = x; }, tick: (ms) => { t += ms; } };
}
const settle = () => new Promise((r) => setImmediate(r));

test("page: a session clipboard text is written to the browser; while the window is unfocused it waits for focus", async () => {
    const p = page({ focus: false });
    assert.deepStrictEqual(p.states, ["on"]);
    await p.sync.out("from the session");
    assert.deepStrictEqual(p.nav.writes, []); assert.strictEqual(p.sync.pending(), true);
    p.setFocus(true); await p.sync.focus();
    assert.deepStrictEqual(p.nav.writes, ["from the session"]); assert.strictEqual(p.sync.pending(), false);
});

test("page: the session's repeat of its clipboard after our own set is not written again; a later copy of the same text is", async () => {
    const p = page({ local: "" });
    await p.sync.out("A"); assert.deepStrictEqual(p.nav.writes, ["A"]);
    await p.sync.out("A"); assert.deepStrictEqual(p.nav.writes, ["A"], "echo within 3 s");
    p.tick(5000); await p.sync.out("A"); assert.deepStrictEqual(p.nav.writes, ["A", "A"]);
});

test("page: need -> clip-set with the text when it changed, clip-none when it is the same, empty, over 1 MiB or off", async () => {
    const p = page({ local: "local one" });
    await p.sync.need(1); assert.deepStrictEqual(p.posted.pop(), { t: "clip-set", seq: 1, text: "local one" });
    await p.sync.need(2); assert.strictEqual(p.posted.pop().t, "clip-none", "already sent");
    p.setLocal(""); await p.sync.need(3); assert.strictEqual(p.posted.pop().t, "clip-none");
    p.setLocal("z".repeat(lib.CLIP_MAX + 1)); await p.sync.need(4); assert.strictEqual(p.posted.pop().t, "clip-none");
    p.setLocal("é".repeat(lib.CLIP_MAX / 2 + 1)); await p.sync.need(5); assert.strictEqual(p.posted.pop().t, "clip-none", "the cap is in bytes");
    p.setLocal("new"); p.setEnabled(false); await p.sync.need(6); assert.deepStrictEqual(p.posted.pop(), { t: "clip-none", seq: 6, why: "off" });
    await p.sync.out("remote"); assert.deepStrictEqual(p.nav.writes, [], "off: nothing is written either");
    assert.deepStrictEqual(p.states, ["on", "off"]);
});

test("page: a refused read is reported once as denied, answered with clip-none, and clears when a read works again", async () => {
    const p = page({ readErr: "NotAllowedError" });
    await p.sync.need(1);
    assert.strictEqual(p.posted.pop().why, "denied"); assert.deepStrictEqual(p.states, ["on", "denied"]);
    await p.sync.need(2); assert.deepStrictEqual(p.states, ["on", "denied"], "no repeat of the state");
    const q = page({ readErr: "NotAllowedError", focus: false });
    await q.sync.need(1); assert.strictEqual(q.posted.pop().why, "unfocused"); assert.deepStrictEqual(q.states, ["on"], "an unfocused page is not a permission denial");
    const nav = page({ nonav: true }); assert.deepStrictEqual(nav.states, ["unsupported"]);
    await nav.sync.need(1); assert.strictEqual(nav.posted.pop().why, "unsupported");
});

test("page: a write refused inside a gesture is a denial; outside one it waits", async () => {
    const p = page({ writeErr: "NotAllowedError" });
    await p.sync.out("t"); assert.deepStrictEqual(p.states, ["on"]); assert.strictEqual(p.sync.pending(), true);
    await p.sync.focus(); assert.deepStrictEqual(p.states, ["on", "denied"]); assert.strictEqual(p.sync.pending(), false);
});

test("port bridge: clip messages need onClip; they are validated; an oversize text is dropped, not a violation", () => {
    const sent = [], viol = [];
    const mk = (opts) => { const port = { postMessage(m) { sent.push(m); }, close() {}, onmessage: null }; const b = lib.createPortBridge({ openStream() { return { send() {}, close() {} }; } }, port, Object.assign({ onViolation: (w) => viol.push(w) }, opts)); return { port, b }; };
    const got = [];
    const a = mk({ onClip: (k, m) => got.push([k, m.text, m.seq]) });
    a.port.onmessage({ data: { t: "clip-out", text: "hi" } });
    a.port.onmessage({ data: { t: "clip-need", seq: 3 } });
    a.port.onmessage({ data: { t: "clip-gesture" } });
    a.port.onmessage({ data: { t: "clip-out", text: "x".repeat(lib.CLIP_MAX + 1) } });
    assert.deepStrictEqual(got, [["out", "hi", undefined], ["need", undefined, 3], ["gesture", undefined, undefined]]);
    assert.deepStrictEqual(viol, []);
    a.b.post({ t: "clip-state", on: false }); assert.deepStrictEqual(sent.pop(), { t: "clip-state", on: false });
    a.port.onmessage({ data: { t: "clip-out", text: 5 } }); assert.deepStrictEqual(viol, ["bad clip"]);
    const b = mk({}); b.port.onmessage({ data: { t: "clip-out", text: "hi" } }); assert.deepStrictEqual(viol.slice(1), ["unknown message type"], "no clipboard bridge, no clip messages");
    const c = mk({ onClip() {} }); c.port.onmessage({ data: { t: "clip-need", seq: 0 } }); assert.strictEqual(viol.pop(), "bad clip");
});

test("the clipboard sources never log: no console / trace call in the bridge code", () => {
    const root = path.join(__dirname, "..", "..");
    const grab = (file, from, to) => { const s = fs.readFileSync(path.join(root, file), "utf8"); const i = s.indexOf(from), j = s.indexOf(to, i); assert.ok(i >= 0 && j > i); return s.slice(i, j); };
    const parts = [grab("selkies-client.js", "function createClipboardSync", "var api = {"), grab("selkies/selkies-shell.js", "// ---- 3a. the clipboard bridge", "// ---- 3b. mouse capture"),
                   grab("selkies-ui.js", "var clipSync = null", "function randomNonce")];
    parts.forEach((p) => assert.ok(!/console\.|trace\(|setStatus\(/.test(p.replace(/\/\/.*$/gm, "")), "a log call in the clipboard code"));
});
