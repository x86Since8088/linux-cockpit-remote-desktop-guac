// SPDX-License-Identifier: BSD-3-Clause
// Saved Selkies defaults (the Selkies tab): the schema against the Session form and the real server's settings, validation of the
// untrusted file, the precedence on the form, the store's conflict detection, the seeding of the client's storage, and the wiring.
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const ROOT = path.join(__dirname, "..", "..");
const read = (f) => fs.readFileSync(path.join(ROOT, f), "utf8");
const json = (f) => JSON.parse(read(f));
const D = require("../../selkies-defaults.js");
const shell = require("../../selkies/selkies-shell.js");
const OWN = json("schema/selkies-defaults.json"), SESSION = json("schema/session-types.json");
const SERVER = json("tests/js/fixtures/selkies-server-settings.json").settings;
const FIELDS = D.fields(OWN, SESSION), field = (n) => FIELDS.find((f) => f.name === n);

// ---- the schema -------------------------------------------------------------------------------------------
test("schema: Session fields take their names, options, limits and help from session-types.json", () => {
    ["open_in", "hide_pause_after", "connection", "transport"].forEach((n) => {
        assert.deepStrictEqual(field(n).options.map((o) => o[0]), SESSION.properties[n].enum, n);
        assert.deepStrictEqual(field(n).options.map((o) => o[1]), SESSION.properties[n].enum.map((v) => SESSION["x-fields"][n].optionLabels[v]), n + " labels");
        assert.strictEqual(field(n).help, SESSION.properties[n].description);
        assert.strictEqual(field(n).builtin, SESSION.properties[n].default);
    });
    ["tdisc", "tinput", "tlife"].forEach((n) => assert.deepStrictEqual([field(n).min, field(n).max], [SESSION.properties[n]["x-min"], SESSION.properties[n]["x-max"]], n));
    assert.deepStrictEqual(field("resolution").options.map((o) => o[0]), SESSION.properties.resolution.enum);
});
test("schema: stream options, ranges and built-ins agree with what the real server announces; nothing offered is locked", () => {
    const serverName = { hidpi: "use_css_scaling", resolution: "manual_resolution" };
    FIELDS.filter((f) => f.group === "stream").forEach((f) => {
        const s = SERVER[serverName[f.name] || f.name];
        assert.ok(s, f.name + ": not in the server's settings");
        assert.ok(s.locked !== true, f.name + " is locked");
        if (f.type === "int") {
            assert.deepStrictEqual([f.min, f.max], [s.min, s.max], f.name);
            assert.strictEqual(f.builtin, s.default, f.name + " built-in");
        } else if (f.type === "enum" && s.allowed) {
            assert.deepStrictEqual(f.options.map((o) => o[0]), s.allowed, f.name);
            if (f.builtin !== null) assert.ok(s.allowed.includes(f.builtin));
        }
        if (f.type === "bool") assert.strictEqual(f.builtin, f.invert ? !s.value : s.value, f.name + " built-in");
    });
});
test("schema: the encoder list is the start script's allow-list, first entry = built-in", () => {
    const list = /\n\s*encoders=([a-z0-9,]+)\n/.exec(read("selkies/edy-rdp-selkies-start.sh"))[1].split(",");
    assert.deepStrictEqual(field("encoder").options.map((o) => o[0]), list);
    assert.strictEqual(field("encoder").builtin, list[0]);
});
test("schema: it holds no credential, host or token field", () => {
    FIELDS.forEach((f) => assert.ok(!/pass|user|host|token|key|secret|^port$/i.test(f.name), f.name));
});

