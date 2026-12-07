#!/usr/bin/env node
// Pop-out source choice (guac-rdp.js, TESTHOOK:SESSIONHINT): a brand-new window opens the existing Session modal;
// a window that already chose (sessionStorage) or Reconnect (go=1) connects at once.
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
['SECDECIDE', 'SOURCEPICK', 'SESSIONHINT'].forEach((n) => vm.runInContext(block(n), ctx));
const J = (x) => JSON.parse(JSON.stringify(x));
const ALL = ['isolated', 'virtual', 'console', 'greeter', 'wayland-vnc'];

test('decision: fresh window (no go, no stored choice) opens the modal; go=1 or a stored choice auto-connects', () => {
    assert.strictEqual(ctx.seatShouldAutoConnect(null, null), false);
    assert.strictEqual(ctx.seatShouldAutoConnect('', null), false);
    assert.strictEqual(ctx.seatShouldAutoConnect('0', null), false);
    assert.strictEqual(ctx.seatShouldAutoConnect('true', ''), false);
    assert.strictEqual(ctx.seatShouldAutoConnect('1', null), true);
    assert.strictEqual(ctx.seatShouldAutoConnect(null, '{"target":"console","stream":null,"monitor":null}'), true);
    assert.strictEqual(ctx.seatShouldAutoConnect('1', '{"target":"console"}'), true);
});

test('go flag: added once, removed cleanly, other segments kept', () => {
    assert.strictEqual(ctx.withGoFlag('#seat&target=console&res=auto'), '#seat&target=console&res=auto&go=1');
    assert.strictEqual(ctx.withGoFlag('#seat&go=1&target=console'), '#seat&target=console&go=1');
    assert.strictEqual(ctx.withGoFlag(''), '#go=1');
    assert.strictEqual(ctx.withoutGoFlag('#seat&target=console&go=1'), '#seat&target=console');
    assert.strictEqual(ctx.withoutGoFlag('#seat&gone=1'), '#seat&gone=1');
});

test('someone signed in: console preselected; a different hash source is flagged', () => {
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 1, active_graphical_users: ['eddie'] });
    assert.deepStrictEqual(J(ctx.seatPreselect(a, 'console', ALL)), { value: 'console', requested: 'console', differs: false });
    assert.deepStrictEqual(J(ctx.seatPreselect(a, 'isolated', ALL)), { value: 'console', requested: 'isolated', differs: true });
});

test('nobody signed in: the login screen is preselected', () => {
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 0 });
    assert.deepStrictEqual(J(ctx.seatPreselect(a, 'console', ALL)), { value: 'greeter', requested: 'console', differs: true });
    assert.strictEqual(ctx.seatPreselect(a, 'console', ['console', 'isolated']).value, 'isolated');
});

test('no advice: the hash target stands; an unoffered request falls back to console', () => {
    const none = ctx.localLoginAdvice(null);
    assert.deepStrictEqual(J(ctx.seatPreselect(none, 'virtual', ALL)), { value: 'virtual', requested: 'virtual', differs: false });
    assert.deepStrictEqual(J(ctx.seatPreselect(null, 'remote', ALL)), { value: 'console', requested: 'console', differs: false });
});

test('"(recommended)" is appended to the #target option the advice names', () => {
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 1 });
    assert.strictEqual(ctx.recommendedLabel('Console', 'console', a), 'Console (recommended)');
    assert.strictEqual(ctx.recommendedLabel('Login screen', 'greeter', a), 'Login screen');
    assert.strictEqual(ctx.recommendedLabel('Console', 'console', null), 'Console');
});

