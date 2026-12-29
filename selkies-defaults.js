// SPDX-License-Identifier: BSD-3-Clause
//
// edy-rdp:schema selkies-defaults
// selkies-defaults.js -- the Selkies tab: per-user default Selkies settings (docs/SELKIES.md, "Saved defaults").
//
// Three parts, all driven by schema/selkies-defaults.json (which points at schema/session-types.json for the Session fields):
//   pure        validate/parse the file, the stored-key pairs for the sandboxed client ("seeds"), the precedence layer
//   store       ~/.config/edy-rdp/selkies-defaults.json through cockpit.file as the signed-in user (never superuser)
//   mount       the tab's form
// The file is UNTRUSTED on read: size capped, every key checked against the schema, anything else is dropped and reported.
// It only ever holds the settings named in the schema: no credential, host or token.
(function (global) {
    "use strict";

    function has(o, k) { return !!o && Object.prototype.hasOwnProperty.call(o, k); }
    function isObject(v) { return !!v && typeof v === "object" && !Array.isArray(v); }

    // ---- the fields, in tab order, with names, options and limits resolved -------------------------------------
    function fields(own, session) {
        var out = [];
        own["x-session"].forEach(function (x) {
            var p = session.properties[x.name], f = session["x-fields"][x.name] || {}, d = {
                group: "start", name: x.name, label: p.title, apply: x.apply, help: x.help || p.description || "",
                builtin: has(x, "builtin") ? x.builtin : p["default"] };
            if (p["enum"]) {
                d.type = "enum";
                d.options = p["enum"].map(function (v) {
                    var o = ((f.base || {}).options || {})[v] || {};
                    return [v, (f.optionLabels || {})[v] || o.label || v];
                });
            } else if (p["x-timer"] && p["x-timer"] !== "keep") {
                d.type = "int"; d.min = p["x-min"]; d.max = p["x-max"]; d.timer = p["x-timer"]; d.builtin = undefined;
            } else d.type = "bool";
            out.push(d);
        });
        own["x-stream"].forEach(function (s) {
            var d = Object.assign({ group: "stream", apply: "next" }, s);
            if (s.type === "resolution") {
                var labels = session["x-fields"][s.from].optionLabels;
                d.options = session.properties[s.from]["enum"].map(function (v) { return [v, labels[v] || v]; });
            }
            out.push(d);
        });
        return out;
    }
    function optionLabel(f, v) {
        var o = (f.options || []).filter(function (p) { return p[0] === v; })[0];
        return o ? o[1] : String(v);
    }
    // what the field does when nothing is saved, as words
    function builtinText(f, modeInfo) {
        if (f.timer) {
            var sec = modeInfo && modeInfo[{ disconnected: "idle_ttl", input: "input_ttl", lifetime: "life_ttl" }[f.timer]];
            return typeof sec !== "number" ? "the host's setting" : sec > 0 ? "the host's setting, " + Math.round(sec / 60) + " minutes" : "the host's setting, off";
        }
        if (f.builtinText) return f.builtinText;
        if (f.type === "bool") return f.builtin ? "on" : "off";
        if (f.options) return optionLabel(f, f.builtin);
        return String(f.builtin);
    }

    // value -> the value when it is acceptable for the field, else undefined
    function accept(f, v) {
        if (f.type === "bool") return typeof v === "boolean" ? v : undefined;
        if (f.type === "int") return typeof v === "number" && Math.floor(v) === v && v >= f.min && v <= f.max ? v : undefined;
        return typeof v === "string" && f.options.some(function (p) { return p[0] === v; }) ? v : undefined;
    }

    // ---- the file --------------------------------------------------------------------------------------------
    function empty() { return { session: {}, stream: {} }; }
    function groupKey(f) { return f.group === "start" ? "session" : "stream"; }
    // -> {values: {session, stream}, ignored: [key...], error: null | "not-object" | "version"}
    function validate(own, session, doc) {
        var res = { values: empty(), ignored: [], error: null };
        if (!isObject(doc)) { res.error = "not-object"; return res; }
        if (doc.version !== own["x-version"]) { res.error = "version"; return res; }
        var list = fields(own, session), seen = {};
        ["session", "stream"].forEach(function (g) {
            if (!has(doc, g)) return;
            if (!isObject(doc[g])) { res.ignored.push(g); return; }
            Object.keys(doc[g]).forEach(function (k) {
                var f = list.filter(function (x) { return x.name === k && groupKey(x) === g; })[0];
                var v = f ? accept(f, doc[g][k]) : undefined;
                if (v === undefined) res.ignored.push(g + "." + String(k).slice(0, 40)); else res.values[g][f.name] = v;
                seen[g] = true;
            });
        });
        Object.keys(doc).forEach(function (k) { if (k !== "version" && k !== "session" && k !== "stream") res.ignored.push(String(k).slice(0, 40)); });
        res.ignored = res.ignored.slice(0, 20);
        return res;
    }
    // text (null = no file) -> like validate(), plus error "too-large" | "not-json"
    function parse(own, session, text) {
        if (text === null || text === undefined) return { values: empty(), ignored: [], error: null };
        if (typeof text !== "string" || text.length > own["x-max-bytes"]) return { values: empty(), ignored: [], error: "too-large" };
        var doc;
        try { doc = JSON.parse(text); } catch (e) { return { values: empty(), ignored: [], error: "not-json" }; }
        return validate(own, session, doc);
    }
    function serialize(own, values) {
        return JSON.stringify({ version: own["x-version"], session: values.session, stream: values.stream }, null, 2) + "\n";
    }

    // ---- the client's stored settings ------------------------------------------------------------------------
    // stream values -> [[storage name, text]] : exactly what the Selkies client reads from its storage (checked again by the shell)
    function seeds(own, stream) {
        var out = [];
        own["x-stream"].forEach(function (f) {
            if (!has(stream, f.name)) return;
            var v = stream[f.name];
            if (f.type === "resolution") {
                var m = /^([0-9]+)x([0-9]+)$/.exec(v);
                out.push([f.storage, m ? "true" : "false"]);
                if (m) { out.push([f.also[0], m[1]]); out.push([f.also[1], m[2]]); }
                return;
            }
            out.push([f.storage, String(f.type === "bool" && f.invert ? !v : v)]);
            if (f.explicit) out.push([f.storage + "_explicit_choice", "true"]);     // the client ignores these without the mark
        });
        return out;
    }
    // the open desktop's stored pairs -> stream values (anything unknown or out of range is left out)
    function fromSeeds(own, session, pairs) {
        var got = {}, out = {};
        (Array.isArray(pairs) ? pairs : []).forEach(function (p) { if (Array.isArray(p) && typeof p[0] === "string" && typeof p[1] === "string") got[p[0]] = p[1]; });
        fields(own, session).forEach(function (f) {
            if (f.group !== "stream" || !has(got, f.storage)) return;
            if (f.explicit && got[f.storage + "_explicit_choice"] !== "true") return;     // the client stored it by itself, the user did not choose it
            var t = got[f.storage], v;
            if (f.type === "bool") v = t === "true" ? !f.invert : t === "false" ? !!f.invert : undefined;
            else if (f.type === "int") v = /^[0-9]{1,7}$/.test(t) ? parseInt(t, 10) : undefined;
            else if (f.type === "resolution") v = t === "true" ? got[f.also[0]] + "x" + got[f.also[1]] : t === "false" ? "window" : undefined;
            else v = t;
            if (v !== undefined && accept(f, v) !== undefined) out[f.name] = v;
        });
        return out;
    }

    // ---- precedence on the Session form ----------------------------------------------------------------------
    // URL hash value > a choice made during this page visit > saved default > last-used (localStorage) > built-in.
    // The last two are what the fields already hold; this layer only puts a SAVED default over them, remembers what was there,
    // and takes it back when the form no longer describes a Selkies desktop. io = {get(key), set(key, value), can(key, value)}.
    function createLayer(io) {
        var url = {}, user = {}, before = {};
        return {
            fromUrl: function (key, value) { url[key] = value; },
            choose: function (key) { user[key] = true; delete before[key]; delete url[key]; },
            explicit: function (key) { return has(url, key) || has(user, key); },        // only these go back into the hash
            forget: function (key) { delete before[key]; },              // the field was just given its own value again
            lastUsed: function (key, live) { return has(before, key) && !has(url, key) ? before[key] : live; },
            apply: function (saved, on, keys) {
                keys.forEach(function (key) {
                    if (on && has(saved, key) && !user[key]) {
                        var want = has(url, key) ? url[key] : saved[key];
                        if (!io.can(key, want)) return;
                        if (!has(before, key)) before[key] = io.get(key);
                        io.set(key, want);
                    } else if (has(before, key)) {
                        io.set(key, before[key]); delete before[key];
                    }
                });
            }
        };
    }

    // ---- the store -------------------------------------------------------------------------------------------
    // cockpit.file as the signed-in user. The tag cockpit returns detects a second browser saving in between.
    function createStore(cockpit, own, session) {
        var path = null;
        function where() {
            return path ? Promise.resolve(path) : new Promise(function (ok, no) {
                cockpit.user().then(function (u) {
                    if (!u || typeof u.home !== "string" || u.home.charAt(0) !== "/") return no(new Error("no home folder"));
                    path = u.home + "/" + own["x-path"]; ok(path);
                }, no);
            });
        }
        function handle(p) { return cockpit.file(p, { max_read_size: own["x-max-bytes"] }); }
        function read(p) {
            return new Promise(function (ok, no) {
                var f = handle(p);
                f.read().then(function (content, tag) { f.close(); ok({ content: content, tag: tag }); }, function (e) { f.close(); no(e); });
            });
        }
        function run(argv) { return new Promise(function (ok, no) { cockpit.spawn(argv, { err: "message" }).then(ok, no); }); }
        // -> {values, ignored, error, tag}. Never rejects: a file that cannot be read is "no defaults" plus the reason.
        function load() {
            return where().then(read).then(function (r) {
                return Object.assign(parse(own, session, r.content), { tag: r.tag });
            }).catch(function (e) {
                return { values: empty(), ignored: [], error: e && e.problem === "too-large" ? "too-large" : "unreadable", tag: undefined };
            });
        }
        // tag: what load() returned (undefined = overwrite whatever is there). Rejects with {problem: "change-conflict"} on a clash.
        function save(values, tag) {
            var text = serialize(own, values);
            return where().then(function (p) {
                var dir = p.slice(0, p.lastIndexOf("/"));
                return run(["mkdir", "-p", "--", dir]).then(function () { return run(["chmod", "700", "--", dir]); }).then(function () {
                    return new Promise(function (ok, no) {
                        var f = handle(p);
                        (tag === undefined ? f.replace(text) : f.replace(text, tag)).then(function () { f.close(); ok(); }, function (e) { f.close(); no(e); });
                    });
                }).then(function () { return run(["chmod", "600", "--", p]); }).then(function () { return read(p); }).then(function (r) {
                    if (r.content !== text) { var e = new Error("changed"); e.problem = "change-conflict"; throw e; }
                    return r.tag;
                });
            });
        }
        return { load: load, save: save };
    }

    // ---- the tab ---------------------------------------------------------------------------------------------
    var PROBLEMS = {
        "too-large": "The saved file is larger than allowed and was ignored.",
        "not-json": "The saved file is not valid JSON and was ignored.",
        "not-object": "The saved file has the wrong shape and was ignored.",
        "version": "The saved file was written by a different version of this plugin and was ignored.",
        "unreadable": "The saved file could not be read and was ignored."
    };
    function note(res) {
        if (res.error) return PROBLEMS[res.error] + " Saving replaces it.";
        return res.ignored.length ? "Ignored (not valid): " + res.ignored.join(", ") + ". Saving removes these." : "";
    }

    // o = {root, own, session, store, state (the result of store.load()), confirm(text), modeInfo(), copy() -> Promise of pairs or null,
    //      onSaved(values)}
    function mount(o) {
        var doc = o.root.ownerDocument, own = o.own, list = fields(own, o.session), controls = {}, saved = o.state.values, tag = o.state.tag;
        var bad = !!o.state.error;
        function el(name, attrs, text) {
            var e = doc.createElement(name);
            Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
            if (text !== undefined) e.textContent = text;
            return e;
        }
        o.root.textContent = "";
        var form = el("form", { "class": "sd-form", novalidate: "", "aria-label": "Selkies defaults" });
        var problem = el("div", { "class": "status err", id: "sd-problem", role: "alert" });
        form.appendChild(el("p", { "class": "hint" }, "Your defaults for Selkies desktops, stored on this host for your account, so they follow you to any browser. A field left at Not set uses the built-in default. A value in a link, or one you change in the Session window, wins over what is saved here."));
        form.appendChild(problem);
        Object.keys(own["x-groups"]).forEach(function (g) {
            var set = el("fieldset", { "class": "sd-group" }), grid = el("div", { "class": "sd-grid" });
            set.appendChild(el("legend", {}, own["x-groups"][g].title));
            set.appendChild(el("p", { "class": "sd-intro" }, own["x-groups"][g].intro));
            list.filter(function (f) { return f.group === g; }).forEach(function (f) {
                var id = "sd-" + f.name, box = el("div", { "class": "f sd-field" }), c;
                var title = f.label + (g === "start" ? (f.apply === "start" ? " \u2013 new desktop" : " \u2013 next connection") : "");
                box.appendChild(el("label", { "for": id }, title));
                if (f.type === "int") c = el("input", { id: id, type: "number", min: String(f.min), max: String(f.max), step: "1", inputmode: "numeric", placeholder: "Not set" });
                else {
                    c = el("select", { id: id });
                    c.appendChild(el("option", { value: "" }, "Not set: " + builtinText(f)));
                    (f.type === "bool" ? [["true", "On"], ["false", "Off"]] : f.options).forEach(function (p) { c.appendChild(el("option", { value: p[0] }, p[1])); });
                }
                c.setAttribute("aria-describedby", id + "-help");
                box.appendChild(c);
                var help = el("span", { "class": "sd-help", id: id + "-help" });
                box.appendChild(help);
                grid.appendChild(box);
                controls[f.name] = { f: f, el: c, help: help };
            });
            set.appendChild(grid);
            form.appendChild(set);
        });
        var bar = el("div", { "class": "sd-actions" });
        var save = el("button", { type: "submit", id: "sd-save" }, "Save");
        var discard = el("button", { type: "button", id: "sd-discard", "class": "sec" }, "Discard changes");
        var reset = el("button", { type: "button", id: "sd-reset", "class": "sec" }, "Reset to built-in defaults");
        var copy = el("button", { type: "button", id: "sd-copy", "class": "sec", title: "Fill Picture and stream from the desktop open in this page, to check and then Save" }, "Copy from the open desktop");
        var status = el("span", { id: "sd-status", "class": "sd-state", role: "status", "aria-live": "polite" });
        [save, discard, reset, copy, status].forEach(function (b) { bar.appendChild(b); });
        form.appendChild(bar);
        o.root.appendChild(form);

        function helpText() {
            var info = o.modeInfo ? o.modeInfo() : null;
            Object.keys(controls).forEach(function (n) {
                var c = controls[n], range = c.f.type === "int" ? " (" + c.f.min + " to " + c.f.max + ")" : "";
                c.help.textContent = "Built-in: " + builtinText(c.f, info) + range + ". " + c.f.help;
            });
        }
        function show(values) {
            Object.keys(controls).forEach(function (n) {
                var c = controls[n], v = values[groupKey(c.f)][n];
                c.el.value = v === undefined ? "" : String(v);
                c.el.removeAttribute("aria-invalid");
            });
        }
        // -> {values, invalid: [labels]}
        function collect() {
            var values = empty(), invalid = [];
            Object.keys(controls).forEach(function (n) {
                var c = controls[n], f = c.f, t = c.el.value, wrong = c.el.validity && c.el.validity.badInput, v;
                if (t !== "") {
                    v = accept(f, f.type === "bool" ? t === "true" : f.type === "int" ? Number(t) : t);
                    if (v === undefined) wrong = true; else values[groupKey(f)][n] = v;
                }
                if (wrong) { invalid.push(f.label); c.el.setAttribute("aria-invalid", "true"); } else c.el.removeAttribute("aria-invalid");
            });
            return { values: values, invalid: invalid };
        }
        function canon(values) {
            var keys = [];
            ["session", "stream"].forEach(function (g) { Object.keys(values[g]).sort().forEach(function (k) { keys.push(g + "." + k + "=" + values[g][k]); }); });
            return keys.join("\n");
        }
        function dirty() { var c = collect(); return c.invalid.length > 0 || canon(c.values) !== canon(saved); }
        function say(text, kind) { status.textContent = text; status.className = "sd-state" + (kind ? " " + kind : ""); }
        function refresh(message, kind) {
            var d = dirty();
            discard.disabled = !d; save.disabled = !d && !bad && !o.state.ignored.length;
            if (message !== undefined) say(message, kind);
            else say(d ? "Unsaved changes." : canon(saved) ? "Saved." : "Nothing saved: built-in defaults are used.", d ? "warn" : "");
        }
        function showProblem() { problem.textContent = note(o.state); problem.hidden = !problem.textContent; }
        function reload() {
            return o.store.load().then(function (r) {
                o.state = r; saved = r.values; tag = r.tag; bad = !!r.error;
                show(saved); showProblem(); refresh(); o.onSaved(saved);
            });
        }
        function write(values, expected, done) {
            save.disabled = true; say("Saving\u2026");
            return o.store.save(values, expected).then(function (t) {
                tag = t; saved = values; bad = false; o.state = { values: values, ignored: [], error: null, tag: t };
                show(saved); showProblem(); refresh(done); o.onSaved(saved);
            }, function (e) {
                if (e && e.problem === "change-conflict") {
                    if (o.confirm("These defaults were saved from somewhere else since this page read them.\n\nOK: overwrite them with what you see here.\nCancel: keep the other save and reload it (your changes here are dropped)."))
                        return write(values, undefined, done);
                    return reload().then(function () { say("Reloaded the saved defaults; your changes were dropped.", "warn"); });
                }
                refresh("Could not save: " + ((e && (e.message || e.problem)) || "unknown error"), "err");
                save.disabled = false;
            });
        }
        form.addEventListener("submit", function (ev) {
            ev.preventDefault();
            var c = collect();
            if (c.invalid.length) { refresh("Not saved. Out of range: " + c.invalid.join(", ") + ".", "err"); return; }
            write(c.values, tag, "Saved.");
        });
        form.addEventListener("input", function () { refresh(); });
        form.addEventListener("change", function () { refresh(); });
        discard.addEventListener("click", function () { show(saved); refresh(); });
        reset.addEventListener("click", function () {
            if (!o.confirm("Reset to built-in defaults? Every saved Selkies default is removed.")) return;
            write(empty(), tag, "Reset: built-in defaults are used.");
        });
        copy.addEventListener("click", function () {
            var p = o.copy ? o.copy() : null;
            if (!p) { say("No desktop is open in this page. Connect one on the Connect tab first.", "err"); return; }
            p.then(function (pairs) {
                var got = fromSeeds(own, o.session, pairs), n = Object.keys(got).length;
                if (!n) { say("The open desktop has no changed stream settings to copy.", "warn"); return; }
                Object.keys(got).forEach(function (k) { controls[k].el.value = String(got[k]); });
                refresh("Copied " + n + " settings from the open desktop. Check them, then Save.", "warn");
            }, function () { say("The open desktop did not answer.", "err"); });
        });
        show(saved); showProblem(); helpText(); refresh();
        return {
            dirty: dirty,
            discard: function () { show(saved); refresh(); },
            // the tab was opened: pick up another browser's save (never over unsaved edits) and the host's timer values
            shown: function () { helpText(); if (!dirty()) reload(); }
        };
    }

    var api = { fields: fields, builtinText: builtinText, accept: accept, empty: empty, validate: validate, parse: parse, serialize: serialize,
                seeds: seeds, fromSeeds: fromSeeds, createLayer: createLayer, createStore: createStore, mount: mount, note: note };
    if (typeof module !== "undefined" && module.exports) module.exports = api;
    global.GuacSelkiesDefaults = api;
})(typeof window !== "undefined" ? window : globalThis);
