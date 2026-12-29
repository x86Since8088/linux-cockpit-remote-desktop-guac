#!/usr/bin/env node
// SPDX-License-Identifier: BSD-3-Clause
// The Session form is declared in schema/session-types.json and interpreted by sessionform.js.
//   drift      the schema and index.html / guac-rdp.js TARGETS name the same targets, fields, options and labels
//   engine     every target x streaming x Selkies state x companion state: visible fields, option state, chosen values
//   DOM        the engine applied to a small fake page: hides, disables, falls back, remembers per target, defaults
//   refs       every x-refs entry resolves and every file carrying the edy-rdp:schema marker is listed
'use strict';
const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ROOT = path.join(__dirname, '..', '..');
const read = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8');
const SCHEMA = JSON.parse(read('schema/session-types.json'));
const HTML = read('index.html');
const form = require('../../sessionform.js');
const TYPES = Object.keys(SCHEMA['x-types']);

function decode(s) {
  return s.replace(/&mdash;/g, '—').replace(/&times;/g, '×').replace(/&amp;/g, '&').replace(/&rarr;/g, '→').replace(/&larr;/g, '←');
}
function selectOptions(id) {
  const m = new RegExp('<select id="' + id + '">([\\s\\S]*?)</select>').exec(HTML);
  assert.ok(m, 'select #' + id + ' not in index.html');
  const out = {};
  const re = /<option value="([^"]*)">([^<]*)<\/option>/g; let o;
  while ((o = re.exec(m[1])) !== null) out[o[1]] = decode(o[2]);
  return out;
}

// ---- drift ------------------------------------------------------------------------------------------------
test('drift: Session targets: index.html options == schema types, same order, same labels', () => {
  const html = selectOptions('target');
  assert.deepStrictEqual(Object.keys(html), SCHEMA.properties.target.enum);
  assert.deepStrictEqual(TYPES.slice().sort(), SCHEMA.properties.target.enum.slice().sort());
  TYPES.forEach((t) => assert.strictEqual(html[t], SCHEMA['x-types'][t].label, t));
});
test('drift: every select in the schema has exactly the options index.html has (values and, where declared, labels)', () => {
  ['streaming', 'authmode', 'resolution', 'scale'].forEach((name) => {
    const f = SCHEMA['x-fields'][name], html = selectOptions(f.id);
    assert.deepStrictEqual(Object.keys(html).sort(), SCHEMA.properties[name]['enum'].slice().sort(), name + ' values');
    if (f.optionLabels) assert.deepStrictEqual(html, f.optionLabels, name + ' labels');
    if (f.base.options) assert.deepStrictEqual(Object.keys(f.base.options), Object.keys(html), name + ' option declarations');
    TYPES.forEach((t) => { const o = ((SCHEMA['x-types'][t].fields[name] || {}).options) || {};
      Object.keys(o).forEach((v) => assert.ok(v in html, t + '/' + name + '/' + v + ' is not an option in index.html')); });
  });
});
test('drift: every field id, wrapper and note id in the schema exists in index.html, and the order names exactly the fields', () => {
  const ids = new Set(); let m; const re = /\bid="([^"]+)"/g; while ((m = re.exec(HTML)) !== null) ids.add(m[1]);
  Object.keys(SCHEMA['x-fields']).forEach((n) => {
    const f = SCHEMA['x-fields'][n];
    [f.id, f.wrap, f.noteId].filter(Boolean).forEach((i) => assert.ok(ids.has(i), n + ': #' + i + ' missing from index.html'));
  });
  assert.ok(ids.has(SCHEMA['x-hint'].id));
  assert.deepStrictEqual(SCHEMA['x-order'].slice().sort(), Object.keys(SCHEMA['x-fields']).sort());
  const props = Object.keys(SCHEMA.properties).filter((p) => p !== 'target' || true);
  Object.keys(SCHEMA['x-fields']).filter((n) => n !== 'companionsetup' && n !== 'timers').forEach((n) => assert.ok(props.includes(n), n + ' has no property'));
});
test('drift: every form control in index.html Session window is a field of the schema', () => {
  const have = new Set(Object.values(SCHEMA['x-fields']).map((f) => f.id));
  ['target', 'streaming', 'opt-companion', 'opt-keep', 't-disc', 't-input', 't-life', 'host', 'port', 'authmode', 'user', 'pass', 'resolution', 'scale',
   'opt-clipboard', 'opt-audio', 'opt-xmouse', 'opt-trace'].forEach((i) => {
    assert.ok(new RegExp('<(input|select)\\b[^>]*\\bid="' + i + '"').test(HTML), i + ' not in index.html');
    assert.ok(have.has(i), i + ' not in the schema');
  });
});
test('drift: guac-rdp.js TARGETS (connection plumbing) agrees with the schema', () => {
  const src = read('guac-rdp.js'), b = src.indexOf('var TARGETS = {'), e = src.indexOf('\n    };', b);
  assert.ok(b >= 0 && e > b);
  const ctx = vm.createContext({}); vm.runInContext(src.slice(b, e + 7) + '\nthis.T = TARGETS;', ctx);
  assert.deepStrictEqual(Object.keys(ctx.T).sort(), TYPES.slice().sort());
  TYPES.forEach((t) => {
    const s = SCHEMA['x-types'][t], c = ctx.T[t];
    assert.strictEqual(c.port, s['x-connection'].port, t + ' port');
    assert.strictEqual(c.mode, s['x-connection'].mode, t + ' mode');
    assert.strictEqual(!!c.managed, s.managed, t + ' managed');
    assert.strictEqual(!!c.remote, s.remote, t + ' remote');
    assert.strictEqual(!!c.admin, s.admin, t + ' admin');
    assert.strictEqual(!!c.vnc, s.vnc, t + ' vnc');
    assert.ok(!('note' in c), t + ': the note text lives in the schema');
  });
});

