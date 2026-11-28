#!/usr/bin/env node
// Unit tests for the extra mouse controls (I87) in ../../guac-rdp.js: horizontal
// wheel (MX Master thumb wheel) -> Shift + vertical wheel clicks, and browser
// back/forward buttons 3/4 -> Alt+Left / Alt+Right. The TESTHOOK:XMOUSE block is
// extracted verbatim and run standalone via `vm` with stubbed outer-scope names.
'use strict';

const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '..', '..', 'guac-rdp.js'), 'utf8');
const BEGIN = '// TESTHOOK:XMOUSE:BEGIN';
const END = '// TESTHOOK:XMOUSE:END';
const b = SRC.indexOf(BEGIN), e = SRC.indexOf(END);
assert.ok(b !== -1 && e > b, 'guac-rdp.js TESTHOOK:XMOUSE sentinels not found');
const block = SRC.slice(b, e);

const SHIFT = 0xFFE1, ALT = 0xFFE9, LEFT = 0xFF51, RIGHT = 0xFF53;

// log entries: ['key', 'down'|'up', keysym] and ['mouse', x, y, up, down, left]
function makeSandbox(opts) {
    opts = opts || {};
    const log = [];
    const client = opts.noClient ? null : {
        sendMouseState: (s) => log.push(['mouse', s.x, s.y, !!s.up, !!s.down, !!s.left]),
    };
    const listeners = [];
    const ctx = vm.createContext({
        client,
        keyboard: { pressed: opts.pressed || {} },
        sendGuestKeyEvent: (down, ks) => log.push(['key', down ? 'down' : 'up', ks]),
        realShiftDown: () => !!(opts.pressed && (opts.pressed[SHIFT] || opts.pressed[0xFFE2])),
        guestMouseState: (st) => st,
    });
    vm.runInContext(block, ctx);
    if (opts.off) vm.runInContext('xmouseOn = false', ctx);
    const box = { addEventListener: (t, f, o) => listeners.push([t, f, o]) };
    ctx.installExtraMouse(box);
    const on = (t) => listeners.filter((l) => l[0] === t).map((l) => l[1]);
    if (!opts.noPointer) ctx.xmNoteState({ x: 100, y: 50, left: false, middle: false, right: false });
    return { ctx, log, listeners, box, on };
}

function ev(props) {
    const o = Object.assign({ deltaX: 0, deltaY: 0, deltaMode: 0, type: 'wheel', button: 0 }, props);
    o.prevented = 0; o.stopped = 0;
    o.preventDefault = () => { o.prevented++; };
    o.stopPropagation = () => { o.stopped++; };
    return o;
}
function wheel(s, props) { const x = ev(props); s.on('wheel').forEach((f) => f(x)); return x; }
function button(s, type, btn) { const x = ev({ type, button: btn }); s.on(type).forEach((f) => f(x)); return x; }
const mice = (s) => s.log.filter((l) => l[0] === 'mouse');
const keys = (s) => s.log.filter((l) => l[0] === 'key');

test('install: wheel (non-passive, capture) + mousedown/mouseup/auxclick, idempotent', () => {
    const s = makeSandbox();
    s.ctx.installExtraMouse(s.box);
    assert.strictEqual(s.on('wheel').length, 1);
    assert.strictEqual(s.listeners.find((l) => l[0] === 'wheel')[2].passive, false);
    assert.strictEqual(s.listeners.find((l) => l[0] === 'wheel')[2].capture, true);
    ['mousedown', 'mouseup', 'auxclick'].forEach((t) => assert.strictEqual(s.on(t).length, 1, t));
});

test('deltaX accumulates in pixel mode: sub-step deltas send nothing, the step that crosses sends one click', () => {
    const s = makeSandbox();
    wheel(s, { deltaX: 20 }); wheel(s, { deltaX: 20 });
    assert.strictEqual(s.log.length, 0);
    wheel(s, { deltaX: 20 });                       // 60 >= 50
    assert.strictEqual(mice(s).length, 2);          // one click = press + release
    wheel(s, { deltaX: 40 });                       // remainder 10 + 40 = 50 -> another click
    assert.strictEqual(mice(s).length, 4);
});

test('deltaMode: lines and pages scale to pixels', () => {
    let s = makeSandbox();
    wheel(s, { deltaX: 1, deltaMode: 1 });          // 40 px: not yet
    assert.strictEqual(s.log.length, 0);
    wheel(s, { deltaX: 1, deltaMode: 1 });          // 80 px total: one click, 30 left over
    assert.strictEqual(mice(s).length, 2);
    s = makeSandbox();
    wheel(s, { deltaX: 1, deltaMode: 2 });          // 800 px = 16 steps, capped
    assert.strictEqual(mice(s).length, 2 * s.ctx.XM_MAX_STEPS);
});

test('Shift+wheel sequence: Shift down, wheel DOWN for deltaX>0 at the pointer position, Shift up', () => {
    const s = makeSandbox();
    wheel(s, { deltaX: 50 });
    assert.deepStrictEqual(s.log, [
        ['key', 'down', SHIFT],
        ['mouse', 100, 50, false, true, false],     // wheel down pressed
        ['mouse', 100, 50, false, false, false],    // released
        ['key', 'up', SHIFT],
    ]);
});

test('direction: deltaX<0 -> wheel UP; flipping the constant inverts', () => {
    let s = makeSandbox();
    wheel(s, { deltaX: -50 });
    assert.deepStrictEqual(mice(s)[0], ['mouse', 100, 50, true, false, false]);
    s = makeSandbox();
    vm.runInContext('XM_RIGHT_IS_WHEEL_DOWN = false', s.ctx);
    wheel(s, { deltaX: 50 });
    assert.deepStrictEqual(mice(s)[0], ['mouse', 100, 50, true, false, false]);
});

