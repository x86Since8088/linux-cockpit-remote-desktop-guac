#!/usr/bin/env node
// The audio/clipboard unlock helpers (guac-rdp.js, TESTHOOK:MEDIAUNLOCK): a pop-out has no click of its
// own, so the first gesture resumes the shared AudioContext (one shot), and the banner asks only for what
// is actually blocked.
'use strict';

const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '..', '..', 'guac-rdp.js'), 'utf8');
const b = SRC.indexOf('// TESTHOOK:MEDIAUNLOCK:BEGIN'), e = SRC.indexOf('// TESTHOOK:MEDIAUNLOCK:END');
assert.ok(b !== -1 && e > b, 'TESTHOOK:MEDIAUNLOCK sentinels not found');
const ctx = vm.createContext({});
vm.runInContext(SRC.slice(b, e), ctx);

function fakeDoc() {
    const l = {};
    return {
        l,
        addEventListener(t, f, cap) { (l[t] = l[t] || []).push({ f, cap }); },
        removeEventListener(t, f) { l[t] = (l[t] || []).filter((x) => x.f !== f); },
        fire(t) { (l[t] || []).slice().forEach((x) => x.f({ type: t })); },
        count() { return Object.values(l).reduce((n, a) => n + a.length, 0); },
    };
}

test('the first gesture runs the callback once and removes every listener', () => {
    const d = fakeDoc(); let n = 0;
    ctx.onFirstGesture(d, () => { n++; });
    assert.strictEqual(d.count(), 3);
    d.fire('keydown'); d.fire('pointerdown'); d.fire('touchstart');
    assert.strictEqual(n, 1);
    assert.strictEqual(d.count(), 0);
});

test('the listeners are capture-phase on pointerdown, keydown and touchstart', () => {
    const d = fakeDoc();
    ctx.onFirstGesture(d, () => {});
    ['pointerdown', 'keydown', 'touchstart'].forEach((t) => {
        assert.ok(d.l[t] && d.l[t][0].cap === true, t + ' is not a capture listener');
    });
});

test('a cancelled one-shot never fires', () => {
    const d = fakeDoc(); let n = 0;
    const cancel = ctx.onFirstGesture(d, () => { n++; });
    cancel(); d.fire('pointerdown');
    assert.strictEqual(n, 0); assert.strictEqual(d.count(), 0);
});

test('audio is blocked when the context is not running, or when nothing has been clicked and no context exists', () => {
    assert.strictEqual(ctx.audioBlocked('suspended', true), true);
    assert.strictEqual(ctx.audioBlocked('running', false), false);
    assert.strictEqual(ctx.audioBlocked(null, false), true);
    assert.strictEqual(ctx.audioBlocked(null, true), false);
    assert.strictEqual(ctx.audioBlocked(null, undefined), false);   // no userActivation API: do not nag
});

test('the banner asks only for what is blocked and wanted', () => {
    const n = (o) => ctx.mediaUnlockNeeds(o);
    assert.deepStrictEqual(JSON.parse(JSON.stringify(n({ wantSound: true, audioState: 'suspended', clipOn: false, clipPerm: 'prompt' }))),
        { audio: true, clip: false, any: true });
    assert.strictEqual(n({ wantSound: false, audioState: 'suspended', clipOn: false, clipPerm: 'granted' }).any, false);
    assert.strictEqual(n({ wantSound: true, audioState: 'running', clipOn: true, clipPerm: 'prompt' }).clip, true);
    assert.strictEqual(n({ wantSound: true, audioState: 'running', clipOn: true, clipPerm: 'granted' }).any, false);
    assert.strictEqual(n({ wantSound: true, audioState: 'running', clipOn: true, clipPerm: null }).any, false);
});

test('the banner text and the Chrome site-setting note are the specified ones', () => {
    assert.strictEqual(ctx.MEDIA_BANNER_TEXT, 'Click to enable sound and clipboard');
    assert.ok(/Site settings .* Sound .* Allow for this address/.test(ctx.MEDIA_BANNER_NOTE));
});

test('the page wires the resume into pop-outs and the Connect click', () => {
    assert.ok(/startPopoutMedia\(\);\s*connect\("virtual"\)/.test(SRC));
    assert.ok(/startPopoutMedia\(\);\s*seatMediaStarted = true;[^\n]*connect\(fp\.target\)/.test(SRC));
    assert.ok(/\$\("go"\)\.addEventListener\("click", function \(\) \{\s*unlockMediaFromGesture\(\);[\s\S]{0,900}\n\s*connect\(\);\s*\}\)/.test(SRC));
});
