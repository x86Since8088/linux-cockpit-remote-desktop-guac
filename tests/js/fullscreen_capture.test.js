#!/usr/bin/env node
// Unit tests for the fullscreen scroll lock, Esc-hold release timing and the relative pointer maths in
// ../../guac-rdp.js (TESTHOOK:FSCAPTURE block, extracted verbatim and run via `vm`), plus the same timing and
// the cursor-hidden auto-grab logic in ../../selkies/selkies-shell.js (pure helpers, exported under node).
'use strict';

const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..', '..');
const SRC = fs.readFileSync(path.join(ROOT, 'guac-rdp.js'), 'utf8');
const b = SRC.indexOf('// TESTHOOK:FSCAPTURE:BEGIN'), e = SRC.indexOf('// TESTHOOK:FSCAPTURE:END');
assert.ok(b !== -1 && e > b, 'TESTHOOK:FSCAPTURE sentinels not found');
const ctx = vm.createContext({});
vm.runInContext(SRC.slice(b, e) + '\nthis.api = { fsActive, fsScrollApply, fsScrollKeyBlocked, createEscHold, createEscLadder, escPlan, escForcedValid, plMove, isTopLevelContext, captureToastText, FS_SCROLL_CLASS, ESC_RELEASE_MOUSE_MS, ESC_EXIT_FULLSCREEN_MS, CHROMIUM_ESC_HOLD_MS };', ctx);
const A = ctx.api;
const shell = require(path.join(ROOT, 'selkies', 'selkies-shell.js'));

function el() {
    const cls = new Set();
    return { classList: { toggle: (c, on) => { if (on) cls.add(c); else cls.delete(c); }, contains: (c) => cls.has(c) }, style: { overflow: 'auto' } };
}
function fakeTimers() {
    let t = 0, nextId = 1; const q = new Map();
    return {
        now: () => t,
        set: (f, ms) => { const id = nextId++; q.set(id, [t + ms, f]); return id; },
        clear: (id) => q.delete(id),
        advance: (ms) => { const end = t + ms; for (;;) { let best = null;
            q.forEach((v, k) => { if (v[0] <= end && (!best || v[0] < q.get(best)[0])) best = k; });
            if (best === null) break; const [at, f] = q.get(best); q.delete(best); t = at; f(); } t = end; },
        pending: () => q.size,
    };
}

test('scroll lock: class on html+body while fullscreen, removed on exit, inline style untouched', () => {
    const doc = { documentElement: el(), body: el(), fullscreenElement: null };
    assert.strictEqual(A.fsScrollApply(doc), false);
    doc.fullscreenElement = {};
    assert.strictEqual(A.fsScrollApply(doc), true);
    assert.ok(doc.documentElement.classList.contains(A.FS_SCROLL_CLASS) && doc.body.classList.contains(A.FS_SCROLL_CLASS));
    doc.fullscreenElement = null;
    A.fsScrollApply(doc);
    assert.ok(!doc.documentElement.classList.contains(A.FS_SCROLL_CLASS) && !doc.body.classList.contains(A.FS_SCROLL_CLASS));
    assert.strictEqual(doc.documentElement.style.overflow, 'auto');   // never overwritten
    assert.strictEqual(doc.body.style.overflow, 'auto');
});
test('scroll lock: webkit-prefixed fullscreen element counts; already fullscreen at load', () => {
    const doc = { documentElement: el(), body: el(), fullscreenElement: null, webkitFullscreenElement: {} };
    assert.strictEqual(A.fsScrollApply(doc), true);
    assert.ok(doc.body.classList.contains(A.FS_SCROLL_CLASS));
});
test('scroll lock: a missing body (script runs in <head>) does not throw', () => {
    assert.strictEqual(A.fsScrollApply({ documentElement: el(), body: null, fullscreenElement: {} }), true);
});
test('scroll keys: page keys are swallowed, form controls and chords are not', () => {
    const k = (code, o) => A.fsScrollKeyBlocked(Object.assign({ code, target: { tagName: 'DIV' } }, o));
    ['ArrowDown', 'ArrowUp', 'PageDown', 'Space', 'Home', 'End'].forEach((c) => assert.ok(k(c), c));
    assert.ok(!k('KeyA'));
    assert.ok(!k('ArrowDown', { target: { tagName: 'SELECT' } }));
    assert.ok(!k('Space', { target: { tagName: 'BUTTON' } }));
    assert.ok(!k('ArrowLeft', { ctrlKey: true }));
});

