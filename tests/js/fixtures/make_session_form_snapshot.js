#!/usr/bin/env node
// Writes tests/js/fixtures/session_form_snapshot.json (a short hash per case): sessionform.evaluate() for the Session window, per target x streaming x
// Selkies state x companion state x admin x manual sign-in. The snapshot was generated with the engine as it was BEFORE it was
// generalised (1.16.0); session_form.test.js asserts the generalised engine still produces exactly this. Regenerate only for an
// intended change of the Session window's behaviour: node tests/js/fixtures/make_session_form_snapshot.js
'use strict';
const fs = require('node:fs'), path = require('node:path'), crypto = require('node:crypto');
const ROOT = path.join(__dirname, '..', '..', '..');
const form = require(path.join(ROOT, 'sessionform.js'));
const SCHEMA = JSON.parse(fs.readFileSync(path.join(ROOT, 'schema', 'session-types.json'), 'utf8'));
const SELKIES = {
  absent: { 'selkies.installed': false, 'selkies.usable': false, 'selkies.why': '', 'selkies.whyShort': '' },
  broken: { 'selkies.installed': true, 'selkies.usable': false, 'selkies.why': 'Your Selkies session could not be started.', 'selkies.whyShort': 'Your Selkies session could not be started' },
  usable: { 'selkies.installed': true, 'selkies.usable': true, 'selkies.why': '', 'selkies.whyShort': '' }
};
function product(lists) { return lists.reduce((acc, l) => acc.flatMap((a) => l.map((x) => a.concat([x]))), [[]]); }
// open_in (1.17.1) hide_pause_after (1.23.0) connection (1.25.5) and transport (1.26.1) are left out of the hash: they are checked on their own in session_form.test.js; the snapshot pins every other field.
function snapshot(evaluate) {
  const out = {};
  const B = [false, true];
  product([Object.keys(SCHEMA['x-types']), ['guac', 'selkies'], Object.keys(SELKIES), B, B, B, ['auto', 'manual'], B]).forEach((c) => {
    const [t, s, sel, mapped, comp, admin, am, active] = c;
    const facts = Object.assign({ admin, active, 'companion.name': 'me-selkies', 'companion.mapped': mapped }, SELKIES[sel]);
    const state = { target: t, streaming: s, authmode: am, companion: comp, host: '', port: '3389', user: '', pass: '',
                    resolution: 'window', scale: 'fit', clipboard: false, audio: false, xmouse: true, trace: false, keep: false, tdisc: '', tinput: '', tlife: '' };
    const m = evaluate(SCHEMA, state, facts, {});
    const f = {};
    Object.keys(m.fields).filter((n) => n !== 'open_in' && n !== 'hide_pause_after' && n !== 'connection' && n !== 'transport').forEach((n) => { const x = m.fields[n]; f[n] = { visible: x.visible, applies: x.applies, enabled: x.enabled, reason: x.reason, note: x.note, value: x.value, options: x.options }; });
    out[c.join('/')] = crypto.createHash('sha256').update(JSON.stringify({ hint: m.hint, fields: f })).digest('hex').slice(0, 20);
  });
  return out;
}
module.exports = { snapshot };
if (require.main === module) {
  const snap = snapshot(form.evaluate);
  fs.writeFileSync(path.join(__dirname, 'session_form_snapshot.json'), JSON.stringify(snap));
  console.log('wrote', Object.keys(snap).length, 'cases');
}
