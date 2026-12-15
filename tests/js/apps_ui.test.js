#!/usr/bin/env node
// SPDX-License-Identifier: BSD-3-Clause
// The Applications page (apps-ui.js, schema/apps-page.json, schema/app-profile.json):
//   desktop entries   parsing, Exec field codes, snap marking, ids, icons
//   profile           the page's validator agrees with tests/app_profile_cases.json (the broker's runs the same file: tests/apps_test.py)
//   page schema       fields, sections, ids and x-refs agree with index.html and the code; the engine's answers for the editor
//   controller        the start / resume requests, the idle watcher for application sessions
'use strict';
const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const ROOT = path.join(__dirname, '..', '..');
const read = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8');
const json = (f) => JSON.parse(read(f));
const form = require('../../sessionform.js');
const apps = require('../../apps-ui.js');
const client = require('../../selkies-client.js');
const PROFILE = json('schema/app-profile.json'), PAGE = json('schema/apps-page.json'), TYPES = json('schema/session-types.json');
const REG = { [PROFILE.$id]: PROFILE, [PAGE.$id]: PAGE, [TYPES.$id]: TYPES };
const HTML = read('index.html');
const CASES = json('tests/app_profile_cases.json');

// ---- desktop entries ----------------------------------------------------------------------------------------
const FIREFOX = `[Desktop Entry]
Version=1.0
Name=Firefox Web Browser
Name[de]=Firefox Webbrowser
Exec=firefox %u
Icon=firefox
Terminal=false
Type=Application
Categories=Network;WebBrowser;

[Desktop Action new-window]
Name=Open a New Window
Exec=firefox --new-window %u
`;
test('desktop entry: the [Desktop Entry] group only, plain Name (not a localised one), actions ignored', () => {
  const e = apps.parseDesktopEntry(FIREFOX);
  assert.deepStrictEqual(e, { name: 'Firefox Web Browser', exec: 'firefox %u', icon: 'firefox', path: '' });
});
test('desktop entry: NoDisplay, Hidden, Terminal, wrong Type and missing Exec/Name are skipped', () => {
  const mk = (extra) => '[Desktop Entry]\nType=Application\nName=X\nExec=x\n' + extra;
  assert.ok(apps.parseDesktopEntry(mk('')));
  ['NoDisplay=true', 'Hidden=true', 'Terminal=true'].forEach((x) => assert.strictEqual(apps.parseDesktopEntry(mk(x + '\n')), null, x));
  assert.ok(apps.parseDesktopEntry(mk('NoDisplay=false\n')), 'false is not true');
  assert.strictEqual(apps.parseDesktopEntry('[Desktop Entry]\nType=Link\nName=X\nURL=http://x\n'), null);
  assert.strictEqual(apps.parseDesktopEntry('[Desktop Entry]\nType=Application\nName=X\n'), null);
  assert.strictEqual(apps.parseDesktopEntry('[Desktop Entry]\nType=Application\nExec=x\n'), null);
  assert.strictEqual(apps.parseDesktopEntry(''), null);
  assert.strictEqual(apps.parseDesktopEntry('Type=Application\nName=X\nExec=x\n'), null, 'keys outside the group do not count');
});
test('desktop entry: control characters in the name are removed, the name is capped, escapes are decoded', () => {
  const e = apps.parseDesktopEntry('[Desktop Entry]\nType=Application\nName=A\\sB\u0007C' + 'x'.repeat(100) + '\nExec=x\n');
  assert.ok(e.name.startsWith('A B C'), JSON.stringify(e.name));
  assert.strictEqual(e.name.length, 64);
});
test('Exec: field codes are removed as whole arguments, %% stays a percent sign, no shell quoting survives', () => {
  const S = apps.splitExec;
  assert.deepStrictEqual(S('firefox %u'), ['firefox']);
  assert.deepStrictEqual(S('gimp-2.10 %U'), ['gimp-2.10']);
  assert.deepStrictEqual(S('/usr/bin/app --file=%f --x %F %i %c %k'), ['/usr/bin/app', '--x']);
  assert.deepStrictEqual(S('env BAMF_DESKTOP_FILE_HINT=/x/y.desktop /usr/bin/app %U'), ['env', 'BAMF_DESKTOP_FILE_HINT=/x/y.desktop', '/usr/bin/app']);
  assert.deepStrictEqual(S('app 100%%'), ['app', '100%']);
  assert.deepStrictEqual(S('"/opt/My App/run" --name="a b" "q\\"uote"'), ['/opt/My App/run', '--name=a b', 'q"uote']);
  assert.deepStrictEqual(S('app "" x'), ['app', '', 'x'], 'an empty quoted argument is an argument');
  assert.deepStrictEqual(S('app $HOME `x` ; rm'), ['app', '$HOME', '`x`', ';', 'rm'], 'shell syntax is just text: there is no shell');
  assert.strictEqual(S('app "unterminated'), null);
  assert.deepStrictEqual(S('  app   x  '), ['app', 'x']);
});
test('profileFromEntry: a valid profile with a unique id, the icon kept only when the schema allows it, cwd only when absolute', () => {
  const entry = { name: 'Firefox Web Browser', exec: 'firefox %u', icon: 'firefox', path: '' };
  const r = apps.profileFromEntry(entry, {}, '/usr/share/applications/firefox.desktop');
  assert.deepStrictEqual(r.profile, { id: 'firefox-web-browser', name: 'Firefox Web Browser', command: ['firefox'], runs_in: 'login', icon: 'firefox' });
  assert.deepStrictEqual(form.validateProfile(PROFILE, REG, r.profile), []);
  assert.strictEqual(r.snap, false);
  const r2 = apps.profileFromEntry(entry, { 'firefox-web-browser': true, 'firefox-web-browser-2': true });
  assert.strictEqual(r2.profile.id, 'firefox-web-browser-3');
  const r3 = apps.profileFromEntry({ name: 'X', exec: 'x', icon: '/etc/passwd', path: 'rel' }, {});
  assert.ok(!('icon' in r3.profile) && !('cwd' in r3.profile));
  const r4 = apps.profileFromEntry({ name: 'X', exec: 'x', icon: '/usr/share/pixmaps/x.png', path: '/srv/x' }, {});
  assert.strictEqual(r4.profile.icon, '/usr/share/pixmaps/x.png'); assert.strictEqual(r4.profile.cwd, '/srv/x');
  assert.ok(apps.profileFromEntry({ name: 'X', exec: '"broken', icon: '', path: '' }, {}).error);
  assert.ok(apps.profileFromEntry({ name: 'X', exec: '%U', icon: '', path: '' }, {}).error, 'nothing left to run');
});
test('ids: slug and uniqueness stay inside the id pattern', () => {
  const re = new RegExp(PROFILE.properties.id.pattern);
  ['Firefox Web Browser', '  --A_b--  ', 'Ünïcode!', '', 'x'.repeat(200), '123'].forEach((n) => assert.ok(re.test(apps.slug(n)), n + ' -> ' + apps.slug(n)));
  assert.strictEqual(apps.slug('GIMP 2.10'), 'gimp-2-10');
  const taken = {}; for (let i = 0; i < 5; i++) { const id = apps.uniqueId('x'.repeat(60), taken); assert.ok(re.test(id), id); assert.ok(!taken[id]); taken[id] = true; }
});
test('snap applications are recognised by command or by the desktop-entry directory', () => {
  assert.strictEqual(apps.isSnap(['/snap/bin/firefox'], ''), true);
  assert.strictEqual(apps.isSnap(['snap', 'run', 'firefox'], ''), true);
  assert.strictEqual(apps.isSnap(['env', 'X=1', '/snap/bin/code'], ''), true);
  assert.strictEqual(apps.isSnap(['firefox'], '/var/lib/snapd/desktop/applications/firefox_firefox.desktop'), true);
  assert.strictEqual(apps.isSnap(['/usr/bin/gimp'], '/usr/share/applications/gimp.desktop'), false);
  assert.strictEqual(apps.isSnap(['/usr/bin/snapshot'], ''), false);
});
test('icons: only plain files under the standard icon directories, never a path outside /usr/share', () => {
  assert.deepStrictEqual(apps.iconCandidates(''), []);
  assert.deepStrictEqual(apps.iconCandidates('/usr/share/pixmaps/x.png'), ['/usr/share/pixmaps/x.png']);
  assert.deepStrictEqual(apps.iconCandidates('/etc/shadow'), []);
  assert.deepStrictEqual(apps.iconCandidates('../../etc/passwd'), []);
  const c = apps.iconCandidates('firefox');
  assert.ok(c.includes('/usr/share/icons/hicolor/48x48/apps/firefox.png') && c.includes('/usr/share/icons/hicolor/scalable/apps/firefox.svg') && c.every((p) => p.startsWith('/usr/share/')));
});
test('the directory scanner output splits into path + text blocks; the scanner script is a fixed string with directories as arguments', () => {
  const b = apps.parseBlocks('\x1e/a/x.desktop\n[Desktop Entry]\nName=X\n\n\x1e/b/y.desktop\nName=Y\n');
  assert.deepStrictEqual(b.map((x) => x.path), ['/a/x.desktop', '/b/y.desktop']);
  assert.ok(b[0].text.startsWith('[Desktop Entry]'));
  assert.deepStrictEqual(apps.parseBlocks(''), []);
  assert.ok(/"\$@"/.test(apps.SCAN) && !/\$\{?dir|\+/.test(apps.SCAN));
});

// ---- the profile validator ----------------------------------------------------------------------------------
test('profile validator: the shared corpus (the broker runs the same file)', () => {
  CASES.forEach((c) => assert.strictEqual(form.validateProfile(PROFILE, REG, c.doc).length === 0, c.valid, c.name));
});

// ---- the page schema agrees with the code ----------------------------------------------------------------------
test('page schema: order, sections and properties name the same fields; ids are unique and exist where the code expects them', () => {
  assert.deepStrictEqual(PAGE['x-order'].slice().sort(), Object.keys(PAGE['x-fields']).sort());
  assert.deepStrictEqual(PAGE['x-order'].slice().sort(), Object.keys(PAGE.properties).sort());
  assert.deepStrictEqual(PAGE['x-sections'].flatMap((s) => s.fields).sort(), Object.keys(PAGE['x-fields']).sort());
  const ids = Object.values(PAGE['x-fields']).map((f) => f.id);
  assert.strictEqual(new Set(ids).size, ids.length);
  const page = form.resolve(PAGE, REG);
  Object.keys(page['x-fields']).forEach((n) => assert.ok(page.properties[n], n + ' has a property'));
  ['tab-apps', 'panel-apps', 'apps-root', 'apps-status'].forEach((i) => assert.ok(HTML.includes('id="' + i + '"'), i));
  assert.ok(HTML.includes('id="panel-apps"') && HTML.indexOf('id="tab-apps"') < HTML.indexOf('id="tab-sessions"'));
  const src = read('apps-ui.js');
  ['ap-name', 'ap-id', 'ap-command'].forEach((i) => assert.ok(ids.includes(i) && src.includes('$("' + i + '")'), i));
});
test('page schema: every wm in the profile schema has an editor option; "container" is disabled with its reason', () => {
  const wm = PAGE['x-fields'].wm.base.options;
  assert.deepStrictEqual(Object.keys(wm), PROFILE.properties.wm.enum);
  assert.deepStrictEqual(Object.keys(PROFILE['x-wms']), PROFILE.properties.wm.enum.filter(Boolean));
  const c = PAGE['x-fields'].runs_in.base.options.container;
  assert.strictEqual(c.disabled, true); assert.strictEqual(c.reason, 'Containers arrive in phase A2');
  assert.deepStrictEqual(Object.keys(PAGE['x-fields'].runs_in.base.options), PROFILE.properties.runs_in.enum);
});
test('page schema: x-refs name real functions and ids; marker files match x-refs, for both Applications schemas', () => {
  [PROFILE, PAGE].forEach((sch) => {
    const name = sch.$id.replace('edy-rdp:schema:', '');
    sch['x-refs'].forEach((r) => {
      const src = read(r.file);
      (r.functions || []).forEach((fn) => assert.ok(new RegExp('function\\s+' + fn + '\\b|def\\s+' + fn + '\\b|\\b' + fn + '\\s*[:=]\\s*function|\\b' + fn + '\\s*:').test(src), name + ' ' + r.file + ': ' + fn));
      (r.ids || []).forEach((id) => assert.ok(src.includes('id="' + id + '"'), name + ' ' + r.file + ': id ' + id));
    });
    const walk = (dir, out) => { fs.readdirSync(path.join(ROOT, dir), { withFileTypes: true }).forEach((d) => {
      const rel = dir ? dir + '/' + d.name : d.name;
      if (d.isDirectory()) { if (!/^(\.git|node_modules|tests|docs|selkies-web|guacamole-common-js|schema)$/.test(d.name)) walk(rel, out); }
      else if (/\.(js|html|py|sh)$/.test(d.name)) out.push(rel); }); return out; };
    const marked = walk('', []).filter((f) => new RegExp('edy-rdp:schema ' + name + '\\b').test(read(f))).sort();
    assert.deepStrictEqual(marked, sch['x-refs'].map((r) => r.file).sort(), name);
  });
});
test('page: apps-ui.js loads after sessionform.js and selkies-ui.js and before guac-rdp.js, and ships in the payload', () => {
  const order = [...HTML.matchAll(/<script[^>]*src="([^"]+)"/g)].map((m) => m[1]);
  const at = (n) => order.indexOf(n);
  assert.ok(at('sessionform.js') < at('selkies-ui.js') && at('selkies-ui.js') < at('apps-ui.js') && at('apps-ui.js') < at('guac-rdp.js'));
  assert.match(read('install.sh'), /^PAGE=\([^)]*\bapps-ui\.js\b/m);
  assert.ok(read('guac-rdp.js').includes('var TAB_NAMES = ["connect", "apps", "sessions"'));
});
test('versions agree: VERSION, manifest.json and the page footer', () => {
  const v = read('VERSION').trim();
  assert.strictEqual(json('manifest.json').version, v);
  assert.ok(HTML.includes('<span id="appver">' + v + '</span>'));
});

// ---- the editor's answers (the engine on the apps-page schema) --------------------------------------------------
function fakeEditor() {
  const els = {};
  const page = form.resolve(PAGE, REG);
  Object.keys(page['x-fields']).forEach((n) => {
    const f = page['x-fields'][n]; if (f.kind === 'group') return;
    const e = { id: f.id, value: '', checked: false, hidden: false, disabled: false, textContent: '', opts: {} };
    if (f.kind === 'select') ((page.properties[n] || {}).enum || []).forEach((v) => { e.opts[v] = { value: v, disabled: false, textContent: v, title: '' }; });
    e.querySelector = (sel) => e.opts[/value="([^"]*)"/.exec(sel)[1]] || null;
    els[f.id] = e;
    [f.wrap, f.noteId].filter(Boolean).forEach((i) => { els[i] = { id: i, hidden: false, textContent: '' }; });
  });
  els['ap-runs-in'].value = 'login';
  return { page, els, doc: { getElementById: (i) => els[i] || null } };
}
const FACTS = { 'companion.mapped': false, 'wm.openbox': false, 'wm.matchbox': false, 'command.snap': false, editing: false, readonly: false, 'selkies.usable': true };
test('editor: companion, openbox and matchbox are disabled with a reason until the host can do them; container always', () => {
  const t = fakeEditor(), e = form.create(t.page, { doc: t.doc });
  e.setFacts(FACTS); e.sync();
  const o = t.els['ap-runs-in'].opts, w = t.els['ap-wm'].opts;
  assert.strictEqual(o.login.disabled, false); assert.strictEqual(o.companion.disabled, true); assert.strictEqual(o.container.disabled, true);
  assert.strictEqual(o.container.title, 'Containers arrive in phase A2');
  assert.strictEqual(o.companion.title, 'Set up the separate account in the Session window first.');
  assert.strictEqual(w.selkies.disabled, false); assert.strictEqual(w.openbox.disabled, true); assert.strictEqual(w.matchbox.disabled, true);
  assert.strictEqual(w.openbox.title, 'Optional host package: openbox.');
  e.setFacts({ 'companion.mapped': true, 'wm.openbox': true }); e.sync();
  assert.strictEqual(o.companion.disabled, false); assert.strictEqual(w.openbox.disabled, false); assert.strictEqual(w.matchbox.disabled, true);
});
test('editor: the Id is fixed once saved; an administrator entry is read-only; a snap command adds its note', () => {
  const t = fakeEditor(), e = form.create(t.page, { doc: t.doc });
  e.setFacts(FACTS); e.sync();
  assert.strictEqual(t.els['ap-id'].disabled, false); assert.strictEqual(t.els['ap-name'].disabled, false);
  e.setFacts({ editing: true }); e.sync();
  assert.strictEqual(t.els['ap-id'].disabled, true); assert.strictEqual(t.els['ap-name'].disabled, false);
  e.setFacts({ readonly: true }); e.sync();
  ['ap-name', 'ap-id', 'ap-command', 'ap-runs-in', 'ap-wm', 'ap-cwd'].forEach((i) => assert.strictEqual(t.els[i].disabled, true, i));
  e.setFacts({ readonly: false, editing: false, 'command.snap': true }); e.sync();
  const note = e.last().fields.runs_in.note;
  assert.match(note, /snap application/);
});
test('editor: profile <-> form values round-trips, one command argument per line, NAME=value environment lines', () => {
  const prof = { id: 'gimp', name: 'GIMP', command: ['/usr/bin/gimp', '--new-instance', 'a b.png'], runs_in: 'login', cwd: '~/pics', icon: 'gimp', wm: 'openbox',
                 env: { LANG: 'C', X: 'a=b' }, session: { resolution: '1920x1080', scale: 'fit', audio: false, clipboard: true, open_in: 'page', hide_pause_after: '10', keep: true, tdisc: '30', tinput: '', tlife: '480' } };
  const vals = form.valuesFromProfile(PAGE_RESOLVED(), prof);
  assert.strictEqual(vals.command, '/usr/bin/gimp\n--new-instance\na b.png');
  assert.strictEqual(vals.env, 'LANG=C\nX=a=b');
  const back = form.profileFromValues(PAGE_RESOLVED(), vals);
  assert.deepStrictEqual(back.errors, {});
  const want = JSON.parse(JSON.stringify(prof)); want.session.tinput = '';
  delete back.profile.session.tinput;       // empty text fields are stored as given: the timers stay "default"
  delete want.session.tinput;
  assert.deepStrictEqual(back.profile, want);
  assert.deepStrictEqual(form.validateProfile(PROFILE, REG, back.profile), []);
  assert.deepStrictEqual(form.profileFromValues(PAGE_RESOLVED(), Object.assign({}, vals, { env: 'oops' })).errors, { env: 'line 1: write NAME=value' });
});
function PAGE_RESOLVED() { return form.resolve(PAGE, REG); }
test('editor: an error maps back to the field that owns it', () => {
  const p = PAGE_RESOLVED();
  assert.strictEqual(form.fieldOfError(p, '$.session.tdisc: has the wrong form'), 'tdisc');
  assert.strictEqual(form.fieldOfError(p, '$.command[0]: has the wrong form'), 'command');
  assert.strictEqual(form.fieldOfError(p, '$.env{lower}: has the wrong form'), 'env');
  assert.strictEqual(form.fieldOfError(p, '$.id: has the wrong form'), 'id');
});
test('editor: the deny list is the schema\'s and the page enforces it', () => {
  assert.ok(form.envDenied('LD_PRELOAD', PROFILE['x-env-deny']) && form.envDenied('SELKIES_X', PROFILE['x-env-deny']) && !form.envDenied('LANG', PROFILE['x-env-deny']));
  const errs = form.validateProfile(PROFILE, REG, { id: 'a', name: 'a', runs_in: 'login', command: ['a'], env: { HOME: '/x' } });
  assert.ok(errs.some((e) => /HOME/.test(e)));
});

