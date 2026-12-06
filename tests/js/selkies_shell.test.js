// SPDX-License-Identifier: BSD-3-Clause
// The sandbox shell (selkies/selkies-shell.js), the shipped selkies-web/ package and the page code that frames it.
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const shell = require("../../selkies/selkies-shell.js");
const ROOT = path.join(__dirname, "..", "..");
const WEB = path.join(ROOT, "selkies-web");

test("memStorage behaves like Storage and keeps nothing outside itself", () => {
    const s = shell.memStorage();
    s.setItem("a", 1); assert.strictEqual(s.getItem("a"), "1"); assert.strictEqual(s.length, 1);
    assert.strictEqual(s.getItem("nope"), null); assert.strictEqual(s.key(0), "a"); assert.strictEqual(s.key(5), null);
    s.removeItem("a"); assert.strictEqual(s.length, 0);
    s.setItem("__proto__", "x"); assert.strictEqual(s.getItem("__proto__"), "x");   // no prototype pollution
    assert.strictEqual(({}).x, undefined);
});

test("resolve never escapes the client root", () => {
    assert.strictEqual(shell.resolve("assets/main.js", "./x.js"), "assets/x.js");
    assert.strictEqual(shell.resolve("assets/main.js", "../selkies-core.js"), "selkies-core.js");
    assert.throws(() => shell.resolve("assets/main.js", "../../etc/passwd"), /escapes/);
});

test("import graph: dependencies first, cycles and missing files are errors", () => {
    const mods = { "assets/a.js": 'import{n as e}from"./b.js";x', "assets/b.js": 'import"./c.js";y', "assets/c.js": "z", "core.js": "w" };
    assert.deepStrictEqual(shell.order(mods, ["assets/a.js", "core.js"]), ["assets/c.js", "assets/b.js", "assets/a.js", "core.js"]);
    assert.throws(() => shell.order({ "a.js": 'import"./b.js"', "b.js": 'import"./a.js"' }, ["a.js"]), /cycle/);
    assert.throws(() => shell.order({}, ["a.js"]), /missing module/);
});

test("rewrite points relative imports at blob URLs and leaves everything else alone", () => {
    const urls = { "assets/b.js": "blob:null/1" };
    assert.strictEqual(shell.rewrite("assets/a.js", 'import{n}from"./b.js";import("./b.js");import("./gone.js");let s="./b.js"', urls),
        'import{n}from"blob:null/1";import("blob:null/1");import("./gone.js");let s="./b.js"');
});

