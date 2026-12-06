#!/usr/bin/env node
// Unit tests for the pop-out "disconnected" modal (I88) in ../../guac-rdp.js.
// The TESTHOOK:DCMODAL block is extracted verbatim and run via `vm` against a
// tiny fake DOM; the wiring into the tunnel/client handlers is asserted on the
// shipped source text.
'use strict';

const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '..', '..', 'guac-rdp.js'), 'utf8');
const BEGIN = '// TESTHOOK:DCMODAL:BEGIN';
const END = '// TESTHOOK:DCMODAL:END';
const b = SRC.indexOf(BEGIN), e = SRC.indexOf(END);
assert.ok(b !== -1 && e > b, 'guac-rdp.js TESTHOOK:DCMODAL sentinels not found');
const block = SRC.slice(b, e);

function el(tag) {
    const o = {
        tag, children: [], attrs: {}, listeners: {}, parentNode: null, disabled: false,
        textContent: '', focused: 0,
        setAttribute(k, v) { o.attrs[k] = v; },
        addEventListener(t, f) { (o.listeners[t] = o.listeners[t] || []).push(f); },
        appendChild(c) { o.children.push(c); c.parentNode = o; return c; },
        removeChild(c) { o.children = o.children.filter((x) => x !== c); c.parentNode = null; },
        focus() { o.focused++; },
        fire(t, ev) { (o.listeners[t] || []).forEach((f) => f(ev)); },
    };
    return o;
}
function flat(n) { return (n.textContent || '') + ' ' + n.children.map(flat).join(' '); }
function ev(props) {
    const o = Object.assign({ key: '', target: null }, props);
    o.prevented = 0; o.stopped = 0;
    o.preventDefault = () => { o.prevented++; };
    o.stopPropagation = () => { o.stopped++; };
    o.stopImmediatePropagation = () => { o.stopped++; };
    return o;
}

function make(opts) {
    opts = opts || {};
    const docL = {};
    const document = {
        body: el('body'),
        createElement: el,
        addEventListener(t, f) { (docL[t] = docL[t] || []).push(f); },
        removeEventListener(t, f) { docL[t] = (docL[t] || []).filter((x) => x !== f); },
    };
    const calls = { reload: 0, connect: [], keyReset: 0, replaced: [] };
    const timers = [];
    const ctx = vm.createContext({
        document,
        location: { hash: opts.hash || '#seat&target=console', reload() { calls.reload++; } },
        history: { state: null, replaceState(st, t, url) { calls.replaced.push(url); } },
        withGoFlag(h) { return h + '&go=1'; },
        MONITOR_MODE: opts.monitor === undefined ? false : opts.monitor,
        SEAT_MODE: opts.seat === undefined ? true : opts.seat,
        activeKey: 'console',
        keyboard: { reset() { calls.keyReset++; } },
        connect(k) { calls.connect.push(k); },
        setTimeout(f, ms) { timers.push({ f, ms, live: true }); return timers.length; },
        clearTimeout(id) { if (timers[id - 1]) timers[id - 1].live = false; },
    });
    vm.runInContext(block, ctx);
    const docFire = (t, x) => (docL[t] || []).slice().forEach((f) => f(x));
    const modal = () => document.body.children.find((c) => c.attrs && c.attrs.role === 'alertdialog');
    const button = () => ctx.dcBtn;
    return { ctx, document, calls, timers, docFire, modal, button };
}

test('shown on relay-channel close after the session was up, in a pop-out (seat and monitor)', () => {
    for (const o of [{ seat: true, monitor: false }, { seat: false, monitor: true }]) {
        const s = make(o);
        assert.strictEqual(s.ctx.dcOnDrop(true, 'Relay error: relay channel closed (disconnected)'), true);
        const m = s.modal();
        assert.ok(m, 'modal in DOM');
        assert.strictEqual(m.attrs.role, 'alertdialog');
        assert.strictEqual(m.attrs['aria-modal'], 'true');
        assert.match(flat(m), /Disconnected from the remote session/);
        assert.match(flat(m), /relay channel closed \(disconnected\)/);
        assert.ok(s.button().focused > 0, 'Reconnect button focused');
    }
});

test('not shown outside a pop-out (main window keeps today\'s behaviour)', () => {
    const s = make({ seat: false, monitor: false });
    assert.strictEqual(s.ctx.dcOnDrop(true, 'x'), false);
    assert.strictEqual(s.modal(), undefined);
});

test('not shown for an initial-connect failure (session was never up)', () => {
    const s = make();
    assert.strictEqual(s.ctx.dcOnDrop(false, 'Relay error: x'), false);
    assert.strictEqual(s.modal(), undefined);
});

