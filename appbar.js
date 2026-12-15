// SPDX-License-Identifier: BSD-3-Clause
//
// edy-rdp:schema apps-page
// appbar.js -- the bar of an APPLICATION pop-out (design 9.11, docs/APPS.md "The application bar").
// The bar is DATA: schema/apps-page.json "x-appbar" lists the groups and items (icon, text, badge, countdown, toggle, button, form,
// filepicker, logview), their rules (enabled / reason / visible from the facts), their confirmation texts and the disabled reasons.
// This file renders it (create), keeps the facts (setFacts), formats the countdown (countdownText), implements the app controls
// over the broker's app-* operations (createActions) and the chunked file transfer (createTransfer). selkies-ui.js supplies the
// session; the broker acts on the caller's OWN session by sid only. No DOM of the bar is built anywhere else.
(function (global) {
    "use strict";

    var CHUNK_UP = 32 * 1024;
    var ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789";

    function sf() { return global.GuacSessionForm || (typeof require === "function" ? require("./sessionform.js") : null); }
    function fill(tpl, vars) { return String(tpl == null ? "" : tpl).replace(/\{([A-Za-z0-9_.]+)\}/g, function (m, k) { return vars && vars[k] != null ? String(vars[k]) : ""; }); }
    function has(o, k) { return Object.prototype.hasOwnProperty.call(o, k); }

    // ---- pure helpers ---------------------------------------------------------------------------------------------
    function fmtTime(sec) {
        sec = Math.max(0, Math.floor(sec));
        var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
        return h ? h + ":" + ("0" + m).slice(-2) + ":" + ("0" + s).slice(-2) : m + ":" + ("0" + s).slice(-2);
    }
    // info: {keep, idle_left, input_left, life_left} (whole seconds or null, as the broker reports them); elapsed: seconds since it was read.
    // Precedence: Keep Running shows that (the lifetime limit, if any, is appended); else the no-input timer while connected, else the
    // disconnected timer; the maximum lifetime is appended when it is the nearer limit or the only one.
    function countdownText(info, texts, elapsed) {
        if (!info) return texts.unknown;
        var left = function (v) { return typeof v === "number" ? Math.max(0, v - (elapsed || 0)) : null; };
        var life = left(info.life_left), main = null, key = null;
        if (info.keep) { key = "keep"; }
        else if (typeof info.input_left === "number") { key = "input"; main = left(info.input_left); }
        else if (typeof info.idle_left === "number") { key = "idle"; main = left(info.idle_left); }
        if (key === "keep") return texts.keep + (life !== null ? fill(texts.lifeAlso, { time: fmtTime(life) }) : "");
        if (key === null) return life !== null ? fill(texts.life, { time: fmtTime(life) }) : "";
        var t = fill(texts[key], { time: fmtTime(main) });
        return t + (life !== null && life < main ? fill(texts.lifeAlso, { time: fmtTime(life) }) : "");
    }
    // One item against the facts: {visible, enabled, reason, label, title}. Rules patch it in order (the same rule language as the fields).
    function evalItem(item, facts, S) {
        var st = { visible: true, enabled: true, reason: "", label: item.label, title: item.title };
        if (item.show && !S.match(item.show, facts)) st.visible = false;
        (item.rules || []).forEach(function (r) {
            if (!S.match(r["if"], facts)) return;
            var t = r.then || {};
            if (has(t, "visible")) st.visible = !!t.visible;
            if (has(t, "enabled")) st.enabled = !!t.enabled;
            if (has(t, "reason")) st.reason = S.interp(t.reason, facts);
            if (has(t, "label")) st.label = t.label;
        });
        if (!st.enabled && st.reason) st.title = st.reason;
        return st;
    }

    // ---- rendering ------------------------------------------------------------------------------------------------
    function el(doc, tag, attrs, text) {
        var e = doc.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
        if (text != null) e.textContent = text;
        return e;
    }

    // opts: {schema (x-appbar), doc, host, actions: {name: fn(item, api)}, iconNode(icon) -> Node|null, transfer (createTransfer), readLog(n) -> Promise<lines>,
    //        now() -> ms, texts (x-appbar.texts)}.
    function create(opts) {
        var S = opts.S || sf(), doc = opts.doc || global.document, schema = opts.schema, now = opts.now || function () { return Date.now(); };
        var facts = {}, items = {}, panels = {}, countInfo = null, countAt = 0, openName = null, destroyed = false;
        var root = el(doc, "div", { id: schema.id || "app-bar", role: "region", "aria-label": schema.label || "Application controls", "class": "appbar" });
        var note = el(doc, "div", { id: "appbar-note", "class": "appbar-note", role: "status", "aria-live": "polite" });

        function itemFacts() { return facts; }
        function run(item, ev) {
            var st = evalItem(item, facts, S);
            if (!st.enabled || facts.busy) return;
            var fn = opts.actions && opts.actions[item.action];
            if (item.confirm && opts.confirm && !opts.confirm(fill(S.interp(item.confirm, facts)))) return;
            if (fn) fn(item, api, ev);
        }
        function button(item, cls) {
            var b = el(doc, "button", { type: "button", id: item.id, "class": ("sec " + (cls || "") + (item.danger ? " danger" : "")).trim() }, item.label);
            b.addEventListener("click", function (ev) { run(item, ev); });
            return b;
        }
        function openPanelOf(item) {
            var p = el(doc, "div", { id: item.id, "class": "appbar-panel", hidden: "" });
            p.setAttribute("data-panel", item.open);
            panels[item.open] = (panels[item.open] || []).concat([p]);
            return p;
        }
        function build(item) {
            var e;
            switch (item.kind) {
            case "icon": e = el(doc, "span", { id: item.id, "class": "appbar-icon", "aria-hidden": "true" }); break;
            case "text": e = el(doc, "span", { id: item.id, "class": "appbar-text" }); break;
            case "badge": e = el(doc, "span", { id: item.id, "class": "badge" }, item.text); break;
            case "countdown": e = el(doc, "span", { id: item.id, "class": "appbar-countdown muted", role: "timer" }); break;
            case "toggle": e = button(item, "appbar-toggle"); e.setAttribute("aria-pressed", "false"); break;
            case "button": e = button(item); break;
            case "form": e = buildForm(item); break;
            case "filepicker": e = buildPicker(item); break;
            case "logview": e = buildLog(item); break;
            case "windowlist": e = buildWindows(item); break;
            default: return null;
            }
            if (item.title && item.kind !== "form" && item.kind !== "filepicker" && item.kind !== "logview" && item.kind !== "windowlist") e.setAttribute("title", item.title);
            items[item.id] = { item: item, el: e };
            return e;
        }
        function buildForm(item) {
            var p = openPanelOf(item), inputs = {};
            item.fields.forEach(function (f) {
                var lab = el(doc, "label", { "class": "appbar-field" }, f.label + " "), inp = el(doc, "input", { type: "text", inputmode: "numeric", size: "6", placeholder: f.placeholder || "", id: item.id + "-" + f.key });
                lab.appendChild(inp); p.appendChild(lab); inputs[f.key] = inp;
            });
            var save = el(doc, "button", { type: "button", id: item.id + "-save" }, item.save), cancel = el(doc, "button", { type: "button", "class": "sec", id: item.id + "-cancel" }, item.cancel);
            var msg = el(doc, "span", { "class": "appbar-msg", role: "alert" });
            save.addEventListener("click", function () {
                var vals = {}; Object.keys(inputs).forEach(function (k) { vals[k] = String(inputs[k].value == null ? "" : inputs[k].value).trim(); });
                var fn = opts.actions && opts.actions[item.open + "-save"];
                if (fn) fn(vals, api, msg);
            });
            cancel.addEventListener("click", function () { api.closePanel(); });
            p.appendChild(save); p.appendChild(cancel); p.appendChild(msg);
            p._inputs = inputs; p._msg = msg;
            return p;
        }
        function buildLog(item) {
            var p = openPanelOf(item), pre = el(doc, "pre", { "class": "appbar-log", id: item.id + "-text", tabindex: "0" }), T = item.texts;
            var refresh = el(doc, "button", { type: "button", "class": "sec", id: item.id + "-refresh" }, T.refresh), close = el(doc, "button", { type: "button", "class": "sec", id: item.id + "-close" }, T.close);
            function load() {
                if (!opts.readLog) return Promise.resolve();
                return Promise.resolve(opts.readLog(item.lines || 200)).then(function (lines) {
                    pre.textContent = lines && lines.length ? lines.join("\n") : T.empty;
                }, function (e) { pre.textContent = fill(T.failed, { why: e && e.message ? e.message : e }); });
            }
            refresh.addEventListener("click", load); close.addEventListener("click", function () { api.closePanel(); });
            p.appendChild(pre); p.appendChild(refresh); p.appendChild(close);
            p._load = load;
            return p;
        }
        // The Windows submenu (design 9.10): the session's top-level windows, dialogs nested under their parent. A click focuses and raises the
        // window in the session; "Open in new window" opens a browser window for that one window (the click is the user gesture); "Close"
        // asks that window to close politely. opts.windows = {list() -> Promise<[{key,title,class,type,parent}]>, focus(key), close(key), popout(key)}.
        function buildWindows(item) {
            var p = openPanelOf(item), T = item.texts, ul = el(doc, "ul", { "class": "appbar-windows", id: item.id + "-list" }), msg = el(doc, "div", { "class": "appbar-msg", role: "status" });
            var close = el(doc, "button", { type: "button", "class": "sec", id: item.id + "-close" }, T.close), timer = null, menuOpen = false;
            var memo = opts.state || (opts.state = {}), btnItem = item.button ? items[item.button] : null;
            // item.expanded (schema): the list is shown whenever the menu opens; the Windows button then collapses / expands it. A collapse is
            // remembered for this page only (opts.state, never stored).
            var expanded = has(memo, "winExpanded") ? !!memo.winExpanded : !!item.expanded;
            p._sticky = !!item.expanded; p.hidden = !expanded;
            function active() { return menuOpen && !p.hidden && !destroyed; }
            function paint() {
                var b = btnItem && btnItem.el;
                if (!b || !item.expanded) return;
                b.textContent = expanded ? (T.hide || btnItem.item.label) : btnItem.item.label;
                b.setAttribute("aria-expanded", expanded ? "true" : "false");
            }
            p._expanded = function () { return expanded; };
            p._toggle = function () {
                expanded = !expanded; memo.winExpanded = expanded; p.hidden = !expanded; paint();
                if (!expanded) { if (timer) { global.clearTimeout(timer); timer = null; } } else if (active()) load();
            };
            p._menu = function (on) {
                menuOpen = on;
                if (!on) { if (timer) { global.clearTimeout(timer); timer = null; } } else if (active()) load();
            };
            p.appendChild(ul); p.appendChild(msg); p.appendChild(close);
            function say(t, err) { msg.textContent = t || ""; msg.className = "appbar-msg" + (err ? " err" : ""); }
            function label(w) { return (w.title || T.untitled) + (w["class"] ? " \u2014 " + w["class"] : ""); }
            function act(fn, key, okText) {
                return Promise.resolve().then(function () { return fn(key); }).then(function () { if (okText) say(okText); },
                    function (e) { say(fill(T.failed, { why: e && e.message ? e.message : e }), true); load(); });
            }
            function row(w, depth) {
                var li = el(doc, "li", { "class": "appbar-window" + (depth ? " nested" : ""), "data-key": w.key });
                var pick = el(doc, "button", { type: "button", "class": "sec appbar-win-pick", title: T.focusTitle }, label(w));
                pick.addEventListener("click", function () { act(opts.windows.focus, w.key, fill(T.focused, { title: w.title || T.untitled })); });
                var pop = el(doc, "button", { type: "button", "class": "sec appbar-win-pop", title: T.popoutTitle }, T.popout);
                pop.addEventListener("click", function () {                  // synchronous: the click is the gesture the browser needs for window.open
                    var w2 = opts.windows.popout ? opts.windows.popout(w.key) : null;
                    say(w2 ? fill(T.popped, { title: w.title || T.untitled }) : T.blocked, !w2);
                });
                var cl = el(doc, "button", { type: "button", "class": "sec appbar-win-close", title: T.closeTitle }, T.closeWindow);
                cl.addEventListener("click", function () { act(opts.windows.close, w.key, fill(T.closing, { title: w.title || T.untitled })); });
                li.appendChild(pick); li.appendChild(pop); li.appendChild(cl);
                return li;
            }
            function render(list) {
                ul.textContent = "";
                var byKey = {}, kids = {};
                list.forEach(function (w) { byKey[w.key] = w; });
                list.forEach(function (w) { if (w.parent && byKey[w.parent]) (kids[w.parent] = kids[w.parent] || []).push(w); });
                function add(w, depth, into) {
                    var li = row(w, depth); into.appendChild(li);
                    if (kids[w.key]) { var sub = el(doc, "ul", { "class": "appbar-windows nested" }); li.appendChild(sub); kids[w.key].forEach(function (c) { add(c, depth + 1, sub); }); }
                }
                list.filter(function (w) { return !(w.parent && byKey[w.parent]); }).forEach(function (w) { add(w, 0, ul); });
                if (!list.length) say(T.empty);
            }
            function load() {
                if (!opts.windows) { say(T.none, true); return Promise.resolve(); }
                return Promise.resolve(opts.windows.list()).then(function (list) {
                    say(""); render(list || []);
                    if (timer) { global.clearTimeout(timer); timer = null; }
                    if (active() && opts.setTimeout !== false) {                  // while the menu is open and the list shown it follows the session (a few seconds)
                        timer = global.setTimeout(function () { timer = null; if (active()) load(); }, T.refreshMs || 3000);
                        if (timer && typeof timer.unref === "function") timer.unref();
                    }
                }, function (e) { ul.textContent = ""; say(fill(T.failed, { why: e && e.message ? e.message : e }), true); });
            }
            close.addEventListener("click", function () { if (item.expanded) p._toggle(); else api.closePanel(); });
            p._load = load; p._list = ul;
            paint();
            return p;
        }
        function buildPicker(item) {
            var p = openPanelOf(item), T = item.texts, dir = "", list = el(doc, "ul", { "class": "appbar-files", id: item.id + "-list" }), msg = el(doc, "div", { "class": "appbar-msg", role: "status" });
            var head = el(doc, "div", { "class": "appbar-pathrow" }), path = el(doc, "code", { id: item.id + "-path" }, "/"), up = el(doc, "button", { type: "button", "class": "sec", id: item.id + "-up" }, T.up);
            var close = el(doc, "button", { type: "button", "class": "sec", id: item.id + "-close" }, T.close);
            head.appendChild(up); head.appendChild(path); head.appendChild(close);
            p.appendChild(head); p.appendChild(list); p.appendChild(msg);
            function say(t, err) { msg.textContent = t || ""; msg.className = "appbar-msg" + (err ? " err" : ""); }
            function load(d) {
                dir = d == null ? dir : d;
                path.textContent = "/" + dir; up.disabled = !dir; say(T.loading);
                return Promise.resolve(opts.transfer.ls(dir)).then(function (r) {
                    list.textContent = ""; say("");
                    if (!r.entries.length) say(T.empty);
                    r.entries.forEach(function (en) {
                        var li = el(doc, "li", {}), b = el(doc, "button", { type: "button", "class": "sec appbar-file" }, (en.type === "dir" ? "📁 " : "") + en.name + (en.type === "file" ? " (" + size(en.size) + ")" : ""));
                        b.setAttribute("data-name", en.name); b.setAttribute("data-type", en.type);
                        b.addEventListener("click", function () {
                            if (en.type === "dir") { load(dir ? dir + "/" + en.name : en.name); return; }
                            say(fill(T.progress, { name: en.name, percent: 0 }));
                            opts.transfer.download(en.name, dir, function (pc) { say(fill(T.progress, { name: en.name, percent: pc })); }).then(function (r2) {
                                if (opts.save) opts.save(en.name, r2.blob);
                                say(fill(T.downloaded, { name: en.name }));
                            }, function (e) { say(fill(T.failedFile, { name: en.name, why: e && e.message ? e.message : e }), true); });
                        });
                        li.appendChild(b); list.appendChild(li);
                    });
                }, function (e) { list.textContent = ""; say(fill(T.failed, { why: e && e.message ? e.message : e }), true); });
            }
            up.addEventListener("click", function () { var i = dir.lastIndexOf("/"); load(i < 0 ? "" : dir.slice(0, i)); });
            close.addEventListener("click", function () { api.closePanel(); });
            p._load = function () { return load(dir); }; p._dir = function () { return dir; }; p._say = say;
            return p;
        }
        function size(n) { return n >= 1048576 ? (n / 1048576).toFixed(1) + " MiB" : n >= 1024 ? Math.round(n / 1024) + " KiB" : n + " B"; }

        (schema.groups || []).forEach(function (g) {
            var ge = el(doc, "div", { "class": "appbar-group", role: "group", "aria-label": g.label, "data-group": g.id });
            (g.items || []).forEach(function (it) { var e = build(it); if (e) ge.appendChild(e); });
            if (g.note) ge.setAttribute("data-note", g.note);
            root.appendChild(ge);
        });
        root.appendChild(note);
        if (opts.host) opts.host.appendChild(root);

        function applyFacts() {
            Object.keys(items).forEach(function (id) {
                var it = items[id], item = it.item, e = it.el, st = evalItem(item, facts, S);
                if (item.kind === "form" || item.kind === "filepicker" || item.kind === "logview" || item.kind === "windowlist") return;
                e.hidden = !st.visible;
                if (item.kind === "text") e.textContent = fill(S.interp(item.text, facts));
                if (item.kind === "icon") {
                    var ic = facts["app.icon"];
                    if (it.icon !== ic) { it.icon = ic; e.textContent = ""; var n = opts.iconNode && ic ? opts.iconNode(ic) : null; if (n) e.appendChild(n); }
                }
                if (item.kind === "button" || item.kind === "toggle") {
                    e.disabled = !st.enabled; e.setAttribute("aria-disabled", st.enabled ? "false" : "true");
                    e.title = st.enabled ? (item.title || "") : (st.reason || item.title || "");
                    if (st.reason && !st.enabled) e.setAttribute("data-reason", st.reason); else e.removeAttribute("data-reason");
                    if (item.kind === "toggle") { var on = !!facts[item.checked]; e.setAttribute("aria-pressed", on ? "true" : "false"); e.classList.toggle("on", on); }
                }
            });
            tick();
        }
        function tick() {
            Object.keys(items).forEach(function (id) {
                if (items[id].item.kind !== "countdown") return;
                items[id].el.textContent = countdownText(countInfo, items[id].item.texts, countInfo ? (now() - countAt) / 1000 : 0);
            });
        }
        var api = {
            el: root, note: note, schema: schema,
            setFacts: function (f) { Object.keys(f).forEach(function (k) { facts[k] = f[k]; }); applyFacts(); },
            facts: function () { return facts; },
            setCountdown: function (info) { countInfo = info || null; countAt = now(); tick(); },
            tick: tick,
            item: function (id) { return items[id] ? items[id].el : null; },
            state: function (id) { return items[id] ? evalItem(items[id].item, facts, S) : null; },
            click: function (id) { var it = items[id]; if (it) run(it.item); },
            panel: function (name) { return panels[name] || []; },
            openPanel: function (name) {
                api.closePanel();
                (panels[name] || []).forEach(function (p) { if (p._sticky) { if (p.hidden) p._toggle(); else if (p._load) p._load(); return; } p.hidden = false; if (p._load) p._load(); });
                openName = name;
                return panels[name] ? panels[name][0] : null;
            },
            closePanel: function () { Object.keys(panels).forEach(function (k) { panels[k].forEach(function (p) { if (!p._sticky) p.hidden = true; }); }); openName = null; },
            // The pop-out's hamburger panel opened / closed (selkies-ui.js forwards it): the expanded Windows list is shown and polled only while it is open.
            setMenuOpen: function (on) { Object.keys(panels).forEach(function (k) { panels[k].forEach(function (p) { if (p._menu) p._menu(!!on); }); }); },
            openName: function () { return openName; },
            say: function (text, err) { note.textContent = text || ""; note.className = "appbar-note" + (err ? " err" : ""); },
            destroy: function () { destroyed = true; if (root.parentNode) root.parentNode.removeChild(root); }
        };
        return api;
    }

    // ---- the app controls -----------------------------------------------------------------------------------------
    // env: {op(name, extra) -> Promise<broker reply>, say(text, isErr), texts (x-appbar.texts), app {id, name}, account(), session() -> {keep, ...},
    //       setKeep(bool) / setTimers(obj) -> Promise<reply>, view {fullscreen(), capture(), setMuted(on), muted(), setFit(on), fit()},
    //       settings(), upload(), refresh(), whyText}
    function createActions(env) {
        var T = env.texts || {};
        function failed(what, r) {
            var why = (r && (r.message || r.reason || r.error)) || "no answer";
            env.say(fill(T.failed, { what: what, why: why }), true);
        }
        function call(what, opn, extra, ok) {
            return Promise.resolve(env.op(opn, extra || {})).then(function (r) {
                if (r && r.ok) { if (ok) ok(r); return r; }
                failed(what, r);
                return r;
            }, function (e) { failed(what, { message: e && e.message }); });
        }
        var name = function () { return env.app.name || env.app.id; };
        return {
            close: function (item, api) { return call("Close", "app-close", {}, function (r) { env.say(r.message || fill(T.closed, { name: name() })); }); },
            force: function () { return call("Force quit", "app-kill", {}, function () { env.say(fill(T.killed, { name: name() })); }); },
            restart: function () {
                env.say(fill(T.restarting, { name: name() }));
                // The session survives: this window stays connected (no reconnect, no end-of-session handling here).
                return call("Restart", "app-restart", {}, function () { env.say(fill(T.restarted, { name: name() })); });
            },
            newcopy: function () { /* disabled by the schema until phase A1.5b */ },
            windows: function (item, api) {
                var p = api.panel ? api.panel("windows")[0] : null;
                if (p && p._sticky && p._toggle) p._toggle();             // an expanded list: the button collapses / expands it
                else api.openPanel("windows");
            },
            keep: function () {
                var want = !(env.session() && env.session().keep);
                return Promise.resolve(env.setTimers({ keep: want })).then(function (r) {
                    if (r && r.ok) { env.say(want ? T.keepOn : T.keepOff); if (env.refresh) env.refresh(); } else failed("Keep Running", r);
                }, function (e) { failed("Keep Running", { message: e && e.message }); });
            },
            timers: function (item, api) {
                var o = (env.session() && env.session().overrides) || {}, p = api.panel("timers")[0];
                if (p) ["disconnected", "input", "lifetime"].forEach(function (k) { p._inputs[k].value = o[k] ? String(Math.round(o[k] / 60)) : ""; p._msg.textContent = ""; });
                api.openPanel("timers");
            },
            "timers-save": function (vals, api, msg) {
                var r = env.timersFromMinutes ? env.timersFromMinutes(vals) : { timers: vals };
                if (r.error) { msg.textContent = r.error; return; }
                delete r.timers.keep;                       // this form never changes Keep Running (its own toggle does)
                return Promise.resolve(env.setTimers(r.timers)).then(function (a) {
                    if (a && a.ok) { api.closePanel(); env.say(T.timersSaved); if (env.refresh) env.refresh(); } else msg.textContent = (a && (a.message || a.reason)) || "failed";
                }, function (e) { msg.textContent = (e && e.message) || "failed"; });
            },
            upload: function () { if (env.upload) env.upload(); },
            download: function (item, api) { api.openPanel("download"); },
            log: function (item, api) { api.openPanel("log"); },
            fullscreen: function () { env.view.fullscreen(); },
            capture: function () { env.view.capture(); },
            mute: function () { var on = !env.view.muted(); env.view.setMuted(on); env.say(on ? T.muted : T.unmuted); if (env.refresh) env.refresh(); },
            fit: function () { var on = !env.view.fit(); env.view.setFit(on); env.say(on ? T.fitOn : T.fitOff); if (env.refresh) env.refresh(); },
            settings: function () { env.settings(); }
        };
    }

    // ---- file transfer over the broker's app-ls / app-get / app-put -----------------------------------------------
    function b64(u8) {
        var s = "", i;
        for (i = 0; i < u8.length; i += 8192) s += String.fromCharCode.apply(null, u8.subarray(i, i + 8192));
        return (typeof btoa === "function" ? btoa : function (x) { return Buffer.from(x, "binary").toString("base64"); })(s);
    }
    function unb64(t) {
        if (typeof atob === "function") { var s = atob(t), u = new Uint8Array(s.length), i; for (i = 0; i < s.length; i++) u[i] = s.charCodeAt(i); return u; }
        return new Uint8Array(Buffer.from(t, "base64"));
    }
    function newId() {
        var a = new Uint8Array(12), s = "", i;
        if (global.crypto && global.crypto.getRandomValues) global.crypto.getRandomValues(a); else for (i = 0; i < a.length; i++) a[i] = Math.floor(Math.random() * 256);
        for (i = 0; i < a.length; i++) s += ID_ALPHABET.charAt(a[i] % ID_ALPHABET.length);
        return s;
    }
    function TransferError(code, message) { var e = new Error(message || code); e.code = code; return e; }
    // op(name, extra) -> Promise<reply>. Everything is by the session's sid (added by the caller's op).
    function createTransfer(op, opts) {
        opts = opts || {};
        function must(r, what) {
            if (r && r.ok) return r;
            throw TransferError((r && r.reason) || "failed", (r && r.message) || (r && r.reason) || what);
        }
        return {
            ls: function (dir) { return Promise.resolve(op("app-ls", { dir: dir || "" })).then(function (r) { return must(r, "list"); }); },
            // chunks go in order; "exists" is reported before any data moves (the first chunk), so the page can ask and call again with overwrite
            upload: function (file, o) {
                o = o || {};
                var id = newId(), total = file.size, off = 0;
                function next() {
                    var end = Math.min(off + CHUNK_UP, total), last = end >= total;
                    return Promise.resolve(file.slice(off, end).arrayBuffer()).then(function (buf) {
                        return op("app-put", { dir: o.dir || "", name: file.name, id: id, offset: off, data: b64(new Uint8Array(buf)), final: last, overwrite: !!o.overwrite });
                    }).then(function (r) {
                        must(r, "upload");
                        off = end;
                        if (o.onProgress) o.onProgress(total ? Math.floor(100 * off / total) : 100);
                        return last ? { size: total } : next();
                    });
                }
                return next().catch(function (e) {
                    return Promise.resolve(op("app-put", { dir: o.dir || "", name: file.name, id: id, offset: 0, abort: true })).then(function () { throw e; }, function () { throw e; });
                });
            },
            download: function (name, dir, onProgress) {
                var parts = [], got = 0;
                function next() {
                    return Promise.resolve(op("app-get", { dir: dir || "", name: name, offset: got, length: 256 * 1024 })).then(function (r) {
                        must(r, "download");
                        var u = unb64(r.data || "");
                        if (u.length) { parts.push(u); got += u.length; }
                        if (onProgress) onProgress(r.size ? Math.min(100, Math.floor(100 * got / r.size)) : 100);
                        if (r.eof || !u.length) return { blob: typeof Blob === "function" ? new Blob(parts) : parts, size: got };
                        return next();
                    });
                }
                return next();
            }
        };
    }

    var api = { create: create, createActions: createActions, createTransfer: createTransfer, countdownText: countdownText, fmtTime: fmtTime, evalItem: evalItem, fill: fill, TransferError: TransferError, CHUNK_UP: CHUNK_UP };
    global.GuacAppBar = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