// ---- engine -----------------------------------------------------------------------------------------------
const SELKIES = {            // the probe's three answers
  absent: { 'selkies.installed': false, 'selkies.usable': false, 'selkies.why': '', 'selkies.whyShort': '' },
  broken: { 'selkies.installed': true, 'selkies.usable': false, 'selkies.why': 'Your Selkies session could not be started.', 'selkies.whyShort': 'Your Selkies session could not be started' },
  usable: { 'selkies.installed': true, 'selkies.usable': true, 'selkies.why': '', 'selkies.whyShort': '' }
};
function ev(target, streaming, sel, o) {
  o = o || {};
  const facts = Object.assign({ admin: !!o.admin, active: !!o.active, 'companion.name': 'me-selkies', 'companion.mapped': !!o.mapped }, SELKIES[sel]);
  const state = { target, streaming, authmode: o.authmode || 'auto', companion: !!o.companion, host: '', port: o.port || '3389', user: '', pass: '',
                  resolution: 'window', scale: 'fit', clipboard: false, audio: false, xmouse: true, trace: false };
  return form.evaluate(SCHEMA, state, facts, o);
}
const DEFAULTS = form.create(SCHEMA, { doc: { getElementById: () => null } });
const PHYS = 'Not applicable: this shows your own physical session';
// independent expectation per target (written out by hand, not read from the schema)
const WANT = {
  isolated:      { auth: false, host: false, port: false, user: false, pass: false, clip: true,  guac: 'Guacamole — GNOME Remote Login (RDP)', comp: 'Coming later: needs a managed credential for the companion' },
  virtual:       { auth: true,  host: false, port: false, user: false, pass: false, clip: true,  guac: 'Guacamole (RDP)', comp: PHYS },
  console:       { auth: true,  host: false, port: false, user: false, pass: false, clip: true,  guac: 'Guacamole (RDP)', comp: PHYS },
  greeter:       { auth: true,  host: false, port: false, user: false, pass: false, clip: true,  guac: 'Guacamole (RDP)', comp: 'Not applicable: this shows the login screen' },
  'wayland-vnc': { auth: false, host: false, port: false, user: false, pass: false, clip: true,  guac: 'Guacamole (VNC)', comp: 'Coming later: the relay starts this desktop for your login only' },
  vnc:           { auth: false, host: true,  port: true,  user: false, pass: true,  clip: false, guac: 'Guacamole (VNC)', comp: 'Not applicable: remote host', dport: '5900' },
  remote:        { auth: false, host: true,  port: true,  user: true,  pass: true,  clip: false, guac: 'Guacamole (RDP)', comp: 'Not applicable: remote host', dport: '3389' }
};
test('engine: every target x streaming x Selkies state x companion state', () => {
  let n = 0;
  TYPES.forEach((t) => ['guac', 'selkies'].forEach((s) => Object.keys(SELKIES).forEach((sel) => [false, true].forEach((mapped) => [false, true].forEach((comp) => {
    n++;
    const w = WANT[t], m = ev(t, s, sel, { mapped, companion: comp }), F = m.fields, id = [t, s, sel, mapped, comp].join('/');
    const installed = sel !== 'absent', canSelkies = t === 'isolated' && sel === 'usable';
    assert.strictEqual(F.authmode.visible, w.auth, id + ' authmode');
    assert.strictEqual(F.host.visible, w.host, id + ' host'); assert.strictEqual(F.port.visible, w.port, id + ' port');
    assert.strictEqual(F.user.visible, w.user, id + ' user'); assert.strictEqual(F.pass.visible, w.pass, id + ' pass');
    assert.strictEqual(DEFAULTS.defaultFor(t, 'clipboard'), w.clip, id + ' clipboard default');
    ['resolution', 'scale', 'clipboard', 'audio', 'xmouse', 'trace', 'target'].forEach((f) => assert.ok(F[f].visible, id + ' ' + f + ' always shown'));
    // Streaming: shown only when Selkies is installed; Guacamole always selectable; Selkies only for Isolated + usable
    assert.strictEqual(F.streaming.visible, installed, id + ' streaming visible');
    const og = F.streaming.options.find((o) => o.value === 'guac'), os = F.streaming.options.find((o) => o.value === 'selkies');
    assert.strictEqual(og.disabled, false, id); assert.strictEqual(og.label, w.guac, id);
    assert.strictEqual(os.disabled, !canSelkies, id + ' selkies option');
    if (canSelkies) assert.strictEqual(os.label, 'Selkies — separate private desktop', id);
    else if (t !== 'isolated') assert.strictEqual(os.label, 'Selkies — Isolated session only', id);
    else if (sel === 'broken') assert.strictEqual(os.label, 'Selkies — unavailable: Your Selkies session could not be started', id);
    if (!canSelkies && sel !== 'absent') assert.ok(os.reason, id + ' a disabled option says why');
    assert.strictEqual(F.streaming.value, (s === 'selkies' && canSelkies) ? 'selkies' : 'guac', id + ' chosen engine');
    // companion: applies only for Isolated + Selkies (as chosen after the fallback); the reason says why otherwise
    const chosenSelkies = F.streaming.value === 'selkies', applies = t === 'isolated' && chosenSelkies;
    assert.strictEqual(F.companion.visible, installed, id + ' companion visible');
    assert.strictEqual(F.companion.applies, applies, id + ' companion applies');
    assert.strictEqual(F.companion.enabled, applies, id + ' companion enabled');
    if (applies) { assert.strictEqual(F.companion.note, '(me-selkies, isolated from your session)', id); assert.strictEqual(F.companion.reason, ''); }
    else assert.strictEqual(F.companion.note, t === 'isolated' ? w.comp : w.comp, id + ' companion note');
    if (!applies) assert.strictEqual(F.companion.reason, w.comp, id);
    // setup panel: toggle on + applies + account not mapped yet + Selkies installed
    assert.strictEqual(F.companionsetup.visible, installed && comp && applies && !mapped, id + ' setup panel');
  })))));
  assert.strictEqual(n, 7 * 2 * 3 * 2 * 2);
});
test('engine: Sign in = manual shows the credential fields on local desktops only', () => {
  ['virtual', 'console', 'greeter'].forEach((t) => {
    const a = ev(t, 'guac', 'absent', { authmode: 'auto' }).fields, b = ev(t, 'guac', 'absent', { authmode: 'manual' }).fields;
    assert.deepStrictEqual([a.user.visible, a.pass.visible, b.user.visible, b.pass.visible], [false, false, true, true], t);
  });
  ['isolated', 'wayland-vnc'].forEach((t) => {
    const b = ev(t, 'guac', 'absent', { authmode: 'manual' }).fields;
    assert.deepStrictEqual([b.authmode.visible, b.user.visible, b.pass.visible], [false, false, false], t);
  });
});
test('engine: the hint text (description + what applies)', () => {
  const h = (t, o) => ev(t, 'guac', 'absent', o).hint;
  assert.strictEqual(h('isolated'), SCHEMA['x-types'].isolated.description + '  You reach your own session; no credentials needed.');
  assert.match(h('console', { admin: false }), /Requires administrative access\.  ⚠ Needs administrative access\.$/);
  assert.match(h('console', { admin: true }), /The gate key is read from the server; you never see or type it\.$/);
  assert.strictEqual(h('console', { admin: true, authmode: 'manual' }), SCHEMA['x-types'].console.description);
  assert.match(h('vnc'), /Password only/); assert.match(h('remote'), /allow-listed\.$/);
  assert.match(h('virtual'), /The gate key is read/);
});
test('engine: a remembered engine is used where it is valid and falls back to Guacamole where it is not', () => {
  const pref = { streaming: 'selkies' };
  assert.strictEqual(ev('isolated', 'guac', 'usable', { pref }).fields.streaming.value, 'selkies');
  assert.strictEqual(ev('isolated', 'guac', 'broken', { pref }).fields.streaming.value, 'guac');
  assert.strictEqual(ev('virtual', 'selkies', 'usable', { pref }).fields.streaming.value, 'guac');
});
test('engine: notes name the reason and the "next Connect" rule', () => {
  assert.strictEqual(ev('isolated', 'guac', 'broken').fields.streaming.note, 'Your Selkies session could not be started.');
  assert.strictEqual(ev('isolated', 'selkies', 'usable').fields.streaming.note, 'A separate private desktop (not GNOME), streamed over this Cockpit connection.');
  assert.strictEqual(ev('isolated', 'guac', 'usable').fields.streaming.note, '');
  assert.strictEqual(ev('virtual', 'guac', 'usable').fields.streaming.note, '');
  assert.strictEqual(ev('isolated', 'selkies', 'usable', { active: true }).fields.streaming.note,
    'A separate private desktop (not GNOME), streamed over this Cockpit connection. A change applies on the next Connect.');
  assert.strictEqual(ev('virtual', 'guac', 'usable', { active: true }).fields.streaming.note, 'A change applies on the next Connect.');
  // the companion toggle is locked while a Selkies session is live, though it still applies
  const c = ev('isolated', 'selkies', 'usable', { active: true }).fields.companion;
  assert.deepStrictEqual([c.applies, c.enabled], [true, false]);
});
test('engine: defaults apply only to fields the user has not touched', () => {
  assert.strictEqual(ev('vnc', 'guac', 'absent', { port: '3389' }).fields.port.value, '5900');
  assert.strictEqual(ev('remote', 'guac', 'absent', { port: '5900' }).fields.port.value, '3389');
  assert.strictEqual(ev('vnc', 'guac', 'absent', { port: '5901', touched: { port: true } }).fields.port.value, '5901');
  assert.strictEqual(ev('isolated', 'guac', 'absent', { port: '1234' }).fields.port.value, '1234', 'no default for this type: leave it');
});

