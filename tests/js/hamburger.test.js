// SPDX-License-Identifier: BSD-3-Clause
// The floating, movable menu button of every pop-out (hamburger.js): collapsed by default (no reserved strip), opens the bar contents as a
// panel anchored to the button, Esc / click outside closes, drag is not a click, clamped, persisted per window kind, no focus theft.
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const { Doc, fakeWin } = require('./fixtures/fakedom.js');
const H = require('../../hamburger.js');
const ROOT = path.join(__dirname, '..', '..');

function rig(kind, over) {
  const doc = new Doc(), win = fakeWin(doc, 800, 600), panel = doc.createElement('div');
  panel.id = 'seatbar'; panel.offsetWidth = 300; panel.offsetHeight = 200; doc.body.appendChild(panel);
  const log = { focus: 0, toggles: [] };
  const hb = H.create(Object.assign({ win, doc, storage: win.storage, kind, panel, returnFocus: () => { log.focus++; }, onToggle: (o) => log.toggles.push(o) }, over || {}));
  return { doc, win, panel, hb, log, btn: hb.button };
}
const down = (r, x, y, id) => r.btn.dispatch('pointerdown', { pointerId: id || 1, clientX: x, clientY: y, button: 0 });
const move = (r, x, y, id) => r.btn.dispatch('pointermove', { pointerId: id || 1, clientX: x, clientY: y });
const up = (r, id) => r.btn.dispatch('pointerup', { pointerId: id || 1 });

