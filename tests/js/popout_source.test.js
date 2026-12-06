#!/usr/bin/env node
// Pop-out Source picker decisions (guac-rdp.js, TESTHOOK:SOURCEPICK + SECDECIDE): which source a URL names,
// and the "who is signed in on the local screen" recommendation.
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
vm.runInContext(block('SECDECIDE'), ctx);
vm.runInContext(block('SOURCEPICK'), ctx);
const J = (x) => JSON.parse(JSON.stringify(x));

test('no target in the URL opens the console mirror; an unknown or host-needing target does too', () => {
    assert.strictEqual(ctx.seatSourceFromHash(null, null, true), 'console');
    assert.strictEqual(ctx.seatSourceFromHash('remote', null, true), 'console');
    assert.strictEqual(ctx.seatSourceFromHash('vnc', null, true), 'console');
    assert.strictEqual(ctx.seatSourceFromHash('isolated-selkies', null, true), 'console');   // not a target name
});

test('a named target is kept; Isolated carries its streaming choice', () => {
    ['virtual', 'console', 'greeter', 'wayland-vnc', 'isolated'].forEach((t) => assert.strictEqual(ctx.seatSourceFromHash(t, null, true), t));
    assert.strictEqual(ctx.seatSourceFromHash('isolated', 'selkies', true), 'isolated-selkies');
    assert.strictEqual(ctx.seatSourceFromHash('isolated', 'selkies', false), 'isolated');
    assert.strictEqual(ctx.seatSourceFromHash('isolated', 'guac', true), 'isolated');
});

test('a source value maps back to a target and a streaming engine', () => {
    assert.deepStrictEqual(J(ctx.seatSourceParts('isolated-selkies')), { target: 'isolated', stream: 'selkies' });
    assert.deepStrictEqual(J(ctx.seatSourceParts('isolated')), { target: 'isolated', stream: 'guac' });
    assert.deepStrictEqual(J(ctx.seatSourceParts('console')), { target: 'console', stream: null });
});

test('someone signed in: the hint names them and recommends the console mirror', () => {
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 1, active_graphical_users: ['eddie'] });
    assert.strictEqual(a.signedIn, true);
    assert.strictEqual(a.text, 'eddie is signed in on this computer’s screen — Console (mirror) is recommended');
    assert.deepStrictEqual(J(a.recommend), ['console']);
    const src = ctx.SEAT_SOURCES.find((s) => s.value === 'console');
    assert.ok(/\(recommended\)$/.test(ctx.recommendedLabel('X', src.value, a)));
    assert.ok(!/recommended/.test(ctx.recommendedLabel('X', 'greeter', a)));
});

test('someone signed in but the relay gave no name: still advises, without inventing one', () => {
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 2 });
    assert.ok(/^Someone is signed in/.test(a.text));
});

test('nobody signed in: the hint recommends the login screen or Isolated', () => {
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 0 });
    assert.strictEqual(a.signedIn, false);
    assert.ok(/Login screen or Isolated is recommended/.test(a.text));
    assert.ok(/\(recommended\)$/.test(ctx.recommendedLabel('X', 'greeter', a)));
    assert.ok(/\(recommended\)$/.test(ctx.recommendedLabel('X', 'isolated', a)));
    assert.ok(!/recommended/.test(ctx.recommendedLabel('X', 'console', a)));
});

test('unknown (failed probe, null count) gives no advice and no recommended label', () => {
    [null, { ok: false }, { ok: true, active_graphical_sessions: null }, { ok: true }].forEach((r) => {
        const a = ctx.localLoginAdvice(r);
        assert.strictEqual(a.text, ''); assert.strictEqual(a.signedIn, null);
        assert.ok(ctx.SEAT_SOURCES.every((s) => !/recommended/.test(ctx.recommendedLabel('X', s.value, a))));
    });
});

test('the page wires the source choice into the Session modal: no Source select, switching reconnects and persists', () => {
    assert.ok(!/seatsource/.test(SRC), 'the bar has no duplicate Source select');
    assert.ok(/saveControls\(\);[^\n]*\n[\s\S]{0,200}rememberSeatChoice\(\);[\s\S]{0,300}teardown\(true\);[\s\S]{0,200}connect\(seatSourceParts\(value\)\.target\)/.test(SRC) ||
              /function applySeatSource[\s\S]{0,700}saveControls\(\);/.test(SRC) && /function switchSeatSource[\s\S]{0,500}connect\(seatSourceParts\(value\)\.target\)/.test(SRC));
    assert.ok(/if \(seatSwitchPending\(\)\) \{ switchSeatSource\(currentSeatSource\(\)\)/.test(SRC), 'Connect while connected switches source in-page');
    assert.ok(/"target=" \+ encodeURIComponent\(seatSourceParts\(cs\)\.target\)/.test(SRC));
    assert.ok(!/\$\("target"\)\.value = "console";\s*refreshUi\(\);\s*connect\("console"\)/.test(SRC), 'enterSeatMode must not force console');
});
