// SPDX-License-Identifier: BSD-3-Clause
//
// sessionform.js -- the one small engine behind the Session window.
// edy-rdp:schema session-types
//
// schema/session-types.json DECLARES the form: every session type (target), which fields it shows, each field's
// options (with a "disabled + reason" per option), defaults, and the field-to-field rules. This file interprets it
// at page time. Static rules say what a session type ALLOWS; runtime facts (the Selkies probe, the companion
// account, administrative access) say what is AVAILABLE on this host now, and overlay the static answer.
//
//   evaluate(schema, state, facts, opts)  PURE. state = the form's values, facts = runtime facts, opts = {pref, touched}.
//                                 Returns {fields: {name: {visible, applies, enabled, reason, note, value, options}}, hint}.
//   create(schema, opts)          an engine bound to a document: sync() reads the form, evaluates, writes the result
//                                 back (shows/hides, enables/disables options with reasons, picks a valid value when
//                                 the current one became invalid, applies defaults to fields the user has not touched).
//   load(url)                     fetch the schema (same origin) and create the engine.
//
// Rule language (all in the schema, none here): a rule is {if: {key: value | [any of] | {not: value}}, then: {patch}};
// keys are form fields (their RESOLVED values, in x-order), "<field>.applies", and facts such as "selkies.usable".
// A patch changes visible/applies/enabled/reason/note/default and merges options by value. Text may name facts: {selkies.why}.
(function (global) {
    "use strict";

    function has(o, k) { return Object.prototype.hasOwnProperty.call(o, k); }
    function clone(o) { return o === undefined ? undefined : JSON.parse(JSON.stringify(o)); }

    // condition -> bool. An empty condition always matches.
    function match(cond, ctx) {
        if (!cond) return true;
        return Object.keys(cond).every(function (k) {
            var want = cond[k], got = ctx[k];
            if (Array.isArray(want)) return want.indexOf(got) >= 0;
            if (want && typeof want === "object" && has(want, "not")) return got !== want.not;
            return got === want;
        });
    }
    function interp(text, ctx) {
        return String(text == null ? "" : text).replace(/\{([A-Za-z0-9_.]+)\}/g, function (m, k) { return ctx[k] == null ? "" : String(ctx[k]); });
    }
    // patch a field spec: options merge by value (one level deep), rules/notes append, everything else replaces
    function patch(spec, p) {
        Object.keys(p || {}).forEach(function (k) {
            if (k === "options") {
                spec.options = spec.options || {};
                Object.keys(p.options).forEach(function (v) { spec.options[v] = Object.assign({}, spec.options[v] || {}, clone(p.options[v])); });
            } else if (k === "rules" || k === "notes") spec[k] = (spec[k] || []).concat(clone(p[k]));
            else spec[k] = clone(p[k]);
        });
        return spec;
    }

    function specFor(schema, name, target) {
        var f = schema["x-fields"][name], t = schema["x-types"][target];
        var spec = patch({}, f.base);
        if (t && t.fields && has(t.fields, name)) patch(spec, t.fields[name]);
        return spec;
    }

    function evaluate(schema, state, facts, opts) {
        opts = opts || {};
        var touched = opts.touched || {}, pref = opts.pref || {};
        var ctx = Object.assign({ admin: false, active: false }, facts || {}), model = { fields: {}, hint: "" };
        var target = state.target, type = schema["x-types"][target] || null;
        Object.keys(state).forEach(function (k) { ctx[k] = state[k]; });
        schema["x-order"].forEach(function (name) {
            var f = schema["x-fields"][name], spec = specFor(schema, name, target), out;
            (spec.rules || []).forEach(function (r) { if (match(r["if"], ctx)) { var rules = spec.rules; patch(spec, r.then); spec.rules = rules; } });
            var visible = spec.visible !== false;
            if (spec.requires && spec.requires.visible && !ctx[spec.requires.visible]) visible = false;
            var applies = spec.applies !== false, locked = !!(spec.lockWhen && match(spec.lockWhen, ctx));
            out = { id: f.id, visible: visible, applies: applies, enabled: applies && spec.enabled !== false && !locked,
                    reason: applies ? "" : interp(spec.reason, ctx) };
            var value = has(state, name) ? state[name] : undefined;
            if (spec.options) {                       // a select with per-option state
                var order = Object.keys(spec.options), list = order.map(function (v) {
                    var o = spec.options[v], disabled = !!o.disabled, label = o.label || v, reason = interp(o.reason, ctx);
                    if (!disabled && o.requires && !ctx[o.requires]) {   // runtime overlay: allowed for this type, not available here
                        disabled = true; label = o.unavailableLabel || label; reason = interp(o.unavailableReason, ctx);
                    }
                    return { value: v, label: interp(label, ctx), disabled: disabled, reason: disabled ? reason : "" };
                });
                var ok = function (v) { return list.some(function (o) { return o.value === v && !o.disabled; }); };
                var pick = [pref[name], value, spec["default"]].filter(function (v) { return v !== undefined; }).filter(ok)[0];
                if (pick === undefined) { var first = list.filter(function (o) { return !o.disabled; })[0]; pick = first ? first.value : value; }
                value = pick; out.options = list;
            } else if (f.applyDefault && !touched[name] && spec["default"] !== undefined) value = spec["default"];
            else if (value === undefined && spec["default"] !== undefined) value = spec["default"];
            out.value = value;
            ctx[name] = value; ctx[name + ".applies"] = applies; ctx[name + ".visible"] = visible;
            var note = "";
            if (spec.notes) note = spec.notes.filter(function (n) { return match(n["if"], ctx); })
                .map(function (n) { return interp(n.text, ctx); }).filter(Boolean).join(" ");
            else note = applies ? interp(spec.note, ctx) : out.reason;
            out.note = note;
            model.fields[name] = out;
        });
        if (type) {
            var extra = (type.hint || []).filter(function (h) { return match(h["if"], ctx); })[0];
            model.hint = type.description + (extra ? extra.text : "");
        }
        return model;
    }

    function readState(schema, doc) {
        var st = {};
        Object.keys(schema["x-fields"]).forEach(function (name) {
            var f = schema["x-fields"][name], el = doc.getElementById(f.id);
            if (!el || f.kind === "group") return;
            st[name] = f.kind === "checkbox" ? !!el.checked : el.value;
        });
        return st;
    }

    // write a model into the page. Only what the schema manages is touched: hidden on wrappers, the disabled state
    // of fields flagged manageEnabled, option text/disabled/title, select values, note text, and the hint.
    function apply(schema, model, doc) {
        Object.keys(model.fields).forEach(function (name) {
            var f = schema["x-fields"][name], m = model.fields[name], el = doc.getElementById(f.id);
            var wrap = f.wrap ? doc.getElementById(f.wrap) : null;
            if (wrap) wrap.hidden = !m.visible;
            if (!el) return;
            if (m.options) {
                m.options.forEach(function (o) {
                    var oe = el.querySelector('option[value="' + o.value + '"]');
                    if (!oe) return;
                    oe.disabled = o.disabled; oe.textContent = o.label; oe.title = o.reason;
                });
            }
            if (f.kind === "select" && m.value !== undefined && (m.options || f.applyDefault) && el.value !== m.value) el.value = m.value;
            if (f.kind === "text" && f.applyDefault && m.value !== undefined && el.value !== String(m.value)) el.value = m.value;
            if (f.manageEnabled) el.disabled = !m.enabled;
            if (f.noteId) { var ne = doc.getElementById(f.noteId); if (ne) ne.textContent = m.note; }
        });
        var h = schema["x-hint"] && doc.getElementById(schema["x-hint"].id);
        if (h) h.textContent = model.hint;
    }

    // The per-session timer fields (schema properties with "x-timer"): minutes in the form, seconds on the wire.
    // Returns {errors: {field: message}, timers: {disconnected|input|lifetime: seconds (0 = the default), keep: bool}}.
    // An empty text = 0 = use the default. The broker validates again (it never trusts the page).
    function timersRequest(schema, state) {
        var errors = {}, timers = {};
        Object.keys(schema.properties).forEach(function (name) {
            var p = schema.properties[name], k = p["x-timer"];
            if (!k) return;
            if (k === "keep") { timers.keep = !!state[name]; return; }
            var v = String(state[name] == null ? "" : state[name]).trim();
            if (v === "") { timers[k] = 0; return; }
            var n = /^[0-9]{1,5}$/.test(v) ? parseInt(v, 10) : NaN;
            if (isNaN(n) || (n !== 0 && (n < (p["x-min"] || 1) || n > (p["x-max"] || 10080)))) { errors[name] = p["x-error"] || "Invalid value."; return; }
            timers[k] = n * 60;
        });
        return { errors: errors, timers: timers };
    }

    function create(schema, opts) {
        opts = opts || {};
        var doc = opts.doc || global.document, facts = {}, touched = {}, prefs = {}, last = null;
        function state() { return readState(schema, doc); }
        function prefFor(st) {
            // the choice remembered per Session target; the first visit remembers what the form held
            var t = st.target;
            prefs[t] = prefs[t] || {};
            Object.keys(schema["x-fields"]).forEach(function (n) {
                if (schema["x-fields"][n].rememberPerTarget && !has(prefs[t], n) && has(st, n)) prefs[t][n] = st[n];
            });
            return prefs[t];
        }
        var eng = {
            schema: schema,
            setFacts: function (f) { Object.assign(facts, f || {}); },
            facts: function () { return Object.assign({}, facts); },
            touch: function (name) { touched[name] = true; },
            remember: function (name, value) { var st = state(); prefFor(st)[name] = value; },
            // evaluate the CURRENT form (no write): used by callers that need one field's answer
            model: function (over) { var st = Object.assign(state(), over || {}); return evaluate(schema, st, facts, { pref: prefFor(st), touched: touched }); },
            fieldState: function (name, over) { return eng.model(over).fields[name]; },
            sync: function () {
                var st = state(), m = evaluate(schema, st, facts, { pref: prefFor(st), touched: touched });
                apply(schema, m, doc);
                last = m;
                return m;
            },
            last: function () { return last; },
            values: function () { return state(); },
            timersRequest: function () { return timersRequest(schema, state()); },
            // the default of a field for a session type (static; e.g. the Clipboard default per target)
            defaultFor: function (target, name) {
                var spec = specFor(schema, name, target);
                return spec["default"];
            },
            // listen to the fields that drive others (and the text fields, to learn what the user touched)
            bind: function (onChange) {
                Object.keys(schema["x-fields"]).forEach(function (name) {
                    var f = schema["x-fields"][name], el = doc.getElementById(f.id);
                    if (!el) return;
                    if (f.kind === "text") el.addEventListener("input", function (ev) { if (ev.isTrusted !== false) touched[name] = true; });
                    if (!f.driver) return;
                    el.addEventListener("change", function (ev) {
                        if (ev.isTrusted !== false) touched[name] = true;
                        if (f.rememberPerTarget) eng.remember(name, f.kind === "checkbox" ? el.checked : el.value);
                        if (onChange) onChange(name);
                    });
                });
            }
        };
        return eng;
    }

    function load(url, opts) {
        return global.fetch(url || "schema/session-types.json", { credentials: "same-origin" }).then(function (r) {
            if (!r.ok) throw new Error("session-types.json " + r.status);
            return r.json();
        }).then(function (schema) { return create(schema, opts); });
    }

    var api = { timersRequest: timersRequest, evaluate: evaluate, create: create, load: load, apply: apply, match: match, interp: interp };
    global.GuacSessionForm = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
