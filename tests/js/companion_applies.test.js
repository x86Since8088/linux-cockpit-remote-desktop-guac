// SPDX-License-Identifier: BSD-3-Clause
// The companion toggle's rules (now in schema/session-types.json): where the "Use companion account" toggle is enabled, and the reason shown where it is not.
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const lib = require("../../selkies-client.js");
const ROOT = path.join(__dirname, "..", "..");

// companionApplies() was a lookup table in selkies-client.js; it is now the "companion" field of
// schema/session-types.json, evaluated by sessionform.js. Same answers, asked of the engine.
const form = require("../../sessionform.js");
const SCHEMA = JSON.parse(fs.readFileSync(path.join(ROOT, "schema", "session-types.json"), "utf8"));
const FACTS = { admin: true, active: false, "selkies.installed": true, "selkies.usable": true, "selkies.why": "", "selkies.whyShort": "",
                "companion.name": "me-selkies", "companion.mapped": false };
function applies(t, s) {
    const m = form.evaluate(SCHEMA, { target: t, streaming: s, authmode: "auto", companion: false }, FACTS).fields.companion;
    return { ok: m.applies, reason: m.reason };
}

test("enabled only for Isolated + Selkies", () => {
    assert.deepStrictEqual(applies("isolated", "selkies"), { ok: true, reason: "" });
});

test("disabled with a reason everywhere else, and the reason says why", () => {
    const want = {
        "isolated/guac": /^Coming later: needs a managed credential for the companion$/,
        "wayland-vnc/guac": /^Coming later/,
        "console/guac": /^Not applicable: this shows your own physical session$/,
        "virtual/guac": /^Not applicable: this shows your own physical session$/,
        "greeter/guac": /^Not applicable: this shows the login screen$/,
        "remote/guac": /^Not applicable: remote host$/,
        "vnc/guac": /^Not applicable: remote host$/
    };
    Object.keys(want).forEach((k) => {
        const [t, s] = k.split("/");
        const r = applies(t, s);
        assert.strictEqual(r.ok, false, k);
        assert.match(r.reason, want[k], k);
    });
});

test("the engine does not enable a target Selkies cannot serve", () => {
    ["wayland-vnc", "console", "virtual", "greeter", "remote", "vnc", "nonsense"].forEach((t) =>
        assert.strictEqual(applies(t, "selkies").ok, false, String(t)));
});

test("begin sends mode only when the companion is chosen", async () => {
    const sent = [];
    const mk = () => ({
        addEventListener(ev, f) { this[ev] = f; },
        send(frame) { sent.push(frame); }, close() {}
    });
    const ctl = lib.create({ channelFactory: mk, setTimeout: () => 0, clearTimeout: () => {} });
    ctl.begin().catch(() => {});
    const txt = (f) => Buffer.from(f.slice(5)).toString();
    assert.deepStrictEqual(JSON.parse(txt(sent[0])), { op: "start" });
    ctl.setMode("companion");
    ctl.begin().catch(() => {});
    assert.deepStrictEqual(JSON.parse(txt(sent[1])), { op: "start", mode: "companion" });
    ctl.setMode("bogus");
    ctl.begin().catch(() => {});
    assert.deepStrictEqual(JSON.parse(txt(sent[2])), { op: "start" });
});

test("the toggle is persisted with the other session controls and is in the Session modal", () => {
    const js = fs.readFileSync(path.join(ROOT, "guac-rdp.js"), "utf8");
    assert.ok(/key: "comp",\s+id: "opt-companion",\s+kind: "check"/.test(js));
    assert.ok(/"streamwrap", "companionwrap", "companionsetup"/.test(js));
    assert.ok(/id="opt-companion"/.test(fs.readFileSync(path.join(ROOT, "index.html"), "utf8")));
});
