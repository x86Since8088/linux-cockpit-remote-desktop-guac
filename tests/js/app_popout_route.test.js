#!/usr/bin/env node
// An application's pop-out (#seat&...&app=<id>&appmode=...) always connects through the Selkies application path,
// only after the Selkies probe answered, and its hash is never rewritten to Guacamole before then.
'use strict';

const assert = require('node:assert');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT = path.join(__dirname, '..', '..');
const SRC = fs.readFileSync(path.join(ROOT, 'guac-rdp.js'), 'utf8');
const SEL = fs.readFileSync(path.join(ROOT, 'selkies-ui.js'), 'utf8');
function block(name) {
    const b = SRC.indexOf('// TESTHOOK:' + name + ':BEGIN'), e = SRC.indexOf('// TESTHOOK:' + name + ':END');
    assert.ok(b !== -1 && e > b, name + ' sentinels not found');
    return SRC.slice(b, e);
}
const ctx = vm.createContext({});
vm.runInContext(block('SESSIONHINT'), ctx);

// ---- the hash value of a control -------------------------------------------------------------------------
test('hashControlValue: an application pop-out always names target=isolated and stream=selkies', () => {
    assert.strictEqual(ctx.hashControlValue('stream', 'guac', null, true), 'selkies');
    assert.strictEqual(ctx.hashControlValue('target', 'console', null, true), 'isolated');
    assert.strictEqual(ctx.hashControlValue('res', 'window', null, true), 'window', 'other controls are untouched');
});
test('hashControlValue: before the probe the value the page was loaded with is kept, not the transient default', () => {
    assert.strictEqual(ctx.hashControlValue('stream', 'guac', { stream: 'selkies', target: 'isolated' }, false), 'selkies');
    assert.strictEqual(ctx.hashControlValue('target', 'isolated', { stream: 'selkies' }, false), 'isolated', 'a key with no held value follows the control');
    assert.strictEqual(ctx.hashControlValue('stream', 'guac', null, false), 'guac', 'after the probe (no hold) the control rules');
});

