// SPDX-License-Identifier: BSD-3-Clause
// The pop-out stream-delay adapters of selkies/selkies-shell.js (1.23.0): pure helpers, run in node. The behaviour against a real
// server and a real browser is tests/selkies-popout/harness.js (manual; its counts are in CHANGELOG.md).
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const shell = require("../../selkies/selkies-shell.js");
const ROOT = path.join(__dirname, "..", "..");
const read = (f) => fs.readFileSync(path.join(ROOT, f), "utf8");

const SETTINGS = JSON.stringify({ type: "server_settings", settings: {
    enable_resize: { locked: false, overridden: true, value: true }, audio_enabled: { locked: false, overridden: true, value: false },
    use_css_scaling: { locked: true, overridden: false, value: true }, use_cpu: { locked: false, overridden: false, value: true },
    framerate: { default: 60, max: 240, min: 8, overridden: true, value: [8, 240] }, mode: { overridden: true, value: "websockets" },
    clipboard_in_enabled: { value: true } } });

test("storagePrefix is the client's own key prefix (origin + pathname, unsafe characters -> _)", () => {
    assert.strictEqual(shell.storagePrefix("null", "/cockpit/@localhost/guac-rdp-selkies/index.html"), "null_cockpit__localhost_guac-rdp-selkies_index.html");
});

test("settingsSeeds: only booleans the server locks or overrides, under the client's storage names; nothing for any other message", () => {
    const seeds = shell.settingsSeeds(SETTINGS, "P");
    assert.deepStrictEqual(seeds, [["P_enable_resize", "true"], ["P_audio_enabled", "false"], ["P_useCssScaling", "true"]]);
    assert.deepStrictEqual(shell.settingsSeeds('{"type":"stream_info"}', "P"), []);
    assert.deepStrictEqual(shell.settingsSeeds("MODE websockets", "P"), []);
    assert.deepStrictEqual(shell.settingsSeeds('{"type":"server_settings","settings":', "P"), [], "a broken message seeds nothing");
    assert.deepStrictEqual(shell.settingsSeeds(JSON.stringify({ type: "x", settings: {} }), "P"), []);
});

test("seedSettings never overwrites a stored value and the client then finds nothing to sanitize", () => {
    const st = shell.memStorage();
    st.setItem("P_audio_enabled", "true");
    assert.strictEqual(shell.seedSettings(st, SETTINGS, "P"), 2);
    assert.strictEqual(st.getItem("P_audio_enabled"), "true");
    assert.strictEqual(st.getItem("P_enable_resize"), "true");
    assert.strictEqual(shell.seedSettings(st, SETTINGS, "P"), 0, "idempotent");
});

function rig(secs, hidden) {
    const timers = [], state = { hidden: hidden === true, calls: 0 };
    const wrap = shell.createHideDebounce(() => secs.v, () => state.hidden,
        (f, ms) => { const t = { f, ms, live: true }; timers.push(t); return t; }, (t) => { t.live = false; });
    const fn = wrap(() => { state.calls++; });
    return { state, timers, fire: () => timers.filter((t) => t.live).forEach((t) => { t.live = false; t.f(); }), ev: () => fn.call(null, {}) };
}

test("hide debounce: a quick hide/show never reaches the client as a hide; the show still does", () => {
    const secs = { v: 10 }, r = rig(secs);
    r.state.hidden = true; r.ev();
    assert.strictEqual(r.state.calls, 0);
    assert.strictEqual(r.timers.filter((t) => t.live)[0].ms, 10000);
    r.state.hidden = false; r.ev();
    assert.strictEqual(r.timers.filter((t) => t.live).length, 0, "the timer is cancelled");
    assert.strictEqual(r.state.calls, 1, "only the visible event (wake lock + keyframe) reaches the client");
});

test("hide debounce: still hidden after N seconds -> the client is told once; the show is passed on", () => {
    const secs = { v: 10 }, r = rig(secs);
    r.state.hidden = true; r.ev(); r.ev();            // a repeated event does not arm a second timer
    assert.strictEqual(r.timers.length, 1);
    r.fire(); assert.strictEqual(r.state.calls, 1);
    r.state.hidden = false; r.ev(); assert.strictEqual(r.state.calls, 2);
});