// ---- the idle watcher (the start/resume requests are tested in selkies_client.test.js) ---------------------------------
const TYPES_IDLE = TYPES['x-idle'];
test('idle watcher: an application session gets the same three warnings, named after the application, and its toasts close when it ends', async () => {
  const T = TYPES_IDLE, toasts = [], reconnects = [];
  let answer = { ok: true, sessions: {}, modes: {}, apps: [{ app: 'gimp', name: 'GIMP', mode: 'login', idle_left: 120, warn: true, keep: false, input_ttl: 1200, input_left: 100, input_warn: true, life_ttl: 3600, life_left: 200, life_warn: true }] };
  const w = client.createIdleWatcher({ text: T, probe: () => Promise.resolve(JSON.parse(JSON.stringify(answer))),
    toast: (key, text, action, run) => { const t = { key, text, action, run, closed: false, update(x) { this.text = x; }, close() { this.closed = true; } }; toasts.push(t); return t; },
    reconnect() {}, reconnectApp: (a) => reconnects.push(a.app), setTimeout: () => 1, clearTimeout() {} });
  await w.poll();
  assert.deepStrictEqual(toasts.map((t) => t.key).sort(), ['app:gimp:login', 'app:gimp:login:input', 'app:gimp:login:life']);
  assert.match(toasts.find((t) => t.key === 'app:gimp:login').text, /^GIMP will be removed in 2 min\. Reconnect to keep it\.$/);
  assert.match(toasts.find((t) => t.key === 'app:gimp:login:input').text, /^No input for 18 min; GIMP will be removed in 2 min/);
  toasts.find((t) => t.key === 'app:gimp:login').run();
  assert.deepStrictEqual(reconnects, ['gimp']);
  await w.poll();
  assert.strictEqual(toasts.length, 3, 'updated in place, not repeated');
  answer = Object.assign({}, answer, { apps: [] });
  await w.poll();
  assert.ok(toasts.every((t) => t.closed));
});