// ---- DOM binding on a fake page ------------------------------------------------------------------------------
function fakePage(init) {
  const els = {};
  const mk = (id, o) => { els[id] = Object.assign({ id, value: '', checked: false, hidden: false, disabled: false, textContent: '', listeners: {},
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); },
    fire(t, trusted) { (this.listeners[t] || []).forEach((f) => f({ isTrusted: trusted !== false })); },
    querySelector(sel) { const v = /value="([^"]*)"/.exec(sel)[1]; return (this.opts || {})[v] || null; } }, o); return els[id]; };
  const sel = (id, vals) => { const e = mk(id, { opts: {}, value: vals[0] }); vals.forEach((v) => { e.opts[v] = { value: v, disabled: false, textContent: v, title: '' }; }); return e; };
  sel('target', TYPES); sel('streaming', ['guac', 'selkies']); sel('authmode', ['auto', 'manual']);
  sel('resolution', ['window']); sel('scale', ['fit']);
  ['opt-companion', 'opt-clipboard', 'opt-audio', 'opt-xmouse', 'opt-trace'].forEach((i) => mk(i));
  ['host', 'port', 'user', 'pass'].forEach((i) => mk(i)); els.port.value = '3389';
  ['streamwrap', 'companionwrap', 'companionsetup', 'hostwrap', 'portwrap', 'authwrap', 'credwrap', 'passwrap', 'hint', 'streamnote', 'companionnote'].forEach((i) => mk(i));
  Object.keys(init || {}).forEach((k) => { els[k].value = init[k]; });
  return { doc: { getElementById: (i) => els[i] || null }, els };
}
const FACTS_USABLE = Object.assign({ 'companion.name': 'me-selkies', 'companion.mapped': false }, SELKIES.usable);
test('DOM: sync shows/hides wrappers, relabels and disables options with the reason, writes the hint', () => {
  const p = fakePage({ target: 'virtual' }), e = form.create(SCHEMA, { doc: p.doc });
  e.setFacts(FACTS_USABLE); e.sync();
  assert.strictEqual(p.els.authwrap.hidden, false); assert.strictEqual(p.els.hostwrap.hidden, true); assert.strictEqual(p.els.credwrap.hidden, true);
  assert.strictEqual(p.els.streamwrap.hidden, false);
  assert.strictEqual(p.els.streaming.opts.selkies.disabled, true);
  assert.strictEqual(p.els.streaming.opts.selkies.textContent, 'Selkies — Isolated session only');
  assert.strictEqual(p.els.streaming.opts.selkies.title, 'Selkies runs in the Isolated session only');
  assert.strictEqual(p.els.streaming.opts.guac.textContent, 'Guacamole (RDP)');
  assert.strictEqual(p.els['opt-companion'].disabled, true);
  assert.strictEqual(p.els.companionnote.textContent, PHYS);
  assert.match(p.els.hint.textContent, /^A new virtual monitor/);
  p.els.target.value = 'remote'; e.sync();
  assert.strictEqual(p.els.hostwrap.hidden, false); assert.strictEqual(p.els.credwrap.hidden, false); assert.strictEqual(p.els.authwrap.hidden, true);
  p.els.authmode.value = 'manual'; p.els.target.value = 'console'; e.sync();
  assert.strictEqual(p.els.credwrap.hidden, false); assert.strictEqual(p.els.passwrap.hidden, false);
});
test('DOM: not installed hides Streaming and the companion; probe flips them on', () => {
  const p = fakePage({ target: 'isolated' }), e = form.create(SCHEMA, { doc: p.doc });
  e.setFacts(SELKIES.absent); e.sync();
  assert.strictEqual(p.els.streamwrap.hidden, true); assert.strictEqual(p.els.companionwrap.hidden, true);
  e.setFacts(FACTS_USABLE); e.sync();
  assert.strictEqual(p.els.streamwrap.hidden, false); assert.strictEqual(p.els.companionwrap.hidden, false);
  assert.strictEqual(p.els.streaming.opts.selkies.disabled, false);
  assert.strictEqual(p.els['opt-companion'].disabled, true, 'Isolated + Guacamole: not applicable yet');
  p.els.streaming.value = 'selkies'; e.remember('streaming', 'selkies'); e.sync();   // what the change event does
  assert.strictEqual(p.els['opt-companion'].disabled, false);
  assert.strictEqual(p.els.companionnote.textContent, '(me-selkies, isolated from your session)');
  p.els['opt-companion'].checked = true; e.sync();
  assert.strictEqual(p.els.companionsetup.hidden, false, 'toggle on, no account yet');
  e.setFacts({ 'companion.mapped': true }); e.sync();
  assert.strictEqual(p.els.companionsetup.hidden, true);
});
test('DOM: the engine chosen per target is remembered; an invalid choice falls back; the form value follows', () => {
  const p = fakePage({ target: 'isolated' }), e = form.create(SCHEMA, { doc: p.doc }); let calls = 0;
  e.setFacts(FACTS_USABLE); e.bind(() => { calls++; e.sync(); });
  p.els.streaming.value = 'selkies'; p.els.streaming.fire('change');
  assert.strictEqual(calls, 1);
  p.els.target.value = 'virtual'; p.els.target.fire('change');
  assert.strictEqual(p.els.streaming.value, 'guac', 'Selkies cannot serve this target');
  p.els.target.value = 'isolated'; p.els.target.fire('change');
  assert.strictEqual(p.els.streaming.value, 'selkies', 'the Isolated choice came back');
  e.setFacts({ 'selkies.usable': false, 'selkies.why': 'x.', 'selkies.whyShort': 'x' }); e.sync();
  assert.strictEqual(p.els.streaming.value, 'guac', 'probe says unusable now');
  assert.strictEqual(p.els.streaming.opts.selkies.textContent, 'Selkies — unavailable: x');
  assert.strictEqual(p.els.streamnote.textContent, 'x.');
});
test('DOM: the port default follows the target until the user types a port', () => {
  const p = fakePage({ target: 'vnc' }), e = form.create(SCHEMA, { doc: p.doc });
  e.setFacts(SELKIES.absent); e.bind(() => e.sync()); e.sync();
  assert.strictEqual(p.els.port.value, '5900');
  p.els.target.value = 'remote'; p.els.target.fire('change'); assert.strictEqual(p.els.port.value, '3389');
  p.els.port.value = '3390'; p.els.port.fire('input', true);
  p.els.target.value = 'vnc'; p.els.target.fire('change'); assert.strictEqual(p.els.port.value, '3390');
  const q = fakePage({ target: 'vnc' }), f = form.create(SCHEMA, { doc: q.doc }); f.bind(() => f.sync());
  q.els.port.value = '9'; q.els.port.fire('input', false);   // a script, not the user
  q.els.target.fire('change'); assert.strictEqual(q.els.port.value, '5900');
});

