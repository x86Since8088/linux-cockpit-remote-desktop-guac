// SPDX-License-Identifier: BSD-3-Clause
// The decoder watchdog's output report (selkies/0030) and the fallback this window remembers (selkies/0031).
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs"), path = require("path");
const shell = require("../../selkies/selkies-shell.js");
const lib = require("../../selkies-client.js");
const ROOT = path.join(__dirname, "..", "..");
const read = (f) => fs.readFileSync(path.join(ROOT, f), "utf8");
const core = read("selkies-web/selkies-core.js");
const P = "frame", tick = (f) => f();

test("0030: the shipped client has the one place the shell rewrites, and the page counts what it adds as output", () => {
    assert.strictEqual(core.split(shell.PRESENT_ANCHOR).length - 1, 1);
    assert.notStrictEqual(shell.reportDecoderOutput(core), core);
    assert.ok(core.includes("(t.presents||0)>0&&(Ve=performance.now())"));
    assert.strictEqual(shell.reportDecoderOutput("nothing here"), "nothing here");
    assert.ok(shell.rewrite("selkies-core.js", core, {}).includes("self.__edyAliveAt"), "applied by the module rewrite, pop-out or not");
});

test("0030: an output is reported at most once a second, and not when the worker reads the socket (it has its own timer)", () => {
    const added = shell.reportDecoderOutput(shell.PRESENT_ANCHOR).replace("presentedFrames++;", "").replace("if (statsOpen) noteDecoded(f);", "");
    const run = new Function("self", "performance", "wirePort", added), posted = [], self = { postMessage: (m) => posted.push(m) };
    let now = 5000;
    const clock = { now: () => now };
    for (; now < 8000; now += 33) run(self, clock, null);
    assert.strictEqual(posted.length, 3);
    assert.deepStrictEqual(posted[0], { type: "wireStats", gen: -1, chunks: 0, frames: 0, lastId: -1, presents: 1, rows: null });
    now += 5000; run(self, clock, {});
    assert.strictEqual(posted.length, 3, "with a socket port nothing is added");
});

function frame(saved, fallback) {                         // one frame's storage, as the shell sets it up
    const local = shell.memStorage(), session = shell.memStorage(), sent = [];
    shell.applyDefaults(local, saved, P);
    shell.applyFallback(local, fallback, P);
    shell.watchFallback(local, session, P, (m) => sent.push(m), tick);
    return { local, session, sent };
}
function noDecoder(f, to) {                               // the client's Ea(): remember the pick, mark the tab, switch
    f.local.setItem(P + "_encoder_pick", f.local.getItem(P + "_encoder"));
    f.local.setItem(P + "_encoder", to);
    f.session.setItem(P + "_encoder_pick_tab", "2026-12-29T00:00:00Z no decoder for h265enc");
}
function crash(f, n, to) {                                // the client's Cl(): count, switch, then the reason
    f.local.setItem(P + "_crash_count", String(n));
    f.local.setItem(P + "_encoder_pick", f.local.getItem(P + "_encoder"));
    f.local.setItem(P + "_encoder", to);
    f.session.setItem(P + "_encoder_pick_tab", "2026-12-29T00:00:00Z decoder crash " + n + " in this browser (no_output)");
}
const SAVED = [["encoder", "h265enc"]];

test("0031: the fallback is carried into the next frame; a saved encoder that failed is not forced again", () => {
    const mem = lib.createFallbackMemory();
    let f = frame(SAVED, mem.apply({}).fallback);
    assert.strictEqual(f.local.getItem(P + "_encoder"), "h265enc");
    noDecoder(f, "h264enc");
    const note = mem.report(f.sent.at(-1));
    assert.strictEqual(note, "This window streams with the H.264 encoder: this browser cannot decode H.265.");
    f = frame(SAVED, mem.apply({}).fallback);
    assert.strictEqual(f.local.getItem(P + "_encoder"), "h264enc");
    assert.ok(Object.keys(f.local).includes(P + "_encoder"), "shown, so the first SETTINGS message carries it");
    // another saved encoder that never failed is honoured
    f = frame([["encoder", "av1enc"]], mem.apply({}).fallback);
    assert.strictEqual(f.local.getItem(P + "_encoder"), "av1enc");
});