test("hide debounce: the timer does nothing when the page was shown without an event", () => {
    const r = rig({ v: 3 }); r.state.hidden = true; r.ev(); r.state.hidden = false; r.fire();
    assert.strictEqual(r.state.calls, 0);
});

test("hide debounce: 0 is upstream, -1 never pauses, null (not a pop-out) is upstream", () => {
    [0, null].forEach((v) => { const r = rig({ v }); r.state.hidden = true; r.ev(); assert.strictEqual(r.state.calls, 1); assert.strictEqual(r.timers.length, 0); });
    const r = rig({ v: -1 }); r.state.hidden = true; r.ev(); assert.strictEqual(r.timers.length, 0); assert.strictEqual(r.state.calls, 0);
    r.state.hidden = false; r.ev(); assert.strictEqual(r.state.calls, 1);
});

test("isHideHandler recognises the client's hide/show listener by its STOP_VIDEO, not the other visibility listeners", () => {
    assert.strictEqual(shell.isHideHandler(async () => { try { m.send(`STOP_VIDEO`); } catch (e) { /* x */ } }), true);
    assert.strictEqual(shell.isHideHandler(() => { document.visibilityState; }), false);
    assert.strictEqual(shell.isHideHandler("STOP_VIDEO"), false);
    const core = read("selkies-web/selkies-core.js"), i = core.indexOf("document.addEventListener(`visibilitychange`,async()=>{");
    assert.ok(i > 0 && core.slice(i, i + 4000).includes("STOP_VIDEO") && core.slice(i, i + 4000).includes("Tab is hidden, stopping video pipeline"));
    const others = [...core.matchAll(/addEventListener\(`visibilitychange`,([^,)]{1,12})\)/g)];
    others.forEach((m) => assert.ok(!/STOP_VIDEO/.test(m[1])));
});

test("/api/status is recognised for the document's own host only, and the local answer is what the server runs as", () => {
    const doc = "https://h:9090/cockpit/@localhost/guac-rdp-selkies/index.html?socket_worker=false";
    assert.strictEqual(shell.isStatusRequest("https://h:9090/cockpit/@localhost/guac-rdp-selkies/api/status", doc), true);
    assert.strictEqual(shell.isStatusRequest("api/status", doc), true);
    assert.strictEqual(shell.isStatusRequest("https://evil/api/status", doc), false);
    assert.strictEqual(shell.isStatusRequest("api/other", doc), false);
    assert.deepStrictEqual(JSON.parse(shell.STATUS_BODY), { current_mode: "websockets", enable_dual_mode: false });
    const start = read("selkies/edy-rdp-selkies-start.sh");
    assert.ok(/--mode=websockets --enable-dual-mode=false/.test(start), "the local answer must match the server flags");
});

test("classicInlineWorkers: the shipped clipboard worker becomes a classic blob worker; any other text is untouched", () => {
    const core = read("selkies-web/selkies-core.js"), out = shell.classicInlineWorkers(core);
    assert.ok(core.includes("import.meta.url") && !out.includes("import.meta.url"));
    assert.ok(out.includes("new Worker(t,{name:e?.name})") && !out.includes("{type:`module`,name:e?.name}"));
    const a = core.indexOf("var Tr=\""), b = core.indexOf("\",Er=");
    assert.ok(!/\b(import|export)\b/.test(core.slice(a, b)), "the worker source must stay free of import/export (it runs as a classic script)");
    assert.strictEqual(shell.classicInlineWorkers("let a=1"), "let a=1");
    // every view gets the decoder-output report (selkies/0030); beyond that an in-page view is byte for byte as shipped
    assert.strictEqual(shell.rewrite("selkies-core.js", core, {}), shell.reportDecoderOutput(core), "not a pop-out (rewrite without opts)");
    assert.strictEqual(shell.rewrite("selkies-core.js", core, {}, { popout: true }), shell.classicInlineWorkers(shell.reportDecoderOutput(core)));
});