// ---- x-refs and the marker -------------------------------------------------------------------------------------
function walk(dir, out) {
  fs.readdirSync(path.join(ROOT, dir), { withFileTypes: true }).forEach((d) => {
    const rel = dir ? dir + '/' + d.name : d.name;
    if (d.isDirectory()) { if (!/^(\.git|node_modules|tests|docs|selkies-web|guacamole-common-js|schema)$/.test(d.name)) walk(rel, out); }
    else if (/\.(js|html|py|sh)$/.test(d.name)) out.push(rel);
  });
  return out;
}
test('refs: every x-refs entry names a real file, function and element id', () => {
  SCHEMA['x-refs'].forEach((r) => {
    const src = read(r.file);
    (r.functions || []).forEach((fn) => assert.ok(new RegExp('function\\s+' + fn + '\\b|\\b' + fn + '\\s*[:=]\\s*function|\\b' + fn + '\\s*:').test(src), r.file + ': function ' + fn));
    (r.ids || []).forEach((id) => assert.ok(src.includes('id="' + id + '"'), r.file + ': id ' + id));
  });
});
test('refs: every file carrying the edy-rdp:schema marker is listed in x-refs, and every listed file carries it', () => {
  const marked = walk('', []).filter((f) => /edy-rdp:schema session-types/.test(read(f))).sort();
  assert.deepStrictEqual(marked, SCHEMA['x-refs'].map((r) => r.file).sort());
});
test('page: sessionform.js loads before the scripts that use it, and ships with the schema directory', () => {
  const order = [...HTML.matchAll(/<script[^>]*src="([^"]+)"/g)].map((m) => m[1]);
  assert.ok(order.indexOf('sessionform.js') >= 0 && order.indexOf('sessionform.js') < order.indexOf('selkies-ui.js') && order.indexOf('selkies-ui.js') < order.indexOf('guac-rdp.js'));
  const inst = read('install.sh');
  assert.match(inst, /^PAGE=\([^)]*\bsessionform\.js\b/m); assert.match(inst, /^PAGE_DIRS=\([^)]*\bschema\b/m);
});
test('page: the retained behaviours stay (Connect enabled when Disconnect is disabled, seat choice key, companion wording)', () => {
  const js = read('guac-rdp.js');
  assert.match(js, /\$\("go"\)\.disabled = busy; \$\("stop"\)\.disabled = !busy;/);
  assert.match(js, /var SEAT_CHOSEN_KEY = "edy-seat-chosen";/);
  assert.ok(SCHEMA['x-fields'].companion.base.note.includes('isolated from your session'));
  assert.ok(!/GUAC_LABEL|COMPANION_RULES|CLIP_AUTO_SCENARIOS/.test(js + read('selkies-ui.js') + read('selkies-client.js')), 'the scattered tables are gone');
});

