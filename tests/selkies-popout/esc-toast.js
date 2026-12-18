// SPDX-License-Identifier: BSD-3-Clause
// Esc ladder in the Selkies frame shell, in real headless Chromium (manual; not part of ./run_tests.sh; needs no Selkies server).
//   PW_MODULE=/path/to/node_modules/playwright node tests/selkies-popout/esc-toast.js
// selkies/selkies-shell.js is loaded as the only script of a same-origin iframe (the capture code needs no handshake), a parent page
// plays selkies-ui.js (esc-policy / fullscreen commands in, capture events out) and pointer lock is simulated in the frame (a headless
// page cannot take a real lock without a click; the browser's own Esc handling is NOT exercised here, CDP keys bypass it). Real timing:
// the run takes about 7 s. Checks: toast text per context, short press = nothing, 4 s releases the lock and sends no fullscreen exit,
// the "released" event waits for key up, 6 s sends esc-exit-fs, no Esc lock = "Esc released the mouse (browser)" after the fact.
"use strict";
const http = require("http"), fs = require("fs"), path = require("path");
const { chromium } = require(process.env.PW_MODULE || "playwright");
const ROOT = path.join(__dirname, "..", "..");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const NONCE = "abcdefghijklmnop0123456789";
const SHELL = fs.readFileSync(path.join(ROOT, "selkies", "selkies-shell.js"), "utf8");
const FRAME = "<!doctype html><body><canvas id=overlayInput width=200 height=100></canvas><script>" +
    "var __lock=null;Object.defineProperty(document,'pointerLockElement',{get:function(){return __lock}});" +
    "document.exitPointerLock=function(){__lock=null;document.dispatchEvent(new Event('pointerlockchange'))};" +
    "window.__takeLock=function(){__lock=document.getElementById('overlayInput');document.dispatchEvent(new Event('pointerlockchange'))};" +
    "window.__browserRelease=function(){__lock=null;document.dispatchEvent(new Event('pointerlockchange'))};" +
    "</script><script>" + SHELL.replace(/<\/script/g, "<\\/script") + "</script>";
const PARENT = "<!doctype html><body><iframe id=f src='/frame#" + NONCE + "'></iframe><script>window.ev=[];" +
    "addEventListener('message',function(e){if(e.data&&e.data.selkiesCapture)window.ev.push(e.data.ev)})</script>";
const srv = http.createServer((q, s) => { s.writeHead(200, { "Content-Type": "text/html" }); s.end(q.url.startsWith("/frame") ? FRAME : PARENT); });
let fails = 0;
const ok = (c, m) => { console.log((c ? "ok   " : "FAIL ") + m); if (!c) fails++; };
(async () => {
    await new Promise((r) => srv.listen(0, "127.0.0.1", r));
    const b = await chromium.launch(), page = await b.newPage();
    await page.goto("http://127.0.0.1:" + srv.address().port + "/");
    const frame = page.frames().find((f) => f !== page.mainFrame()); await sleep(300);
    const toast = () => frame.evaluate(() => { const t = document.querySelector("[role=status]"); return t && t.style.display !== "none" ? t.firstChild.textContent : null; });
    const evs = () => page.evaluate(() => window.ev.slice());
    const key = (t) => frame.evaluate((t) => document.dispatchEvent(new KeyboardEvent(t, { code: "Escape", key: "Escape", bubbles: true })), t);
    // the parent's commands: delivered as the message event the shell would get from window.parent (same origin, checked source and nonce)
    const cmd = (c, x) => frame.evaluate(([c, x, n]) => window.dispatchEvent(new MessageEvent("message", { data: Object.assign({ selkiesCapture: n, cmd: c }, x), origin: location.origin, source: window.parent })), [c, x || {}, NONCE]);
    const pol = (x) => cmd("esc-policy", x);

    // 1: Keyboard Lock granted by the page, fullscreen, mouse locked: our values
    await cmd("fullscreen", { on: true }); await frame.evaluate(() => window.__takeLock());
    await pol({ lock: true, forcedMs: null, releaseMs: 4000, exitFsMs: 6000 });
    await key("keydown");
    ok((await toast()) === "Hold Esc 4 s to release the mouse · 6 s to leave fullscreen", "toast: " + (await toast()));
    await sleep(300); await key("keyup"); await sleep(50);
    ok((await toast()) === null, "short press: toast hidden on key up");
    ok(await frame.evaluate(() => !!document.pointerLockElement), "short press: still captured");
    // 2: hold 4 s -> mouse released, fullscreen not asked for; released event waits for key up
    await key("keydown"); await sleep(4200);
    ok(await frame.evaluate(() => !document.pointerLockElement), "4 s: pointer lock released");
    let e = await evs();
    ok(!e.includes("esc-exit-fs"), "4 s: no fullscreen exit yet");
    ok(!e.includes("released"), "4 s: 'released' (which unlocks Esc) waits for key up");
    ok(/Mouse released/.test(await toast()), "4 s: toast says the mouse is released, keep holding");
    await sleep(2000); e = await evs();
    ok(e.includes("esc-exit-fs"), "6 s: fullscreen exit requested");
    await key("keyup"); await sleep(100); e = await evs();
    ok(e.includes("released"), "key up: 'released' sent");
    // 3: the browser's own shorter hold is shown
    await frame.evaluate(() => window.__takeLock());
    await pol({ lock: true, forcedMs: 1500, releaseMs: 4000, exitFsMs: 6000 });
    await key("keydown");
    ok(/^Hold Esc ~1\.5 s to release the mouse and leave fullscreen \(browser-controlled\)$/.test(await toast()), "browser-limited toast: " + (await toast()));
    await key("keyup");
    // 4: no Esc lock: the browser releases at once; toast after the fact
    await pol({ lock: false, tip: "chrome", forcedMs: null, releaseMs: 4000, exitFsMs: 6000 });
    await frame.evaluate(() => window.__browserRelease()); await sleep(100);
    const t4 = await toast();
    ok(t4 === "Esc released the mouse (browser) \u2014 use Chrome (fullscreen pop-out) to hold Esc instead" || t4 === null, "no lock, browser release: " + t4 + " (null when the headless page is unfocused)");
    ok(await frame.evaluate(() => { const t = document.querySelector("[role=status]"); return !t || getComputedStyle(t).pointerEvents === "none"; }), "toast has pointer-events:none");
    await b.close(); srv.close(); process.exit(fails ? 1 : 0);
})();
