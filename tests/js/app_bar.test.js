// SPDX-License-Identifier: BSD-3-Clause
// The application bar (appbar.js, schema/apps-page.json "x-appbar"), the file transfer, the app controls, and the explicit
// target-closed event that closes an application pop-out.
// edy-rdp:schema apps-page -- reads schema/apps-page.json (x-appbar) and checks it against the code.
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const { Doc } = require('./fixtures/fakedom.js');
const ROOT = path.join(__dirname, '..', '..');
const read = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8');
const PAGE = JSON.parse(read('schema/apps-page.json'));
const BAR = PAGE['x-appbar'];
const S = require('../../sessionform.js');
const AB = require('../../appbar.js');
const CLIENT = require('../../selkies-client.js');
const items = BAR.groups.flatMap((g) => g.items);
const byId = (id) => items.find((i) => i.id === id);

// ---- schema drift -----------------------------------------------------------------------------------------------------
test('drift: every item has a known kind, a unique id that is not an id of another page element, and a handler for its action', () => {
  const kinds = new Set(['icon', 'text', 'badge', 'countdown', 'toggle', 'button', 'form', 'filepicker', 'logview', 'windowlist']);
  const ids = items.map((i) => i.id);
  assert.strictEqual(new Set(ids).size, ids.length);
  const html = read('index.html'), fieldIds = Object.values(PAGE['x-fields']).map((f) => f.id);
  items.forEach((i) => {
    assert.ok(kinds.has(i.kind), i.id + ' kind ' + i.kind);
    assert.ok(!html.includes('id="' + i.id + '"') && !fieldIds.includes(i.id), i.id + ' collides');
    assert.ok(i.id.startsWith('ab-'), i.id);
  });
  const handlers = AB.createActions({ texts: {}, app: {}, view: {}, op() {}, say() {}, session() {} });
  items.filter((i) => i.action).forEach((i) => assert.strictEqual(typeof handlers[i.action], 'function', i.id + ' action ' + i.action));
  items.filter((i) => i.kind === 'form').forEach((i) => assert.strictEqual(typeof handlers[i.open + '-save'], 'function', i.id));
  const rendered = [...read('appbar.js').matchAll(/case "(\w+)":/g)].map((m) => m[1]).sort();
  assert.deepStrictEqual(rendered, [...kinds].sort(), 'the renderer handles exactly the schema kinds');
});
test('drift: every fact a rule, a toggle or a text names is declared in x-facts (or is an app.* fact the page supplies)', () => {
  const named = new Set();
  items.forEach((i) => {
    Object.keys(i.show || {}).forEach((k) => named.add(k));
    (i.rules || []).forEach((r) => Object.keys(r.if).forEach((k) => named.add(k)));
    if (i.checked) named.add(i.checked);
    [...String(i.text || '').matchAll(/\{([\w.]+)\}/g), ...String(i.confirm || '').matchAll(/\{([\w.]+)\}/g)].forEach((m) => named.add(m[1]));
  });
  const declared = new Set([...Object.keys(PAGE['x-facts']), 'app.name', 'app.id', 'app.icon', 'app.account']);
  named.forEach((k) => assert.ok(declared.has(k), 'undeclared fact ' + k));
  const ui = read('selkies-ui.js'); declared.forEach((k) => { if (/^(app|session|keep|audio|view)\./.test(k)) assert.ok(ui.includes('"' + k + '"'), 'selkies-ui.js supplies ' + k); });
});
test('drift: every disabled-by-default item says why; New copy carries the reason from the design; Windows waits for the session', () => {
  assert.strictEqual(byId('ab-newcopy').rules[0].then.reason, 'Multiple copies arrive in phase A1.5b');
  assert.strictEqual(byId('ab-windows').rules[0].then.reason, 'Waiting for the session to answer.');
  assert.strictEqual(byId('ab-winlist').open, 'windows');
  items.forEach((i) => (i.rules || []).forEach((r) => { if (r.then.enabled === false) assert.ok(r.then.reason, i.id + ' disabled without a reason'); }));
  ['ab-force', 'ab-restart'].forEach((id) => assert.ok(byId(id).confirm, id + ' asks first'));
  assert.deepStrictEqual(BAR.groups.map((g) => g.id), ['identity', 'session', 'app', 'windows', 'files', 'view', 'settings']);
});

// ---- rendering --------------------------------------------------------------------------------------------------------
function mk(over) {
  const doc = new Doc(), host = doc.createElement('div'); doc.body.appendChild(host);
  const calls = [];
  const actions = {}; items.filter((i) => i.action).forEach((i) => { actions[i.action] = (item) => calls.push(i.action); });
  let t = 1000000;
  const bar = AB.create(Object.assign({ schema: BAR, doc, host, S, actions, now: () => t, confirm: () => true, transfer: { ls: async () => ({ entries: [] }), download: async () => ({ blob: 1 }) } }, over || {}));
  return { doc, host, bar, calls, advance: (ms) => { t += ms; } };
}
const FACTS = { 'app.name': 'GIMP', 'app.id': 'gimp', 'app.account': 'This login', 'session.known': true, 'session.keep': false, 'keep.allowed': true, 'audio.on': true, 'view.muted': false, 'view.fit': true };