// ---- the engine was generalised for the Applications page: the Session window must not change --------------------
test('snapshot: the Session window evaluates exactly as before the engine was generalised (every target x streaming x Selkies x companion x admin x sign-in x active)', () => {
  const snap = require('./fixtures/make_session_form_snapshot.js').snapshot(form.evaluate);
  const want = JSON.parse(read('tests/js/fixtures/session_form_snapshot.json'));
  assert.strictEqual(Object.keys(snap).length, 1344);
  const diff = Object.keys(want).filter((k) => snap[k] !== want[k]);
  assert.deepStrictEqual(diff, [], 'cases that changed: ' + diff.slice(0, 5).join(', '));
});

test('open_in (1.17.1): a Session window field for the Selkies desktop only, default "This page"', () => {
  assert.deepStrictEqual(SCHEMA.properties.open_in.enum, ['page', 'popout']);
  assert.strictEqual(SCHEMA.properties.open_in.default, 'page');
  assert.deepStrictEqual(SCHEMA['x-fields'].open_in.optionLabels, { page: 'This page', popout: 'Pop-out window' });
  assert.strictEqual(SCHEMA['x-fields'].open_in.id, 'opt-openin');
  const vis = (target, streaming) => ev(target, streaming, 'usable').fields.open_in.visible;
  assert.strictEqual(vis('isolated', 'selkies'), true);
  assert.strictEqual(vis('isolated', 'guac'), false);
  assert.strictEqual(vis('console', 'guac'), false);
  assert.strictEqual(ev('isolated', 'selkies', 'absent').fields.open_in.visible, false, 'no Selkies installed: nothing to open');
});

