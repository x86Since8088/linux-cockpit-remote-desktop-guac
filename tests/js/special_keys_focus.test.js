#!/usr/bin/env node
// "Special keys" / Fullscreen toggles must leave the keyboard in the session. In a Selkies stream that is the sandboxed
// frame (#selkies-frame); the parent's #display is a plain div that cannot take focus, so focusing it left Ctrl+C / Ctrl+V
// (and every other key) on the toggle button in the parent page, never reaching the stream (1.19.3).
'use strict';
const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '..', '..', 'guac-rdp.js'), 'utf8');
const b = SRC.indexOf('// TESTHOOK:FOCUSSTREAM:BEGIN'), e = SRC.indexOf('// TESTHOOK:FOCUSSTREAM:END');
assert.ok(b !== -1 && e > b, 'FOCUSSTREAM sentinels not found');
function run(els) {
    const calls = [];
    const mk = (n) => ({ focus() { calls.push(n); } });
    const byId = {};
    Object.keys(els).forEach((k) => { if (els[k]) byId[k] = mk(k); });
    const ctx = vm.createContext({ document: { getElementById: (id) => byId[id] || null }, $: (id) => byId[id] || null });
    vm.runInContext(SRC.slice(b, e), ctx);
    ctx.focusStream();
    return calls;
}

test('a Selkies frame takes the focus, not #display', () => {
    assert.deepStrictEqual(run({ 'selkies-frame': true, display: true }), ['selkies-frame']);
});
test('without a Selkies frame #display is focused (Guacamole)', () => {
    assert.deepStrictEqual(run({ display: true }), ['display']);
});
test('the Special keys and Fullscreen handlers focus the stream, not #display', () => {
    const sk = SRC.slice(SRC.indexOf('function addSpecialKeysToggle'), SRC.indexOf('function addFullscreenButton'));
    assert.ok(/focusStream\(\)/.test(sk) && !/\$\("display"\)\.focus/.test(sk));
    const fs_ = SRC.slice(SRC.indexOf('function addFullscreenButton'), SRC.indexOf('function addFullscreenButton') + 1500);
    assert.ok(/focusStream\(\)/.test(fs_));
    assert.ok(/settled = function \(\) \{ lock\(\); focusStream\(\); \}/.test(SRC), 'refocus once fullscreen settles');
});