test('idle watcher: the life toast of an application says the name, a desktop keeps "Your <label> desktop"', async () => {
  const T = TYPES_IDLE, toasts = [];
  const answer = { ok: true, sessions: { login: true }, modes: { login: { idle_ttl: 900, idle_left: 120, warn: true, life_ttl: 3600, life_left: 200, life_warn: true } },
                   apps: [{ app: 'gimp', name: 'GIMP', mode: 'login', life_ttl: 3600, life_left: 200, life_warn: true }] };
  const w = client.createIdleWatcher({ text: T, probe: () => Promise.resolve(JSON.parse(JSON.stringify(answer))),
    toast: (key, text) => { const t = { key, text, update() {}, close() {} }; toasts.push(t); return t; },
    reconnect() {}, reconnectApp() {}, setTimeout: () => 1, clearTimeout() {} });
  await w.poll();
  assert.strictEqual(toasts.find((t) => t.key === 'app:gimp:login:life').text, 'GIMP reaches its maximum lifetime in 4 min and will be removed.');
  assert.match(toasts.find((t) => t.key === 'login').text, /^Your This login desktop will be removed in 2 min\. Reconnect to keep it\./);
  assert.match(toasts.find((t) => t.key === 'login:life').text, /^Your This login desktop reaches its maximum lifetime/);
});