// ---- the untrusted file -----------------------------------------------------------------------------------
const doc = (session, stream) => JSON.stringify({ version: 1, session: session || {}, stream: stream || {} });
test("validate: good values pass; each bad key is dropped and named, the rest survive", () => {
    const r = D.parse(OWN, SESSION, doc({ open_in: "popout", clipboard: false, tdisc: 30, connection: "turbo", pass: "x", tinput: 0, tlife: 1.5, companion: "yes" },
        { encoder: "h265enc", framerate: 500, video_crf: "25", evil: 1, use_cpu: false, resolution: "1x1", scaling_dpi: "144", __proto__x: 2 }));
    assert.strictEqual(r.error, null);
    assert.deepStrictEqual(r.values.session, { open_in: "popout", clipboard: false, tdisc: 30 });
    assert.deepStrictEqual(r.values.stream, { encoder: "h265enc", use_cpu: false, scaling_dpi: "144" });
    ["session.connection", "session.pass", "session.tinput", "session.tlife", "session.companion", "stream.framerate", "stream.video_crf", "stream.evil", "stream.resolution"]
        .forEach((k) => assert.ok(r.ignored.includes(k), k));
});
test("validate: a key in the wrong group, prototype names and unknown top-level keys are ignored", () => {
    const r = D.parse(OWN, SESSION, '{"version":1,"session":{"encoder":"h264enc","__proto__":{"a":1},"constructor":"x"},"stream":[],"host":"h"}');
    assert.deepStrictEqual(r.values, { session: {}, stream: {} });
    assert.ok(r.ignored.includes("session.encoder") && r.ignored.includes("session.constructor") && r.ignored.includes("stream") && r.ignored.includes("host"));
    assert.strictEqual({}.a, undefined);
});
test("validate: a bad file is no defaults plus a reason, never a throw", () => {
    [["{", "not-json"], ["[]", "not-object"], ["null", "not-object"], ['{"version":2}', "version"], ["{}", "version"], ["x".repeat(20000), "too-large"]].forEach(([t, e]) => {
        const r = D.parse(OWN, SESSION, t);
        assert.strictEqual(r.error, e, t.slice(0, 20));
        assert.deepStrictEqual(r.values, { session: {}, stream: {} });
        assert.ok(D.note(r).length > 0);
    });
    assert.strictEqual(D.parse(OWN, SESSION, null).error, null, "no file yet");
});

// ---- the store --------------------------------------------------------------------------------------------
function fakeCockpit(files, opts) {
    const log = [], state = { rev: 1 };
    const tagOf = (p) => (p in files ? "t" + files[p].rev : "-");
    return { log, files,
        user: () => Promise.resolve({ home: "/home/t" }),
        spawn: (argv, o) => { log.push(argv.join(" ")); assert.ok(!o.superuser, "never superuser"); return Promise.resolve(""); },
        file: (p, o) => {
            assert.ok(o && !o.superuser && o.max_read_size === 16384);
            return { close() {},
                read: () => (opts && opts.readError ? Promise.reject(opts.readError) : { then: (ok) => ok(p in files ? files[p].text : null, tagOf(p)) }),
                replace: (text, tag) => {
                    if (tag !== undefined && tag !== tagOf(p)) return Promise.reject({ problem: "change-conflict" });
                    files[p] = { text, rev: ++state.rev }; log.push("replace " + p); return Promise.resolve();
                } };
        } };
}
const FILE = "/home/t/.config/edy-rdp/selkies-defaults.json";
test("store: 0700 folder, 0600 file, as the user; load reads back what save wrote; a second browser's save is a conflict", async () => {
    const files = {}, c = fakeCockpit(files), a = D.createStore(c, OWN, SESSION), b = D.createStore(c, OWN, SESSION);
    const first = await a.load(), other = await b.load();
    assert.deepStrictEqual([first.values, first.tag, first.error], [{ session: {}, stream: {} }, "-", null]);
    await a.save({ session: { open_in: "popout" }, stream: { framerate: 30 } }, first.tag);
    assert.ok(c.log.includes("chmod 700 -- /home/t/.config/edy-rdp") && c.log.includes("chmod 600 -- " + FILE));
    assert.strictEqual(JSON.parse(files[FILE].text).version, 1);
    assert.deepStrictEqual((await b.load()).values.stream, { framerate: 30 });
    await assert.rejects(b.save({ session: {}, stream: {} }, other.tag), (e) => e.problem === "change-conflict");
    assert.deepStrictEqual(JSON.parse(files[FILE].text).stream, { framerate: 30 }, "the first save was kept");
});
test("store: a file that is too large or unreadable loads as no defaults", async () => {
    for (const [problem, want] of [["too-large", "too-large"], ["access-denied", "unreadable"]]) {
        const r = await D.createStore(fakeCockpit({}, { readError: { problem } }), OWN, SESSION).load();
        assert.strictEqual(r.error, want);
        assert.deepStrictEqual(r.values, { session: {}, stream: {} });
    }
});

