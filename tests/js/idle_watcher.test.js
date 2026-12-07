// SPDX-License-Identifier: BSD-3-Clause
// Cleanup warnings (selkies-client.js createIdleWatcher), the schema's texts and the per-session timer fields.
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const lib = require("../../selkies-client.js");
const form = require("../../sessionform.js");
const SCHEMA = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "schema", "session-types.json"), "utf8"));
const T = SCHEMA["x-idle"];

function mode(over) {
    return Object.assign({ available: true, idle_ttl: 900, idle_left: 900, warn: false, keep: false, input_ttl: 0, input_left: null,
                           input_warn: false, life_ttl: 0, life_left: null, life_warn: false }, over || {});
}
function rig() {
    const r = { answer: { ok: true, sessions: { login: true, companion: false }, modes: { login: mode(), companion: mode({ idle_left: null }) } },
                toasts: [], ran: [], reconnects: [], summaries: [], timers: [], clock: 0 };
    r.timerFns = [];
    r.w = lib.createIdleWatcher({
        text: T,
        probe: () => Promise.resolve(JSON.parse(JSON.stringify(r.answer))),
        toast: (key, text, action, run) => {
            const t = { key, text, action, run, closed: false, updates: [], update(x) { this.text = x; this.updates.push(x); }, close() { this.closed = true; } };
            r.toasts.push(t); return t;
        },
        reconnect: (m) => r.reconnects.push(m),
        onPoll: (s) => r.summaries.push(s),
        setTimeout: (f, ms) => { r.timers.push(ms); r.timerFns.push(f); return r.timerFns.length; },
        clearTimeout: () => {}
    });
    return r;
}
const open = (r) => r.toasts.filter((t) => !t.closed);

test("a disconnected desktop in warning gets ONE toast, updated in place", async () => {
    const r = rig();
    r.answer.modes.login = mode({ idle_left: 290, warn: true });
    await r.w.poll(); await r.w.poll();
    assert.strictEqual(r.toasts.length, 1);
    assert.strictEqual(r.toasts[0].text, "Your This login desktop will be removed in 5 min. Reconnect to keep it.");
    assert.strictEqual(r.toasts[0].action, "Reconnect");
    r.answer.modes.login = mode({ idle_left: 170, warn: true });
    await r.w.poll();
    assert.strictEqual(r.toasts.length, 1);
    assert.strictEqual(r.toasts[0].text, "Your This login desktop will be removed in 3 min. Reconnect to keep it.");
    assert.ok(!/lost/.test(r.toasts[0].text));                      // nothing in login/companion is lost-on-cleanup today
});

test("the warning toast lists 'Everything in it is lost.' only for a mode the schema says loses everything", async () => {
    const t2 = JSON.parse(JSON.stringify(T)); t2.modes.login.lostOnCleanup = true;
    const texts = [];
    const w = lib.createIdleWatcher({ text: t2, probe: () => Promise.resolve({ ok: true, sessions: { login: true }, modes: { login: mode({ idle_left: 60, warn: true }) } }),
        toast: (k, text) => { texts.push(text); return { update() {}, close() {} }; }, reconnect() {} });
    await w.poll();
    assert.ok(texts[0].endsWith(" Everything in it is lost."), texts[0]);
    assert.strictEqual(SCHEMA["x-idle"].modes.login.lostOnCleanup, false); assert.strictEqual(SCHEMA["x-idle"].modes.companion.lostOnCleanup, false);
});

test("Reconnect runs the page's Connect for that mode", async () => {
    const r = rig();
    r.answer.sessions.companion = true;
    r.answer.modes.companion = mode({ idle_left: 100, warn: true });
    await r.w.poll();
    assert.strictEqual(open(r)[0].text.startsWith("Your Separate account desktop"), true);
    open(r)[0].run();
    assert.deepStrictEqual(r.reconnects, ["companion"]);
});

test("no toast while attached (idle_left null), and the toast closes when the desktop is reconnected or gone", async () => {
    const r = rig();
    r.answer.modes.login = mode({ idle_left: null, warn: false });
    await r.w.poll(); assert.strictEqual(r.toasts.length, 0);
    r.answer.modes.login = mode({ idle_left: 120, warn: true });
    await r.w.poll(); assert.strictEqual(open(r).length, 1);
    r.answer.modes.login = mode({ idle_left: null, warn: false });   // reconnected
    await r.w.poll(); assert.strictEqual(open(r).length, 0);
    r.answer.modes.login = mode({ idle_left: 100, warn: true });     // a NEW warning period: a new toast
    await r.w.poll(); assert.strictEqual(r.toasts.length, 2);
    r.answer.sessions.login = false;                                  // removed
    await r.w.poll(); assert.strictEqual(open(r).length, 0);
});