test('selkies-ui wording: an application session names the application, the desktop keeps its wording', () => {
  global.window = global;
  delete require.cache[require.resolve('../../selkies-ui.js')];
  delete require.cache[require.resolve('../../popout-close.js')]; require('../../popout-close.js'); global.GuacPopoutClose._reset();
  require('../../selkies-ui.js');
  const wording = global.GuacSelkiesUI._wording;
  const d = wording(null), a = wording({ name: 'Text Editor' });
  assert.strictEqual(d.connected, 'Selkies desktop connected.');
  assert.strictEqual(a.connected, 'Text Editor connected.');
  assert.strictEqual(d.takeBack, 'Taking this Selkies desktop back\u2026');
  assert.strictEqual(a.takeBack, 'Taking this Text Editor back\u2026');
  assert.strictEqual(d.gone, 'Your Selkies desktop was logged off.');
  assert.strictEqual(a.gone, 'Text Editor was closed.');
  assert.strictEqual(d.ended, 'Selkies session ended.');
  assert.strictEqual(a.ended, 'Text Editor ended.');
  assert.match(d.disconnected, /^Disconnected\. Your Selkies desktop keeps running/);
  assert.match(a.disconnected, /^Disconnected\. Your Text Editor keeps running/);
  assert.strictEqual(d.superseded, 'This Selkies desktop was opened in another window or tab');
  assert.strictEqual(a.superseded, 'This Text Editor was opened in another window or tab');
  assert.match(d.click, /desktop/);
  for (const k of Object.keys(a)) assert.ok(!/desktop/i.test(a[k]), k + ' still says desktop: ' + a[k]);
});