for (const [name, make] of [
    ['page', (T, cb) => A.createEscHold(1500, T.now, T.set, T.clear, cb)],
    ['frame shell', (T, cb) => shell.createEscHold(1500, T.now, T.set, T.clear, cb)],
]) {
    test('Esc hold (' + name + '): a short Esc never releases; a hold of 1.5 s does', () => {
        const T = fakeTimers(); let rel = 0; const h = make(T, () => rel++);
        h.down(); T.advance(400); h.up(); T.advance(5000);
        assert.strictEqual(rel, 0); assert.strictEqual(T.pending(), 0);
        h.down(); T.advance(1499); assert.strictEqual(rel, 0); T.advance(1);
        assert.strictEqual(rel, 1); assert.ok(!h.held());
    });
    test('Esc hold (' + name + '): key repeat does not restart the clock; release then press starts over', () => {
        const T = fakeTimers(); let rel = 0; const h = make(T, () => rel++);
        h.down(); T.advance(1000); h.down(true); T.advance(400); assert.strictEqual(rel, 0);
        h.up(); T.advance(2000); assert.strictEqual(rel, 0);
        h.down(); T.advance(1500); assert.strictEqual(rel, 1);
    });
    test('Esc hold (' + name + '): a repeat after the threshold releases even if the timer did not fire', () => {
        let t = 0, rel = 0; const h = make({ now: () => t, set: () => 1, clear: () => {} }, () => rel++);
        h.down(); t = 1600; h.down(true); assert.strictEqual(rel, 1);
    });
}

test('relative pointer: movement accumulates and is clamped to the display', () => {
    let p = { x: 100, y: 100 };
    p = A.plMove(p, 10, -20, 800, 600); assert.deepStrictEqual({ ...p }, { x: 110, y: 80 });
    p = A.plMove(p, -500, -500, 800, 600); assert.deepStrictEqual({ ...p }, { x: 0, y: 0 });
    p = A.plMove(p, 5000, 5000, 800, 600); assert.deepStrictEqual({ ...p }, { x: 799, y: 599 });
    p = A.plMove(p, undefined, undefined, 800, 600); assert.deepStrictEqual({ ...p }, { x: 799, y: 599 });
});

test('selkies cursor message: hidden = no image or handle 0; visible otherwise; other text ignored', () => {
    assert.strictEqual(shell.cursorHidden('cursor,{"handle":0}'), true);
    assert.strictEqual(shell.cursorHidden('cursor,{"curdata":"","handle":5}'), true);
    assert.strictEqual(shell.cursorHidden('cursor,{"curdata":"AAAA","handle":"7","hotx":1,"hoty":1}'), false);
    assert.strictEqual(shell.cursorHidden('cursor,{"curdata":"AAAA","handle":"0"}'), true);
    assert.strictEqual(shell.cursorHidden('clipboard,abc'), null);
    assert.strictEqual(shell.cursorHidden('cursor,not json'), null);
    assert.strictEqual(shell.cursorHidden(undefined), null);
});
test('auto grab: only in fullscreen, once per hidden edge, debounced, re-arms after the cursor shows', () => {
    const T = fakeTimers(); let grabs = 0; const g = shell.createAutoGrab(() => grabs++, 250, T.set, T.clear);
    g.cursor(true); T.advance(1000); assert.strictEqual(grabs, 0, 'not fullscreen');
    g.fullscreen(true); T.advance(250); assert.strictEqual(grabs, 1, 'fullscreen entered while hidden');
    g.cursor(true); T.advance(1000); assert.strictEqual(grabs, 1, 'same edge: once');
    g.cursor(false); g.cursor(true); T.advance(100); g.cursor(false); T.advance(1000); assert.strictEqual(grabs, 1, 'flicker is debounced');
    g.cursor(true); T.advance(250); assert.strictEqual(grabs, 2);
    g.suppress(); g.cursor(true); T.advance(1000); g.cursor(true); assert.strictEqual(grabs, 2, 'a manual release suppresses until the cursor shows again');
    g.cursor(false); g.cursor(true); T.advance(250); assert.strictEqual(grabs, 3);
    g.fullscreen(false); g.cursor(false); g.cursor(true); T.advance(1000); assert.strictEqual(grabs, 3);
});