test('collapsed by default: a small button floats top-left, the panel is hidden, nothing is reserved', () => {
  const r = rig('app');
  assert.strictEqual(r.btn.id, 'seathb');
  assert.strictEqual(r.panel.hidden, true);
  assert.strictEqual(r.hb.isOpen(), false);
  assert.deepStrictEqual(r.hb.position(), { x: 8, y: 8 });
  assert.strictEqual(r.btn.getAttribute('aria-expanded'), 'false');
  assert.strictEqual(r.doc.documentElement.classList.contains('hb-open'), false);
  const css = fs.readFileSync(path.join(ROOT, 'guac-rdp.css'), 'utf8');
  assert.match(css, /html\.monitor \{ --seatbar-h: 0px; \}/, 'the display gets the full window');
  assert.match(css, /html\.monitor #seathb \{[^}]*position:fixed; z-index:40;[^}]*opacity:\.55/);
  assert.doesNotMatch(css, /#seatbar \{[^}]*left:0; right:0/, 'no full-width strip');
});
test('a click opens the panel under the button; a second click closes it and the stream gets the keyboard back', () => {
  const r = rig('desktop');
  r.btn.dispatch('click', { detail: 1 });
  assert.strictEqual(r.hb.isOpen(), true); assert.strictEqual(r.panel.hidden, false);
  assert.strictEqual(r.btn.getAttribute('aria-expanded'), 'true');
  assert.strictEqual(r.panel.style.left, '8px'); assert.strictEqual(r.panel.style.top, '54px');   // below the 40px button + gap
  assert.strictEqual(r.log.focus, 0, 'opening does not move focus for a mouse click');
  r.btn.dispatch('click', { detail: 1 });
  assert.strictEqual(r.hb.isOpen(), false); assert.strictEqual(r.log.focus, 1);
  assert.deepStrictEqual(r.log.toggles, [true, false]);
});
test('opening by keyboard moves focus into the panel; a mouse press never focuses the button', () => {
  const r = rig('desktop'); const b = r.doc.createElement('button'); r.panel.appendChild(b);
  const ev = down(r, 10, 10); assert.strictEqual(ev.prevented, true, 'preventDefault on press keeps focus in the stream');
  up(r);
  r.btn.dispatch('click', { detail: 0 });                                    // Enter / Space
  assert.strictEqual(r.doc.activeElement, b);
});
test('Esc and a press outside close it; a press on the button or inside the panel does not; focus moving into the stream frame closes it', () => {
  const r = rig('desktop'); r.hb.open();
  r.doc.fire('keydown', { key: 'a' }); assert.strictEqual(r.hb.isOpen(), true);
  r.doc.fire('keydown', { key: 'Escape' }); assert.strictEqual(r.hb.isOpen(), false);
  r.hb.open();
  const inside = r.doc.createElement('span'); r.panel.appendChild(inside);
  r.doc.fire('pointerdown', { target: inside }); assert.strictEqual(r.hb.isOpen(), true);
  r.doc.fire('pointerdown', { target: r.btn }); assert.strictEqual(r.hb.isOpen(), true);
  r.doc.fire('pointerdown', { target: r.doc.body }); assert.strictEqual(r.hb.isOpen(), false);
  r.hb.open(); r.doc.activeElement = { tagName: 'IFRAME' }; r.win.fire('blur'); assert.strictEqual(r.hb.isOpen(), false, 'a click into the stream (the frame took focus)');
  r.hb.open(); r.doc.activeElement = r.panel; r.win.fire('blur'); assert.strictEqual(r.hb.isOpen(), true, 'a file dialog blurring the window does not close it');
});
test('a drag moves the button, is clamped to the viewport, is not a click, and is saved', () => {
  const r = rig('app');
  down(r, 20, 20); move(r, 22, 21);
  assert.deepStrictEqual(r.hb.position(), { x: 8, y: 8 }, 'under the 4px threshold nothing moves');
  move(r, 120, 220);
  assert.deepStrictEqual(r.hb.position(), { x: 108, y: 208 });
  move(r, 5000, 5000);
  assert.deepStrictEqual(r.hb.position(), { x: 760, y: 560 }, 'clamped: the 40px button stays inside the 800x600 window');
  move(r, -900, -900);
  assert.deepStrictEqual(r.hb.position(), { x: 0, y: 0 });
  move(r, 300, 100); up(r);
  assert.deepStrictEqual(JSON.parse(r.win.storage.getItem(H.KEY + 'app')), { x: 288, y: 88 });
  const ev = r.btn.dispatch('click', { detail: 1 });
  assert.strictEqual(r.hb.isOpen(), false, 'the click that ends a drag is swallowed');
  assert.strictEqual(ev.prevented, true);
  r.btn.dispatch('click', { detail: 1 });
  assert.strictEqual(r.hb.isOpen(), true, 'the next real click works');
});
test('a stale suppressed click never swallows a later press (touch: no click after a drag)', () => {
  const r = rig('app');
  down(r, 10, 10); move(r, 100, 100); up(r);
  down(r, 100, 100); up(r);                                                   // a new press resets the flag
  r.btn.dispatch('click', { detail: 1 });
  assert.strictEqual(r.hb.isOpen(), true);
});
test('the position is saved per window kind and restored, clamped; a resize re-clamps', () => {
  const doc = new Doc(), win = fakeWin(doc, 800, 600);
  win.storage.setItem(H.KEY + 'desktop', JSON.stringify({ x: 300, y: 200 }));
  win.storage.setItem(H.KEY + 'app', JSON.stringify({ x: 9999, y: -50 }));
  const mk = (kind) => { const p = doc.createElement('div'); doc.body.appendChild(p); return H.create({ win, doc, storage: win.storage, kind, panel: p }); };
  const d = mk('desktop'), a = mk('app');
  assert.deepStrictEqual(d.position(), { x: 300, y: 200 }, 'the desktop pop-out has its own place');
  assert.deepStrictEqual(a.position(), { x: 760, y: 0 }, 'a stale value is clamped into the window');
  win.innerWidth = 400; win.innerHeight = 300; win.fire('resize');
  assert.deepStrictEqual(d.position(), { x: 300, y: 200 }); assert.deepStrictEqual(a.position(), { x: 360, y: 0 });
  win.innerWidth = 320; win.innerHeight = 240; win.fire('resize');
  assert.deepStrictEqual(d.position(), { x: 280, y: 200 });
  win.storage.setItem(H.KEY + 'desktop', 'junk');
  assert.deepStrictEqual(mk('desktop').position(), { x: 8, y: 8 }, 'a broken value is the default place');
});
test('the open panel follows the button, flips above it when there is no room below, and stays inside the window', () => {
  const r = rig('desktop');
  r.hb.moveTo(700, 500); r.hb.open();
  assert.strictEqual(r.panel.style.left, '492px');                              // 800 - 300 - 8
  assert.strictEqual(r.panel.style.top, '294px');                               // above: 500 - 6 - 200
  r.hb.moveTo(10, 10); assert.strictEqual(r.panel.style.top, '56px'); assert.strictEqual(r.panel.style.left, '10px');
});
test('nothing done on the button or in the panel reaches the remote session', () => {
  const r = rig('app'); r.hb.open();
  ['pointerdown', 'pointerup', 'mousedown', 'mouseup', 'touchstart', 'touchend', 'wheel', 'contextmenu'].forEach((t) => {
    const ev = r.btn.dispatch(t, { pointerId: 1, button: 0, clientX: 5, clientY: 5 }); assert.strictEqual(ev.stopped, true, 'button ' + t);
    const inner = r.doc.createElement('span'); r.panel.appendChild(inner);
    const e2 = inner.dispatch(t, {}); assert.strictEqual(e2.stopped, true, 'panel ' + t);
  });
  const k = r.panel.dispatch('keydown', { key: 'x' }); assert.strictEqual(k.stopped, true, 'typing in the panel is not typed into the session');
});
test('pop-outs of every kind use it: the desktop and monitor pop-outs and the application pop-out, with the ids the other code uses', () => {
  const js = fs.readFileSync(path.join(ROOT, 'guac-rdp.js'), 'utf8');
  assert.strictEqual((js.match(/bar\.id = "seatbar";\s*document\.body\.appendChild\(bar\);\s*makeSeatMenu\(bar\);/g) || []).length, 2, 'monitor and seat pop-outs');
  assert.match(js, /kind: POPOUT_APP \? "app" : "desktop"/);
  const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
  const order = [...html.matchAll(/<script[^>]*src="([^"]+)"/g)].map((m) => m[1]);
  assert.ok(order.indexOf('hamburger.js') > 0 && order.indexOf('hamburger.js') < order.indexOf('guac-rdp.js'));
  assert.match(fs.readFileSync(path.join(ROOT, 'install.sh'), 'utf8'), /^PAGE=\([^)]*\bhamburger\.js\b[^)]*\bappbar\.js\b|^PAGE=\([^)]*\bappbar\.js\b[^)]*\bhamburger\.js\b/m);
});