test('connection (1.25.5): a Session window field for the Selkies desktop only, default adaptive, lan = fixed rate; URL control cn=', () => {
  assert.deepStrictEqual(SCHEMA.properties.connection.enum, ['adaptive', 'lan']);
  assert.strictEqual(SCHEMA.properties.connection.default, 'adaptive');
  assert.strictEqual(SCHEMA['x-fields'].connection.id, 'opt-connection');
  assert.deepStrictEqual(Object.keys(SCHEMA['x-fields'].connection.optionLabels), SCHEMA.properties.connection.enum);
  const vis = (target, streaming) => ev(target, streaming, 'usable').fields.connection.visible;
  assert.strictEqual(vis('isolated', 'selkies'), true);
  assert.strictEqual(vis('isolated', 'guac'), false);
  assert.strictEqual(vis('console', 'guac'), false);
  assert.strictEqual(ev('isolated', 'selkies', 'absent').fields.connection.visible, false);
  const fs = require('node:fs'), pth = require('node:path');
  const html = fs.readFileSync(pth.join(__dirname, '..', '..', 'index.html'), 'utf8');
  const opts = [...html.match(/<select id="opt-connection">([\s\S]*?)<\/select>/)[1].matchAll(/<option value="([a-z]+)"[^>]*>([^<]*)</g)].map((m) => [m[1], m[2]]);
  assert.deepStrictEqual(opts.map((o) => o[0]), SCHEMA.properties.connection.enum, 'index.html offers exactly the schema values');
  opts.forEach((o) => assert.strictEqual(o[1], SCHEMA['x-fields'].connection.optionLabels[o[0]]));
  assert.ok(html.includes('id="connectionwrap"'));
  const g = fs.readFileSync(pth.join(__dirname, '..', '..', 'guac-rdp.js'), 'utf8');
  assert.ok(/key: "cn",\s+id: "opt-connection", kind: "select"/.test(g), 'URL control cn=');
  assert.ok(g.includes('connection: function () { var e = $("opt-connection")'), 'the page hands the value to selkies-ui');
  const ui = fs.readFileSync(pth.join(__dirname, '..', '..', 'selkies-ui.js'), 'utf8');
  assert.ok(ui.includes('ctl.setConnection(env.connection ? env.connection() : null)'));
});