test('context detection: only an unframed window is a top-level context (Keyboard Lock allowed)', () => {
    const top = {}; top.top = top;
    assert.strictEqual(A.isTopLevelContext(top), true);
    assert.strictEqual(A.isTopLevelContext({ top: {} }), false);               // framed (Cockpit shell iframe, Selkies frame)
    assert.strictEqual(A.isTopLevelContext({ get top() { throw new Error('x'); } }), false);
    assert.strictEqual(A.isTopLevelContext(null), false);
});
test('toast text: hold values only when Escape is really locked', () => {
    assert.match(A.captureToastText(true, null), /hold Esc 4 s to release the mouse \u00b7 6 s to leave fullscreen/);
    assert.match(A.captureToastText(false), /press Esc to release the mouse/);
    assert.doesNotMatch(A.captureToastText(false), /hold/);
});

// ---- the Esc ladder: 4 s releases the mouse, 6 s leaves fullscreen (owner 2026-12-18) ----
test('Esc values: esc_release_mouse_ms = 4000, esc_exit_fullscreen_ms = 6000, Chromium default 1500', () => {
    assert.strictEqual(A.ESC_RELEASE_MOUSE_MS, 4000);
    assert.strictEqual(A.ESC_EXIT_FULLSCREEN_MS, 6000);
    assert.strictEqual(A.CHROMIUM_ESC_HOLD_MS, 1500);
    assert.strictEqual(shell.ESC_RELEASE_MOUSE_MS, 4000);
    assert.strictEqual(shell.ESC_EXIT_FULLSCREEN_MS, 6000);
});
for (const [name, mk] of [['page', (...a) => A.createEscLadder(...a)], ['frame shell', (...a) => shell.createEscLadder(...a)]]) {
    const ladder = (T, log) => mk([{ ms: 4000, run: () => log.push('mouse') }, { ms: 6000, run: () => log.push('fs') }], T.now, T.set, T.clear);
    test('Esc ladder (' + name + '): a short press runs nothing (it passes through to the remote)', () => {
        const T = fakeTimers(), log = []; const h = ladder(T, log);
        h.down(); T.advance(3999); h.up(); T.advance(10000);
        assert.deepStrictEqual(log, []); assert.strictEqual(T.pending(), 0); assert.ok(!h.held());
    });
    test('Esc ladder (' + name + '): 4 s releases the mouse only, 6 s then leaves fullscreen, each once', () => {
        const T = fakeTimers(), log = []; const h = ladder(T, log);
        h.down(); T.advance(3999); assert.deepStrictEqual(log, []);
        T.advance(1); assert.deepStrictEqual(log, ['mouse']);          // 4 s: mouse, NOT fullscreen
        h.down(true); T.advance(1999); assert.deepStrictEqual(log, ['mouse']);
        T.advance(1); assert.deepStrictEqual(log, ['mouse', 'fs']);    // 6 s
        T.advance(5000); h.down(true); assert.deepStrictEqual(log, ['mouse', 'fs']);
    });
    test('Esc ladder (' + name + '): key up after the mouse stage cancels the fullscreen stage', () => {
        const T = fakeTimers(), log = []; const h = ladder(T, log);
        h.down(); T.advance(4500); h.up(); T.advance(10000);
        assert.deepStrictEqual(log, ['mouse']); assert.strictEqual(T.pending(), 0);
        h.down(); T.advance(4000); assert.deepStrictEqual(log, ['mouse', 'mouse']);   // a new press starts over
    });
    test('Esc ladder (' + name + '): a late timer is made up by a key repeat', () => {
        let t = 0; const log = []; const h = mk([{ ms: 4000, run: () => log.push('mouse') }, { ms: 6000, run: () => log.push('fs') }], () => t, () => 1, () => {});
        h.down(); t = 6100; assert.strictEqual(h.down(true), true); assert.deepStrictEqual(log, ['mouse', 'fs']);
    });
}