test("the shipped client's whole import graph resolves with the shell's own rules", () => {
    const info = JSON.parse(fs.readFileSync(path.join(WEB, "selkies-files.json"), "utf8"));
    const mods = {};
    info.modules.forEach((n) => { mods[n] = fs.readFileSync(path.join(WEB, n), "utf8"); });
    const ord = shell.order(mods, info.entry);
    assert.ok(ord.length >= 5 && ord.indexOf("assets/rolldown-runtime-Dl_DZoUm.js") < ord.indexOf("assets/main-DQQxVplc.js"));
    ord.forEach((n) => assert.ok(!/\bfrom\s*["']\.\.?\//.test(shell.rewrite(n, mods[n], Object.fromEntries(ord.map((m) => [m, "blob:x"]))))));
});

test("selkies-web: every file matches selkies-files.json, no stray files, version agrees", () => {
    const info = JSON.parse(fs.readFileSync(path.join(WEB, "selkies-files.json"), "utf8"));
    const skip = new Set(["index.html", "manifest.json", "selkies-files.json", "VERSION", "NOTICE.txt"]);
    const walk = (d, rel) => fs.readdirSync(d, { withFileTypes: true }).flatMap((e) =>
        e.isDirectory() ? walk(path.join(d, e.name), rel + e.name + "/") : [rel + e.name]);
    const found = walk(WEB, "").filter((f) => !skip.has(f)).sort();
    assert.deepStrictEqual(found, Object.keys(info.sha256).sort());
    found.forEach((f) => assert.strictEqual(crypto.createHash("sha256").update(fs.readFileSync(path.join(WEB, f))).digest("hex"), info.sha256[f], f));
    assert.strictEqual(fs.readFileSync(path.join(WEB, "VERSION"), "utf8").trim(), info.version);
});

test("index.html: one inline script == selkies/selkies-shell.js, no external script, and its hash is pinned in the CSP", () => {
    const html = fs.readFileSync(path.join(WEB, "index.html"), "utf8");
    const scripts = [...html.matchAll(/<script([^>]*)>([\s\S]*?)<\/script>/g)];
    assert.strictEqual(scripts.length, 1);
    assert.ok(!/\ssrc=/.test(scripts[0][1]), "the shell must be inline: a sandboxed frame cannot fetch scripts (CORP)");
    const src = fs.readFileSync(path.join(ROOT, "selkies", "selkies-shell.js"), "utf8");
    assert.strictEqual(scripts[0][2], src);
    const man = JSON.parse(fs.readFileSync(path.join(WEB, "manifest.json"), "utf8"));
    const h = crypto.createHash("sha256").update(src).digest("base64");
    assert.ok(man["content-security-policy"].includes("'sha256-" + h + "'"), "CSP hash must match the inlined shell");
    assert.strictEqual(man.name, "guac-rdp-selkies");
});

test("package CSP is as tight as the client allows", () => {
    const csp = JSON.parse(fs.readFileSync(path.join(WEB, "manifest.json"), "utf8"))["content-security-policy"];
    const d = Object.fromEntries(csp.split(";").map((x) => x.trim().split(/\s+/)).map((a) => [a[0], a.slice(1)]));
    assert.deepStrictEqual(d["default-src"], ["'none'"]);
    assert.ok(!d["script-src"].includes("'unsafe-inline'"), "no unsafe-inline for scripts");
    assert.ok(!d["script-src"].includes("'unsafe-eval'"), "measured: the client runs without eval");
    // 'wasm-unsafe-eval' is the one addition: the libopus codec is WebAssembly; it does not allow eval()
    assert.deepStrictEqual(d["script-src"].filter((x) => !/^'sha256-/.test(x)).sort(), ["'wasm-unsafe-eval'", "blob:"]);
    assert.ok(d["style-src"].includes("'unsafe-inline'"), "styles keep unsafe-inline (documented, measured)");
    assert.ok(d["script-src"].some((x) => /^'sha256-/.test(x)));
    ["connect-src", "img-src", "media-src", "worker-src", "font-src"].forEach((k) =>
        assert.ok(d[k].every((x) => x === "blob:" || x === "data:"), k + " must allow only blob:/data:: " + d[k]));
    assert.ok(!/(^|\s)(https?:|wss?:|\*)/.test(csp.replace(/frame-ancestors[^;]*/, "")), "no network scheme or wildcard");
    assert.deepStrictEqual(d["base-uri"], ["'none'"]); assert.deepStrictEqual(d["form-action"], ["'none'"]);
    assert.deepStrictEqual(d["frame-ancestors"], ["'self'"]);
});

test("the page frames the client sandboxed WITHOUT allow-same-origin, and exposes no global to it", () => {
    const ui = fs.readFileSync(path.join(ROOT, "selkies-ui.js"), "utf8");
    const m = ui.match(/setAttribute\("sandbox", "([^"]*)"\)/);
    assert.ok(m, "the iframe must be created with a sandbox attribute");
    const tokens = m[1].split(/\s+/);
    assert.deepStrictEqual(tokens, ["allow-scripts", "allow-pointer-lock"]);   // pointer lock: Capture mouse + fullscreen auto-capture
    assert.ok(!tokens.includes("allow-same-origin") && !tokens.includes("allow-top-navigation"));
    assert.ok(!/global\.GuacSelkies\s*=/.test(ui), "no window.GuacSelkies facade any more");
    assert.ok(/ev\.source !== f\.contentWindow/.test(ui) && /ev\.origin !== "null"/.test(ui));
    assert.ok(!/allow-same-origin/.test(ui.replace(/\/\/[^\n]*/g, "")), "only comments may mention it");
});

test("the shell checks the sender of the port: parent window and the real origin only", () => {
    const src = fs.readFileSync(path.join(ROOT, "selkies", "selkies-shell.js"), "utf8");
    assert.ok(/ev\.source !== window\.parent \|\| ev\.origin !== parentOrigin/.test(src));
    assert.ok(/accepted = true/.test(src));
    assert.ok(!/cockpit/.test(src.replace(/\/\/[^\n]*/g, "")), "the shell never references cockpit");
});

test("b2: only the known-refused self requests are failed locally; api/status and foreign hosts are not touched", () => {
    const doc = "https://h:9090/cockpit/@localhost/guac-rdp-selkies/index.html?socket_worker=false";
    const d = (u) => shell.selfFetchDenied(u, doc);
    assert.strictEqual(d("manifest.json"), true);
    assert.strictEqual(d(doc), true, "the document's own URL (the HEAD update probe)");
    assert.strictEqual(d("https://h:9090/cockpit/@localhost/guac-rdp-selkies/api/websockets"), true);
    assert.strictEqual(d({ url: "https://h:9090/cockpit/@localhost/guac-rdp-selkies/index.html" }), true, "a Request-like object");
    assert.strictEqual(d("api/status"), false, "the documented probe keeps going to the network layer");
    assert.strictEqual(d("https://evil.example/manifest.json"), false);
    assert.strictEqual(d("https://h:9091/cockpit/@localhost/guac-rdp-selkies/manifest.json"), false, "other port = other host");
    assert.strictEqual(d("http://h:9090/cockpit/@localhost/guac-rdp-selkies/manifest.json"), false);
    assert.strictEqual(d("/cockpit/login"), false);
    assert.strictEqual(d("http://[bad"), false);
});

test("b2: @font-face rules are dropped, every other rule is kept byte for byte", () => {
    const css = '@font-face{font-family:Inter Variable;src:url(./inter-latin.woff2)format("woff2-variations");unicode-range:U+??}a{color:red}@font-face{font-family:x;src:url(y.woff2)}.b{margin:0}';
    assert.strictEqual(shell.stripFontFaces(css), "a{color:red}.b{margin:0}");
    const real = fs.readFileSync(path.join(WEB, "assets", "src-e5BndWGk.css"), "utf8");
    assert.ok(/@font-face/.test(real) && !/@font-face/.test(shell.stripFontFaces(real)));
    assert.ok(!/woff2?/.test(shell.stripFontFaces(real).replace(/data:[^)]*/g, "")), "no font file reference is left");
});

test("b2: the client's data: worklet URLs are decoded to source text; nothing else is", () => {
    const src = "class P extends AudioWorkletProcessor{process(){return true}}\nregisterProcessor('p', P);";
    assert.strictEqual(shell.dataJsText("data:text/javascript;charset=utf-8," + encodeURIComponent(src)), src);
    assert.strictEqual(shell.dataJsText("data:text/javascript," + encodeURIComponent(src)), src);
    assert.strictEqual(shell.dataJsText("blob:null/abc"), null);
    assert.strictEqual(shell.dataJsText("https://h/x.js"), null);
    assert.strictEqual(shell.dataJsText("data:text/html,<b>"), null);
    assert.strictEqual(shell.dataJsText("data:text/javascript,%E0%A4%A"), null, "malformed escapes do not throw");
    const core = fs.readFileSync(path.join(WEB, "selkies-core.js"), "utf8");
    assert.ok(/`data:text\/javascript;charset=utf-8,\$\{encodeURIComponent\(e\)\}`/.test(core), "the shipped client still builds worklets this way");
});

test("codec: the client's Opus worker URL becomes a blob: URL of the shipped codec, and its own import is rewritten", () => {
    const info = JSON.parse(fs.readFileSync(path.join(WEB, "selkies-files.json"), "utf8"));
    ["codecs/libopus-wasm/index.js", "codecs/libopus-wasm/libopus.generated.js", "codecs/libopus-wasm/LICENSE"].forEach((f) =>
        assert.ok(info.sha256[f], f + " must be shipped and hash-listed"));
    const mods = {};
    info.modules.forEach((n) => { mods[n] = fs.readFileSync(path.join(WEB, n), "utf8"); });
    assert.deepStrictEqual(shell.codecNames(mods).sort(), ["codecs/libopus-wasm/index.js", "codecs/libopus-wasm/libopus.generated.js"]);
    // codecs are created first, so the client modules can name them
    const urls = {};
    shell.order(mods, shell.codecNames(mods)).forEach((n) => { urls[n] = "blob:null/" + n.length + n.replace(/\W/g, ""); });
    assert.deepStrictEqual(shell.order(mods, shell.codecNames(mods)),
        ["codecs/libopus-wasm/libopus.generated.js", "codecs/libopus-wasm/index.js"]);
    const core = shell.rewrite("selkies-core.js", mods["selkies-core.js"], urls);
    assert.ok(!/new URL\(`codecs\//.test(core), "the document.baseURI codec URL must be gone");
    assert.ok(core.includes(JSON.stringify(urls["codecs/libopus-wasm/index.js"])));
    const idx = shell.rewrite("codecs/libopus-wasm/index.js", mods["codecs/libopus-wasm/index.js"], urls);
    assert.ok(idx.includes(urls["codecs/libopus-wasm/libopus.generated.js"]) && !/from "\.\//.test(idx.split("\n")[0]));
});

test("codec: an unknown codec name is left alone (a failure stays a failure, never a network URL)", () => {
    const t = "return new URL(`codecs/other/index.js`,document.baseURI).href";
    assert.strictEqual(shell.rewriteCodecUrls(t, { "codecs/libopus-wasm/index.js": "blob:x" }), t);
});

test("codec: the WebAssembly is inline in the shipped codec (no fetch, so connect-src stays blob:/data:)", () => {
    const g = fs.readFileSync(path.join(WEB, "codecs", "libopus-wasm", "libopus.generated.js"), "utf8");
    assert.ok(g.includes("function findWasmBinary(){return binaryDecode("), "binary must be embedded");
});