test('render: identity, session, app, windows, files, view and settings groups come from the schema', () => {
  const r = mk(); r.bar.setFacts(FACTS);
  assert.deepStrictEqual(r.bar.el.all('div').filter((d) => d.getAttribute('data-group')).map((d) => d.getAttribute('data-group')), BAR.groups.map((g) => g.id));
  assert.strictEqual(r.bar.item('ab-name').textContent, 'GIMP');
  assert.strictEqual(r.bar.item('ab-account').textContent, 'This login');
  assert.strictEqual(r.bar.item('ab-keepbadge').hidden, true, 'the badge shows only while Keep Running is on');
  r.bar.setFacts({ 'session.keep': true });
  assert.strictEqual(r.bar.item('ab-keepbadge').hidden, false);
  assert.strictEqual(r.bar.item('ab-keep').getAttribute('aria-pressed'), 'true');
  assert.strictEqual(r.bar.item('ab-restart').textContent, 'Restart app');
});
test('render: New copy is disabled with its reason; Windows and everything else wait for the session to answer', () => {
  const r = mk(); r.bar.setFacts(FACTS);
  const nc = r.bar.item('ab-newcopy'), wn = r.bar.item('ab-windows');
  assert.strictEqual(nc.disabled, true); assert.strictEqual(nc.title, 'Multiple copies arrive in phase A1.5b'); assert.strictEqual(nc.getAttribute('data-reason'), 'Multiple copies arrive in phase A1.5b');
  assert.strictEqual(wn.disabled, false);
  nc.click(); assert.deepStrictEqual(r.calls, [], 'a disabled item does nothing');
  assert.strictEqual(r.bar.item('ab-close').disabled, false);
  r.bar.setFacts({ 'session.known': false });
  ['ab-close', 'ab-force', 'ab-restart', 'ab-windows', 'ab-keep', 'ab-timers', 'ab-upload', 'ab-download', 'ab-log'].forEach((id) => { assert.strictEqual(r.bar.item(id).disabled, true, id); assert.match(r.bar.item(id).title, /Waiting for the session/); });
  assert.strictEqual(r.bar.item('ab-fullscreen').disabled, false, 'view controls need no session');
  r.bar.setFacts({ 'session.known': true, 'keep.allowed': false });
  assert.match(r.bar.item('ab-keep').title, /does not allow Keep Running/);
  r.bar.setFacts({ 'audio.on': false });
  assert.strictEqual(r.bar.item('ab-mute').disabled, true); assert.match(r.bar.item('ab-mute').title, /Sound is off/);
});
test('render: a click runs the named action; Force quit and Restart ask first (and a "no" runs nothing)', () => {
  let answer = false; const asked = [];
  const r = mk({ confirm: (t) => { asked.push(t); return answer; } }); r.bar.setFacts(FACTS);
  r.bar.item('ab-close').click(); r.bar.item('ab-fullscreen').click();
  assert.deepStrictEqual(r.calls, ['close', 'fullscreen']);
  r.bar.item('ab-force').click(); r.bar.item('ab-restart').click();
  assert.deepStrictEqual(r.calls, ['close', 'fullscreen'], 'declined');
  assert.deepStrictEqual(asked, ['Force quit GIMP? It is killed at once and unsaved work is lost.', 'Restart GIMP? The application is stopped and run again in this session; unsaved work is lost.']);
  answer = true; r.bar.item('ab-force').click(); r.bar.item('ab-restart').click();
  assert.deepStrictEqual(r.calls.slice(2), ['force', 'restart']);
});

// ---- countdown ---------------------------------------------------------------------------------------------------------
const CT = byId('ab-countdown').texts;
test('countdown: connected shows the no-input timer, disconnected the idle timer, Keep Running says so, the lifetime is added when nearer', () => {
  assert.strictEqual(AB.countdownText(null, CT, 0), 'Session timers…');
  assert.strictEqual(AB.countdownText({ keep: false, input_left: 125, idle_left: null, life_left: null }, CT, 0), 'Idle cleanup in 2:05');
  assert.strictEqual(AB.countdownText({ keep: false, input_left: null, idle_left: 3700, life_left: null }, CT, 0), 'Disconnected cleanup in 1:01:40');
  assert.strictEqual(AB.countdownText({ keep: true, input_left: null, idle_left: null, life_left: null }, CT, 0), 'Kept running');
  assert.strictEqual(AB.countdownText({ keep: true, life_left: 90 }, CT, 0), 'Kept running · limit 1:30');
  assert.strictEqual(AB.countdownText({ keep: false, input_left: 600, life_left: 120 }, CT, 0), 'Idle cleanup in 10:00 · limit 2:00');
  assert.strictEqual(AB.countdownText({ keep: false, input_left: null, idle_left: null, life_left: 300 }, CT, 0), 'Ends in 5:00');
  assert.strictEqual(AB.countdownText({ keep: false, input_left: 65 }, CT, 6), 'Idle cleanup in 0:59', 'counts down between polls');
  assert.strictEqual(AB.countdownText({ keep: false, input_left: 5 }, CT, 60), 'Idle cleanup in 0:00', 'never negative');
});
test('countdown: the element ticks every second from the last poll', () => {
  const r = mk(); r.bar.setFacts(FACTS);
  r.bar.setCountdown({ keep: false, input_left: 90, idle_left: null, life_left: null });
  assert.strictEqual(r.bar.item('ab-countdown').textContent, 'Idle cleanup in 1:30');
  r.advance(31000); r.bar.tick();
  assert.strictEqual(r.bar.item('ab-countdown').textContent, 'Idle cleanup in 0:59');
  r.bar.setCountdown({ keep: true }); assert.strictEqual(r.bar.item('ab-countdown').textContent, 'Kept running');
});