const CTX = (o) => Object.assign({ captured: true, fullscreen: true, escLocked: true, forcedMs: null, releaseMs: 4000, exitFsMs: 6000 }, o);
const planOf = (name, o) => (name === 'page' ? A : shell).escPlan(CTX(o));
for (const name of ['page', 'frame shell']) {
    test('Esc toast text (' + name + '): our values when the browser forces nothing shorter', () => {
        const p = planOf(name, {});
        assert.strictEqual(p.text, 'Hold Esc 4 s to release the mouse \u00b7 6 s to leave fullscreen');
        assert.strictEqual(p.mode, 'hold'); assert.strictEqual(p.barMs, 6000);
        assert.strictEqual(planOf(name, { captured: false }).text, 'Hold Esc 6 s to leave fullscreen');
        assert.strictEqual(planOf(name, { fullscreen: false }).text, 'Hold Esc 4 s to release the mouse');
        assert.strictEqual(planOf(name, { releaseMs: 2500, exitFsMs: 7000 }).text, 'Hold Esc 2.5 s to release the mouse \u00b7 7 s to leave fullscreen');
    });
    test('Esc toast text (' + name + '): the browser\'s own shorter hold is shown, and it ends mouse and fullscreen together', () => {
        const p = planOf(name, { forcedMs: 1500 });
        assert.strictEqual(p.mode, 'browser-limited'); assert.strictEqual(p.barMs, 1500);
        assert.match(p.text, /^Hold Esc ~1\.5 s to release the mouse and leave fullscreen \(browser-controlled\)$/);
        assert.doesNotMatch(p.text, /4 s|6 s/);
        // not captured: only fullscreen, still the browser's value
        assert.strictEqual(planOf(name, { captured: false, forcedMs: 1500 }).text, 'Hold Esc ~1.5 s to leave fullscreen (browser)');
    });
    test('Esc toast text (' + name + '): a browser hold between ours keeps our mouse time and shows its fullscreen time', () => {
        const p = planOf(name, { forcedMs: 5000 });
        assert.strictEqual(p.mode, 'hold');
        assert.strictEqual(p.text, 'Hold Esc 4 s to release the mouse \u00b7 ~5 s to leave fullscreen (browser)');
        assert.strictEqual(planOf(name, { forcedMs: 9000 }).text, 'Hold Esc 4 s to release the mouse \u00b7 6 s to leave fullscreen');   // longer than ours: ours
    });
    test('Esc toast text (' + name + '): without the Esc lock the browser acts at once and no hold is promised', () => {
        const p = planOf(name, { escLocked: false });
        assert.strictEqual(p.mode, 'browser-instant'); assert.strictEqual(p.text, 'Esc released the mouse (browser)');
        assert.doesNotMatch(p.text, /Hold/);
        assert.strictEqual(planOf(name, { escLocked: false, captured: false }).text, 'Esc leaves fullscreen at once (browser)');
        assert.strictEqual(planOf(name, { captured: false, fullscreen: false }).mode, 'none');
    });
    test('Esc toast text (' + name + '): instant release carries the advice that fits the browser and context', () => {
        const chrome = ' \u2014 use Chrome (fullscreen pop-out) to hold Esc instead';
        const fsTip = ' \u2014 go fullscreen in a pop-out to hold Esc instead';
        // no navigator.keyboard.lock (Firefox, Safari): point at Chrome
        assert.strictEqual(planOf(name, { escLocked: false, tip: 'chrome' }).text, 'Esc released the mouse (browser)' + chrome);
        assert.strictEqual(planOf(name, { escLocked: false, captured: false, tip: 'chrome' }).text, 'Esc leaves fullscreen at once (browser)' + chrome);
        // Chromium, but windowed pop-out or in-page frame: point at the fullscreen pop-out
        assert.strictEqual(planOf(name, { escLocked: false, tip: 'fullscreen' }).text, 'Esc released the mouse (browser)' + fsTip);
        // unknown / absent / junk tip: no advice; and never on a hold message
        assert.strictEqual(planOf(name, { escLocked: false, tip: null }).text, 'Esc released the mouse (browser)');
        assert.strictEqual(planOf(name, { escLocked: false, tip: 'other' }).text, 'Esc released the mouse (browser)');
        assert.strictEqual(planOf(name, { escLocked: true, tip: 'chrome' }).text, planOf(name, { escLocked: true }).text);
        assert.ok(!/\n/.test(planOf(name, { escLocked: false, tip: 'chrome' }).text), 'one line');
    });
}
test('Esc toast text: the page and the frame shell produce the same text for every context', () => {
    for (const captured of [true, false]) for (const fullscreen of [true, false]) for (const escLocked of [true, false])
        for (const forcedMs of [null, 1500, 2000, 4000, 5000, 6000, 9000]) {
            const c = CTX({ captured, fullscreen, escLocked, forcedMs });
            assert.deepStrictEqual({ ...A.escPlan(c) }, { ...shell.escPlan(c) }, JSON.stringify(c));
        }
});
test('capture toast names the real browser hold when it is shorter', () => {
    assert.match(A.captureToastText(true, 1500), /hold Esc ~1\.5 s to release the mouse and leave fullscreen \(browser-controlled\)/);
    assert.match(A.captureToastText(true, null), /hold Esc 4 s to release the mouse/);
});
test('a measured browser hold is accepted only inside a sane window, rounded to 50 ms', () => {
    assert.strictEqual(A.escForcedValid(1512), 1500); assert.strictEqual(A.escForcedValid(1540), 1550);
    assert.strictEqual(A.escForcedValid(100), null); assert.strictEqual(A.escForcedValid(60000), null);
    assert.strictEqual(A.escForcedValid(NaN), null); assert.strictEqual(A.escForcedValid('1500'), null);
});

