// SPDX-License-Identifier: BSD-3-Clause
//
// edy-rdp:schema apps-page
// edy-rdp:schema app-profile
// apps-ui.js -- the Applications tab: a catalog of applications you can stream on their own (no desktop around them),
// an editor generated from schema/apps-page.json, and "Add from installed apps". The page and its fields are DATA
// (schema/apps-page.json + schema/app-profile.json + schema/session-types.json, interpreted by sessionform.js); this file is
// the glue: it reads and writes YOUR profiles as you (cockpit.file under ~/.config/edy-rdp/apps), reads the administrator's
// catalog (/etc/edy-rdp/apps.d, read-only here), reads desktop entries as you, and asks selkies-ui.js to start or re-attach
// a one-application Selkies session. The root broker never reads your home: the page sends the full profile and the broker
// validates it again (docs/APPS.md).
// The pure helpers (desktop-entry parsing, Exec field codes, ids) are exported for tests/js/apps_ui.test.js.
(function (global) {
    "use strict";
    var ID_RE = /^[a-z0-9][a-z0-9-]{0,47}$/;
    var ICON_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$/;
    var FIELD_CODE_RE = /%[A-Za-z%]/g;

    // ---- pure helpers -----------------------------------------------------------------------------------
    function slug(name) {
        var s = String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 48).replace(/-+$/, "");
        return s || "app";
    }
    function uniqueId(base, taken) {
        var id = slug(base), n = 2, t = taken || {};
        while (t[id]) { var suffix = "-" + n++; id = slug(base).slice(0, 48 - suffix.length).replace(/-+$/, "") + suffix; }
        return id;
    }
    function unescapeValue(v) {
        return String(v).replace(/\\(.)/g, function (m, c) { return c === "s" ? " " : c === "n" ? "\n" : c === "t" ? "\t" : c === "r" ? "\r" : c === "\\" ? "\\" : m; });
    }
    // The [Desktop Entry] group of a .desktop file: the fields the page needs, or null for an entry that is not an application the
    // user could start from a menu (Type other than Application, NoDisplay, Hidden, Terminal=true, no Exec).
    function parseDesktopEntry(text) {
        var inGroup = false, kv = {};
        String(text || "").replace(/\r/g, "").split("\n").forEach(function (line) {
            if (!line || line.charAt(0) === "#") return;
            var g = /^\[(.*)\]\s*$/.exec(line);
            if (g) { inGroup = g[1] === "Desktop Entry"; return; }
            if (!inGroup) return;
            var i = line.indexOf("=");
            if (i < 1) return;
            var k = line.slice(0, i).trim();
            if (/^[A-Za-z0-9-]+$/.test(k) && !Object.prototype.hasOwnProperty.call(kv, k)) kv[k] = line.slice(i + 1).replace(/^\s+/, "");
        });
        if (kv.Type !== "Application" || kv.NoDisplay === "true" || kv.Hidden === "true" || kv.Terminal === "true" || !kv.Exec || !kv.Name) return null;
        return { name: unescapeValue(kv.Name).replace(/[\u0000-\u001f\u007f]/g, " ").trim().slice(0, 64), exec: unescapeValue(kv.Exec),
                 icon: kv.Icon ? unescapeValue(kv.Icon).trim() : "", path: kv.Path ? unescapeValue(kv.Path).trim() : "" };
    }
    // The Exec line as an argument list: split by the Desktop Entry quoting rules (double quotes, backslash escapes inside them),
    // then every argument that carries a field code (%f %F %u %U %i %c %k ...) is dropped whole, and %% becomes %. No shell is
    // ever involved: the list is what the profile stores and what the launcher runs. null = unbalanced quotes.
    function splitExec(exec) {
        var args = [], cur = "", has = false, q = false, s = String(exec);
        for (var i = 0; i < s.length; i++) {
            var c = s.charAt(i);
            if (q) {
                if (c === "\\" && i + 1 < s.length && '"`$\\'.indexOf(s.charAt(i + 1)) >= 0) cur += s.charAt(++i);
                else if (c === '"') q = false;
                else cur += c;
            } else if (c === '"') { q = true; has = true; }
            else if (c === " " || c === "\t") { if (has || cur !== "") { args.push(cur); cur = ""; has = false; } }
            else cur += c;
        }
        if (q) return null;
        if (has || cur !== "") args.push(cur);
        var out = [];
        args.forEach(function (a) {
            var bad = false, v = a.replace(FIELD_CODE_RE, function (m) { if (m === "%%") return "\u0001"; bad = true; return ""; });
            if (!bad) out.push(v.replace(/\u0001/g, "%"));
        });
        return out;
    }
    function isSnap(argv, entryPath) {
        var a0 = String((argv && argv[0]) || "").split("/").pop();
        return String(entryPath || "").indexOf("/var/lib/snapd/") === 0 || a0 === "snap" || (argv || []).some(function (a) { return String(a).indexOf("/snap/") === 0; });
    }
    // A profile from a parsed desktop entry. `taken` = {id: true} of the ids in use. Returns {profile, snap} or {error}.
    function profileFromEntry(entry, taken, entryPath) {
        var argv = splitExec(entry.exec);
        if (!argv || !argv.length) return { error: "The Exec line could not be read." };
        var prof = { id: uniqueId(entry.name, taken), name: entry.name || argv[0], command: argv, runs_in: "login" };
        var ic = entry.icon;
        if (ic && (ICON_NAME_RE.test(ic) || /^\/usr\/share\/(?!.*\.\.)[A-Za-z0-9._+\/@-]{1,240}$/.test(ic))) prof.icon = ic;
        if (entry.path && /^\/[^\u0000]*$/.test(entry.path)) prof.cwd = entry.path;
        return { profile: prof, snap: isSnap(argv, entryPath) };
    }
    // Where a theme icon name could be read from as a plain file (the page can read these as the user; no icon-theme library).
    function iconCandidates(icon) {
        if (!icon) return [];
        if (icon.charAt(0) === "/") return /\.(png|svg)$/.test(icon) ? [icon] : [];
        if (!ICON_NAME_RE.test(icon)) return [];
        var out = [];
        ["48x48", "64x64", "128x128", "256x256", "32x32"].forEach(function (s) { out.push("/usr/share/icons/hicolor/" + s + "/apps/" + icon + ".png"); });
        out.push("/usr/share/icons/hicolor/scalable/apps/" + icon + ".svg", "/usr/share/pixmaps/" + icon + ".png", "/usr/share/pixmaps/" + icon + ".svg");
        return out;
    }
    // output of the directory scanner: "\x1e<path>\n<content>" blocks
    function parseBlocks(out) {
        return String(out || "").split("\u001e").slice(1).map(function (b) {
            var i = b.indexOf("\n");
            return { path: i < 0 ? b : b.slice(0, i), text: i < 0 ? "" : b.slice(i + 1) };
        });
    }
    var SCAN = 'ext=$1; shift; for d in "$@"; do case "$d" in "~/"*) d="$HOME/${d#??}";; esac; '
        + 'for f in "$d"/*."$ext"; do [ -f "$f" ] && [ -r "$f" ] || continue; printf \'\\036%s\\n\' "$f"; head -c 32768 "$f"; printf \'\\n\'; done; done; exit 0';

    // ---- the page --------------------------------------------------------------------------------------
    var env = null, registry = null, pageSchema = null, profSchema = null, T = null;
    var items = [], bad = [], running = {}, installed = null, form = null, editor = null, home = "", ready = false, pollTimer = null;
    var iconCache = {};

    function $(id) { return global.document.getElementById(id); }
    function el(tag, attrs, text) {
        var e = global.document.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) { if (attrs[k] !== null && attrs[k] !== undefined) e.setAttribute(k, attrs[k]); });
        if (text !== undefined) e.textContent = text;
        return e;
    }
    function fill(tpl, vars) { return String(tpl).replace(/\{(\w+)\}/g, function (m, k) { return vars[k] == null ? "" : String(vars[k]); }); }
    function status(text, kind) { var s = $("apps-status"); if (s) { s.textContent = text || ""; s.className = "status" + (kind ? " " + kind : ""); } }
    function sel() { return global.GuacSelkiesUI; }
    function userDir() { return pageSchema["x-storage"].user.replace(/^~/, home); }
    function adminDir() { return pageSchema["x-storage"].admin; }

    function scan(ext, dirs) {
        return global.cockpit.spawn(["sh", "-c", SCAN, "sh", ext].concat(dirs), { err: "message" }).then(parseBlocks);
    }
    function validate(doc) { return global.GuacSessionForm.validateProfile(profSchema, registry, doc); }

    function loadProfiles() {
        return Promise.all([
            scan("json", [pageSchema["x-storage"].user]).catch(function (e) { status(fill(T["x-texts"].loadFailed, { why: e && e.message ? e.message : e }), "err"); return []; }),
            scan("json", [adminDir()]).catch(function (e) { status(fill(T["x-texts"].adminFailed, { why: e && e.message ? e.message : e }), "err"); return []; })
        ]).then(function (both) {
            items = []; bad = [];
            [["user", both[0]], ["admin", both[1]]].forEach(function (g) {
                g[1].forEach(function (b) {
                    var file = b.path.split("/").pop(), doc, errs;
                    try { doc = JSON.parse(b.text); } catch (e) { bad.push(file); return; }
                    errs = validate(doc);
                    if (errs.length || file !== doc.id + ".json") { bad.push(file); return; }
                    items.push({ source: g[0], profile: doc, path: b.path });
                });
            });
            items.sort(function (a, b) { return a.profile.name.toLowerCase() < b.profile.name.toLowerCase() ? -1 : 1; });
        });
    }
    function refreshRunning() {
        var s = sel();
        if (!s || !s.reprobe) return Promise.resolve();
        return s.reprobe().then(function () {
            running = {};
            (s.runningApps() || []).forEach(function (a) { running[a.app] = a; });
        }, function () { running = {}; });
    }

    // ---- catalog --------------------------------------------------------------------------------------
    function loadIcon(img, icon) {
        if (!icon) return;
        if (iconCache[icon] !== undefined) { if (iconCache[icon]) { img.src = iconCache[icon]; img.hidden = false; } return; }
        var cands = iconCandidates(icon), i = 0;
        function next() {
            if (i >= cands.length) { iconCache[icon] = ""; return; }
            var p = cands[i++], svg = /\.svg$/.test(p);
            global.cockpit.file(p, { binary: true, max_read_size: 262144 }).read().then(function (data) {
                if (!data || !data.length) { next(); return; }
                var s = ""; for (var k = 0; k < data.length; k++) s += String.fromCharCode(data[k]);
                iconCache[icon] = "data:" + (svg ? "image/svg+xml" : "image/png") + ";base64," + global.btoa(s);
                img.src = iconCache[icon]; img.hidden = false;
            }, next);
        }
        next();
    }
    // a small icon element for an application: its letter at once, the theme icon in place of it when it can be read
    function iconNode(name, icon) {
        var box = el("span", { "class": "app-iconbox" }), ico = el("span", { "class": "app-icon", "aria-hidden": "true" }, String(name || "?").charAt(0).toUpperCase());
        var img = el("img", { "class": "app-img", alt: "", width: "20", height: "20" }); img.hidden = true;
        img.addEventListener("load", function () { ico.hidden = true; });
        box.appendChild(img); box.appendChild(ico);
        if (global.cockpit) loadIcon(img, icon);
        return box;
    }
    function renderCatalog() {
        var root = $("apps-grid");
        if (!root) return;
        root.textContent = "";
        var C = pageSchema["x-catalog"], A = C.card.actions;
        if (!items.length) root.appendChild(el("p", { "class": "muted" }, C.empty));
        items.forEach(function (it) {
            var p = it.profile, run = running[p.id], card = el("div", { "class": "app-card", "data-app": p.id, "data-source": it.source });
            var head = el("div", { "class": "app-head" }), ico = el("span", { "class": "app-icon", "aria-hidden": "true" }, (p.name || "?").charAt(0).toUpperCase());
            var img = el("img", { "class": "app-img", alt: "", width: "32", height: "32" }); img.hidden = true;
            head.appendChild(img); head.appendChild(ico);
            var title = el("strong", {}, p.name); head.appendChild(title);
            card.appendChild(head);
            var meta = el("div", { "class": "app-meta" });
            meta.appendChild(el("span", { "class": "badge" }, C.card.runsInLabels[p.runs_in] || p.runs_in));
            if (it.source === "admin") meta.appendChild(el("span", { "class": "badge app-admin" }, C.card.badges.admin));
            if (run) meta.appendChild(el("span", { "class": "badge app-running" }, C.card.badges.running));
            if (isSnap(p.command, "")) meta.appendChild(el("span", { "class": "badge app-snap", title: T["x-installed"].snapNote }, C.card.badges.snap));
            card.appendChild(meta);
            card.appendChild(el("div", { "class": "hint app-cmd" }, p.command.join(" ")));
            var row = el("div", { "class": "row app-actions" });
            A.forEach(function (a) {
                if (a.sources && a.sources.indexOf(it.source) < 0) return;
                var b = el("button", { type: "button", "class": a.primary ? "" : "sec" + (a.danger ? " danger" : ""), "data-action": a.id }, a.id === "launch" && run ? a.runningLabel : a.label);
                if (a.id === "launch" && p.runs_in === "container") { b.disabled = true; b.title = "Containers arrive in phase A2"; }
                b.addEventListener("click", function () { act(a, it); });
                row.appendChild(b);
            });
            card.appendChild(row);
            root.appendChild(card);
            loadIcon(img, p.icon); img.addEventListener("load", function () { ico.hidden = true; });
        });
        if (bad.length) root.appendChild(el("p", { "class": "hint" }, "Ignored (not a valid profile): " + bad.join(", ")));
    }
    function act(a, it) {
        if (a.id === "launch") return launch(it);
        if (a.id === "edit") return openEditor(it);
        if (a.id === "duplicate") return openEditor(it, true);
        if (a.id === "delete") {
            if (!global.confirm(fill(a.confirm, { name: it.profile.name }))) return;
            global.cockpit.file(it.path).replace(null).then(function () {
                status(fill(T["x-texts"].deleted, { name: it.profile.name }));
                return reload();
            }, function (e) { status(fill(T["x-texts"].loadFailed, { why: e && e.message }), "err"); });
        }
    }
    // the cards first (they need only the files); which of them are running is added when the broker answers
    function reload() {
        var done = loadProfiles().then(renderCatalog);
        done.then(refreshRunning).then(renderCatalog);
        return done;
    }

    // ---- launch ---------------------------------------------------------------------------------------
    function itemById(id) { for (var i = 0; i < items.length; i++) if (items[i].profile.id === id) return items[i]; return null; }
    // where an application opens: its profile's session.open_in; a profile without the field (or one we do not know) = a pop-out window
    function openInFor(id) { var it = itemById(id); return sel() && sel().appOpenIn ? sel().appOpenIn(it && it.profile) : "popout"; }
    // Launch / "Running - Connect": ONE entry. A pop-out is opened here, synchronously, inside the click (before anything is awaited).
    function launch(it) {
        var p = it.profile, s = sel();
        if (!s || !s.usable()) { status(T["x-texts"].needSelkies, "err"); return Promise.resolve(); }
        var run = running[p.id], mode = (run && run.mode) || p.runs_in, openIn = s.appOpenIn(p);
        var req = run ? { resume: p.id, mode: mode, sid: run.public } : it.source === "admin" ? { catalog: p.id, mode: p.runs_in } : { app: p, mode: p.runs_in };
        var info = { id: p.id, name: p.name, mode: run ? mode : p.runs_in, session: p.session || {}, sid: run ? run.public : undefined };
        status(fill(T["x-texts"][run ? "connecting" : "launching"], { name: p.name }));
        if (openIn === "popout") {
            return s.openApp(req, info, "popout").then(function (r) { if (r && r.popout) return refreshRunning().catch(function () {}); }, function () { /* reported */ });
        }
        if (env.showConnect) env.showConnect();
        if (!run && env.applySession) env.applySession(p.session || {});
        return s.connectApp(req, info).then(function () { return run ? undefined : refreshRunning(); }, function () { /* connectApp reported it */ });
    }

    // ---- editor ---------------------------------------------------------------------------------------
    function hostFacts(extra) {
        var s = sel(), f = s && s.hostFacts ? s.hostFacts() : {};
        return Object.assign({ "companion.mapped": false, "wm.openbox": false, "wm.matchbox": false, "selkies.usable": false, "command.snap": false,
                               editing: false, readonly: false }, f, extra || {});
    }
    function syncEditor() {
        if (!form) return;
        var cmd = $("ap-command") ? global.GuacSessionForm.parseLines($("ap-command").value) : [];
        var m;
        form.setFacts(hostFacts({ "command.snap": isSnap(cmd, ""), editing: editor.editing, readonly: editor.readonly }));
        m = form.sync();
        Object.keys(m.fields).forEach(function (n) {           // the notes (the form engine writes them only where a field names a note id)
            var f = pageSchema["x-fields"][n], ne = $(f.noteId || (f.id + "-note"));
            if (ne && ne.className !== "hint err") ne.textContent = m.fields[n].note || "";
        });
    }
    function dialog() {
        var d = $("apps-editor");
        if (d) return d;
        d = el("dialog", { id: "apps-editor" });
        d.addEventListener("click", function (e) { if (e.target === d) d.close(); });
        global.document.body.appendChild(d);
        return d;
    }
    function openEditor(it, duplicate) {
        var d = dialog(), E = pageSchema["x-editor"], prof = it ? JSON.parse(JSON.stringify(it.profile)) : { runs_in: "login", command: [""], name: "", id: "" };
        var readonly = !!(it && it.source === "admin" && !duplicate), editing = !!(it && !duplicate && it.source === "user");
        if (duplicate) { prof.id = uniqueId(prof.id + "-copy", itemsById()); prof.name = (prof.name + " copy").slice(0, 64); }
        editor = { editing: editing, readonly: readonly, idTouched: editing || !!duplicate, original: it };
        d.textContent = "";
        var head = el("div", { "class": "row" }), title = el("strong", {}, readonly ? E.viewTitle : editing ? E.editTitle : E.newTitle);
        title.style.flex = "1";
        var x = el("button", { type: "button", "class": "sec", title: "Close" }, "\u2715"); x.addEventListener("click", function () { d.close(); });
        head.appendChild(title); head.appendChild(x); d.appendChild(head);
        if (readonly) d.appendChild(el("p", { "class": "hint" }, E.adminNote));
        var box = el("div", { id: "apps-form" }); d.appendChild(box);
        form = global.GuacSessionForm.create(pageSchema, { doc: global.document });
        form.render(box);
        global.GuacSessionForm.setValues(pageSchema, global.document, global.GuacSessionForm.valuesFromProfile(pageSchema, prof));
        form.bind(syncEditor);
        $("ap-command").addEventListener("input", syncEditor);
        var shimTimer = null;
        function shimsSoon() { global.clearTimeout(shimTimer); shimTimer = global.setTimeout(refreshShims, 400); }
        $("ap-command").addEventListener("input", shimsSoon); $("ap-runs-in").addEventListener("change", shimsSoon);
        refreshShims();
        $("ap-name").addEventListener("input", function () { if (!editor.idTouched) { $("ap-id").value = uniqueId($("ap-name").value, itemsById()); } });
        $("ap-id").addEventListener("input", function (ev) { if (ev.isTrusted !== false) editor.idTouched = true; });
        var msg = el("p", { id: "apps-editor-status", "class": "hint", role: "status" }); d.appendChild(msg);
        var btns = el("div", { "class": "row" });
        if (!readonly) {
            var save = el("button", { type: "button", id: "apps-save" }, E.save), sl = el("button", { type: "button", id: "apps-save-launch", "class": "sec" }, E.saveAndLaunch);
            save.addEventListener("click", function () { saveEditor(false); });
            sl.addEventListener("click", function () { saveEditor(true); });
            btns.appendChild(save); btns.appendChild(sl);
        }
        var cancel = el("button", { type: "button", "class": "sec" }, E.cancel); cancel.addEventListener("click", function () { d.close(); });
        btns.appendChild(cancel); d.appendChild(btns);
        syncEditor();
        if (d.showModal && !d.open) d.showModal();
    }
    // the shims list of the editor: ask the broker which shims match the profile as edited (the last valid one when the form is mid-edit)
    function refreshShims() {
        var s = sel(), T = pageSchema["x-texts"], f = pageSchema["x-fields"].shims, box = $(f.id);
        if (!box || !editor) return;
        var r = global.GuacSessionForm.profileFromValues(pageSchema, form.values()), prof = r.profile;
        if (prof.session && !Object.keys(prof.session).length) delete prof.session;
        if (!s || !s.shimsFor || validate(prof).length) { box.textContent = ""; box.appendChild(el("p", { "class": "hint" }, T.shimsNone)); return; }
        s.shimsFor(prof).then(function (res) {
            if (!$(f.id) || $(f.id) !== box) return;                                 // the editor was closed or reopened meanwhile
            if (res && res.ok) global.GuacSessionForm.renderShimRows(global.document, f.id, res, { none: T.shimsNone, engine: T.shimsEngine }, { readonly: editor.readonly });
            else { box.textContent = ""; box.appendChild(el("p", { "class": "hint err" }, fill(T.shimsFailed, { why: res && (res.reason || res.error) || "refused" }))); }
        }, function (e) { if ($(f.id) === box) { box.textContent = ""; box.appendChild(el("p", { "class": "hint err" }, fill(T.shimsFailed, { why: e && e.message ? e.message : e }))); } });
    }
    function itemsById() { var t = {}; items.forEach(function (i) { t[i.profile.id] = true; }); return t; }

    // the edited profile from the form, checked with the same schema the broker uses; {profile} or {errors: {field: text}}
    function profileFromForm() {
        var r = global.GuacSessionForm.profileFromValues(pageSchema, form.values()), errs = r.errors;
        var prof = r.profile;
        if (prof.session && !Object.keys(prof.session).length) delete prof.session;
        global.GuacSessionForm.validateProfile(profSchema, registry, prof).forEach(function (e) {
            var n = global.GuacSessionForm.fieldOfError(pageSchema, e) || "name";
            if (!errs[n]) errs[n] = pageSchema["x-fields"][n].errorText || e.replace(/^\$[^:]*:\s*/, "");
        });
        if (!editor.editing) {
            var taken = itemsById();
            if (taken[prof.id] && !errs.id) errs.id = "An application with this Id already exists.";
        }
        return Object.keys(errs).length ? { errors: errs } : { profile: prof };
    }
    function saveEditor(andLaunch) {
        var r = profileFromForm(), msg = $("apps-editor-status");
        global.GuacSessionForm.showErrors(pageSchema, global.document, r.errors || {});
        if (r.errors) { msg.textContent = T["x-texts"].invalid; msg.className = "hint err"; return Promise.resolve(); }
        var p = r.profile, path = userDir() + "/" + p.id + ".json";
        return global.cockpit.spawn(["mkdir", "-p", "-m", "700", userDir()], { err: "message" })
            .then(function () { return global.cockpit.file(path, { syntax: JSON }).replace(p); })
            .then(function () {
                $("apps-editor").close();
                status(fill(T["x-texts"].saved, { name: p.name }));
                return reload().then(function () {
                    var it = items.filter(function (i) { return i.profile.id === p.id && i.source === "user"; })[0];
                    if (andLaunch && it) return launch(it);
                });
            }, function (e) { msg.textContent = fill(T["x-texts"].loadFailed, { why: e && e.message ? e.message : e }); msg.className = "hint err"; });
    }

    // ---- Add from installed apps -----------------------------------------------------------------------
    function listInstalled() {
        var X = pageSchema["x-installed"];
        return scan("desktop", X.dirs).then(function (blocks) {
            var seen = {}, out = [];
            blocks.forEach(function (b) {
                var e = parseDesktopEntry(b.text);
                if (!e) return;
                var key = e.name + "\u0000" + e.exec;
                if (seen[key]) return;
                seen[key] = true;
                out.push({ entry: e, path: b.path, snap: isSnap(splitExec(e.exec) || [], b.path) });
            });
            out.sort(function (a, b) { return a.entry.name.toLowerCase() < b.entry.name.toLowerCase() ? -1 : 1; });
            return out;
        });
    }
    function openInstalled() {
        var d = dialog(), X = pageSchema["x-installed"];
        editor = { editing: false, readonly: false };
        d.textContent = "";
        var head = el("div", { "class": "row" }), title = el("strong", {}, X.title); title.style.flex = "1";
        var x = el("button", { type: "button", "class": "sec", title: "Close" }, "\u2715"); x.addEventListener("click", function () { d.close(); });
        head.appendChild(title); head.appendChild(x); d.appendChild(head);
        d.appendChild(el("p", { "class": "hint" }, X.intro));
        var filter = el("input", { type: "text", id: "apps-filter", placeholder: X.filter, "aria-label": X.filter, autocomplete: "off" });
        d.appendChild(filter);
        var list = el("div", { id: "apps-installed", "class": "apps-installed" }, "\u2026"); d.appendChild(list);
        if (d.showModal && !d.open) d.showModal();
        listInstalled().then(function (rows) {
            installed = rows;
            function draw() {
                var q = filter.value.toLowerCase();
                list.textContent = "";
                var shown = rows.filter(function (r) { return !q || r.entry.name.toLowerCase().indexOf(q) >= 0; });
                if (!shown.length) list.appendChild(el("p", { "class": "muted" }, X.none));
                shown.forEach(function (r) {
                    var row = el("div", { "class": "row app-installed-row" }), nm = el("span", {}, r.entry.name); nm.style.flex = "1";
                    row.appendChild(nm);
                    if (r.snap) row.appendChild(el("span", { "class": "badge app-snap" }, X.snapNote));
                    var b = el("button", { type: "button", "class": "sec" }, X.pick);
                    b.addEventListener("click", function () {
                        var res = profileFromEntry(r.entry, itemsById(), r.path);
                        if (res.error) { status(res.error, "err"); return; }
                        d.close();
                        openEditor({ source: "new", profile: res.profile }, true);
                        $("ap-id").value = res.profile.id; $("ap-name").value = res.profile.name;
                        editor.editing = false; editor.idTouched = false; syncEditor();
                    });
                    row.appendChild(b); list.appendChild(row);
                });
            }
            filter.addEventListener("input", draw); draw();
        }, function (e) { list.textContent = fill(T["x-texts"].loadFailed, { why: e && e.message ? e.message : e }); });
    }

    // ---- wiring ---------------------------------------------------------------------------------------
    function buildShell() {
        var root = $("apps-root"), C = pageSchema["x-catalog"];
        root.textContent = "";
        var bar = el("div", { "class": "bar" });
        C.toolbar.forEach(function (b) { bar.appendChild(el("button", { type: "button", id: b.id, "class": b.id === "apps-new" ? "" : "sec" }, b.label)); });
        root.appendChild(bar);
        root.appendChild(el("div", { id: "apps-grid", "class": "apps-grid" }));
        $("apps-new").addEventListener("click", function () { openEditor(null); });
        $("apps-add").addEventListener("click", openInstalled);
        $("apps-refresh").addEventListener("click", function () { reload(); });
    }
    function show() {
        if (!ready) return Promise.resolve();
        status("");
        var go = reload();
        if (!pollTimer) pollTimer = global.setInterval(function () {
            var pan = $("panel-apps");
            if (pan && !pan.hidden) refreshRunning().then(renderCatalog); else { global.clearInterval(pollTimer); pollTimer = null; }
        }, 10000);
        return go;
    }
    var initP = null;
    // The request that STARTS an application again from its saved profile (a pop-out whose session ended: "Launch again").
    // null when the profile is not in the user's list or the administrator catalog any more.
    function launchRequest(id) {
        return (initP || Promise.resolve()).then(function () { return pageSchema ? loadProfiles() : null; }).then(function () {
            var it = itemById(id);
            if (!it) return null;
            var p = it.profile;
            return { req: it.source === "admin" ? { catalog: p.id, mode: p.runs_in } : { app: p, mode: p.runs_in },
                     info: { id: p.id, name: p.name, mode: p.runs_in }, session: p.session || {} };
        }, function () { return null; });
    }
    // "Edit app settings" of an application window: open the editor for that application, here (the opener page forwards the request).
    function editApp(id) {
        return (initP || Promise.resolve()).then(function () { return pageSchema ? loadProfiles() : null; }).then(function () {
            var it = itemById(id);
            if (it) openEditor(it);
            return !!it;
        }, function () { return false; });
    }
    function init(e) {
        env = e;
        if (!global.cockpit || !$("apps-root")) return Promise.resolve();
        return initP = Promise.all([global.cockpit.user(), global.GuacSessionForm.loadAll(["schema/apps-page.json", "schema/app-profile.json", "schema/session-types.json"])]).then(function (r) {
            home = r[0].home || "";
            registry = r[1];
            profSchema = registry["edy-rdp:schema:app-profile"];
            T = registry["edy-rdp:schema:apps-page"];
            pageSchema = global.GuacSessionForm.resolve(T, registry);
            buildShell();
            ready = true;
            var pan = $("panel-apps");
            if (pan && !pan.hidden) show();                 // the page opened on this tab (#tab=apps): selectTab ran before the schemas arrived
        }, function (err) { status("The Applications page definition could not be loaded: " + (err && err.message ? err.message : err), "err"); });
    }

    var api = { init: init, editApp: editApp, show: show, launch: launch, launchRequest: launchRequest, openInFor: openInFor, renderCatalog: renderCatalog, openEditor: openEditor, saveEditor: saveEditor,
                listInstalled: listInstalled, loadProfiles: loadProfiles, parseDesktopEntry: parseDesktopEntry, splitExec: splitExec, profileFromEntry: profileFromEntry,
                isSnap: isSnap, iconNode: iconNode, slug: slug, uniqueId: uniqueId, iconCandidates: iconCandidates, parseBlocks: parseBlocks, SCAN: SCAN };
    // test seam (tests/js/apps_ui.test.js): the module's private state without a Cockpit page
    api._seed = function (o) { if (o.T) T = o.T; if (o.items) items = o.items; if (o.running) running = o.running; if (o.env) env = o.env; };
    global.GuacAppsUI = api;
    if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