test('wiring: deliberate disconnects are excluded, every unexpected path calls dcOnDrop', () => {
    // user Disconnect / window close / reconnect-for-settings all run teardown(),
    // which sets `disposing`; the drop hooks require !disposing.
    assert.match(SRC, /var wasUp = sessionWasOpen, mine = \(client === myClient\) && !disposing;[\s\S]{0,200}teardown\(true\);\s*\n\s*if \(mine\) dcOnDrop\(wasUp,/);
    assert.match(SRC, /var dcDrop = !errored && !disposing && client === myClient;[\s\S]{0,400}if \(dcDrop\) dcOnDrop\(dcWasUp,/);
    assert.match(SRC, /tunnel\.onerror = function \(e\) \{ explain\("Relay error", e\); \};/);
    assert.match(SRC, /client\.onerror = function \(e\) \{ explain\("RDP error", e\); \};/);
    assert.match(SRC, /"relay channel closed \(" \+ options\.problem \+ "\)"/);
    assert.match(SRC, /if \(s === 3 && client === myClient\) dcOnConnected\(\);/);
    // the Disconnect button uses the graceful teardown(false) (disposing=true)
    assert.match(SRC, /setStatus\("Disconnecting…"\);\s*greeterFollowArmed = false;\s*teardown\(false\);/);
    // teardown() sets disposing before anything else
    assert.match(SRC, /function teardown\(immediate\) \{\s*if \(disposing\) return;\s*disposing = true;/);
});

test('cannot be dismissed: backdrop clicks and Escape do nothing, no close control', () => {
    const s = make();
    s.ctx.dcOnDrop(true, 'r');
    const m = s.modal();
    for (const t of ['mousedown', 'mouseup', 'click', 'dblclick', 'contextmenu']) {
        const x = ev({ target: m });
        m.fire(t, x);
        assert.ok(x.prevented > 0 && x.stopped > 0, t + ' swallowed');
        assert.strictEqual(s.modal(), m, 'still shown after ' + t);
    }
    const esc = ev({ key: 'Escape', target: s.button() });
    s.docFire('keydown', esc);
    assert.ok(esc.prevented > 0 && esc.stopped > 0);
    assert.strictEqual(s.modal(), m);
    const all = flat(m);
    assert.ok(!/close|×/i.test(all.replace(/aria-modal/g, '')), 'no close affordance');
    assert.strictEqual(m.children[0].children.filter((c) => c.tag === 'button').length, 1);
});

test('focus is trapped on the Reconnect button', () => {
    const s = make();
    s.ctx.dcOnDrop(true, 'r');
    const before = s.button().focused;
    const tab = ev({ key: 'Tab', target: s.button() });
    s.docFire('keydown', tab);
    assert.ok(tab.prevented > 0);
    assert.ok(s.button().focused > before);
    const m = s.modal(), f0 = s.button().focused;
    m.fire('focusin', { target: { other: true } });
    assert.ok(s.button().focused > f0, 'stray focus pulled back');
});

test('input blocked while shown; Enter/Space still activate the button; released on hide', () => {
    const s = make();
    s.ctx.dcOnDrop(true, 'r');
    for (const t of ['keydown', 'keyup', 'keypress']) {
        const x = ev({ key: 'a', target: { box: true } });
        s.docFire(t, x);
        assert.ok(x.prevented > 0 && x.stopped > 0, t + ' blocked');
    }
    assert.ok(s.calls.keyReset > 0, 'held keys released');
    const enter = ev({ key: 'Enter', target: s.button() });
    s.docFire('keydown', enter);
    assert.strictEqual(enter.prevented, 0, 'Enter reaches the button');
    s.ctx.dcOnConnected();
    const x = ev({ key: 'a' });
    s.docFire('keydown', x);
    assert.strictEqual(x.prevented, 0, 'handlers removed after hide');
});

test('Reconnect: reloads the page immediately, no connect(), no timer; shows Reconnecting, disabled', () => {
    const s = make();
    s.ctx.dcOnDrop(true, 'r');
    s.button().fire('click', ev({}));
    assert.strictEqual(s.calls.reload, 1);
    assert.deepStrictEqual(s.calls.connect, []);
    assert.strictEqual(s.timers.length, 0);
    assert.strictEqual(s.button().disabled, true);
    assert.match(s.button().textContent, /Reconnecting/);
    assert.ok(s.modal(), 'stays up while the reload happens');
});

test('double-click / concurrent reconnect guard: a single reload', () => {
    const s = make();
    s.ctx.dcOnDrop(true, 'r');
    s.button().fire('click', ev({}));
    s.button().fire('click', ev({}));
    s.button().fire('click', ev({}));
    assert.strictEqual(s.calls.reload, 1);
    assert.deepStrictEqual(s.calls.connect, []);
});

test('a drop event after Reconnect was clicked is swallowed (no second reload, no new modal)', () => {
    const s = make();
    s.ctx.dcOnDrop(true, 'r');
    s.button().fire('click', ev({}));
    assert.strictEqual(s.ctx.dcOnDrop(false, 'x'), true);
    assert.strictEqual(s.calls.reload, 1);
});

test('if the page reconnects on its own the modal is hidden', () => {
    const s = make();
    s.ctx.dcOnDrop(true, 'r');
    s.ctx.dcOnConnected();
    assert.strictEqual(s.modal(), undefined);
});

test('dead code removed: no in-place reconnect path, timeout constant or timer', () => {
    assert.ok(!/RECONNECT_TIMEOUT_MS|dcTimer|dcReload/.test(block));
    assert.ok(!/(^|[^A-Za-z])connect\(/.test(block));
});

test('a second drop while the modal is up does not stack modals', () => {
    const s = make();
    s.ctx.dcOnDrop(true, 'a');
    s.ctx.dcOnDrop(true, 'b');
    assert.strictEqual(s.document.body.children.length, 1);
});

test('Reconnect in a seat pop-out sets go=1 (skips the source chooser) before the reload; a monitor window does not', () => {
    const s = make({ seat: true, monitor: false });
    s.ctx.dcOnDrop(true, 'r');
    s.button().fire('click');
    assert.deepStrictEqual(s.calls.replaced, ['#seat&target=console&go=1']);
    assert.strictEqual(s.calls.reload, 1);
    const m = make({ seat: false, monitor: true, hash: '#monitor=2' });
    m.ctx.dcOnDrop(true, 'r');
    m.button().fire('click');
    assert.deepStrictEqual(m.calls.replaced, []);
    assert.strictEqual(m.calls.reload, 1);
});