test('direction change discards the opposite remainder', () => {
    const s = makeSandbox();
    wheel(s, { deltaX: 40 });
    wheel(s, { deltaX: -40 });                      // would be 0 net if kept; reset instead
    assert.strictEqual(s.log.length, 0);
    wheel(s, { deltaX: -10 });
    assert.strictEqual(mice(s).length, 2);          // -50 reached
});

test('a held mouse button is kept in the wheel states (drag + scroll)', () => {
    const s = makeSandbox();
    s.ctx.xmNoteState({ x: 7, y: 9, left: true });
    wheel(s, { deltaX: 50 });
    assert.deepStrictEqual(mice(s)[0], ['mouse', 7, 9, false, true, true]);
    assert.deepStrictEqual(mice(s)[1], ['mouse', 7, 9, false, false, true]);
});

test('a Shift the user is physically holding is preserved (no synthetic press/release)', () => {
    const s = makeSandbox({ pressed: { [SHIFT]: true } });
    wheel(s, { deltaX: 50 });
    assert.strictEqual(keys(s).length, 0);
    assert.strictEqual(mice(s).length, 2);
});

test('preventDefault on horizontal wheel; pure horizontal also hidden from Guacamole.Mouse', () => {
    const s = makeSandbox();
    const x = wheel(s, { deltaX: 5 });
    assert.strictEqual(x.prevented, 1);
    assert.strictEqual(x.stopped, 1);
});

test('vertical scroll is unchanged: not prevented, not stopped, nothing sent', () => {
    const s = makeSandbox();
    const x = wheel(s, { deltaY: 120 });
    assert.strictEqual(x.prevented, 0);
    assert.strictEqual(x.stopped, 0);
    assert.strictEqual(s.log.length, 0);
});

test('diagonal: horizontal part goes through the new path, vertical part is left to Guacamole.Mouse (not double-sent)', () => {
    const s = makeSandbox();
    const x = wheel(s, { deltaX: 50, deltaY: 120 });
    assert.strictEqual(x.prevented, 1);
    assert.strictEqual(x.stopped, 0);               // still reaches Guacamole.Mouse, which uses deltaY only
    assert.strictEqual(mice(s).length, 2);          // one horizontal click only
});

test('option off: horizontal wheel still prevented, nothing sent; accumulator does not carry over', () => {
    const s = makeSandbox({ off: true });
    const x = wheel(s, { deltaX: 500 });
    assert.strictEqual(x.prevented, 1);
    assert.strictEqual(s.log.length, 0);
    vm.runInContext('xmouseOn = true', s.ctx);
    wheel(s, { deltaX: 20 });
    assert.strictEqual(s.log.length, 0);
});

test('no client: nothing sent, still prevented', () => {
    const s = makeSandbox({ noClient: true });
    const x = wheel(s, { deltaX: 500 });
    assert.strictEqual(x.prevented, 1);
    assert.strictEqual(s.log.length, 0);
    const d = button(s, 'mousedown', 3);
    assert.strictEqual(d.prevented, 1);
    assert.strictEqual(s.log.length, 0);
});

test('no pointer position yet: nothing sent', () => {
    const s = makeSandbox({ noPointer: true });
    wheel(s, { deltaX: 500 });
    assert.strictEqual(s.log.length, 0);
});

test('back button (3): Alt down, Left down, Left up, Alt up', () => {
    const s = makeSandbox();
    const x = button(s, 'mousedown', 3);
    assert.deepStrictEqual(s.log, [['key', 'down', ALT], ['key', 'down', LEFT], ['key', 'up', LEFT], ['key', 'up', ALT]]);
    assert.strictEqual(x.prevented, 1);
    assert.strictEqual(x.stopped, 1);
});

test('forward button (4): Alt+Right', () => {
    const s = makeSandbox();
    button(s, 'mousedown', 4);
    assert.deepStrictEqual(keys(s).map((k) => k[2]), [ALT, RIGHT, RIGHT, ALT]);
});

test('mouseup and auxclick of 3/4 are prevented and stopped but send nothing (one tap per press)', () => {
    const s = makeSandbox();
    ['mouseup', 'auxclick'].forEach((t) => {
        const x = button(s, t, 3);
        assert.strictEqual(x.prevented, 1, t);
        assert.strictEqual(x.stopped, 1, t);
    });
    assert.strictEqual(s.log.length, 0);
});

test('other buttons are untouched (left/middle/right reach Guacamole.Mouse)', () => {
    const s = makeSandbox();
    [0, 1, 2].forEach((n) => {
        const x = button(s, 'mousedown', n);
        assert.strictEqual(x.prevented, 0);
        assert.strictEqual(x.stopped, 0);
    });
    assert.strictEqual(s.log.length, 0);
});

test('option off: back/forward still prevented from navigating, nothing sent', () => {
    const s = makeSandbox({ off: true });
    ['mousedown', 'mouseup', 'auxclick'].forEach((t) => {
        const x = button(s, t, 4);
        assert.strictEqual(x.prevented, 1, t);
    });
    assert.strictEqual(s.log.length, 0);
});

test('Alt the user is physically holding is not pressed/released again', () => {
    const s = makeSandbox({ pressed: { [ALT]: true } });
    button(s, 'mousedown', 3);
    assert.deepStrictEqual(keys(s).map((k) => k[2]), [LEFT, LEFT]);
});