// ---- open_in: pop-out windows for applications (1.17.1) -----------------------------------------------------------------------
test('schema: app sessions default to a pop-out, the desktop to this page; a legacy profile (no field) validates and means pop-out', () => {
  assert.strictEqual(PROFILE.properties.session.properties.open_in.default, 'popout');
  assert.strictEqual(TYPES.properties.open_in.default, 'page');
  assert.strictEqual(PROFILE.properties.session.properties.open_in.$ref, 'edy-rdp:schema:session-types#/properties/open_in');
  assert.strictEqual(PAGE['x-fields'].open_in.path, 'session.open_in');
  assert.ok(PAGE['x-order'].includes('open_in') && PAGE['x-sections'].find((s) => s.id === 'session').fields.includes('open_in'));
  const legacy = { id: 'gimp', name: 'GIMP', command: ['/usr/bin/gimp'], runs_in: 'login', session: { audio: true } };
  assert.deepStrictEqual(form.validateProfile(PROFILE, REG, legacy), []);
  assert.notDeepStrictEqual(form.validateProfile(PROFILE, REG, Object.assign({}, legacy, { session: { open_in: 'window' } })), [], 'only page | popout');
  const vals = form.valuesFromProfile(form.resolve(PAGE, REG), legacy);
  assert.strictEqual(vals.open_in, 'popout', 'the editor shows a profile saved before the field as Pop-out window');
});

