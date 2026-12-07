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
            setMode() {}, setApp: (r) => log.setApp.push(r), state: () => ({}),
            begin: () => { log.order.push('begin'); log.begin++; return new Promise(() => {}); },
            sessionGone: () => Promise.resolve(false), end: () => Promise.resolve()
        })
    };
    delete require.cache[require.resolve('../../selkies-ui.js')];
    delete global.GuacSelkiesUI;
    require('../../selkies-ui.js');
    global.GuacSelkiesUI.init({
        $: () => el(), form: { setFacts() {}, sync() {}, fieldState: () => ({ applies: false }), bind() {} },
        setStatus: (t, k) => log.status.push([t, k]), setBusy: (b) => log.busy.push(b),
        popoutApp: () => (opts.noApp ? null : { app: 'text-editor', mode: 'login', name: null }), applySession() {}
    });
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