// ---- precedence -------------------------------------------------------------------------------------------
function form(values, unavailable) {
    const f = Object.assign({}, values);
    return { f, io: { get: (k) => f[k], set: (k, v) => { f[k] = v; }, can: (k, v) => !(unavailable || {})[k + "=" + v] } };
}
const KEYS = ["hp", "cn", "tr"];
test("precedence: URL > a choice of this visit > saved default > last used > built-in", () => {
    const t = form({ hp: "5", cn: "adaptive", tr: "websocket" }), L = D.createLayer(t.io);
    L.apply({}, true, KEYS);
    assert.deepStrictEqual(t.f, { hp: "5", cn: "adaptive", tr: "websocket" }, "nothing saved: last used / built-in stay");
    L.apply({ hp: "60", cn: "lan" }, true, KEYS);
    assert.deepStrictEqual(t.f, { hp: "60", cn: "lan", tr: "websocket" }, "saved beats last used");
    t.f.cn = "adaptive"; L.choose("cn"); L.apply({ hp: "60", cn: "lan" }, true, KEYS);
    assert.strictEqual(t.f.cn, "adaptive", "the user's choice beats the saved default");
    const u = form({ hp: "30" }), M = D.createLayer(u.io);
    M.fromUrl("hp", "30"); M.apply({ hp: "60" }, true, ["hp"]);
    assert.strictEqual(u.f.hp, "30", "a link beats the saved default");
    u.f.hp = "0"; M.apply({ hp: "60" }, true, ["hp"]);
    assert.strictEqual(u.f.hp, "30", "and is put back after the page overwrote it (the clipboard rule)");
    u.f.hp = "0"; M.choose("hp"); M.apply({ hp: "60" }, true, ["hp"]);
    assert.strictEqual(u.f.hp, "0", "the user's choice beats the link");
});
test("precedence: leaving Selkies or clearing the default gives the earlier value back; an unavailable option is not forced", () => {
    const t = form({ tr: "websocket", hp: "10" }, { "tr=webrtc": true }), L = D.createLayer(t.io);
    L.apply({ tr: "webrtc", hp: "60" }, true, KEYS.filter((k) => k !== "cn"));
    assert.deepStrictEqual(t.f, { tr: "websocket", hp: "60" });
    assert.strictEqual(L.lastUsed("hp", "60"), "10", "a default is not remembered as the last used value");
    assert.strictEqual(L.explicit("hp"), false, "and does not go into the hash");
    L.apply({ hp: "60" }, false, ["hp"]); assert.strictEqual(t.f.hp, "10");
    L.apply({ hp: "60" }, true, ["hp"]); L.apply({}, true, ["hp"]); assert.strictEqual(t.f.hp, "10");
});

// ---- the client's storage ---------------------------------------------------------------------------------
const ALL = { encoder: "vp9enc", framerate: 24, rate_control_mode: "crf", video_bitrate: 5000, video_crf: 30, video_fullcolor: true, video_10bit: false, video_streaming_mode: true,
    use_cpu: false, cpu_encode_threading: false, use_paint_over_quality: false, video_paintover_crf: 10, video_paintover_burst_frames: 9, jpeg_quality: 80,
    paint_over_jpeg_quality: 95, audio_bitrate: "64000", resolution: "1600x900", scaling_dpi: "144", hidpi: false, force_aligned_resolution: true };