// A page-less harness for selkies-ui.js / apps-ui.js: window.open, localStorage and the status line are recorded.
function harness(over) {
  const h = { opens: [], status: [], blocked: [], store: {}, order: [], popout: null, openResult: undefined };
  global.window = global;
  global.location = { href: 'https://host:9090/cockpit/guac/index.html#tab=apps' };
  global.document = { title: '', getElementById: () => null, addEventListener() {} };
  global.localStorage = { getItem: (k) => (k in h.store ? h.store[k] : null), setItem: (k, v) => { h.store[k] = String(v); }, removeItem: (k) => { delete h.store[k]; } };
  global.open = (url, name, feat) => { h.order.push('open'); h.opens.push({ url, name, feat }); return h.openResult === undefined ? { closed: false, focus() { h.focused = (h.focused || 0) + 1; } } : h.openResult; };
  delete require.cache[require.resolve('../../selkies-ui.js')];
  delete global.GuacSelkiesUI;
  delete require.cache[require.resolve('../../popout-close.js')]; require('../../popout-close.js'); global.GuacPopoutClose._reset();
  require('../../selkies-ui.js');
  global.GuacSelkiesUI.init(Object.assign({ setStatus: (t, k) => h.status.push([t, k]), popoutApp: () => h.popout,
    appBlocked: (text, retry) => h.blocked.push({ text, retry }) }, over || {}));
  return h;
}
const GIMP = { id: 'gimp', name: 'GIMP', mode: 'login' };