// ---- wiring that is not a pure function: read from the source so a refactor cannot silently drop it ----
test('page wiring: stage 1 releases the pointer lock only (never guacReleaseCapture / exitFullscreen); stage 2 exits fullscreen; unlock waits for key up', () => {
    const m = /function escReleaseMouse\(\) \{[\s\S]*?\n    \}\n/.exec(SRC);
    assert.ok(m, 'escReleaseMouse');
    assert.match(m[0], /exitPointerLock/); assert.doesNotMatch(m[0], /exitFullscreen|guacReleaseCapture|kbUnlock/);
    assert.match(SRC, /function escExitFullscreen\(\) \{[\s\S]*?exitFullscreen/);
    assert.match(SRC, /function kbUnlockAfterEsc\(\) \{\s*if \(escHold && escHold\.held\(\)\) escUnlockPending = true/);
    assert.match(SRC, /if \(escUnlockPending\) \{ escUnlockPending = false; kbUnlock\(\); \}/);
});
test('toast is non-interactive: pointer-events none, no focus calls', () => {
    const css = fs.readFileSync(path.join(ROOT, 'guac-rdp.css'), 'utf8');
    assert.match(/#esc-toast \{[^}]*\}/.exec(css)[0], /pointer-events:none/);
    const fn = /function escToastShow[\s\S]*?\n    \}\n/.exec(SRC)[0];
    assert.doesNotMatch(fn, /\.focus\(/);
    const sh = fs.readFileSync(path.join(ROOT, 'selkies', 'selkies-shell.js'), 'utf8');
    assert.match(/function escToastShow[\s\S]*?cssText = "[^;]*;[^"]*pointer-events:none/.exec(sh)[0], /pointer-events:none/);
});