test('wiring: fresh pop-out opens the Session modal without connecting; Connect click unlocks media; one chooser removed', () => {
    assert.ok(!/seatchooser|showSeatChooser|seat-choosing/.test(SRC), 'the separate chooser is gone');
    const seat = SRC.slice(SRC.indexOf('function enterSeatMode()'), SRC.indexOf('// ---- the main Connect panel'));
    assert.ok(/if \(auto\) \{ startPopoutMedia\(\); seatMediaStarted = true; if \(POPOUT_APP\) connectAppPopout\(\); else \{[^\n]*return; \}[\s\S]*card\.showModal\(\);/.test(seat));
    assert.ok(!/\n\s*connect\(fp\.target\);/.test(seat.replace(/if \(auto\)[^\n]*\n/, '')), 'no other unconditional connect');
    assert.ok(/seatShouldAutoConnect\(hashParam\("go"\), raw, !!POPOUT_APP\)/.test(seat));
    assert.ok(/writeHash\(withoutGoFlag\(location\.hash\)\)/.test(seat));
    assert.ok(/if \(SEAT_MODE\) \{ try \{ history\.replaceState\(history\.state, "", withGoFlag\(location\.hash\)\)/.test(SRC));
    assert.ok(/\$\("go"\)\.addEventListener\("click", function \(\) \{\s*unlockMediaFromGesture\(\);/.test(SRC));
    assert.ok(/rememberSeatChoice\(\);\s*if \(dlg && dlg\.open\) dlg\.close\(\);\s*\}\s*connect\(\);/.test(SRC), 'Connect records the choice then connects');
    assert.ok(/connect\("virtual"\);\s*\}/.test(SRC), 'Add Monitor unchanged');
    assert.ok(/sessionStorage\.setItem\(SEAT_CHOSEN_KEY/.test(SRC) && /SEAT_CHOSEN_KEY = "edy-seat-chosen"/.test(SRC));
});

test('hint: checking until the probe settles; a null/failed/timed-out probe settles to an explicit message', () => {
    const none = ctx.localLoginAdvice(null);
    assert.strictEqual(ctx.sessionSourceHint(none, false), ctx.SEAT_HINT_CHECKING);
    const settled = ctx.sessionSourceHint(none, true);
    assert.ok(/Couldn.t tell who is signed in on this computer.s screen/.test(settled) && /pick the source you want/.test(settled));
    assert.notStrictEqual(settled, ctx.SEAT_HINT_CHECKING);
    const a = ctx.localLoginAdvice({ ok: true, active_graphical_sessions: 1, active_graphical_users: ['eddie'] });
    assert.strictEqual(ctx.sessionSourceHint(a, true), a.text);
    assert.ok(/seatAdvice = localLoginAdvice\(r\);\s*seatAdviceSettled = true;/.test(SRC));
    assert.ok(/h\.textContent = sessionSourceHint\(seatAdvice, seatAdviceSettled\)/.test(SRC));
});

test('application pop-outs skip the Session modal (also after a refresh); desktop pop-outs still ask first', () => {
    assert.strictEqual(ctx.seatShouldAutoConnect(null, null, true), true, 'an application window connects at once, no go flag and no stored choice needed');
    assert.strictEqual(ctx.seatShouldAutoConnect(null, null, false), false, 'a desktop pop-out with nothing chosen still opens the Session modal');
    assert.strictEqual(ctx.seatShouldAutoConnect(null, null), false);
    const seat = SRC.slice(SRC.indexOf('function enterSeatMode()'), SRC.indexOf('// ---- the main Connect panel'));
    assert.ok(/seatShouldAutoConnect\(hashParam\("go"\), raw, !!POPOUT_APP\)/.test(seat), 'only a window carrying app=<id> counts as an application');
    assert.ok(/POPOUT_APP \? \(POPOUT_APP\.name \|\| POPOUT_APP\.app\) \+ " \\u2014 Remote Desktop" : "Physical Monitor/.test(seat), 'title "<App> - Remote Desktop"');
});

test('desktop Connect: "Open in: Pop-out window" opens the existing desktop pop-out from the click; the default and the pop-out itself connect in the page', () => {
    assert.ok(/function wantsDesktopPopout\(\) \{\s*return \$\("target"\)\.value === "isolated" && \$\("streaming"\) && \$\("streaming"\)\.value === "selkies" && \$\("opt-openin"\) && \$\("opt-openin"\)\.value === "popout";/.test(SRC));
    assert.ok(/function desktopPopoutClick\(\) \{[^]*?if \(SEAT_MODE \|\| !wantsDesktopPopout\(\)\) return false;[^]*?openSeatWindow\(\);\s*return true;/.test(SRC), 'never from inside a pop-out');
    assert.ok(/\$\("go"\)\.addEventListener\("click", function \(\) \{\s*unlockMediaFromGesture\(\);[^]*?if \(desktopPopoutClick\(\)\) return;/.test(SRC), 'decided synchronously in the click handler');
    const html = fs.readFileSync(path.join(__dirname, '..', '..', 'index.html'), 'utf8');
    assert.ok(/<select id="opt-openin"><option value="page">This page<\/option><option value="popout">Pop-out window<\/option><\/select>/.test(html), 'the first option (the default) is This page');
});
