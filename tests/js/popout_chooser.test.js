#!/usr/bin/env node
// Pop-out source chooser decisions (guac-rdp.js, TESTHOOK:SEATCHOOSER): a fresh window asks, go=1 connects at once.
'use strict';

const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '..', '..', 'guac-rdp.js'), 'utf8');
function block(name) {
    const b = SRC.indexOf('// TESTHOOK:' + name + ':BEGIN'), e = SRC.indexOf('// TESTHOOK:' + name + ':END');
    assert.ok(b !== -1 && e > b, name + ' sentinels not found');
    return SRC.slice(b, e);
}
const ctx = vm.createContext({});
['SECDECIDE', 'SOURCEPICK', 'SEATCHOOSER'].forEach((n) => vm.runInContext(block(n), ctx));
const J = (x) => JSON.parse(JSON.stringify(x));
const ALL = ['isolated', 'virtual', 'console', 'greeter', 'wayland-vnc'];

test('fresh window (no go) shows the chooser; only go=1 auto-connects', () => {
    assert.strictEqual(ctx.seatShouldAutoConnect(null), false);
    assert.strictEqual(ctx.seatShouldAutoConnect(''), false);
    assert.strictEqual(ctx.seatShouldAutoConnect('0'), false);
    assert.strictEqual(ctx.seatShouldAutoConnect('true'), false);
    assert.strictEqual(ctx.seatShouldAutoConnect('1'), true);
});

test('go flag: added once, removed cleanly, other segments kept', () => {
    assert.strictEqual(ctx.withGoFlag('#seat&target=console&res=auto'), '#seat&target=console&res=auto&go=1');
    assert.strictEqual(ctx.withGoFlag('#seat&go=1&target=console'), '#seat&target=console&go=1');
    assert.strictEqual(ctx.withGoFlag(''), '#go=1');
    assert.strictEqual(ctx.withoutGoFlag('#seat&target=console&go=1'), '#seat&target=console');
    assert.strictEqual(ctx.withoutGoFlag('#seat&go=1&target=console'), '#seat&target=console');
    assert.strictEqual(ctx.withoutGoFlag('#seat&target=console'), '#seat&target=console');
    assert.strictEqual(ctx.withoutGoFlag('#seat&gone=1'), '#seat&gone=1');   // only the go key
});

test('someone signed in: console preselected; a different main-window source is flagged', () => {
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 1, active_graphical_users: ['eddie'] });
    assert.deepStrictEqual(J(ctx.seatPreselect(a, 'console', ALL)), { value: 'console', requested: 'console', differs: false });
    assert.deepStrictEqual(J(ctx.seatPreselect(a, 'isolated', ALL)), { value: 'console', requested: 'isolated', differs: true });
});

test('nobody signed in: the login screen is preselected', () => {
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 0 });
    assert.deepStrictEqual(J(ctx.seatPreselect(a, 'console', ALL)), { value: 'greeter', requested: 'console', differs: true });
    // the first recommended source that is offered wins
    assert.strictEqual(ctx.seatPreselect(a, 'console', ['console', 'isolated']).value, 'isolated');
});

test('no advice (probe pending or failed): the main window choice stands; unoffered request falls back to console', () => {
    const none = ctx.localLoginAdvice(null);
    assert.deepStrictEqual(J(ctx.seatPreselect(none, 'virtual', ALL)), { value: 'virtual', requested: 'virtual', differs: false });
    assert.deepStrictEqual(J(ctx.seatPreselect(null, 'isolated-selkies', ALL)), { value: 'console', requested: 'console', differs: false });
});

test('wiring: no unconditional connect in enterSeatMode; Reconnect sets go; chooser connects on a click', () => {
    const seat = SRC.slice(SRC.indexOf('function enterSeatMode()'), SRC.indexOf('// ---- the main Connect panel'));
    assert.ok(/if \(auto\) \{ startPopoutMedia\(\); connect\(fp\.target\); \}\s*else showSeatChooser\(first, sel\);/.test(seat));
    assert.ok(!/\n\s*connect\(fp\.target\);\s*\n\s*\}\s*\/\/ The chooser/.test(seat));
    assert.ok(/writeHash\(withoutGoFlag\(location\.hash\)\)/.test(seat));
    assert.ok(/if \(SEAT_MODE\) \{ try \{ history\.replaceState\(history\.state, "", withGoFlag\(location\.hash\)\)/.test(SRC));
    const ch = SRC.slice(SRC.indexOf('function showSeatChooser'), SRC.indexOf('var seatChooserSync = null;'));
    assert.ok(/unlockMediaFromGesture\(\);[\s\S]{0,1200}connect\(m\.target\)/.test(ch), 'Connect click unlocks media then connects');
    assert.ok(/go\.addEventListener\("click", start\)/.test(ch));
    assert.ok(/ev\.key === "Enter"/.test(ch));
    assert.ok(/sel\.focus\(\)/.test(ch));
    assert.ok(/role", "dialog"/.test(ch));
    assert.ok(!/connect\(/.test(ch.replace(/connect\(m\.target\)/, '')), 'the chooser connects in exactly one place');
    // Add Monitor windows do not share the flow
    assert.ok(/connect\("virtual"\);\s*\}/.test(SRC));
});

test('hint: checking until the probe settles; a null/failed/timed-out probe settles to an explicit message', () => {
    const none = ctx.localLoginAdvice(null);                 // what a timeout or failure resolves to
    assert.strictEqual(ctx.seatChooserHint(none, false), ctx.SEAT_HINT_CHECKING);
    assert.ok(/^Checking/.test(ctx.SEAT_HINT_CHECKING));
    const settled = ctx.seatChooserHint(none, true);
    assert.ok(/Couldn.t tell who is signed in on this computer.s screen/.test(settled) && /pick the source you want/.test(settled));
    assert.notStrictEqual(settled, ctx.SEAT_HINT_CHECKING);
    // real advice wins in both states
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 1, active_graphical_users: ['eddie'] });
    assert.strictEqual(ctx.seatChooserHint(a, true), a.text);
    // main window's choice stays preselected when settled with nothing
    assert.strictEqual(ctx.seatPreselect(none, 'virtual', ['console', 'virtual']).value, 'virtual');
    // wiring: the settled flag is set after the race resolves, and the chooser uses the helper
    assert.ok(/seatAdvice = localLoginAdvice\(r\);\s*seatAdviceSettled = true;/.test(SRC));
    assert.ok(/hint\.textContent = seatChooserHint\(seatAdvice, seatAdviceSettled\)/.test(SRC));
});