test('open_in: a pop-out application is opened synchronously with a per-app window name, before anything is awaited', () => {
  const h = harness();
  const p = global.GuacSelkiesUI.openApp({ app: { id: 'gimp' }, mode: 'login' }, GIMP, 'popout');
  assert.strictEqual(h.opens.length, 1, 'window.open ran inside the call (the click), not in a later tick');
  assert.strictEqual(h.opens[0].name, 'edy-rdp-app-launch-gimp');
  assert.match(h.opens[0].url, /^https:\/\/host:9090\/cockpit\/guac\/index\.html#seat&target=isolated&stream=selkies&app=gimp&appmode=login&appname=GIMP&go=1$/);
  assert.ok(p && typeof p.then === 'function');
  assert.ok(h.store['edy-rdp-app-launch-gimp'], 'a launch leaves the request for the new window');
  assert.deepStrictEqual(JSON.parse(h.store['edy-rdp-app-launch-gimp']).req, { app: { id: 'gimp' }, mode: 'login' });
  assert.ok(!/gimp/.test(h.opens[0].url.replace(/app=gimp|appname=GIMP/g, '')), 'the profile is never in the URL');
});
test('open_in: a second Launch/Connect focuses the open window; a re-attach leaves no launch request; a closed window is opened again', async () => {
  const h = harness();
  await global.GuacSelkiesUI.openApp({ resume: 'gimp', mode: 'login' }, GIMP, 'popout');
  assert.strictEqual(h.store['edy-rdp-app-launch-gimp'], undefined);
  await global.GuacSelkiesUI.openApp({ resume: 'gimp', mode: 'login' }, GIMP, 'popout');
  assert.strictEqual(h.opens.length, 1, 'one window per application');
  assert.strictEqual(h.focused >= 2, true);
  await global.GuacSelkiesUI.openApp({ resume: 'calc', mode: 'login' }, { id: 'calc', name: 'Calc', mode: 'login' }, 'popout');
  assert.deepStrictEqual(h.opens.map((o) => o.name), ['edy-rdp-app-launch-gimp', 'edy-rdp-app-launch-calc']);
});
test('open_in: a blocked pop-up says so, names the application, offers Open window as a fresh gesture, and leaves no stale request', async () => {
  const h = harness(); h.openResult = null;
  const r = await global.GuacSelkiesUI.openApp({ app: { id: 'gimp' }, mode: 'login' }, GIMP, 'popout');
  assert.deepStrictEqual(r, { blocked: true });
  assert.strictEqual(h.blocked.length, 1);
  assert.strictEqual(h.blocked[0].text, 'Your browser blocked the window for GIMP. Allow pop-ups for this site, or click Open window.');
  assert.strictEqual(h.store['edy-rdp-app-launch-gimp'], undefined);
  h.openResult = undefined;
  h.blocked[0].retry();                                          // the button's click
  assert.strictEqual(h.opens.length, 2);
  assert.ok(h.store['edy-rdp-app-launch-gimp']);
});
test('open_in: "page" (and any call from inside a pop-out) never opens a window', async () => {
  let h = harness();
  await assert.rejects(global.GuacSelkiesUI.openApp({ resume: 'gimp', mode: 'login' }, GIMP, 'page'));   // goes to connectApp (no controller in this harness)
  assert.strictEqual(h.opens.length, 0);
  h = harness({ popoutApp: () => ({ app: 'gimp', mode: 'login', name: 'GIMP' }) });
  await assert.rejects(global.GuacSelkiesUI.openApp({ resume: 'gimp', mode: 'login' }, GIMP, 'popout'));
  assert.strictEqual(h.opens.length, 0, 'the pop-out itself connects embedded');
});
test('open_in: an application profile decides; no field or an unknown value means pop-out, "page" embeds', () => {
  harness();
  const f = global.GuacSelkiesUI.appOpenIn;
  assert.strictEqual(f({ session: { open_in: 'page' } }), 'page');
  assert.strictEqual(f({ session: { open_in: 'popout' } }), 'popout');
  assert.strictEqual(f({ session: {} }), 'popout');
  assert.strictEqual(f({}), 'popout');
  assert.strictEqual(f(null), 'popout');
  assert.strictEqual(f({ session: { open_in: 'junk' } }), 'popout');
});
test('open_in: the launch request is handed over once and expires', () => {
  const h = harness();
  global.GuacSelkiesUI.openApp({ app: { id: 'gimp' }, mode: 'login' }, Object.assign({ session: { audio: true } }, GIMP), 'popout');
  const t = global.GuacSelkiesUI._takeHandoff('gimp');
  assert.deepStrictEqual(t.session, { audio: true });
  assert.strictEqual(global.GuacSelkiesUI._takeHandoff('gimp'), null, 'read once');
  h.store['edy-rdp-app-launch-gimp'] = JSON.stringify({ req: { resume: 'gimp' }, ts: Date.now() - 61000 });
  assert.strictEqual(global.GuacSelkiesUI._takeHandoff('gimp'), null, 'a minute later it is stale');
});
test('apps page: Launch and "Running - Connect" call window.open synchronously for pop-out applications; "page" embeds as in 1.17.0', async () => {
  const h = harness();
  const sel = global.GuacSelkiesUI, calls = [];
  const realOpen = sel.openApp;
  global.GuacSelkiesUI = Object.assign({}, sel, { usable: () => true, reprobe: () => Promise.resolve(), runningApps: () => [], openApp: (req, info, how) => { calls.push(['openApp', how, req, info]); return realOpen(req, info, how); },
                                                  connectApp: (req, info) => { calls.push(['connectApp', req, info]); return Promise.resolve(); } });
  delete require.cache[require.resolve('../../apps-ui.js')];
  const A = require('../../apps-ui.js');
  const shown = [];
  const mk = (session) => ({ source: 'user', profile: { id: 'gimp', name: 'GIMP', runs_in: 'login', command: ['/usr/bin/gimp'], session } });
  A._seed({ T: { 'x-texts': { launching: 'Launching {name}', connecting: 'Connecting {name}', needSelkies: 'no' } }, items: [mk({}), mk({ open_in: 'page' })], running: {},
            env: { showConnect: () => shown.push('showConnect'), applySession: () => shown.push('applySession') } });
  const p1 = A.launch(mk({}));                                                  // legacy profile: pop-out
  assert.strictEqual(h.opens.length, 1, 'window.open happened before the promise settled');
  assert.strictEqual(h.opens[0].name, 'edy-rdp-app-launch-gimp');
  assert.deepStrictEqual(shown, [], 'a pop-out does not switch this page to the Connect tab');
  await p1;
  const p2 = A.launch(mk({ open_in: 'page' }));
  await p2;
  assert.strictEqual(h.opens.length, 1, 'no new window for a "page" application');
  assert.deepStrictEqual(shown, ['showConnect', 'applySession']);
  assert.strictEqual(calls[calls.length - 1][0], 'connectApp');
  A._seed({ running: { gimp: { app: 'gimp', mode: 'login', public: 'abcdef0123456789' } } });               // running: Connect re-attaches (resume), still a window
  h.opens.length = 0; delete require.cache[require.resolve('../../selkies-ui.js')];
  A.launch(mk({}));
  assert.deepStrictEqual(calls.filter((c) => c[0] === 'openApp').pop().slice(0, 3), ['openApp', 'popout', { resume: 'gimp', mode: 'login', sid: 'abcdef0123456789' }]);
  assert.strictEqual(A.openInFor('gimp'), 'popout', 'Active Sessions and the idle toast ask the profile');
  A._seed({ items: [mk({ open_in: 'page' })] });
  assert.strictEqual(A.openInFor('gimp'), 'page');
  assert.strictEqual(A.openInFor('unknown'), 'popout', 'an application without a profile here (another user, an admin entry) is a pop-out');
});
test('desktop paths are unchanged: no open_in wording on the desktop connect, and the desktop pop-out is still the Pop-out button', () => {
  const ui = read('selkies-ui.js');
  assert.ok(/curApp = null; ctl\.setApp\(null\);\s*var tgt = \$\("target"\)\.value;/.test(ui), 'connect() of the desktop is untouched');
  assert.ok(/\$\("popout"\)\.addEventListener\("click", openSeatWindow\)/.test(read('guac-rdp.js')));
});

// ---- shims (docs/SHIMS.md): the editor's list, the profile field, the self test and the Active Sessions line ----------------
function tinyDom() {
  const byId = {};
  const node = (tag) => { const n = { tag, children: [], attrs: {}, listeners: {}, _text: '', checked: false, disabled: false,
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'id') byId[v] = this; },
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); },
    fire(t) { (this.listeners[t] || []).forEach((f) => f({})); },
    get textContent() { return this._text + this.children.map((c) => c.textContent || '').join(''); },
    set textContent(v) { this._text = v; this.children = []; } };
    return n; };
  return { byId, createElement: node, createTextNode: (t) => ({ textContent: t }), getElementById: (i) => byId[i] || null };
}
test('shims: the apps page schema carries a "shims" field, the profile schema the {id: bool} property, and the two agree', () => {
  const f = PAGE['x-fields'].shims;
  assert.strictEqual(f.kind, 'shims'); assert.strictEqual(f.path, 'shims'); assert.ok(f.omitEmpty);
  const p = PROFILE.properties.shims;
  assert.strictEqual(p.type, 'object'); assert.strictEqual(p.additionalProperties.type, 'boolean'); assert.ok(p.maxProperties <= 16);
  assert.ok(PAGE['x-sections'].some((s) => s.id === 'shims' && s.fields.includes('shims')));
});
test('shims: profile <-> form values keeps the per-app toggles and drops an empty choice', () => {
  const prof = { id: 'steam', name: 'Steam', command: ['/snap/bin/steam'], runs_in: 'companion', shims: { 'steam-shared-library': true, 'steam-companion-profile': false } };
  const t = fakeEditor();
  const vals = form.valuesFromProfile(t.page, prof);
  assert.deepStrictEqual(vals.shims, prof.shims);
  vals.shims = {};
  assert.strictEqual('shims' in form.profileFromValues(t.page, Object.assign({}, form.valuesFromProfile(t.page, prof), { shims: {} })).profile, false);
  assert.deepStrictEqual(form.profileFromValues(t.page, form.valuesFromProfile(t.page, prof)).profile.shims, prof.shims);
});
test('shims: the list shows a switch only where the shim allows one, says why one is unavailable, and records a change', () => {
  const dom = tinyDom();
  const wrap = dom.createElement('div'); wrap.setAttribute('id', 'ap-shims'); wrap.__toggles = {};
  const rows = { ok: true, engine: true, shims: [
    { id: 'x11-env', title: 'Keep every application on the Selkies X11 display', state: 'on', reason: null, user_toggle: false, enabled: true },
    { id: 'steam-companion-profile', title: 'Use your own Steam profile', state: 'unavailable', reason: 'your home folder is on btrfs, not ext4', user_toggle: true, enabled: true },
    { id: 'steam-shared-library', title: 'Shared Steam library', state: 'off', reason: null, user_toggle: true, enabled: false } ] };
  form.renderShimRows(dom, 'ap-shims', rows, {}, {});
  const line = (id) => wrap.children.find((c) => c.attrs['data-shim'] === id);
  const box = (id) => dom.byId['ap-shims-' + id];
  assert.strictEqual(box('x11-env').disabled, true); assert.strictEqual(box('x11-env').checked, true);
  assert.match(line('x11-env').textContent, /\(always\)/);
  assert.strictEqual(box('steam-companion-profile').disabled, false);
  assert.match(line('steam-companion-profile').textContent, /not available: your home folder is on btrfs/);
  assert.strictEqual(box('steam-shared-library').checked, false);
  box('steam-shared-library').checked = true; box('steam-shared-library').fire('change');
  assert.deepStrictEqual(wrap.__toggles, { 'steam-shared-library': true });
  assert.deepStrictEqual(form.profileFromValues(Object.assign({}, fakeEditor().page), { shims: wrap.__toggles }).profile.shims, { 'steam-shared-library': true });
  form.renderShimRows(dom, 'ap-shims', rows, {}, { readonly: true });                  // an administrator entry: shown, not editable
  assert.strictEqual(box('steam-shared-library').disabled, true);
  assert.strictEqual(box('steam-shared-library').checked, true, 'the recorded choice is kept across a re-render');
  form.renderShimRows(dom, 'ap-shims', { ok: true, engine: true, shims: [] }, { none: 'No shim matches.' }, {});
  assert.strictEqual(wrap.textContent, 'No shim matches.');
  form.renderShimRows(dom, 'ap-shims', { ok: true, engine: false, shims: [] }, { engine: 'No engine.' }, {});
  assert.strictEqual(wrap.textContent, 'No engine.');
});
test('shims: Dependencies lists every loaded shim file, the Self Tests check it, Active Sessions shows them per session', () => {
  const sel = read('selkies-ui.js'), main = read('guac-rdp.js'), cli = read('selkies-client.js');
  assert.ok(sel.includes('function renderShimDeps') && sel.includes('Shim file '), 'Dependencies rows');
  assert.ok(main.includes('name: "Shim files load and validate"') && main.includes('s.shimsReport()'), 'a self test');
  assert.ok(main.includes('data-session-shims') && main.includes('"Shims: "'), 'Active Sessions line');
  assert.ok(sel.includes('shims: Array.isArray(x.shims)'), 'the list row carries the session shims');
  assert.ok(cli.includes('op: "shims"') && cli.includes('op: "shims-report"'), 'the client asks the broker');
  assert.ok(sel.includes('shimsFor: shimsFor') && sel.includes('shimsReport: shimsReport'));
});