test("self-posts targeting location.origin are recognised; '*', '/' and other targets are not", () => {
    assert.strictEqual(shell.isRefusedSelfPost("https://h:9090", "https://h:9090"), true);
    assert.strictEqual(shell.isRefusedSelfPost("https://h:9090", "null"), false);
    assert.strictEqual(shell.isRefusedSelfPost("*", "null"), false);
    assert.strictEqual(shell.isRefusedSelfPost("/", "null"), false);
    assert.strictEqual(shell.isRefusedSelfPost(undefined, "null"), false);
});

test("deliverSelfPost: async local MessageEvent with origin=location.origin, source=window, cloned data", async () => {
    const origin = "https://h:9090", got = [];
    const win = { location: { origin }, dispatchEvent(e) { got.push(e); return true; } };
    const Ev = class { constructor(type, init) { this.type = type; Object.assign(this, init); } };   // node's MessageEvent insists on a MessagePort source
    const msg = { type: "serverSettings", payload: { encoder: { locked: false } } };
    assert.strictEqual(shell.deliverSelfPost(win, msg, origin, null, Ev), true);
    assert.strictEqual(got.length, 0, "delivery is asynchronous");
    msg.payload.encoder.locked = true;                       // mutate after the post: the receiver must see the original
    await new Promise((r) => setTimeout(r, 5));
    assert.strictEqual(got.length, 1);
    const e = got[0];
    assert.strictEqual(e.type, "message"); assert.strictEqual(e.origin, origin); assert.strictEqual(e.source, win);
    assert.deepStrictEqual(e.data, { type: "serverSettings", payload: { encoder: { locked: false } } });
    assert.notStrictEqual(e.data, msg);
    assert.strictEqual(shell.deliverSelfPost(win, { a: 1 }, { targetOrigin: origin }, null, Ev), true, "options form");
    assert.strictEqual(shell.deliverSelfPost(win, { a: 1 }, "*"), false);
    assert.strictEqual(shell.deliverSelfPost(win, { a: 1 }, "https://other"), false);
    assert.strictEqual(shell.deliverSelfPost(win, { a: 1 }), false);
    await new Promise((r) => setTimeout(r, 5));
    assert.strictEqual(got.length, 2);
});

test("focus gate parks a focus() made before any user activation and performs it on the first gesture", () => {
    let active = false; const g = shell.createFocusGate(() => active), done = [];
    assert.strictEqual(g.park("el1"), true); assert.strictEqual(g.park("el2"), true);
    assert.strictEqual(g.activated((e) => done.push(e)), true);
    assert.deepStrictEqual(done, ["el2"], "the last parked element wins");
    assert.strictEqual(g.activated((e) => done.push(e)), false);
    active = true; assert.strictEqual(g.park("el3"), false, "after activation focus() is native");
});

test("the shell turns the adapters on only for a pop-out boot message", () => {
    const src = read("selkies/selkies-shell.js");
    assert.ok(/if \(m\.popout === true\)/.test(src) && /var cfg = \{ popout: false/.test(src));
    ["seedSettings(stand", "(cfg.popout || cfg.transport === \"webrtc\") && isStatusRequest", "cfg.popout ? cfg.hidePauseAfter : null", "cfg.popout && focusGate.park", "this === window && deliverSelfPost(window"].forEach((t) => assert.ok(src.includes(t), t));
});

test("selkies-ui.js: the pop-out frame also delegates screen-wake-lock, the in-page frame does not; the boot message carries the pause setting", () => {
    const src = read("selkies-ui.js");
    assert.ok(src.includes('(popout ? "; screen-wake-lock" : "")'));
    assert.ok(!/focus-without-user-activation[^\n]*setAttribute|setAttribute[^\n]*focus-without-user-activation/.test(src), "an unrecognised token would only add a console warning");
    assert.ok(src.includes("popout ? popoutBoot(boot) : boot"));      // (1.26.1: the WebRTC transport is added to whichever boot message that is)
});