test("seeds: every stream field maps to names the shell accepts; the shell accepts nothing else", () => {
    assert.deepStrictEqual(Object.keys(ALL).sort(), FIELDS.filter((f) => f.group === "stream").map((f) => f.name).sort());
    const seeds = D.seeds(OWN, ALL), st = shell.memStorage();
    assert.strictEqual(shell.applyDefaults(st, seeds, "P"), seeds.length, "nothing refused");
    assert.deepStrictEqual(seeds.map((s) => s[0]).sort(), Object.keys(shell.DEFAULT_KEYS).sort(), "schema and shell list the same names");
    assert.strictEqual(st.getItem("P_useCssScaling"), "true", "HiDPI off = CSS scaling on");
    assert.strictEqual(st.getItem("P_useCssScaling_explicit_choice"), "true");
    assert.deepStrictEqual([st.getItem("P_manual_resolution"), st.getItem("P_manual_width"), st.getItem("P_manual_height")], ["true", "1600", "900"]);
    assert.deepStrictEqual(D.seeds(OWN, { resolution: "window" }), [["manual_resolution", "false"]]);
    assert.deepStrictEqual(D.seeds(OWN, {}), [], "nothing saved, nothing sent");
    const bad = [["command_enabled", "true"], ["framerate", "1e9"], ["encoder", "nvh264enc"], ["__proto__", "1"], ["video_crf"], "x", null, [1, 2]];
    assert.strictEqual(shell.applyDefaults(shell.memStorage(), bad, "P"), 0);
    assert.strictEqual(shell.applyDefaults(st, "framerate", "P"), 0);
});
test("seeds: the client's first settings message (for-in over storage + hasOwnProperty) sees exactly the saved names", () => {
    const st = shell.memStorage(), seen = () => { const o = []; for (const k in st) if (Object.prototype.hasOwnProperty.call(st, k) && k.startsWith("P_")) o.push([k, st.getItem(k)]); return o; };
    assert.deepStrictEqual(seen(), []);
    shell.applyDefaults(st, [["encoder", "vp9enc"], ["video_bitrate", "5000"]], "P");
    assert.deepStrictEqual(seen(), [["P_encoder", "vp9enc"], ["P_video_bitrate", "5000"]]);
    st.setItem("P_encoder", "av1enc");                    // a change in the side panel wins
    assert.strictEqual(seen()[0][1], "av1enc");
    st.removeItem("P_encoder");                           // the client drops a value the server refuses: no null is left to be sent
    assert.deepStrictEqual(seen(), [["P_video_bitrate", "5000"]]);
    st.clear();
    assert.deepStrictEqual(seen(), []);
});
test("seeds: copy from the open desktop reads back the same values; a mark-less or odd stored value is left out", () => {
    const st = shell.memStorage();
    shell.applyDefaults(st, D.seeds(OWN, ALL), "P");
    assert.deepStrictEqual(D.fromSeeds(OWN, SESSION, shell.readDefaults(st, "P")), ALL);
    assert.deepStrictEqual(D.fromSeeds(OWN, SESSION, [["useCssScaling", "true"], ["framerate", "9999"], ["encoder", "zz"], ["video_crf", "20"], null]), { video_crf: 20 });
});

// ---- wiring -----------------------------------------------------------------------------------------------
test("shell: the defaults are stored before the client is imported; the boot message carries them in both views", () => {
    const sh = read("selkies/selkies-shell.js"), boot = sh.slice(sh.indexOf("async function boot(m)"), sh.indexOf("// ---- 3a."));
    assert.ok(boot.indexOf("applyDefaults(stand, m.defaults") > 0 && boot.indexOf("applyDefaults(stand, m.defaults") < boot.indexOf("await import("));
    assert.ok(read("selkies-web/index.html").includes("applyDefaults(stand, m.defaults"), "the shipped shell is rebuilt");
    const ui = read("selkies-ui.js"), show = ui.slice(ui.indexOf("function showFrame()"), ui.indexOf("// ---- the WebRTC transport"));
    assert.ok(/var bootMsg = popout \? popoutBoot\(boot\) : boot;[\s\S]*defaults: streamSeed[\s\S]*postMessage\(bootMsg\)/.test(show));
    assert.strictEqual((ui.match(/takeStreamSeed\(\);/g) || []).length, 2, "taken when the page connects (desktop and application), not on a reconnect");
});
test("ui: saved timers are sent only to a new desktop", () => {
    const ui = read("selkies-ui.js"), c = ui.slice(ui.indexOf("function connect() {"), ui.indexOf("function connectApp("));
    assert.ok(/savedTimers = !timersTouched/.test(c) && /ctl\.probe\(\)[\s\S]*!desktopRunning\(\)[\s\S]*sendTimers\(\)/.test(c));
});
test("page: the tab is hidden until Selkies is installed, ships with the installer, and the store never asks for superuser", () => {
    assert.ok(/id="tab-selkies" data-panel="panel-selkies" hidden/.test(read("index.html")));
    assert.ok(/^PAGE=\([^)]*\bselkies-defaults\.js\b/m.test(read("install.sh")));
    assert.ok(!/superuser:/.test(read("selkies-defaults.js")));
});
