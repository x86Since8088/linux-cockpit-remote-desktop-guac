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
vm.runInContext(SRC.slice(b, e) + '\nthis.api = { fsActive, fsScrollApply, fsScrollKeyBlocked, createEscHold, plMove, isTopLevelContext, captureToastText, FS_SCROLL_CLASS, ESC_HOLD_MS };', ctx);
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
test('toast text: press-and-hold only when Escape is really locked', () => {
    assert.match(A.captureToastText(true), /press and hold Esc to release the mouse/);
    assert.match(A.captureToastText(false), /press Esc to release the mouse/);
    assert.doesNotMatch(A.captureToastText(false), /hold/);
});