test("takeLeft: the last seen time left for the reconnect status line", async () => {
    const r = rig();
    r.answer.modes.login = mode({ idle_left: 170, warn: true });
    await r.w.poll();
    assert.strictEqual(r.w.takeLeft("login"), 170);
    assert.strictEqual(r.w.takeLeft("login"), null);                  // taken once
    assert.strictEqual(r.w.reconnectedText(170), "Reconnected; the desktop had 3 min left.");
    r.answer.modes.login = mode({ idle_left: null }); await r.w.poll();
    assert.strictEqual(r.w.takeLeft("login"), null);                  // attached or unknown
});

test("polls every 30 s, every 10 s while any desktop is in warning", async () => {
    const r = rig();
    r.w.start(); await new Promise((x) => setImmediate(x));
    assert.deepStrictEqual(r.timers, [30000]);
    r.answer.modes.login = mode({ idle_left: 100, warn: true });
    r.timerFns[0](); await new Promise((x) => setImmediate(x));
    assert.deepStrictEqual(r.timers, [30000, 10000]);
    r.w.stop();
});

test("input-idle warning is shown while connected, with the idle minutes; it closes on input", async () => {
    const r = rig();
    r.answer.modes.login = mode({ idle_left: null, input_ttl: 1800, input_left: 240, input_warn: true });
    await r.w.poll();
    assert.strictEqual(r.toasts.length, 1);
    assert.strictEqual(r.toasts[0].text, "No input for 26 min; this This login desktop will be removed in 4 min. Move the mouse to keep it.");
    assert.strictEqual(r.toasts[0].action, null);
    r.answer.modes.login = mode({ idle_left: null, input_ttl: 1800, input_left: 1790, input_warn: false });
    await r.w.poll(); assert.strictEqual(open(r).length, 0);
});

test("lifetime warning, and Keep Running: no idle or disconnected warning, a badge flag instead", async () => {
    const r = rig();
    r.answer.modes.login = mode({ keep: true, idle_left: null, life_ttl: 7200, life_left: 200, life_warn: true });
    await r.w.poll();
    assert.strictEqual(r.toasts.length, 1);
    assert.strictEqual(r.toasts[0].text, "Your This login desktop reaches its maximum lifetime in 4 min and will be removed.");
    assert.deepStrictEqual(r.summaries[r.summaries.length - 1], { keep: { login: true } });
});

test("countdown text comes from the schema", () => {
    assert.strictEqual(lib.createIdleWatcher({ text: T, probe() {}, toast() {}, reconnect() {} }).fill(T.countdown, { minutes: 12 }), "removed in 12 min");
    assert.strictEqual(T.note.replace("{duration}", "60 min"), "Idle cleanup: 60 min after disconnect");
});

test("timer fields: minutes in, seconds out, empty = default, validated from the schema", () => {
    const st = (o) => Object.assign({ keep: false, tdisc: "", tinput: "", tlife: "" }, o);
    assert.deepStrictEqual(form.timersRequest(SCHEMA, st({})), { errors: {}, timers: { keep: false, disconnected: 0, input: 0, lifetime: 0 } });
    assert.deepStrictEqual(form.timersRequest(SCHEMA, st({ keep: true, tdisc: "120", tinput: " 30 ", tlife: "0" })).timers,
        { keep: true, disconnected: 7200, input: 1800, lifetime: 0 });
    ["abc", "-5", "1.5", "10081", "999999"].forEach((v) => assert.ok(form.timersRequest(SCHEMA, st({ tlife: v })).errors.tlife, v));
    assert.ok(form.timersRequest(SCHEMA, st({ tdisc: "x" })).errors.tdisc);
});

test("the timer fields are part of the Isolated + Selkies form only", () => {
    const facts = { "selkies.installed": true, "selkies.usable": true };
    const vis = (target, streaming) => form.evaluate(SCHEMA, { target, streaming, companion: false }, facts).fields.timers.visible;
    assert.strictEqual(vis("isolated", "selkies"), true);
    assert.strictEqual(vis("isolated", "guac"), false);
    assert.strictEqual(vis("remote", "guac"), false);
    assert.strictEqual(form.evaluate(SCHEMA, { target: "isolated", streaming: "selkies" }, {}).fields.timers.visible, false);   // Selkies not installed
});