test("0031: the crash count survives the reload, so the loop ends at jpeg; the user is told once per outcome", () => {
    const mem = lib.createFallbackMemory(), notes = [];
    for (let n = 1; n <= 3; n++) {
        const f = frame(SAVED, mem.apply({}).fallback), before = Number(f.local.getItem(P + "_crash_count")) || 0;
        assert.strictEqual(before, n - 1);
        crash(f, before + 1, before + 1 >= 3 ? "jpeg" : "h264enc");
        notes.push(mem.report(f.sent.at(-1)));
        assert.strictEqual(mem.report(f.sent.at(-1)), null, "the same outcome is not told twice");
    }
    const last = frame(SAVED, mem.apply({}).fallback);
    assert.strictEqual(last.local.getItem(P + "_encoder"), "jpeg");
    assert.ok(notes[2].includes("JPEG") && notes[2].includes("video decoder failed"));
});

test("0031: a healthy picture clears the remembered crash count and keeps the encoder", () => {
    const mem = lib.createFallbackMemory();
    let f = frame(SAVED, mem.apply({}).fallback);
    crash(f, 1, "h264enc"); mem.report(f.sent.at(-1));
    f = frame(SAVED, mem.apply({}).fallback);
    f.local.removeItem(P + "_crash_count");
    assert.strictEqual(mem.report(f.sent.at(-1)), null);
    assert.deepStrictEqual(mem.apply({}).fallback, { use: "h264enc", failed: ["h265enc"], crashes: 0 });
});

test("0031: the frame ignores a bad boot value; the page refuses a bad report", () => {
    const st = shell.memStorage();
    for (const bad of [null, 1, { use: "evil", failed: [] }, { use: "jpeg", failed: "h265enc" }, { use: 5, failed: [], crashes: 1e9 }]) shell.applyFallback(st, bad, P);
    assert.strictEqual(st.getItem(P + "_encoder"), null);
    assert.strictEqual(st.getItem(P + "_crash_count"), null);
    const mem = lib.createFallbackMemory();
    const ok = { use: "h264enc", failed: "h265enc", why: "crash", crashes: 1 };
    for (const bad of [{ use: "x" }, { failed: "<b>" }, { why: "because" }, { crashes: -1 }, { crashes: 1.5 }, { why: "healthy" }])
        assert.strictEqual(mem.report(Object.assign({}, ok, bad)), null);
    assert.deepStrictEqual(mem.apply({ t: "boot" }), { t: "boot", fallback: { use: null, failed: [], crashes: 0 } });
});

function bridge() {
    const got = [], violations = [], port = { postMessage() {}, close() {} };
    lib.createPortBridge({ openStream() {} }, port, { onFallback: (m) => got.push(m), onViolation: (w) => violations.push(w) });
    return { send: (data) => port.onmessage && port.onmessage({ data }), got, violations };
}

test("0031: the port passes only the four validated fields; anything else closes the bridge", () => {
    let b = bridge();
    b.send({ t: "fallback", use: "h264enc", failed: "", why: "no-decoder", crashes: 0, extra: "x" });
    assert.deepStrictEqual(b.got, [{ use: "h264enc", failed: "", why: "no-decoder", crashes: 0 }]);
    b = bridge();
    b.send({ t: "fallback", use: "h264enc", failed: "", why: "no-decoder", crashes: "1" });
    assert.deepStrictEqual(b.got, []);
    assert.deepStrictEqual(b.violations, ["bad fallback"]);
});

test("0031: wiring: reports only when the boot message asked, and the window's memory is in the boot message and the status line", () => {
    assert.ok(/if \(m\.fallback && typeof m\.fallback === "object"\) \{[\s\S]{0,300}watchFallback\(/.test(read("selkies/selkies-shell.js")));
    const ui = read("selkies-ui.js");
    assert.ok(/bootMsg = fallbacks\.apply\(bootMsg\)/.test(ui) && /onFallback: onFallback/.test(ui));
    assert.ok(/env\.setStatus\(fallbackText \|\|/.test(ui));
    assert.ok(read("selkies-web/index.html").includes("upstream-patch: selkies/0030"), "the shipped shell is rebuilt");
});