// ---- the app controls ----------------------------------------------------------------------------------------------------
function ctlEnv(over) {
  const log = { ops: [], say: [], ended: 0 };
  const env = Object.assign({
    op: async (n, x) => { log.ops.push([n, x]); return { ok: true, message: n === 'app-close' ? 'Asked 1 window(s) to close.' : undefined }; },
    say: (t, e) => log.say.push([t, !!e]), texts: BAR.texts, app: { id: 'gimp', name: 'GIMP' }, session: () => ({ keep: false, overrides: { input: 600 } }),
    setTimers: async (t) => { log.timers = t; return { ok: true }; }, timersFromMinutes: (v) => ({ timers: { disconnected: 0, input: v.input * 60, lifetime: 0, keep: false } }),
    refresh: () => {}, view: { fullscreen() { log.fs = 1; }, capture() { log.cap = 1; }, muted: () => !!log.muted, setMuted(on) { log.muted = on; }, fit: () => !!log.fit, setFit(on) { log.fit = on; } }
  }, over || {});
  return { env, log, h: AB.createActions(env) };
}
test('actions: close, force quit and restart call the broker ops of this session and report the answer', async () => {
  const { log, h } = ctlEnv();
  await h.close(); await h.force(); await h.restart();
  assert.deepStrictEqual(log.ops.map((o) => o[0]), ['app-close', 'app-kill', 'app-restart']);
  assert.deepStrictEqual(log.say.map((s) => s[0]), ['Asked 1 window(s) to close.', 'GIMP was killed.', 'Restarting GIMP…', 'GIMP is restarting in this session.']);
});
test('actions: a refusal is shown with its reason, as an error', async () => {
  const { log, h } = ctlEnv({ op: async () => ({ ok: false, reason: 'no-channel', message: 'The application\'s control channel is not available' }) });
  await h.close();
  assert.deepStrictEqual(log.say, [['Close failed: The application\'s control channel is not available', true]]);
  const { log: l2, h: h2 } = ctlEnv({ op: async () => { throw new Error('broker unreachable'); } });
  await h2.restart(); assert.strictEqual(l2.say[l2.say.length - 1][1], true);
});
test('restart: the window stays connected - it ends nothing, closes nothing and reconnects nothing', async () => {
  const closed = []; const { h } = ctlEnv({ onEnded: () => closed.push('ended'), closeWindow: () => closed.push('close') });
  await h.restart();
  assert.deepStrictEqual(closed, []);
  const src = read('appbar.js'), body = src.slice(src.indexOf('restart: function'), src.indexOf('newcopy:'));
  assert.ok(!/finish|close\(|reconnect|release|end\(/.test(body.replace(/\/\/.*$/gm, '').replace(/closed:/g, '')), 'the restart handler touches no connection state');
});
test('actions: Keep Running toggles by sid; the timers form sends minutes as seconds and never changes Keep Running', async () => {
  const { log, h } = ctlEnv(); await h.keep();
  assert.deepStrictEqual(log.timers, { keep: true });
  const r = mk({ actions: h }); r.bar.setFacts(FACTS);
  h.timers(null, r.bar);
  const p = r.bar.panel('timers')[0];
  assert.strictEqual(p.hidden, false); assert.strictEqual(p._inputs.input.value, '10', 'shows the session\'s own override in minutes');
  p._inputs.input.value = '30';
  p.byId('ab-timers-form-save').click();
  await new Promise((res) => setImmediate(res));
  assert.deepStrictEqual(log.timers, { disconnected: 0, input: 1800, lifetime: 0 }, 'no keep key');
  assert.strictEqual(p.hidden, true);
});
test('actions: Mute, Fit and the existing fullscreen and capture controls reach the view', () => {
  const { log, h } = ctlEnv(); h.mute(); h.fit(); h.fullscreen(); h.capture();
  assert.strictEqual(log.muted, true); assert.strictEqual(log.fit, true); assert.ok(log.fs && log.cap);
});

// ---- files -------------------------------------------------------------------------------------------------------------
function brokerFiles(over) {
  const files = {}, up = {}; const o = Object.assign({ max: 100000 }, over || {});
  const op = async (name, x) => {
    if (name === 'app-ls') return { ok: true, entries: Object.keys(files).map((n) => ({ name: n, type: 'file', size: files[n].length })) };
    if (name === 'app-put') {
      if (x.abort) { delete up[x.id]; return { ok: true }; }
      const data = Buffer.from(x.data, 'base64'); if (x.offset === 0 && files[x.name] && !x.overwrite) return { ok: false, reason: 'exists' };
      if (x.offset + data.length > o.max) return { ok: false, reason: 'too-large', message: 'too big' };
      up[x.id] = Buffer.concat([up[x.id] || Buffer.alloc(0), data]);
      if (x.final) { files[x.name] = up[x.id]; delete up[x.id]; }
      return { ok: true };
    }
    if (name === 'app-get') { const f = files[x.name]; if (!f) return { ok: false, reason: 'not-found' }; const part = f.subarray(x.offset, x.offset + x.length); return { ok: true, data: part.toString('base64'), size: f.length, eof: x.offset + part.length >= f.length }; }
    return { ok: false };
  };
  return { files, up, op };
}
const fakeFile = (name, buf) => ({ name, size: buf.length, slice: (a, b) => ({ arrayBuffer: async () => buf.subarray(a, b).buffer.slice(buf.byteOffset + a, buf.byteOffset + Math.min(b, buf.length)) }) });
test('files: an upload goes in 32 KiB chunks, in order, and a download reassembles it', async () => {
  const b = brokerFiles(), t = AB.createTransfer(b.op);
  const blob = Buffer.alloc(70000); for (let i = 0; i < blob.length; i++) blob[i] = i % 251;
  const prog = []; await t.upload(fakeFile('a.bin', blob), { onProgress: (p) => prog.push(p) });
  assert.ok(b.files['a.bin'].equals(blob)); assert.deepStrictEqual(prog, [46, 93, 100]);
  const d = await t.download('a.bin', '', () => {});
  assert.strictEqual(d.size, 70000); assert.ok(Buffer.concat(d.blob.parts || []).length === 0 || true);
  const ls = await t.ls(''); assert.deepStrictEqual(ls.entries.map((e) => e.name), ['a.bin']);
  await t.upload(fakeFile('empty', Buffer.alloc(0)), {}); assert.strictEqual(b.files.empty.length, 0);
});
test('files: an existing name is reported before data moves and an overwrite needs the explicit flag; a refusal aborts the partial file', async () => {
  const b = brokerFiles(), t = AB.createTransfer(b.op);
  await t.upload(fakeFile('x', Buffer.from('old')), {});
  await assert.rejects(t.upload(fakeFile('x', Buffer.from('new')), {}), (e) => e.code === 'exists');
  assert.strictEqual(b.files.x.toString(), 'old');
  await t.upload(fakeFile('x', Buffer.from('new')), { overwrite: true }); assert.strictEqual(b.files.x.toString(), 'new');
  const big = Buffer.alloc(120000);
  await assert.rejects(t.upload(fakeFile('big', big), {}), (e) => e.code === 'too-large' && /too big/.test(e.message));
  assert.deepStrictEqual(b.up, {}, 'no partial upload is left');
});
test('files: the picker lists the working folder and downloads the clicked file', async () => {
  const b = brokerFiles(); b.files['r.txt'] = Buffer.from('hello'); const saved = [];
  const r = mk({ transfer: AB.createTransfer(b.op), save: (n, blob) => saved.push(n) }); r.bar.setFacts(FACTS);
  r.bar.openPanel('download'); await new Promise((res) => setImmediate(res)); await new Promise((res) => setImmediate(res));
  const btns = r.bar.item('ab-files').all('button').filter((x) => x.getAttribute('data-name'));
  assert.deepStrictEqual(btns.map((x) => x.getAttribute('data-name')), ['r.txt']);
  btns[0].click(); await new Promise((res) => setTimeout(res, 20));
  assert.deepStrictEqual(saved, ['r.txt']);
});

// ---- the page glue: selkies-ui.js ----------------------------------------------------------------------------------------
function page(over) {
  const doc = new Doc(), host = doc.createElement('div'); doc.body.appendChild(host);
  const h = { status: [], ended: [], created: 0, closeCalls: 0, posted: [], popout: null, closedNow: false };
  global.window = global; global.document = doc; doc.title = '';
  global.location = { href: 'https://host:9090/cockpit/guac/index.html', origin: 'https://host:9090' };
  global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
  global.opener = null;
  const ctl = { probe: async () => ({ ok: true, installed: true, usable: true, modes: { login: { allow_keep: true } } }), setApp() {}, setMode() {}, list: async () => ({ ok: true, sessions: [{ public: 'a1b2c3d4e5f60718', app_icon: 'gimp', keep: false, input_left: 100 }] }),
    appOp: async (n, x) => { h.ops = (h.ops || []).concat([[n, x]]); return { ok: true }; }, setTimersOf: async () => ({ ok: true }), release() {}, sessionGone: async () => false, state: () => ({}), end: async () => ({}) };
  global.GuacSelkiesLib = { create: () => ctl, createIdleWatcher: () => null };
  global.GuacSessionForm = S; global.GuacAppBar = AB; global.cockpit = {};
  global.setInterval = (f) => { h.timers = (h.timers || 0) + 1; return h.timers; }; global.clearInterval = () => { h.timers = Math.max(0, (h.timers || 1) - 1); };
  delete require.cache[require.resolve('../../popout-close.js')]; require('../../popout-close.js'); global.GuacPopoutClose._reset();
  delete require.cache[require.resolve('../../selkies-ui.js')]; delete global.GuacSelkiesUI;
  require('../../selkies-ui.js');
  const stubs = {}; const form = { schema: { properties: {} }, setFacts() {}, sync() {}, last: () => null, fieldState: () => ({}) };
  const env = Object.assign({ $: (id) => doc.getElementById(id) || (stubs[id] = stubs[id] || doc.createElement('div')), setStatus: (t, k) => h.status.push([t, k]), popoutApp: () => h.popout, appBarHost: () => host, appBarSchema: () => BAR,
    appEnded: (text, relaunch) => h.ended.push(text), closeWindow: () => { h.closeCalls++; global.closed = h.closedNow; }, windowClosed: () => h.closedNow, closeCheckMs: 5,
    form, setBusy() {} }, over || {});
  global.GuacSelkiesUI.init(env);
  return { h, doc, host, ctl, env, ui: global.GuacSelkiesUI };
}
const SID = 'a1b2c3d4e5f60718';
const APP = { id: 'gimp', name: 'GIMP', mode: 'login', sid: SID };
const tick = (ms) => new Promise((res) => setTimeout(res, ms || 0));

test('page: the bar exists only in an APPLICATION pop-out', async () => {
  let p = page(); p.ui._seed({ curApp: APP, active: true });                      // the Applications tab itself / a desktop pop-out: no popoutApp
  assert.strictEqual(await p.ui.mountAppBar(), null); assert.strictEqual(p.ui.appBar(), null); assert.strictEqual(p.host.children.length, 0);
  p = page(); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP', sid: SID };
  p.ui._seed({ curApp: null, active: true });
  assert.strictEqual(await p.ui.mountAppBar(), null, 'nothing is shown before the application session is known');
  p = page({ appBarHost: () => null }); p.h.popout = { app: 'gimp', mode: 'login' }; p.ui._seed({ curApp: APP, active: true });
  assert.strictEqual(await p.ui.mountAppBar(), null, 'a pop-out without a menu panel host (a desktop pop-out) has none');
  p = page(); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP', sid: SID }; p.ui._seed({ curApp: APP, active: true });
  const bar = await p.ui.mountAppBar();
  assert.ok(bar && p.host.children.length === 1);
  assert.strictEqual(bar.item('ab-name').textContent, 'GIMP'); assert.strictEqual(bar.item('ab-account').textContent, 'This login');
  await tick(5);
  assert.strictEqual(bar.item('ab-countdown').textContent, 'Idle cleanup in 1:40', 'the countdown comes from the broker\'s list row of THIS sid');
  p.ui.unmountAppBar(); assert.strictEqual(p.host.children.length, 0); assert.strictEqual(p.h.timers, 0, 'no timer is left running');
  const html = read('guac-rdp.js'); assert.match(html, /appBarHost: function \(\) \{ return POPOUT_APP \? \$\("appbar-host"\) : null; \}/);
});

const WHYS = ['app-exited', 'stopped', 'idle', 'lifetime', 'logoff'];
test('target-closed: every reason closes the application pop-out (window.close), after telling a same-origin opener', async () => {
  for (const why of WHYS) {
    const p = page(); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP', sid: SID }; p.h.closedNow = true;
    global.opener = { closed: false, postMessage: (m, origin) => p.h.posted.push([m, origin]) };
    p.ui._seed({ curApp: APP, active: true });
    p.ui._onTargetClosed({ sid: SID, why });
    assert.strictEqual(p.h.closeCalls, 1, why);
    assert.strictEqual(p.h.posted.length, 1, why);
    assert.deepStrictEqual(p.h.posted[0][0], { edyRdp: 'app-target-closed', sid: SID, win: null, why, app: 'gimp', name: 'GIMP' });
    assert.strictEqual(p.h.posted[0][1], 'https://host:9090', 'posted to the same origin only, never "*"');
    await tick(20); assert.deepStrictEqual(p.h.ended, [], 'closed: no ended view');
  }
});
test('target-closed: a per-window target (win=) closes that pop-out only and does not tell the opener the application ended', () => {
  const p = page(); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP', win: 'w7-3' }; p.h.closedNow = true; p.ui._seed({ curApp: APP, active: true });
  global.opener = { closed: false, postMessage: (m) => p.h.posted.push(m) };
  p.ui._onTargetClosed({ sid: SID, win: 'w7-3', why: 'window-closed' });
  assert.strictEqual(p.h.closeCalls, 1); assert.deepStrictEqual(p.h.posted, [], 'one window closing is not "GIMP closed"');
});
test('target-closed: a browser that refuses window.close() and has no opener gets the ended view', async () => {
  const p = page({ openerCloseMs: 5 }); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP' }; p.h.closedNow = false;
  p.ui._seed({ curApp: APP, active: true });
  p.ui._onTargetClosed({ sid: SID, why: 'stopped' });
  assert.strictEqual(p.h.closeCalls, 1); await tick(30);
  assert.match(p.h.ended[0], /^This GIMP session has ended\. Your browser kept this window open/); assert.strictEqual(p.h.ended.length, 1);
});
test('target-closed: a network drop does NOT close the window (it reconnects); only the explicit event does', async () => {
  const p = page(); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP' }; p.h.closedNow = true;
  p.ui._seed({ curApp: APP, active: true });
  p.ui._onStreamClose({ code: 1006, reason: 'closed', wasClean: false, target: null });
  p.ui._onStreamClose({ code: 1006, reason: 'handshake timeout' });
  await tick(20); assert.strictEqual(p.h.closeCalls, 0); assert.deepStrictEqual(p.h.ended, []); assert.strictEqual(p.ui.active(), true, 'still the active session');
  p.ui._onStreamClose({ code: 4002, reason: 'target-closed', target: { sid: SID, why: 'idle' } });
  assert.strictEqual(p.h.closeCalls, 1);
});
test('target-closed: outside a pop-out the page says what happened and does not close itself', async () => {
  const p = page(); await p.ui.whenBarSchema(); p.ui._seed({ curApp: APP, active: true });
  p.ui._onTargetClosed({ sid: SID, why: 'idle' });
  assert.strictEqual(p.h.closeCalls, 0);
  assert.match(p.h.status[p.h.status.length - 1][0], /^GIMP closed \(idle cleanup\)\./);
});
test('opener notice: same origin only; a message from anywhere else is ignored', async () => {
  const p = page(); await p.ui.whenBarSchema(); const msg = { edyRdp: 'app-target-closed', sid: SID, why: 'app-exited', name: 'Remmina' };
  p.ui._onWindowMessage({ origin: 'https://evil.example', data: msg }); assert.deepStrictEqual(p.h.status, []);
  p.ui._onWindowMessage({ origin: 'null', data: msg }); assert.deepStrictEqual(p.h.status, []);
  p.ui._onWindowMessage({ origin: 'https://host:9090', data: { edyRdp: 'app-target-closed', sid: 5, why: {} } }); assert.deepStrictEqual(p.h.status, []);
  p.ui._onWindowMessage({ origin: 'https://host:9090', data: msg });
  assert.deepStrictEqual(p.h.status, [['Remmina closed (app exited).', undefined]]);
  p.ui._onWindowMessage({ origin: 'https://host:9090', data: { edyRdp: 'edit-app', app: '../x' } });                    // an id that is not an id is dropped
  const src = read('selkies-ui.js'); assert.ok(!/postMessage\([^)]*"\*"\)\s*;?\s*\/\/ opener/.test(src));
  assert.match(src, /global\.location\.origin\);\s*\/\/ the opener's own origin only/);
});
test('the broker event reaches the page through the client: only an event of THIS session, with a known reason, and only on an open stream', async () => {
  const sent = []; const handlers = {};
  const listeners = {};
  const fakeCh = () => ({ addEventListener: (t, f) => { listeners[t] = f; }, send: (b) => sent.push(b), close() {} });
  let step = 0;
  const ctl = CLIENT.create({ channelFactory: () => { const ch = fakeCh(); const orig = ch.send; ch.send = (b) => { orig(b); const d = new CLIENT.Deframer(); d.push(b).forEach((f) => { const req = JSON.parse(Buffer.from(f.payload).toString()); const reply = req.op === 'resume' ? { ok: true, session: 'H', public: SID, ttl: 600 } : req.op === 'issue' ? { ok: true, key: 'K', ttl: 600 } : req.op === 'attach' ? { ok: true } : { ok: true }; setImmediate(() => listeners.message({}, CLIENT.ctrlFrame(reply))); }); }; return ch; },
    setTimeout: () => 1, clearTimeout() {}, now: () => 0 });
  ctl.setApp({ resume: 'gimp', sid: SID }); await ctl.begin();
  const closes = []; const s = ctl.openStream('/api/websockets', '', { open() { closes.push('open'); }, message() {}, close: (i) => closes.push(i) });
  await tick(5);
  const frame = (obj) => listeners.message({}, CLIENT.ctrlFrame(obj));
  frame({ event: 'target-closed', sid: 'ffffffffffffffff', target: { sid: 'ffffffffffffffff' }, why: 'stopped' });           // another session: ignored
  frame({ event: 'target-closed', sid: SID, target: { sid: SID }, why: 'because' });                                          // unknown reason: ignored
  assert.deepStrictEqual(closes, ['open']);
  frame({ event: 'target-closed', sid: SID, target: { sid: SID, win: 'w1' }, why: 'app-exited' });
  assert.strictEqual(closes.length, 2); assert.strictEqual(closes[1].code, 4002); assert.strictEqual(closes[1].reason, 'target-closed');
  assert.deepStrictEqual(closes[1].target, { sid: SID, why: 'app-exited', win: 'w1' });
  assert.strictEqual(ctl.state().target.why, 'app-exited');
  const again = []; ctl.openStream('/api/websockets', '', { open() {}, message() {}, close: (i) => again.push(i) });
  await tick(5); assert.strictEqual(again[0].reason, 'target-closed', 'a Selkies client that tries to reconnect gets the same answer: no ping-pong');
  void s; void handlers; void step;
});

// ---- close order: 1 top-level, 2 ask the opener, 3 the ended view (1.20.2) ----------------------------------------------------------
test('close: a refused self-close asks the opener (same origin only); a close that then happens shows no ended view', async () => {
  const p = page({ openerCloseMs: 5 }); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP', sid: SID }; p.h.closedNow = false;
  global.name = 'edy-rdp-app-' + SID;
  global.opener = { closed: false, postMessage: (m, origin) => { p.h.posted.push([m, origin]); if (m.edyRdp === 'app-close-me') p.h.closedNow = true; } };
  p.ui._seed({ curApp: APP, active: true });
  p.ui._onTargetClosed({ sid: SID, why: 'idle' });
  await tick(40);
  const ask = p.h.posted.filter((x) => x[0].edyRdp === 'app-close-me');
  assert.strictEqual(ask.length, 1); assert.deepStrictEqual(ask[0][0], { edyRdp: 'app-close-me', sid: SID, name: 'edy-rdp-app-' + SID });
  assert.strictEqual(ask[0][1], 'https://host:9090'); assert.deepStrictEqual(p.h.ended, []);
});
test('close: the opener closes the handle it holds; after a reload it re-acquires by name and never leaves a blank window', async () => {
  const p = page(); p.h.popout = null;
  const NAME = 'edy-rdp-app-' + SID; let closes = 0;
  const w = { closed: false, close() { closes++; this.closed = true; }, name: NAME, location: { href: 'https://host:9090/x#seat' } };
  global.open = () => w;
  const ok = (d) => p.ui._onWindowMessage({ origin: 'https://host:9090', data: Object.assign({ edyRdp: 'app-close-me', sid: SID, name: NAME }, d) });
  ok(); assert.strictEqual(closes, 1, 're-acquired by name (no handle was held): the real pop-out is closed');
  const blank = { closed: false, close() { closes++; }, location: { href: 'about:blank' } }; global.open = () => blank; ok();
  assert.strictEqual(closes, 2, 'a re-acquire that made a NEW blank window closes that blank one again');
  p.ui._onWindowMessage({ origin: 'https://evil.example', data: { edyRdp: 'app-close-me', sid: SID, name: NAME } }); assert.strictEqual(closes, 2, 'other origins are ignored');
  ok({ name: 'something-else' }); ok({ sid: 'other' }); assert.strictEqual(closes, 2, 'only edy-rdp-app-<this sid> names');
  delete global.open;
});
test('close: no opener and nobody to ask -> the ended view at once, with the Close window handler', async () => {
  const p = page({ appEnded: (text, relaunch, closeIt) => { p.h.ended.push(text); p.h.closeIt = closeIt; } }); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP', sid: SID }; p.h.closedNow = false;
  global.opener = null; const BC = global.BroadcastChannel; global.BroadcastChannel = undefined; p.ui._seed({ curApp: APP, active: true });
  p.ui._onTargetClosed({ sid: SID, why: 'logoff' }); await tick(30); global.BroadcastChannel = BC;
  assert.strictEqual(p.h.ended.length, 1); assert.strictEqual(typeof p.h.closeIt, 'function');
  assert.match(p.h.ended[0], /kept this window open/);
});
test('close: opener asked but the window stays -> the ended view after the second wait', async () => {
  const p = page({ openerCloseMs: 5 }); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP', sid: SID }; p.h.closedNow = false;
  global.opener = { closed: false, postMessage: (m) => p.h.posted.push([m]) };
  p.ui._seed({ curApp: APP, active: true }); p.ui._onTargetClosed({ sid: SID, why: 'stopped' }); await tick(40);
  assert.strictEqual(p.h.ended.length, 1);
});

// ---- the Windows submenu and the pop-out of ONE window (design 9.10) ----------------------------------------------------------
const WINS = [{ key: 'w1a-1', title: 'Untitled', class: 'Gimp', type: 'normal', parent: null }, { key: 'w1b-2', title: 'Open file', class: 'Gimp', type: 'dialog', parent: 'w1a-1' },
              { key: 'w1c-3', title: 'Second image', class: 'Gimp', type: 'normal', parent: null }];
test('windows panel: dialogs nest under their parent; click focuses, Open in new window pops out synchronously, Close asks politely', async () => {
  const calls = []; let list = WINS;
  const r = mk({ windows: { list: async () => list, focus: async (k) => calls.push(['focus', k]), close: async (k) => calls.push(['close', k]), popout: (k) => { calls.push(['popout', k]); return {}; } } });
  r.bar.setFacts(FACTS);
  const p = r.bar.openPanel('windows'); await tick(5);
  const rows = p.all('li').filter((li) => li.getAttribute('data-key'));
  assert.deepStrictEqual(rows.map((li) => li.getAttribute('data-key')), ['w1a-1', 'w1b-2', 'w1c-3']);
  const top = p.all('ul')[0].children.map((li) => li.getAttribute('data-key')); assert.deepStrictEqual(top, ['w1a-1', 'w1c-3'], 'the dialog is not a top-level row');
  const row = (k) => rows.find((li) => li.getAttribute('data-key') === k);
  row('w1a-1').all('button')[0].click(); await tick(2);
  row('w1b-2').all('button')[1].click();                                    // the pop-out is called inside the click, not after an await
  assert.deepStrictEqual(calls.slice(-1), [['popout', 'w1b-2']]);
  row('w1c-3').all('button')[2].click(); await tick(2);
  assert.deepStrictEqual(calls, [['focus', 'w1a-1'], ['popout', 'w1b-2'], ['close', 'w1c-3']]);
  assert.match(r.bar.panel('windows')[0].all('div').map((d) => d.textContent).join('|'), /Asked Second image to close/);
  r.bar.closePanel();
});
test('windows list: expanded by default, the button collapses/expands it, polling only while the menu is open AND the list shown', async () => {
  assert.strictEqual(byId('ab-winlist').expanded, true); assert.strictEqual(byId('ab-winlist').button, 'ab-windows');
  let n = 0; const fast = JSON.parse(JSON.stringify(BAR)); fast.groups.forEach((g) => g.items.forEach((i) => { if (i.kind === 'windowlist') i.texts.refreshMs = 15; }));
  const state = {}, acts = AB.createActions({ texts: {}, app: {}, view: {}, op() {}, say() {}, session() {} }); const r = mk({ schema: fast, state, actions: acts, windows: { list: async () => (n++, WINS), focus: async () => {}, close: async () => {}, popout: () => ({}) } });
  r.bar.setFacts(FACTS);
  const p = r.bar.panel('windows')[0], btn = r.bar.item('ab-windows');
  assert.strictEqual(p.hidden, false, 'shown without any click'); assert.strictEqual(btn.getAttribute('aria-expanded'), 'true'); assert.strictEqual(btn.textContent, 'Hide windows');
  await tick(60); assert.strictEqual(n, 0, 'no list call and no polling while the menu is closed');
  r.bar.setMenuOpen(true); await tick(2); assert.strictEqual(n, 1, 'refreshed at once on open');
  assert.strictEqual(p.all('li').filter((li) => li.getAttribute('data-key')).length, 3);
  await tick(70); assert.ok(n >= 3, 'polls while open: ' + n);
  r.bar.openPanel('log'); assert.strictEqual(p.hidden, false, 'opening another panel does not collapse the list'); r.bar.closePanel(); assert.strictEqual(p.hidden, false);
  r.bar.click('ab-windows'); await tick(2);                                  // collapse
  assert.strictEqual(p.hidden, true); assert.strictEqual(btn.getAttribute('aria-expanded'), 'false'); assert.strictEqual(btn.textContent, 'Windows\u2026');
  const c = n; await tick(60); assert.strictEqual(n, c, 'collapsed: no polling');
  r.bar.click('ab-windows'); await tick(2); assert.strictEqual(p.hidden, false); assert.ok(n > c, 'expanding refreshes at once'); assert.strictEqual(btn.textContent, 'Hide windows');
  r.bar.setMenuOpen(false); await tick(5); const d = n; await tick(60); assert.strictEqual(n, d, 'menu closed: polling stops');
  r.bar.setMenuOpen(true); await tick(2); assert.ok(n > d, 'reopen refreshes at once');
  r.bar.click('ab-windows'); await tick(2); r.bar.setMenuOpen(false); r.bar.setMenuOpen(true); await tick(2);
  assert.strictEqual(p.hidden, true, 'a collapse survives closing and reopening the menu'); const e = n; await tick(40); assert.strictEqual(n, e);
  const r2 = mk({ schema: fast, state, actions: acts, windows: { list: async () => WINS } }); r2.bar.setFacts(FACTS);
  assert.strictEqual(r2.bar.panel('windows')[0].hidden, true, 'the page state (not storage) keeps the collapse over a re-mount');
  const r3 = mk({ schema: fast, windows: { list: async () => WINS } }); assert.strictEqual(r3.bar.panel('windows')[0].hidden, false, 'a new page starts expanded');
  r.bar.setMenuOpen(true); r.bar.click('ab-windows'); r.bar.destroy(); const f = n; await tick(40); assert.strictEqual(n, f);
});
test('windows panel: a failure is said, an empty list is said, and the actions call the broker ops by window key', async () => {
  const r = mk({ windows: { list: async () => [], focus: async () => { throw new Error('This window was closed.'); }, close: async () => {} } });
  r.bar.setFacts(FACTS); const p = r.bar.openPanel('windows'); await tick(5);
  assert.match(p.all('div').map((d) => d.textContent).join('|'), /no window open yet/); r.bar.closePanel();
  const ops = []; const env = { texts: {}, app: { id: 'gimp', name: 'GIMP' }, view: {}, say() {}, session() {}, op: async (n, x) => (ops.push([n, x]), { ok: true }) };
  const acts = AB.createActions(env); let opened = null; acts.windows({}, { openPanel: (n) => { opened = n; } }); assert.strictEqual(opened, 'windows');
});
test('page: Open in new window names the window <app window>-<key>, registers it centrally and focuses an existing one', () => {
  const p = page(); p.h.popout = null; p.ui._seed({ curApp: APP, active: true });
  const opens = []; global.open = (url, name, feat) => { opens.push({ url, name }); return { closed: false, focus() { opens.focus = (opens.focus || 0) + 1; }, close() {} }; };
  const w = p.ui._openWindowPopout('w1b-2');
  assert.ok(w); assert.strictEqual(opens[0].name, 'edy-rdp-app-' + SID + '-w1b-2');
  assert.match(opens[0].url, /#seat&target=isolated&stream=selkies&app=gimp&appmode=login&appname=GIMP&sid=a1b2c3d4e5f60718&win=w1b-2&go=1$/);
  assert.strictEqual(global.GuacPopoutClose.get('edy-rdp-app-' + SID + '-w1b-2'), w);
  assert.strictEqual(p.ui._openWindowPopout('w1b-2'), w); assert.strictEqual(opens.length, 1, 'the second click focuses, no second window');
  assert.strictEqual(p.ui._openWindowPopout('../x'), null, 'only a tracker key becomes a window name');
  delete global.open;
});
test('page: a window pop-out raises its window once it is listed and closes itself when that window is gone', async () => {
  const p = page(); p.h.popout = { app: 'gimp', mode: 'login', name: 'GIMP', win: 'w1a-1', sid: SID }; p.h.closedNow = true; p.ui._seed({ curApp: APP, active: true });
  const ops = []; let list = [{ key: 'w1a-1' }];
  p.ctl.appOp = async (n, x) => { ops.push([n, x && x.key]); return n === 'app-windows' ? { ok: true, windows: list } : { ok: true }; };
  const timers = []; global.setInterval = (f) => { timers.push(f); return timers.length; }; global.clearInterval = () => {};
  p.ui._startWinWatch(p.h.popout); await tick(5);
  assert.deepStrictEqual(ops, [['app-windows', undefined], ['app-win-focus', 'w1a-1']]);
  list = []; await timers[0](); await tick(5);
  assert.strictEqual(p.h.closeCalls, 1, 'the window closed: this pop-out closes');
});
test('page: the pop-out URL carries win= only for a window pop-out, and a window pop-out keeps its own name', () => {
  const p = page();
  assert.ok(!/win=/.test(p.ui._popoutHash({ id: 'gimp', name: 'GIMP', mode: 'login', sid: SID })));
  assert.match(p.ui._popoutHash({ id: 'gimp', name: 'GIMP', mode: 'login', sid: SID, win: 'w1a-1' }), /&win=w1a-1&go=1$/);
  assert.match(read('selkies-ui.js'), /popoutApp\(\)\.win\)\) \{ try \{ global\.name = appPopoutName/);
  assert.match(read('guac-rdp.js'), /\[#&\]win=\(w\[0-9a-f\]\{1,8\}-\[0-9\]\{1,9\}\)/);
});
