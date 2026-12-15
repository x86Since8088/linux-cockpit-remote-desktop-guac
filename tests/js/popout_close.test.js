#!/usr/bin/env node
// popout-close.js: the one place that closes pop-outs (1.20.2): top-level close (iframe case), ask the holder (same origin only),
// the registry by name, the re-acquire after a reload, and the ended-view fallback hook.
'use strict';
const assert = require('node:assert');
const test = require('node:test');

function fresh(over) {
  global.window = global; global.location = { href: 'https://host:9090/p/index.html', origin: 'https://host:9090' };
  global.name = ''; global.opener = null; global.top = global; global.closed = false; global.BroadcastChannel = undefined;
  delete require.cache[require.resolve('../../popout-close.js')]; require('../../popout-close.js');
  const PC = global.GuacPopoutClose; PC._reset(); Object.assign(global, over || {}); return PC;
}
const tick = (ms) => new Promise((r) => setTimeout(r, ms));

test('iframe: the same-origin TOP window is closed, not the frame', async () => {
  const PC = fresh(); const calls = [];
  global.top = { closed: false, location: { origin: 'https://host:9090' }, close() { calls.push('top'); this.closed = true; } };
  global.close = () => calls.push('self');
  const kept = []; PC.closeSelf({ sid: 'abc', closeCheckMs: 5, openerCloseMs: 5, onKept: () => kept.push(1) });
  assert.deepStrictEqual(calls, ['top']); await tick(30); assert.deepStrictEqual(kept, [], 'closed: no ended view'); global.top = global;
});
test('iframe: a cross-origin top (location throws) is never touched', () => {
  const PC = fresh(); global.top = { get location() { throw new Error('cross-origin'); }, close() { throw new Error('no'); } };
  assert.strictEqual(PC.topWindow(), global); global.top = global;
});
test('refused close -> the opener is asked (same origin) -> closes -> no ended view', async () => {
  const PC = fresh(); global.close = () => {}; global.name = 'edy-rdp-app-abc'; const posted = []; let closed = false;
  global.opener = { closed: false, postMessage: (m, o) => { posted.push([m, o]); closed = true; } };
  const kept = []; PC.closeSelf({ sid: 'abc', closeCheckMs: 5, openerCloseMs: 5, windowClosed: () => closed, onKept: () => kept.push(1) });
  await tick(40);
  assert.deepStrictEqual(posted, [[{ edyRdp: 'app-close-me', sid: 'abc', name: 'edy-rdp-app-abc' }, 'https://host:9090']]); assert.deepStrictEqual(kept, []);
});
test('opener link lost (reload): the BroadcastChannel is used; opener gone and no channel -> ended view at once with the "again" hook', async () => {
  let PC = fresh(); const sent = [];
  global.BroadcastChannel = function () { this.postMessage = (m) => sent.push(m); this.close = () => {}; };
  global.close = () => {}; global.name = 'edy-seat-1'; PC.closeSelf({ sid: '', closeCheckMs: 5, openerCloseMs: 5, windowClosed: () => false, onKept() {} });
  await tick(30); assert.strictEqual(sent.length, 1); assert.strictEqual(sent[0].name, 'edy-seat-1');
  PC = fresh(); const kept = []; global.close = () => {};
  PC.closeSelf({ closeCheckMs: 5, windowClosed: () => false, onKept: (again) => kept.push(typeof again) }); await tick(30);
  assert.deepStrictEqual(kept, ['function']);
});
test('holder: closes the registered handle of any plugin pop-out kind; refuses other names, sids and origins; a pop-out never closes others', () => {
  let PC = fresh(); let n = 0; const mk = () => ({ closed: false, close() { n++; this.closed = true; }, location: { href: 'https://host:9090/x' } });
  global.open = (u, name) => mk();
  const a = PC.open('u', 'edy-rdp-app-s1'), b = PC.open('u', 'edy-seat-5'), c = PC.open('u', 'edy-monitor-1-9');
  assert.strictEqual(PC.get('edy-seat-5'), b);
  assert.ok(PC.handleCloseRequest({ name: 'edy-rdp-app-s1', sid: 's1' }) && a.closed);
  assert.ok(PC.handleCloseRequest({ name: 'edy-seat-5' }) && b.closed); assert.ok(PC.handleCloseRequest({ name: 'edy-monitor-1-9' }) && c.closed);
  const before = n;
  for (const d of [{ name: 'other-window' }, { name: 'edy-rdp-app-s2', sid: 's1' }, { name: 'edy-rdp-app-s1', sid: 5 }, { name: '../x' }, null]) assert.strictEqual(PC.handleCloseRequest(d), false);
  PC.onMessage({ origin: 'https://evil.example', data: { edyRdp: 'app-close-me', name: 'edy-seat-5' } }); assert.strictEqual(n, before);
  PC = fresh(); PC.install({ popout: true }); global.open = () => { throw new Error('a pop-out never re-acquires by name'); };
  assert.strictEqual(PC.handleCloseRequest({ name: 'edy-seat-9' }), false, 'a pop-out closes only windows of its own registry');
  const own = mk(); PC.register('edy-rdp-app-s1-w3-1', own); assert.ok(PC.handleCloseRequest({ name: 'edy-rdp-app-s1-w3-1', sid: 's1' }) && own.closed, 'its own per-window pop-out, named <sid>-<window key>');
  delete global.open;
});
test('holder: re-acquires by name after a reload; a blank window that call created is closed again and reported as not found', () => {
  const PC = fresh(); let closes = 0;
  global.open = () => ({ close() { closes++; }, location: { href: 'https://host:9090/p#seat' } });
  assert.strictEqual(PC.handleCloseRequest({ name: 'edy-rdp-app-s1', sid: 's1' }), true); assert.strictEqual(closes, 1);
  global.open = () => ({ close() { closes++; }, location: { href: 'about:blank' } });
  assert.strictEqual(PC.handleCloseRequest({ name: 'edy-rdp-app-s1', sid: 's1' }), false); assert.strictEqual(closes, 2, 'the blank one is closed');
  delete global.open;
});
test('no duplicated close logic: only popout-close.js calls window.close/top.close on a pop-out', () => {
  const fs = require('node:fs'), path = require('node:path');
  for (const f of ['selkies-ui.js', 'guac-rdp.js', 'apps-ui.js', 'appbar.js', 'hamburger.js']) {
    const src = fs.readFileSync(path.join(__dirname, '..', '..', f), 'utf8').replace(/(^|\s)\/\/.*$/gm, '$1');
    assert.ok(!/(?:global|window)\.close\(\)/.test(src), f + ' must route closes through GuacPopoutClose');
    assert.ok(!/global\.open\(|window\.open\(/.test(src), f + ' must open pop-outs through GuacPopoutClose.open');
  }
});