// ---- guac-rdp.js wiring ----------------------------------------------------------------------------------
test('wiring: saveControls writes the held/forced value and an application window leaves localStorage alone', () => {
    const save = SRC.slice(SRC.indexOf('function saveControls()'), SRC.indexOf('var controlHold = null;'));
    assert.ok(/v = hashControlValue\(c\.key, v, controlHold, !!POPOUT_APP\);/.test(save));
    assert.ok(/if \(POPOUT_APP\) return;[^\n]*\n\s*try \{ localStorage\.setItem/.test(save));
});
test('wiring: the hold is captured before loadControls and released only after the probe settled (promise chain, no timer)', () => {
    assert.ok(/controlHold = \{\};[\s\S]*?hashParam\(k\)[\s\S]*?loadControls\(\);/.test(SRC));
    assert.ok(/probeReady\(\)\.then\(releaseControlHold\);/.test(SRC));
    const rel = SRC.slice(SRC.indexOf('function releaseControlHold()'), SRC.indexOf('var sessionForm = null;'));
    assert.ok(/h\.stream === "selkies"/.test(rel) && /\$\("streaming"\)\.value = "selkies"/.test(rel) && /saveControls\(\);/.test(rel));
    assert.ok(!/setTimeout/.test(rel));
});
test('wiring: an application pop-out auto-connects via connectAppPopout, never connect(fp.target)/Guacamole', () => {
    const seat = SRC.slice(SRC.indexOf('function enterSeatMode()'), SRC.indexOf('// ---- the main Connect panel'));
    assert.ok(/if \(POPOUT_APP\) connectAppPopout\(\); else \{ setConnButtons\("busy"\); probeReady\(\)\.then\(function \(\) \{ connect\(fp\.target\); \}\); \}/.test(seat));
    assert.ok(!/setTimeout/.test(seat.slice(seat.indexOf('if (auto)'), seat.indexOf('seatFresh = true;'))), 'no timing race');
    const fn = SRC.slice(SRC.indexOf('function connectAppPopout()'), SRC.indexOf('function connectAs('));
    assert.ok(/GuacSelkiesUI\.connectPopoutApp\(\)/.test(fn));
    assert.ok(/function connect\(forceKey\) \{\s*if \(POPOUT_APP\) \{ connectAppPopout\(\); return; \}/.test(fn), 'the Connect button in an application window takes the same route');
    assert.ok(!/resolveConsoleFallback|connectAs|registerSession/.test(fn.slice(0, fn.indexOf('function connect(forceKey)'))));
});
test('wiring: desktop pop-out also waits for the probe, then connects the same source as before', () => {
    assert.ok(/probeReady\(\)\.then\(function \(\) \{ connect\(fp\.target\); \}\)/.test(SRC));
    assert.ok(/seatShouldAutoConnect\(hashParam\("go"\), raw, !!POPOUT_APP\)/.test(SRC), 'auto-connect rule unchanged');
});
test('selkies-ui: whenProbed and connectPopoutApp are exported; the probe promise always settles', () => {
    assert.ok(/whenProbed: function \(\) \{ return probed; \}, connectPopoutApp: connectPopoutApp/.test(SEL));
    assert.ok(/probed = ctl\.probe\(\)\.then\([\s\S]*?\)\.then\(function \(\) \{ \/\* settled \*\/ \}, function \(\) \{ \/\* settled \*\/ \}\);/.test(SEL));
});

// ---- selkies-ui.js behaviour -----------------------------------------------------------------------------
function load(probeResult, opts) {
    opts = opts || {};
    const log = { status: [], busy: [], setApp: [], begin: 0, order: [] };
    let release;
    const gate = new Promise((r) => { release = r; });
    const el = () => ({ hidden: false, value: 'guac', checked: false, textContent: '', style: {}, addEventListener() {}, setAttribute() {}, classList: { add() {}, remove() {} } });
    global.window = global;
    global.cockpit = {};
    global.document = { title: '', getElementById: () => null, addEventListener() {}, createElement: el };
    global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
    global.GuacSelkiesLib = {
        create: () => ({
            probe: () => gate.then(() => { log.order.push('probe-answered'); return probeResult; }),
            setMode() {}, setApp: (r) => { if (r) log.setApp.push(r); }, state: () => (opts.state || {}),
            begin: () => { log.order.push('begin'); log.begin++; return opts.begin ? opts.begin() : new Promise(() => {}); },
            sessionGone: () => Promise.resolve(false), end: () => Promise.resolve()
        })
    };
    delete require.cache[require.resolve('../../selkies-ui.js')];
    delete global.GuacSelkiesUI;
    delete require.cache[require.resolve('../../popout-close.js')]; require('../../popout-close.js'); global.GuacPopoutClose._reset();
    require('../../selkies-ui.js');
    global.GuacSelkiesUI.init(Object.assign({
        $: () => el(), form: { setFacts() {}, sync() {}, fieldState: () => ({ applies: false }), bind() {} },
        setStatus: (t, k) => log.status.push([t, k]), setBusy: (b) => log.busy.push(b),
        popoutApp: () => (opts.noApp ? null : opts.popout || { app: 'text-editor', mode: 'login', name: null }), applySession() {}
    }, opts.env || {}));
    return { log, release, S: global.GuacSelkiesUI };
}

test('selkies-ui: the app pop-out waits for the probe, then re-attaches by id and mode (never the desktop path)', async () => {
    const t = load({ ok: true, installed: true, usable: true });
    const p = t.S.connectPopoutApp();
    await new Promise((r) => setImmediate(r));
    assert.strictEqual(t.log.begin, 0, 'nothing connects while the probe is unanswered');
    assert.deepStrictEqual(t.log.setApp, []);
    t.release();
    await new Promise((r) => setImmediate(r));
    assert.deepStrictEqual(t.log.setApp, [{ resume: 'text-editor', mode: 'login' }]);
    assert.strictEqual(t.log.begin, 1);
    assert.ok(t.log.order.indexOf('probe-answered') < t.log.order.indexOf('begin'));
    void p;
});
test('selkies-ui: Selkies unusable: the reason is shown, nothing is started, no fallback', async () => {
    const t = load({ ok: true, installed: false, usable: false, reason: 'not-installed' });
    t.release();
    await t.S.connectPopoutApp();
    assert.strictEqual(t.log.begin, 0);
    assert.deepStrictEqual(t.log.setApp, []);
    assert.deepStrictEqual(t.log.status[t.log.status.length - 1], ['Selkies is not installed on this host.', 'err']);
    assert.strictEqual(t.log.busy[t.log.busy.length - 1], false, 'the Connect button is free again');
});
test('selkies-ui: a failed probe is also a reason, not a hang and not a fallback', async () => {
    const t = load(null);
    t.release();
    await t.S.connectPopoutApp();
    assert.strictEqual(t.log.begin, 0);
    assert.strictEqual(t.log.status[t.log.status.length - 1][1], 'err');
});
test('selkies-ui: connectPopoutApp does nothing in a window that is not an application pop-out', async () => {
    const t = load({ ok: true, installed: true, usable: true }, { noApp: true });
    t.release();
    await t.S.connectPopoutApp();
    assert.strictEqual(t.log.begin, 0);
    assert.deepStrictEqual(t.log.status, []);
});

// ---- instance-exact windows: sid= -------------------------------------------------------------------------
const SID = '0123456789abcdef';
test('sid: the pop-out URL carries the session id and the window is named per session; app/appmode stay', () => {
    const t = load({ ok: true, installed: true, usable: true }, { noApp: true });
    const opens = [];
    global.open = (url, name) => { opens.push({ url, name }); return { closed: false, focus() {}, location: { href: 'https://x/#seat' } }; };
    global.location = { href: 'https://h:9090/cockpit/guac/index.html#tab=apps' };
    t.S.openApp({ resume: 'code', mode: 'login', sid: SID }, { id: 'code', name: 'Code', mode: 'login', sid: SID }, 'popout');
    assert.strictEqual(opens[0].url, '', 'an existing window of that name is focused, never navigated');
    assert.strictEqual(opens[0].name, 'edy-rdp-app-' + SID);
    t.S.openApp({ app: { id: 'code' }, mode: 'login' }, { id: 'code', name: 'Code', mode: 'login' }, 'popout');   // a launch: no sid yet
    assert.strictEqual(opens[1].name, 'edy-rdp-app-launch-code');
    assert.ok(/app=code&appmode=login&appname=Code&go=1$/.test(opens[1].url) && !/sid=/.test(opens[1].url));
});
test('sid: a new window for a sid is pointed at the URL (with sid); a live one is left alone', () => {
    let t = load({ ok: true, installed: true, usable: true }, { noApp: true });
    global.location = { href: 'https://h:9090/cockpit/guac/index.html#tab=apps' };
    const win = { closed: false, focus() {}, location: { href: 'about:blank' } };
    global.open = () => win;
    t.S.openApp({ resume: 'code', mode: 'login', sid: SID }, { id: 'code', name: 'Code', mode: 'login', sid: SID }, 'popout');
    assert.ok(/#seat&target=isolated&stream=selkies&app=code&appmode=login&appname=Code&sid=0123456789abcdef&go=1$/.test(win.location.href), win.location.href);
    const live = { closed: false, focus() {}, location: { href: 'https://h/#seat&sid=' + SID } };
    global.open = () => live;
    t = load({ ok: true, installed: true, usable: true }, { noApp: true });
    t.S.openApp({ resume: 'code', mode: 'login', sid: SID }, { id: 'code', name: 'Code', mode: 'login', sid: SID }, 'popout');
    assert.strictEqual(live.location.href, 'https://h/#seat&sid=' + SID, 'a live window is not navigated (its stream would restart)');
});
test('sid: a pop-out with a sid asks the broker for exactly that session', async () => {
    const t = load({ ok: true, installed: true, usable: true }, { popout: { app: 'code', mode: 'login', name: null, sid: SID }, begin: () => Promise.reject(new Error('stop')) });
    t.release();
    await t.S.connectPopoutApp();
    assert.deepStrictEqual(t.log.setApp.pop(), { resume: 'code', mode: 'login', sid: SID });
});
test('sid: an ended session shows the ended state with Launch again and starts nothing', async () => {
    const po = { app: 'code', mode: 'login', name: 'Code', sid: SID }, ended = [];
    const t = load({ ok: true, installed: true, usable: true }, { popout: po, begin: () => Promise.reject(new Error('not-running')), env: { appEnded: (text, again) => ended.push({ text, again }) } });
    global.GuacAppsUI = { launchRequest: (id) => Promise.resolve({ req: { app: { id }, mode: 'login' }, info: { id, name: 'Code', mode: 'login' }, session: {} }) };
    t.release();
    await t.S.connectPopoutApp();
    assert.strictEqual(ended.length, 1);
    assert.strictEqual(ended[0].text, 'This Code session has ended.');
    assert.deepStrictEqual(t.log.setApp, [{ resume: 'code', mode: 'login', sid: SID }], 'only the resume was asked; no start request');
    assert.strictEqual(t.log.begin, 1);
    await ended[0].again();                                            // Launch again is the only way to a new session
    assert.deepStrictEqual(t.log.setApp.pop(), { app: { id: 'code' }, mode: 'login' });
    assert.strictEqual(po.sid, null, 'the dead sid is dropped');
    delete global.GuacAppsUI;
});
test('sid: once the session exists the window keeps it (hash, refresh) and renames itself', async () => {
    const set = [];
    const po = { app: 'code', mode: 'login', name: 'Code', sid: null };
    const t2 = load({ ok: true, installed: true, usable: true }, { popout: po, state: { sid: SID }, begin: () => Promise.resolve(), env: { setSid: (x) => set.push(x) } });
    global.document.createElement = () => ({ setAttribute() {}, addEventListener() {}, style: {}, classList: { add() {} }, appendChild() {} });
    t2.release();
    try { await t2.S.connectPopoutApp(); } catch (e) { /* showFrame needs a real page */ }
    assert.deepStrictEqual(set, [SID]);
    assert.strictEqual(global.name, 'edy-rdp-app-' + SID);
});
test('sid: guac-rdp parses sid from the hash, setSid writes it into the hash, Active Sessions and the card connect by sid', () => {
    assert.ok(/\[#&\]sid=\(\[0-9a-f\]\{16\}\)/.test(SRC));
    assert.ok(/POPOUT_APP\.sid = sid \|\| null;[\s\S]*?keep\.push\("sid=" \+ encodeURIComponent\(sid\)\);[\s\S]*?writeHash\(/.test(SRC));
    assert.ok(/sel\.openApp\(\{ resume: x\.app, mode: x\.mode, sid: x\.public \}/.test(SRC), 'Active Sessions');
    const APPS = fs.readFileSync(path.join(ROOT, 'apps-ui.js'), 'utf8');
    assert.ok(/\{ resume: p\.id, mode: mode, sid: run\.public \}/.test(APPS), 'the app card');
    assert.ok(/ap\.sid \? \["sid=" \+ encodeURIComponent\(ap\.sid\)\]/.test(SRC), 'Pop-out of a streaming app keeps the session');
});