test('hide_pause_after (1.23.0): a Session window field for the Selkies desktop only, default "After 10 seconds", -1 never / 0 at once', () => {
  assert.deepStrictEqual(SCHEMA.properties.hide_pause_after.enum, ['-1', '0', '5', '10', '30', '60', '300']);
  assert.strictEqual(SCHEMA.properties.hide_pause_after.default, '10');
  assert.strictEqual(SCHEMA['x-fields'].hide_pause_after.id, 'opt-hidepause');
  assert.strictEqual(SCHEMA['x-fields'].hide_pause_after.optionLabels['-1'], 'Never');
  assert.strictEqual(SCHEMA['x-fields'].hide_pause_after.optionLabels['0'], 'At once');
  const vis = (target, streaming) => ev(target, streaming, 'usable').fields.hide_pause_after.visible;
  assert.strictEqual(vis('isolated', 'selkies'), true);
  assert.strictEqual(vis('isolated', 'guac'), false);
  assert.strictEqual(vis('console', 'guac'), false);
  assert.strictEqual(ev('isolated', 'selkies', 'absent').fields.hide_pause_after.visible, false);
  const html = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', '..', 'index.html'), 'utf8');
  const opts = [...html.match(/<select id="opt-hidepause">([\s\S]*?)<\/select>/)[1].matchAll(/<option value="(-?\d+)"[^>]*>([^<]*)</g)].map((m) => [m[1], m[2]]);
  assert.deepStrictEqual(opts.map((o) => o[0]), SCHEMA.properties.hide_pause_after.enum, 'index.html offers exactly the schema values');
  opts.forEach((o) => assert.strictEqual(o[1], SCHEMA['x-fields'].hide_pause_after.optionLabels[o[0]]));
});
