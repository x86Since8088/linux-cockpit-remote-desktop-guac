// SPDX-License-Identifier: BSD-3-Clause
//
// sessionform.js -- the one small schema-form engine behind the Session window AND the Applications page's editor.
// edy-rdp:schema session-types
// edy-rdp:schema app-profile
// edy-rdp:schema apps-page
//
// A form is a schema (schema/session-types.json, schema/apps-page.json): x-fields (id, widget kind, per-field state and rules),
// x-order, optional x-types (the Session window's targets; the field named by x-type-field, default "target", picks one),
// properties (plain JSON Schema, which may $ref another shipped schema by its $id), x-sections and labels for render().
// The engine evaluates it (evaluate/sync), builds the DOM from it (render), turns the DOM into a document and back
// (profileFromValues/valuesFromProfile) and validates a document against its schema (check/resolve): the JS twin of
// selkies/edy_rdp_apps.py, so a field added to a schema is rendered, checked here and checked again by the broker.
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

    function typesOf(schema) { return schema["x-types"] || {}; }
    function typeFieldOf(schema) { return schema["x-type-field"] || "target"; }

    function specFor(schema, name, target) {
        var f = schema["x-fields"][name], t = typesOf(schema)[target];
        var spec = patch({}, f.base);
        if (t && t.fields && has(t.fields, name)) patch(spec, t.fields[name]);
        return spec;
    }

    function evaluate(schema, state, facts, opts) {
        opts = opts || {};
        var touched = opts.touched || {}, pref = opts.pref || {};
        var ctx = Object.assign({ admin: false, active: false }, facts || {}), model = { fields: {}, hint: "" };
        var target = state[typeFieldOf(schema)], type = typesOf(schema)[target] || null;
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
            st[name] = f.kind === "checkbox" ? !!el.checked : f.kind === "shims" ? Object.assign({}, el.__toggles || {}) : el.value;     // textarea/lines/env fields are read as their raw text; a shims list as its {id: bool} choices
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
            if (f.kind === "checkbox" && f.applyDefault && m.value !== undefined && el.checked !== !!m.value) el.checked = !!m.value;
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


    // ---- $ref: another shipped schema by its $id --------------------------------------------------------
    // registry: {"edy-rdp:schema:session-types": doc, ...}. A ref is "<$id>#/json/pointer" ("#/pointer" = inside `home`).
    function deref(ref, registry, home) {
        var i = ref.indexOf("#"), base = i < 0 ? ref : ref.slice(0, i), ptr = i < 0 ? "" : ref.slice(i + 1);
        var node = base ? registry[base] : home;
        if (!node) throw new Error("unknown schema " + base);
        ptr.split("/").filter(Boolean).forEach(function (part) { node = node[part.replace(/~1/g, "/").replace(/~0/g, "~")]; if (node === undefined) throw new Error("no " + ref); });
        return node;
    }
    // a copy of `node` with every {"$ref": ..., siblings} replaced by the target merged with the siblings (siblings win)
    function resolveNode(node, registry, home, depth) {
        if (depth > 20) throw new Error("$ref loop");
        if (Array.isArray(node)) return node.map(function (x) { return resolveNode(x, registry, home, depth + 1); });
        if (!node || typeof node !== "object") return node;
        var out = {};
        if (typeof node["$ref"] === "string") {
            var tgt = resolveNode(deref(node["$ref"], registry, home), registry, home, depth + 1);
            Object.keys(tgt).forEach(function (k) { out[k] = clone(tgt[k]); });
        }
        Object.keys(node).forEach(function (k) {
            if (k === "$ref") return;
            var v = resolveNode(node[k], registry, home, depth + 1);
            out[k] = (out[k] && typeof out[k] === "object" && !Array.isArray(out[k]) && v && typeof v === "object" && !Array.isArray(v) && k !== "default")
                ? Object.assign({}, out[k], v) : v;
        });
        return out;
    }
    // resolve every $ref of a form schema's `properties` and `x-fields` (the rest is left alone)
    function resolve(schema, registry) {
        var out = Object.assign({}, schema);
        ["properties", "x-fields"].forEach(function (k) { if (schema[k]) out[k] = resolveNode(schema[k], registry, schema, 0); });
        return out;
    }

    // ---- the JSON Schema subset the profile schema uses; the twin of selkies/edy_rdp_apps.py check() -------------
    function typeOk(t, v) {
        switch (t) {
        case "string": return typeof v === "string";
        case "boolean": return typeof v === "boolean";
        case "integer": return typeof v === "number" && Math.floor(v) === v;
        case "number": return typeof v === "number";
        case "array": return Array.isArray(v);
        case "object": return !!v && typeof v === "object" && !Array.isArray(v);
        case "null": return v === null;
        }
        return false;
    }
    function check(schema, value, registry, home, path, errors) {
        errors = errors || []; path = path || "$"; home = home || schema;
        if (schema["$ref"]) { var m = Object.assign({}, deref(schema["$ref"], registry, home)); Object.keys(schema).forEach(function (k) { if (k !== "$ref") m[k] = schema[k]; }); schema = m; }
        if (schema.type !== undefined && !typeOk(schema.type, value)) { errors.push(path + ": expected " + schema.type); return errors; }
        if (has(schema, "const") && value !== schema.const) errors.push(path + ": not the allowed value");
        if (schema["enum"] && !schema["enum"].some(function (e) { return e === value; })) errors.push(path + ": not one of the allowed values");
        if (typeof value === "string") {
            if (schema.minLength !== undefined && value.length < schema.minLength) errors.push(path + ": too short");
            if (schema.maxLength !== undefined && value.length > schema.maxLength) errors.push(path + ": too long");
            if (schema.pattern !== undefined && !(new RegExp(schema.pattern)).test(value)) errors.push(path + ": has the wrong form");
        }
        if (typeof value === "number") {
            if (schema.minimum !== undefined && value < schema.minimum) errors.push(path + ": too small");
            if (schema.maximum !== undefined && value > schema.maximum) errors.push(path + ": too large");
        }
        if (Array.isArray(value)) {
            if (schema.minItems !== undefined && value.length < schema.minItems) errors.push(path + ": too few items");
            if (schema.maxItems !== undefined && value.length > schema.maxItems) errors.push(path + ": too many items");
            var pre = schema.prefixItems || [];
            value.forEach(function (item, i) {
                if (i < pre.length) check(pre[i], item, registry, home, path + "[" + i + "]", errors);
                else if (schema.items) check(schema.items, item, registry, home, path + "[" + i + "]", errors);
            });
        }
        if (value && typeof value === "object" && !Array.isArray(value)) {
            var props = schema.properties || {};
            (schema.required || []).forEach(function (k) { if (!has(value, k)) errors.push(path + ": " + k + " is required"); });
            if (schema.maxProperties !== undefined && Object.keys(value).length > schema.maxProperties) errors.push(path + ": too many entries");
            Object.keys(value).forEach(function (k) {
                if (schema.propertyNames) check(Object.assign({ type: "string" }, schema.propertyNames), k, registry, home, path + "{" + k.slice(0, 40) + "}", errors);
                if (has(props, k)) check(props[k], value[k], registry, home, path + "." + k, errors);
                else if (schema.additionalProperties === false) errors.push(path + ": unknown field " + k.slice(0, 40));
                else if (schema.additionalProperties && typeof schema.additionalProperties === "object") check(schema.additionalProperties, value[k], registry, home, path + "." + k.slice(0, 40), errors);
            });
        }
        return errors;
    }
    function envDenied(name, deny) {
        deny = deny || {};
        return (deny.names || []).indexOf(name) >= 0 || (deny.prefixes || []).some(function (p) { return name.indexOf(p) === 0; });
    }
    // The whole profile check: schema + the environment deny list + argv[0]. Returns [] or ["$.path: message", ...]
    function validateProfile(profileSchema, registry, doc) {
        if (!doc || typeof doc !== "object" || Array.isArray(doc)) return ["$: not an object"];
        var errs = check(profileSchema, doc, registry, profileSchema);
        if (errs.length) return errs;
        Object.keys(doc.env || {}).forEach(function (n) { if (envDenied(n, profileSchema["x-env-deny"])) errs.push("$.env." + n + ": a variable a profile may not set"); });
        if (doc.command[0].charAt(0) === "-") errs.push("$.command[0]: not a program");
        return errs;
    }

    // ---- form values <-> a document (the editor of the Applications page) ------------------------------
    // x-fields.<n>.path = where the field lives in the document ("name", "session.audio"); kind "lines" = one array item per line,
    // kind "env" = NAME=value lines <-> an object; a field with `omitEmpty` is left out of the document when empty/default-off.
    function getPath(o, p) { return p.split(".").reduce(function (a, k) { return a && typeof a === "object" ? a[k] : undefined; }, o); }
    function setPath(o, p, v) { var ks = p.split("."); ks.slice(0, -1).forEach(function (k) { o[k] = o[k] || {}; o = o[k]; }); o[ks[ks.length - 1]] = v; }
    function parseLines(text) { var l = String(text || "").replace(/\r/g, "").split("\n"); while (l.length && l[l.length - 1] === "") l.pop(); return l; }
    function parseEnv(text) {
        var out = {}, errors = [];
        parseLines(text).forEach(function (line, i) {
            if (line.trim() === "" || line.trim().charAt(0) === "#") return;
            var k = line.indexOf("=");
            if (k < 1) { errors.push("line " + (i + 1) + ": write NAME=value"); return; }
            out[line.slice(0, k).trim()] = line.slice(k + 1);
        });
        return { env: out, errors: errors };
    }
    function profileFromValues(schema, values) {
        var doc = {}, errors = {};
        Object.keys(schema["x-fields"]).forEach(function (name) {
            var f = schema["x-fields"][name]; if (!f.path) return;
            var v = values[name];
            if (f.kind === "lines") v = parseLines(v);
            else if (f.kind === "env") { var e = parseEnv(v); v = e.env; if (e.errors.length) errors[name] = e.errors[0]; }
            else if (f.kind === "text" || f.kind === "textarea") v = String(v == null ? "" : v);
            else if (f.kind === "shims") v = v && typeof v === "object" ? Object.assign({}, v) : {};
            if (f.omitEmpty && (v === "" || (Array.isArray(v) && !v.length) || (v && typeof v === "object" && !Array.isArray(v) && !Object.keys(v).length) || v === false || v === undefined)) return;
            setPath(doc, f.path, v);
        });
        return { profile: doc, errors: errors };
    }
    function valuesFromProfile(schema, profile) {
        var out = {};
        Object.keys(schema["x-fields"]).forEach(function (name) {
            var f = schema["x-fields"][name]; if (!f.path) return;
            var v = getPath(profile || {}, f.path), def = schema.properties && schema.properties[name] && schema.properties[name]["default"];
            if (f.kind === "lines") out[name] = Array.isArray(v) ? v.join("\n") : "";
            else if (f.kind === "env") out[name] = v && typeof v === "object" ? Object.keys(v).map(function (k) { return k + "=" + v[k]; }).join("\n") : "";
            else if (f.kind === "checkbox") out[name] = v === undefined ? !!def : !!v;
            else if (f.kind === "shims") out[name] = v && typeof v === "object" && !Array.isArray(v) ? Object.assign({}, v) : {};
            else out[name] = v === undefined ? (def === undefined ? "" : def) : v;
        });
        return out;
    }
    // map "$.session.tdisc: ..." / "$.command[0]: ..." to the editor field that owns it
    function fieldOfError(schema, err) {
        var m = /^\$\.([A-Za-z0-9_.]+?)(?:[\[{:]|$)/.exec(err), p = m ? m[1] : "", best = null;
        Object.keys(schema["x-fields"]).forEach(function (n) {
            var fp = schema["x-fields"][n].path;
            if (fp && (p === fp || p.indexOf(fp + ".") === 0) && (!best || fp.length > schema["x-fields"][best].path.length)) best = n;
        });
        return best;
    }

    // ---- render: build the DOM of a form from its schema ------------------------------------------------
    // x-sections: [{id, title, fields: [name, ...]}]; per field: label, widget (kind), placeholder, rows, hint (static help text),
    // wrap/noteId (element ids; the same ones sync() shows, hides and writes notes into). Options of a select come from the
    // resolved property's enum, with x-fields.<n>.optionLabels (or base.options.<v>.label) for the text.
    function el(doc, tag, attrs, text) {
        var e = doc.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) { if (attrs[k] !== undefined && attrs[k] !== null) e.setAttribute(k, attrs[k]); });
        if (text !== undefined) e.textContent = text;
        return e;
    }
    function render(schema, container, opts) {
        opts = opts || {};
        var doc = opts.doc || global.document;
        container.textContent = "";
        (schema["x-sections"] || [{ id: "all", title: "", fields: schema["x-order"] }]).forEach(function (sec) {
            var box = el(doc, "fieldset", { "class": "sf-section", id: "sf-sec-" + sec.id });
            if (sec.title) box.appendChild(el(doc, "legend", {}, sec.title));
            if (sec.intro) box.appendChild(el(doc, "p", { "class": "hint" }, sec.intro));
            sec.fields.forEach(function (name) {
                var f = schema["x-fields"][name], prop = (schema.properties || {})[name] || {}, label = f.label || prop.title || name;
                var wrap = el(doc, "div", { "class": "f", id: f.wrap || (f.id + "-wrap") }), input;
                if (f.kind === "shims") {
                    wrap.appendChild(el(doc, "label", { "for": f.id }, label));
                    input = el(doc, "div", { id: f.id, "class": "sf-shims", role: "group", "aria-label": label });
                    input.__toggles = {};
                    wrap.appendChild(input);
                } else if (f.kind === "checkbox") {
                    var l = el(doc, "label", {}); input = el(doc, "input", { type: "checkbox", id: f.id });
                    l.appendChild(input); l.appendChild(doc.createTextNode(" " + label)); wrap.appendChild(l);
                } else {
                    wrap.appendChild(el(doc, "label", { "for": f.id }, label));
                    if (f.kind === "select") {
                        input = el(doc, "select", { id: f.id });
                        (prop["enum"] || []).forEach(function (v) {
                            var bo = ((f.base || {}).options || {})[v] || {};
                            input.appendChild(el(doc, "option", { value: v }, (f.optionLabels || {})[v] || bo.label || (v === "" ? "(default)" : v)));
                        });
                    } else if (f.kind === "textarea" || f.kind === "lines" || f.kind === "env") {
                        input = el(doc, "textarea", { id: f.id, rows: String(f.rows || 3), spellcheck: "false", autocomplete: "off", "class": "sf-area" });
                    } else {
                        input = el(doc, "input", { id: f.id, type: "text", autocomplete: "off", spellcheck: "false", size: f.size ? String(f.size) : null });
                    }
                    if (f.placeholder) input.setAttribute("placeholder", f.placeholder);
                    if (prop.maxLength && input.tagName === "INPUT") input.setAttribute("maxlength", String(prop.maxLength));
                    wrap.appendChild(input);
                }
                if (f.hint) wrap.appendChild(el(doc, "span", { "class": "hint", id: f.id + "-help" }, f.hint));
                wrap.appendChild(el(doc, "span", { "class": "hint", id: f.noteId || (f.id + "-note"), role: "status", "aria-live": "polite" }));
                box.appendChild(wrap);
            });
            container.appendChild(box);
        });
        return container;
    }
    // write values (from valuesFromProfile) into the rendered fields
    function setValues(schema, doc, values) {
        Object.keys(schema["x-fields"]).forEach(function (name) {
            var f = schema["x-fields"][name], e = doc.getElementById(f.id);
            if (!e || !has(values, name) || f.kind === "group") return;
            if (f.kind === "checkbox") e.checked = !!values[name];
            else if (f.kind === "shims") e.__toggles = Object.assign({}, values[name] || {});
            else e.value = values[name];
        });
    }
    // fill a shims list (kind "shims") with the rows the broker's `shims` op returned: [{id, title, state, reason, user_toggle, enabled}].
    // A shim that allows a user toggle gets a switch (checked = enabled; a change is recorded as {id: bool} in the field's value);
    // one that does not is shown ticked and fixed. An unavailable or locked one says why. `texts` = {none, engine}; `opts.readonly`.
    function renderShimRows(doc, id, result, texts, opts) {
        var box = doc.getElementById(id); if (!box) return;
        opts = opts || {}; texts = texts || {};
        var toggles = box.__toggles = box.__toggles || {};
        box.textContent = "";
        var rows = result && result.shims || [];
        if (result && result.engine === false) { box.appendChild(el(doc, "p", { "class": "hint" }, texts.engine || "The shim engine is not available on this host.")); return; }
        if (!rows.length) { box.appendChild(el(doc, "p", { "class": "hint" }, texts.none || "No shim matches this application.")); return; }
        rows.forEach(function (r) {
            var line = el(doc, "div", { "class": "sf-shim", "data-shim": r.id }), l = el(doc, "label", {});
            var cb = el(doc, "input", { type: "checkbox", id: id + "-" + r.id, "data-shim-toggle": r.user_toggle ? "1" : "0" });
            var on = r.user_toggle ? (has(toggles, r.id) ? !!toggles[r.id] : !!r.enabled) : true;
            cb.checked = on;
            if (!r.user_toggle || opts.readonly) cb.disabled = true;
            cb.addEventListener("change", function () { toggles[r.id] = !!cb.checked; });
            l.appendChild(cb); l.appendChild(doc.createTextNode(" " + r.title + (r.user_toggle ? "" : " (always)"))); line.appendChild(l);
            if (r.state === "unavailable" || r.state === "locked") line.appendChild(el(doc, "span", { "class": "hint", "data-shim-why": r.id }, " \u2014 " + (r.state === "locked" ? "in use: " : "not available: ") + (r.reason || "")));
            box.appendChild(line);
        });
    }
    function showErrors(schema, doc, errors) {      // errors: {fieldName: message}; clears every other note's error state
        Object.keys(schema["x-fields"]).forEach(function (name) {
            var f = schema["x-fields"][name], n = doc.getElementById(f.noteId || (f.id + "-note")), e = doc.getElementById(f.id);
            if (!n || !e) return;
            if (has(errors, name)) { n.textContent = errors[name]; n.className = "hint err"; e.setAttribute("aria-invalid", "true"); }
            else if (n.className === "hint err") { n.textContent = ""; n.className = "hint"; e.removeAttribute("aria-invalid"); }
        });
    }

    function create(schema, opts) {
        opts = opts || {};
        var doc = opts.doc || global.document, facts = {}, touched = {}, prefs = {}, last = null;
        function state() { return readState(schema, doc); }
        function prefFor(st) {
            // the choice remembered per Session target; the first visit remembers what the form held
            var t = st[typeFieldOf(schema)];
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
            setValues: function (v) { setValues(schema, doc, v); },
            render: function (container) { return render(schema, container, { doc: doc }); },
            timersRequest: function () { return timersRequest(schema, state()); },
            // the default of a field for a session type (static; e.g. the Clipboard default per target)
            defaultFor: function (target, name) {      // (target = the x-types key, or undefined for a form without types)
                var spec = specFor(schema, name, target);
                return spec["default"];
            },
            // listen to the fields that drive others (and the text fields, to learn what the user touched)
            bind: function (onChange) {
                Object.keys(schema["x-fields"]).forEach(function (name) {
                    var f = schema["x-fields"][name], el = doc.getElementById(f.id);
                    if (!el) return;
                    if (f.kind === "text" || f.kind === "textarea") el.addEventListener("input", function (ev) { if (ev.isTrusted !== false) touched[name] = true; });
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

    // load several shipped schemas at once: {"session": url, ...} -> Promise of {id: doc}, keyed by each document's $id
    function loadAll(urls) {
        return Promise.all(urls.map(function (u) {
            return global.fetch(u, { credentials: "same-origin" }).then(function (r) { if (!r.ok) throw new Error(u + " " + r.status); return r.json(); });
        })).then(function (docs) { var reg = {}; docs.forEach(function (d) { reg[d["$id"]] = d; }); return reg; });
    }

    var api = { timersRequest: timersRequest, evaluate: evaluate, create: create, load: load, apply: apply, match: match, interp: interp,
                resolve: resolve, check: check, validateProfile: validateProfile, envDenied: envDenied, profileFromValues: profileFromValues,
                valuesFromProfile: valuesFromProfile, fieldOfError: fieldOfError, render: render, setValues: setValues, showErrors: showErrors,
                renderShimRows: renderShimRows, parseEnv: parseEnv, parseLines: parseLines, loadAll: loadAll };
    global.GuacSessionForm = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
