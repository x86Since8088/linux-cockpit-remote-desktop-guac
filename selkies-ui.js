// SPDX-License-Identifier: BSD-3-Clause
//
// edy-rdp:schema session-types
// edy-rdp:schema apps-page
// selkies-ui.js -- the "Streaming: Guacamole (default) / Selkies" choice in the Session modal and the
// Selkies session toolbar. DOM glue only; credentials live in selkies-client.js. guac-rdp.js calls
// the hooks (init / refresh / wants / connect / disconnect / active / renderDeps).
(function (global) {
    "use strict";
    var lib = global.GuacSelkiesLib;
    var ctl = null, env = null, probeInfo = null, isActive = false, intentional = false;
    var frame = null, tickTimer = null, reconnectTimer = null, tries = 0, lastPhase = "idle";
    var MAX_TRIES = 6;
    var companionInfo = null;    // the broker's companion-status answer (name, group, mapped, ...)
    var settingUp = false;
    var watcher = null;          // idle cleanup watcher (selkies-client.js createIdleWatcher)
    var timersTouched = false;   // the user edited a timer field: only then does Connect send the timers (else the running desktop keeps its own)
    var curMode = "login";
    var curApp = null;           // {id, name, mode}: this page streams ONE application (Applications tab), not the desktop
    var probed = Promise.resolve();   // settles (never rejects) when the first Selkies probe answered or failed
    var popoutUsed = false;      // a pop-out opened for an application re-attaches to it once (env.popoutApp)
    var streamSeed = [];         // the saved stream defaults as they were when this page connected: a reconnect gets the same ones, a later Save does not reach it
    // the encoder this window's frames fell back to (selkies/0031): page memory only. A cached older selkies-client.js has none.
    var fallbacks = lib && lib.createFallbackMemory ? lib.createFallbackMemory() : null, fallbackText = null;
    var settingsWait = {}, settingsSeq = 0;
    var reconnectLeft = null;    // seconds the desktop had left when we pressed Connect (for the status line)
    var superseded = false;      // another window/tab of this user took the desktop; we do NOT re-attach on our own
    // User-visible wording: the desktop says "Selkies desktop"; a single-application session (curApp) says the application's name.
    function wording(app) {
        var n = app ? app.name : "Selkies desktop";
        return {
            connected: n + " connected.",
            takeBack: "Taking this " + n + " back\u2026",
            superseded: "This " + n + " was opened in another window or tab",
            disconnected: "Disconnected. Your " + n + " keeps running; it is stopped after the idle limit, or press End session.",
            ended: app ? n + " ended." : "Selkies session ended.",
            gone: app ? n + " was closed." : "Your Selkies desktop was logged off.",
            goneHint: app ? " Start it again from the Applications tab." : " Press Connect to start it again.",
            click: app ? "Click the window to capture the mouse" : "Click the desktop to capture the mouse",
            fsDisconnect: "Close the stream; your " + n + " keeps running for the idle limit",
            fsEnd: "Stop your " + n + " and everything running in it",
            frameTitle: n
        };
    }
    function W() { return wording(curApp); }
    function supersededText() { return W().superseded; }
    var REASONS = {
        "not-installed": "Selkies is not installed on this host.",
        "client-version-mismatch": "The installed Selkies and the web client shipped with this plugin differ in version.",
        "unpinned-version": "The installed Selkies is not the release this plugin is built for.",
        "start-failed": "Your Selkies session could not be started.",
        "not-ready": "Your Selkies session did not come up in time.",
        "denied": "The session was refused (it ended or expired). Connect again.",
        "upstream": "The Selkies session did not answer.",
        "no-companion": "The separate account is not set up yet. Use Set up separate account in the Session window.",
        "too-many-apps": "You already run the most applications this host allows. Close one first.",
        "containers-unsupported": "Containers are not available yet.",
        "bad-profile": "The application's settings were refused by the host.",
        "unknown-catalog-app": "That application is not in the administrator catalog.",
        "mode-mismatch": "The application cannot run there.",
        "not-running": "That application is no longer running.",
        "throttled": "Please wait a few seconds and try again."
    };
    function $(id) { return env.$(id); }
    function why(code) { return REASONS[code] || ("Selkies is unavailable (" + code + ")."); }

    function usable() { return !!(probeInfo && probeInfo.installed && probeInfo.usable); }

    // The Streaming field and its note are declared in schema/session-types.json and applied by sessionform.js
    // (edy-rdp:schema session-types). This file only supplies the runtime FACTS the schema overlays on its static
    // rules: whether Selkies is installed/usable on this host now, why not, the companion's name and state.
    function facts() {
        var inst = !!(probeInfo && probeInfo.installed), us = usable();
        var sentence = inst && !us ? why(probeInfo.reason) : "";
        var wr = probeInfo && probeInfo.webrtc ? probeInfo.webrtc : null;       // WebRTC availability for THIS page and login (the broker decides; docs/SELKIES.md)
        return { "selkies.installed": inst, "selkies.usable": us, "selkies.why": sentence, "selkies.whyShort": sentence.replace(/\.$/, ""),
                 "webrtc.available": !!(wr && wr.available), "webrtc.why": wr && !wr.available ? String(wr.text || "not available").replace(/\.$/, "") : "",
                 active: isActive, "companion.name": companionName(), "companion.mapped": companionMapped() };
    }
    // re-apply the Session form with the current facts, then the part of the companion UI the schema cannot express (its text)
    function refresh(target) {
        if (!env || !env.form) return;
        env.form.setFacts(facts());
        env.form.sync();
        refreshCompanion(target);
        idleNote();
    }

    // ---- "Use companion account" (a separate account <you>-selkies; the broker maps your uid to it) -------------------
    function companionName() { return companionInfo && companionInfo.name ? companionInfo.name : "<you>-selkies"; }
    function companionMapped() { return !!(companionInfo && companionInfo.mapped); }
    // the toggle is ON and applies to this target + engine: the desktop will run as the companion
    function companionWanted(target) {
        var cb = env && $("opt-companion");
        return !!cb && cb.checked && !!env.form.fieldState("companion", { target: target }).applies;
    }
    function explainText() {
        var n = companionName(), g = companionInfo && companionInfo.group ? companionInfo.group : "your group";
        return "This creates an account named " + n + ", a member of your group " + g + " (so it can read your home folder, "
            + "and write only where files are group-writable), plus the render and video groups for the GPU. It never joins sudo or "
            + "any admin group. It gets a random password that nobody sees: you reach it with your own Cockpit login. "
            + "It also creates a shared folder ~/Remote-Shared, and in the account's home a link to it and a link " 
            + (companionInfo && companionInfo.home_link_name ? companionInfo.home_link_name : "<you>-home") + " to your home folder. "
            + "Removing the account later is a manual administrator step.";
    }
    function refreshCompanion() {
        var m = env && env.form && env.form.last();
        if (m && m.fields.companionsetup.visible) {
            $("companionexplain").textContent = explainText();
            $("companion-setup").disabled = settingUp;
        }
    }
    function loadCompanion() {
        if (!ctl) return Promise.resolve();
        return ctl.companionStatus().then(function (r) {
            companionInfo = r && r.ok ? r : null;
            if (companionInfo && companionInfo.name) companionInfo.home_link_name = companionInfo.name.replace(/-selkies$/, "") + "-home";
            if (env) refresh($("target").value);
        }, function () { companionInfo = null; });
    }
    var SETUP_ERRORS = {
        "name-collision": "An account with that name already exists and was not created by this plugin, so it was not touched.",
        "bad-name": "Your login name cannot be turned into a valid account name.",
        "main-group-unsuitable": "Your main group is a shared or administrative group; a separate account cannot be tied to it.",
        "unsafe-groups": "The existing account is in an administrative group; it was not used.",
        "useradd-failed": "The account could not be created.", "chpasswd-failed": "The account could not be set up (its password).",
        "mapping-failed": "The account could not be registered.", "denied": "The request was refused.",
        "throttled": "Please wait a few seconds and try again."
    };
    function setupCompanion() {
        if (settingUp || !ctl) return;
        settingUp = true;
        var pr = $("companionprogress"); $("companion-setup").disabled = true;
        pr.textContent = "Creating the separate account\u2026 (a few seconds)";
        ctl.companionEnable().then(function (r) {
            settingUp = false;
            if (r && r.ok) {
                companionInfo = r; companionInfo.home_link_name = String(r.name || "").replace(/-selkies$/, "") + "-home";
                var skipped = Object.keys(r.steps || {}).filter(function (k) { return /^skipped/.test(String(r.steps[k])); });
                pr.textContent = "Done: " + r.name + " is ready." + (skipped.length ? " Not done: " + skipped.join(", ") + "." : "") + " Press Connect.";
                env.setStatus("The separate account " + r.name + " is ready. Press Connect.");
            } else {
                var code = (r && (r.reason || r.error)) || "failed";
                pr.textContent = "Could not set up the account: " + (SETUP_ERRORS[code] || code);
                env.setStatus(pr.textContent, "err");
            }
            refresh($("target").value);
        }, function (e) {
            settingUp = false;
            pr.textContent = "Could not set up the account: " + (e && e.message ? e.message : "broker unreachable");
            env.setStatus(pr.textContent, "err");
            refresh($("target").value);
        });
    }
    // ---- idle cleanup: the timer note in the Session window, the warning toast, the Active Sessions countdown ------
    // Texts and the per-mode labels are declared in schema/session-types.json ("x-idle"); the values come from the probe.
    function idleSchema() { var sc = env && env.form && env.form.schema; return sc && sc["x-idle"] ? sc["x-idle"] : null; }
    function idleNote() {
        var T = idleSchema(), el = T && $(T.noteId);
        if (!el) return;
        var mode = companionWanted($("target").value) ? "companion" : "login";
        var info = probeInfo && probeInfo.modes && probeInfo.modes[mode];
        el.textContent = info && info.idle_ttl && watcher
            ? T.note.replace("{duration}", watcher.idleDuration(info.idle_ttl)) : "";
    }
    function startIdleWatcher() {
        var T = idleSchema();
        if (watcher || !T || !ctl || !env.idleToast || !lib.createIdleWatcher) return;
        watcher = lib.createIdleWatcher({
            text: T, toast: env.idleToast,
            onPoll: function (sum) {
                var b = $("selkies-keep");
                if (b) { b.textContent = T.keepBadge; b.hidden = !(isActive && sum.keep && sum.keep[curApp ? "app:" + curApp.id + ":" + curApp.mode : curMode]); }
            },
            probe: function () { return ctl.probe().then(function (r) { if (r && r.ok) { probeInfo = r; idleNote(); if (r.modes && r.sessions && r.sessions[isActive ? curMode : (companionWanted($("target").value) ? "companion" : "login")]) fillTimersFrom(r.modes[isActive ? curMode : (companionWanted($("target").value) ? "companion" : "login")]); } return r; }); },
            reconnectApp: function (a) {
                if (isActive) return;
                openApp({ resume: a.app, mode: a.mode, sid: a.public }, { id: a.app, name: a.name || a.app, mode: a.mode, sid: a.public }, env.appOpenIn ? env.appOpenIn(a.app) : "popout")
                    .catch(function () { /* reported */ });
            },
            reconnect: function (mode) {
                // the same action as Connect for that mode: pick Isolated + Selkies with the companion toggle at that mode, press Connect
                if (isActive) return;
                var tg = $("target"), st = $("streaming"), cb = $("opt-companion"), go = $("go");
                if (tg.value !== "isolated") { tg.value = "isolated"; tg.dispatchEvent(new global.Event("change")); }
                if (st.value !== "selkies") { st.value = "selkies"; st.dispatchEvent(new global.Event("change")); }
                if (cb) { cb.checked = mode === "companion"; cb.dispatchEvent(new global.Event("change")); }
                if (go && !go.disabled) go.click();
            }
        });
        if (usable()) watcher.start();
    }
    // Active Sessions tab: this user's Selkies desktops (administrators: all) with their effective timers and countdowns
    function listRows() {
        var T = idleSchema();
        if (!ctl || !T || !usable() || !watcher) return Promise.resolve([]);
        return ctl.list().then(function (r) {
            if (!r || !r.ok) return [];
            return (r.sessions || []).map(function (x) {
                var min = watcher.minutes, F = watcher.fill, off = T.off;
                var state = x.streams > 0 ? T.stateConnected
                    : x.keep ? T.stateKeep : F(T.stateDisconnected, { countdown: F(T.countdown, { minutes: min(x.idle_left || 0) }) });
                if (x.streams > 0 && typeof x.input_left === "number") state += F(T.inputCountdown, { minutes: min(x.input_left) });
                if (typeof x.life_left === "number") state += F(T.lifeCountdown, { minutes: min(x.life_left) });
                var d = function (sec) { return sec ? min(sec) + " min" : off; };
                return { mode: x.mode, public: x.public, uid: x.uid, since: x.since, connected: x.streams > 0, keep: !!x.keep,
                         app: x.app || "", appName: x.app_name || "", appIcon: x.app_icon || "",
                         label: (T.modes[x.mode] || {}).label || x.mode, text: state,
                         timersLine: F(T.timersLine, { disc: d(x.idle_ttl), input: d(x.input_ttl), life: d(x.life_ttl) }),
                         shims: Array.isArray(x.shims) ? x.shims.slice() : [], overrides: x.overrides || {}, labels: { edit: T.edit, save: T.save, cancel: T.cancel, keep: T.modes && "Keep Running" } };
            });
        }, function () { return []; });
    }
    // the shims matching an application profile (broker-validated) and the report of every loaded shim file
    function shimsFor(profile) { return ctl && usable() ? ctl.shims(profile) : Promise.reject(new Error("unavailable")); }
    function shimsReport() { return ctl && usable() ? ctl.shimsReport() : Promise.reject(new Error("unavailable")); }
    function stopSession(publicHandle) { return ctl ? ctl.stopPublic(publicHandle) : Promise.reject(new Error("unavailable")); }
    // change the timers of a running desktop (public handle from listRows); minutes in, the broker validates and clamps
    function setTimersOf(publicHandle, form) {
        var T = idleSchema();
        if (!ctl || !T) return Promise.reject(new Error("unavailable"));
        return ctl.setTimersOf(publicHandle, form).then(function (r) {
            if (!r || !r.ok) throw new Error((r && (r.reason || r.error)) || "failed");
            return { clamped: r.clamped || [], text: T.saved + (r.clamped && r.clamped.length ? " " + watcher.fill(T.clamped, { names: r.clamped.join(", ") }) : "") };
        });
    }
    function timersFromMinutes(vals) {            // {disconnected, input, lifetime: minutes (""/0 = default), keep} -> seconds, or {error}
        var sc = env.form.schema, state = {};
        Object.keys(sc.properties).forEach(function (n) {
            var k = sc.properties[n]["x-timer"];
            if (k) state[n] = vals[k];
        });
        var r = global.GuacSessionForm.timersRequest(sc, state);
        var bad = Object.keys(r.errors)[0];
        return bad ? { error: r.errors[bad] } : { timers: r.timers };
    }
    // keep the form showing the running desktop's own settings until the user edits them
    function fillTimersFrom(info) {
        if (timersTouched || !info || !info.overrides) return;
        var o = info.overrides, set = function (id, v) { var e = $(id); if (e) e.value = v ? String(Math.round(v / 60)) : ""; };
        set("t-disc", o.disconnected); set("t-input", o.input); set("t-life", o.lifetime);
        var k = $("opt-keep"); if (k) k.checked = !!o.keep;
    }
    function wants(target) {
        var sel = env && $("streaming");
        return !!sel && target === "isolated" && usable() && sel.value === "selkies";
    }

    function setBar(text) { var e = $("selkies-state"); if (e) e.textContent = text; }
    function fmt(ms) {
        var s = Math.round(ms / 1000);
        return s >= 60 ? Math.floor(s / 60) + "m " + (s % 60) + "s" : s + "s";
    }
    function tick() {
        if (!isActive || !ctl) return;
        var st = ctl.state();
        if (reconnectTimer) return;
        if (superseded) setBar(supersededText() + ".");
        else if (st.phase === "error") setBar("Session key problem: " + why(st.error));
        else setBar((curApp ? curApp.name + ": " : "") + "Connected. Session key renews in " + fmt(Math.max(0, st.ttlMs / 2 - (st.ttlMs - st.expInMs)))
                    + " (renewed " + st.renewals + "x)");
    }

    // ---- the sandboxed Selkies frame --------------------------------------------------------------
    // <iframe sandbox="allow-scripts allow-pointer-lock">: NO allow-same-origin, so the frame has an opaque origin and cannot reach
    // this page, its cockpit object, cookies or storage. Tokens deliberately absent: allow-same-origin (the point),
    // allow-top-navigation, allow-popups, allow-forms, allow-modals, allow-downloads. allow-pointer-lock IS granted:
    // the "Capture mouse" button and the fullscreen auto-capture lock the pointer inside the frame. Fullscreen and clipboard are Permissions-Policy
    // delegations (the allow= attribute), not sandbox tokens.
    // This page owns the Cockpit channel, the key and the handle; the frame gets stream bytes over ONE
    // MessageChannel port, handed to a frame that proves it knows a one-time nonce from the URL fragment.
    var bootData = null, bridge = null, msgListener = null;

    function sha256Hex(buf) {
        return global.crypto.subtle.digest("SHA-256", buf).then(function (d) {
            return Array.prototype.map.call(new Uint8Array(d), function (x) { return ("0" + x.toString(16)).slice(-2); }).join("");
        });
    }
    // fetch the client files once per page (kept in memory only), verifying every file against selkies-files.json
    function loadBoot() {
        if (bootData) return Promise.resolve(bootData);
        var base = "../guac-rdp-selkies/";
        return fetch(base + "selkies-files.json", { credentials: "same-origin" }).then(function (r) {
            if (!r.ok) throw new Error("client manifest " + r.status);
            return r.json();
        }).then(function (info) {
            var modules = {}, styles = [];
            var names = info.modules.concat(info.styles);
            return Promise.all(names.map(function (n) {
                return fetch(base + n, { credentials: "same-origin" }).then(function (r) {
                    if (!r.ok) throw new Error(n + " " + r.status);
                    return r.arrayBuffer();
                }).then(function (buf) {
                    return sha256Hex(buf).then(function (h) {
                        if (h !== info.sha256[n]) throw new Error("hash mismatch for " + n);
                        return [n, new TextDecoder().decode(buf)];
                    });
                });
            })).then(function (pairs) {
                var byName = {}; pairs.forEach(function (p) { byName[p[0]] = p[1]; });
                info.modules.forEach(function (n) { modules[n] = byName[n]; });
                info.styles.forEach(function (n) { styles.push(byName[n]); });
                bootData = { t: "boot", modules: modules, styles: styles, entry: info.entry };
                return bootData;
            });
        });
    }
    // The boot message for a pop-out window: the same client files plus {popout, hidePauseAfter} (selkies-shell.js switches its pop-out adapters on).
    function popoutBoot(boot) {
        var v = env.hidePauseAfter ? parseInt(env.hidePauseAfter(), 10) : NaN;
        return Object.assign({}, boot, { popout: true, hidePauseAfter: isFinite(v) && v >= -1 && v <= 86400 ? v : 10, clip: clipEnabled() });
    }
    // ---- the clipboard of a pop-out (selkies-client.js createClipboardSync; the frame's side is selkies-shell.js, patch selkies/0016) ----
    // The sandboxed frame cannot touch the clipboard; this page can. The session's Clipboard setting (#opt-clipboard, URL clip=) switches it
    // both ways. Status in the hamburger panel: on / off / permission denied. Contents are never logged.
    var clipSync = null, clipOff = null, clipNotified = false;
    var CLIP_TEXT = {
        on: "Clipboard: on (text, both ways; the window must be focused)",
        off: "Clipboard: off (the Clipboard box in the Session window is not ticked)",
        denied: "Clipboard: permission denied. Allow clipboard access for this site in the browser's site settings, then click in this window.",
        unsupported: "Clipboard: not available (the browser offers no clipboard to this page)"
    };
    function clipEnabled() { return env && env.clipboardOn ? !!env.clipboardOn() : true; }
    function showClipState(st) {
        var doc = global.document, host = doc && doc.getElementById("seatbar");
        if (!host) return;
        var el = doc.getElementById("selkies-clip-status");
        if (!el) {
            el = doc.createElement("div"); el.id = "selkies-clip-status"; el.className = "muted seat-clip"; el.setAttribute("role", "status"); el.setAttribute("aria-live", "polite");
            host.appendChild(el);
        }
        el.textContent = CLIP_TEXT[st] || ""; el.setAttribute("data-state", st);
        if (st === "denied" && !clipNotified) { clipNotified = true; if (env.appToast) env.appToast(CLIP_TEXT.denied); }     // one notice, then the status line stays
    }
    function startClipSync() {
        stopClipSync();
        var nav = global.navigator || {}, doc = global.document;
        clipSync = lib.createClipboardSync({
            enabled: clipEnabled, nav: nav.clipboard, perms: nav.permissions, hasFocus: function () { return !!doc.hasFocus(); },
            post: function (m) { if (bridge) bridge.post(m); }, onState: showClipState
        });
        clipSync.refresh(); clipSync.watchPermission();
        var onFocus = function () { if (clipSync) clipSync.focus(); };
        global.addEventListener("focus", onFocus);
        clipOff = function () { global.removeEventListener("focus", onFocus); };
        return clipSync;
    }
    function stopClipSync() { if (clipOff) { clipOff(); clipOff = null; } clipSync = null; }
    function clipSettingChanged() {          // the Clipboard box was (un)ticked while connected
        if (!clipSync) return;
        clipSync.refresh();
        if (bridge) bridge.post({ t: "clip-state", on: clipEnabled() });
    }
    function randomNonce() {
        var a = new Uint8Array(24); global.crypto.getRandomValues(a);
        return btoa(String.fromCharCode.apply(null, a)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");
    }
    function closeBridge() {
        stopClipSync();
        if (msgListener) { global.removeEventListener("message", msgListener); msgListener = null; }
        if (bridge) { bridge.close(); bridge = null; }
    }
    // ---- mouse capture (Pointer Lock inside the frame; see selkies-shell.js) --------------------------
    var capNonce = null, CAP_EVENTS = { locked: 1, released: 1, "esc-hold": 1, "esc-exit-fs": 1, needclick: 1, "needclick-auto": 1, failed: 1, keylock: 1, nokeylock: 1 };
    function toCap(cmd, extra) {
        if (!frame || !frame.contentWindow || !capNonce) return;
        var m = { selkiesCapture: capNonce, cmd: cmd };
        if (extra) Object.keys(extra).forEach(function (k) { m[k] = extra[k]; });
        try { frame.contentWindow.postMessage(m, "*"); } catch (e) { /* frame gone */ }   // "*": an opaque origin cannot be named
    }
    function onCapEvent(ev) {
        if (typeof ev !== "string" || !Object.prototype.hasOwnProperty.call(CAP_EVENTS, ev)) return;   // fixed words only
        var cap = env && env.capture;
        if (!cap) return;
        if (ev === "locked") {
            if (cap.locked) Promise.resolve(cap.locked()).then(function (ok) { escPolicy(ok === true); }); else { cap.captured(); cap.keyLock(); }
        }
        else if (ev === "released" || ev === "esc-hold") { cap.keyUnlock(); escPolicy(false); }
        else if (ev === "esc-exit-fs") exitFs();   // the frame's 6 s Esc hold: leave fullscreen (the frame cannot; the top document owns it)
        else if (ev === "needclick-auto") cap.toast(cap.CLICK_TEXT);
        else if (ev === "needclick") cap.toast(W().click);
        else if (ev === "failed") cap.toast("The browser refused to capture the mouse", "err");
    }
    function onFsChange() {
        var fe = global.document.fullscreenElement || global.document.webkitFullscreenElement;   // the wrapper, or the whole page in a pop-out
        toCap("fullscreen", { on: !!(fe && frame && (fe === frame || fe.contains(frame))) });
    }
    // Tell the frame what Esc will really do: whether the Escape key lock was granted (the frame cannot take it: Keyboard Lock is
    // refused outside a top-level window), the browser's own hold if known, and our two hold times (env.capture.esc()).
    function escPolicy(lock) {
        var cap = env && env.capture, v = cap && cap.esc ? cap.esc() : null;
        toCap("esc-policy", { lock: !!lock, forcedMs: v && v.forcedMs ? v.forcedMs : null, releaseMs: v ? v.releaseMs : undefined, exitFsMs: v ? v.exitFsMs : undefined, tip: v && v.tip ? v.tip : null });
    }
    function forceCapture() { toCap("capture"); }
    function releaseCapture() { toCap("release"); if (env && env.capture) env.capture.keyUnlock(); }

    // The element that goes fullscreen: the iframe PLUS a slim auto-hiding control strip, so the Selkies bar's buttons
    // stay reachable (a fullscreen <iframe> alone covers everything else). The strip is an overlay at the top edge: 6 px
    // of it stay visible as a hot zone (the frame swallows mouse events, so the parent cannot see "mouse near the top"
    // any other way); hovering or focusing it slides it down. It only exists visually while the wrapper is fullscreen
    // (CSS :fullscreen), so a pop-out that fullscreens the whole page keeps its own seat bar and never shows it.
    var wrap = null;
    function fsBtn(id, text, title, danger, fn) {
        var b = document.createElement("button");
        b.id = id; b.type = "button"; b.className = "sec" + (danger ? " danger" : ""); b.textContent = text; b.title = title;
        b.addEventListener("click", function () { fn(); try { if (frame) frame.focus(); } catch (e) { /* keep keys in the desktop */ } });
        return b;
    }
    function exitFs() {
        var d = global.document;
        try { var p = (d.exitFullscreen || d.webkitExitFullscreen).call(d); if (p && p.catch) p.catch(function () {}); } catch (e) { /* not fullscreen */ }
    }
    function buildWrap(f) {
        var w = document.createElement("div"), bar = document.createElement("div");
        w.className = "selkies-fswrap"; w.id = "selkies-fswrap";
        bar.className = "selkies-fsbar"; bar.id = "selkies-fsbar"; bar.setAttribute("role", "toolbar"); bar.setAttribute("aria-label", "Fullscreen controls");
        bar.appendChild(fsBtn("selkies-fs-capture", "Capture mouse", "Capture the mouse (Pointer Lock) for an application that needs it. Press Esc (hold it where the page says so) to release.", false, forceCapture));
        bar.appendChild(fsBtn("selkies-fs-exit", "Exit fullscreen", "Leave fullscreen", false, exitFs));
        bar.appendChild(fsBtn("selkies-fs-disconnect", "Disconnect", W().fsDisconnect, false, disconnect));
        bar.appendChild(fsBtn("selkies-fs-end", "End session", W().fsEnd, true, endSession));
        w.appendChild(f); w.appendChild(bar);
        return w;
    }
    function goFullscreen() {
        var el = wrap || frame;
        if (!el) return;
        try { var p = (el.requestFullscreen || el.webkitRequestFullscreen).call(el); if (p && p.catch) p.catch(function () {}); } catch (e) { /* refused */ }
    }

    function showFrame() {
        var box = $("display");
        closeBridge();
        box.innerHTML = "";
        var nonce = randomNonce(), f = document.createElement("iframe"), handed = false;
        frame = f;
        f.className = "selkies-frame"; f.id = "selkies-frame";
        f.title = W().frameTitle;
        f.setAttribute("sandbox", "allow-scripts allow-pointer-lock");
        // A pop-out also delegates screen-wake-lock (the client keeps the screen on while it streams; the default allowlist is 'self', so the
        // sandboxed frame is refused without it). focus-without-user-activation cannot be delegated (an origin-trial feature): the frame parks that call.
        var popout = !!(env.isPopout && env.isPopout());
        var clip = popout ? startClipSync() : null;
        f.setAttribute("allow", "clipboard-read; clipboard-write; fullscreen; autoplay" + (popout ? "; screen-wake-lock" : ""));
        f.setAttribute("referrerpolicy", "no-referrer");
        capNonce = nonce;
        msgListener = function (ev) {
            if (ev.source === f.contentWindow && ev.origin === "null" && ev.data && ev.data.selkiesCapture === nonce) { onCapEvent(ev.data.ev); return; }
            // strict: from THIS frame's window, whose opaque origin serialises as "null", with THIS nonce, once
            if (handed || ev.source !== f.contentWindow || ev.origin !== "null") return;
            if (!ev.data || ev.data.selkiesReady !== nonce) return;
            handed = true;
            loadBoot().then(function (boot) {
                if (frame !== f || !isActive) return;
                var ch = new MessageChannel();
                bridge = lib.createPortBridge(ctl, ch.port1, {
                    onStreamOpen: onStreamOpen, onStreamClose: onStreamClose, onClip: clip ? clip.onFrame : null,
                    onRtc: function (st, ice) { rtcWatch.state(st, ice); },
                    onFallback: onFallback,
                    onSettings: function (seq, values) { var w = settingsWait[seq]; if (w) { delete settingsWait[seq]; w.ok(values); } },
                    onViolation: function (why) { setBar("The Selkies frame misbehaved (" + why + "); connection closed."); env.setStatus("Selkies frame closed: " + why, "err"); }
                });
                f.contentWindow.postMessage({ selkiesInit: 1 }, "*", [ch.port2]);   // "*": an opaque origin cannot be named
                var bootMsg = popout ? popoutBoot(boot) : boot;
                if (ctl.state().transport === "webrtc") bootMsg = Object.assign({}, bootMsg, { transport: "webrtc" });     // the shell then speaks WebRTC signalling (selkies/0027)
                if (streamSeed.length) bootMsg = Object.assign({}, bootMsg, { defaults: streamSeed });     // the Selkies tab's stream settings (selkies/0029)
                if (fallbacks) bootMsg = fallbacks.apply(bootMsg);     // an encoder that failed in this window is not taken again (selkies/0031)
                ch.port1.postMessage(bootMsg);
            }).catch(function (e) { env.setStatus("Could not load the Selkies client: " + (e && e.message), "err"); finish(true); });
        };
        global.addEventListener("message", msgListener);
        // socket_worker=false: the client would otherwise open its WebSocket in a Worker, where the shim cannot reach it.
        f.src = "../guac-rdp-selkies/index.html?socket_worker=false#" + nonce;
        wrap = buildWrap(f);
        box.appendChild(wrap);
    }

    // ---- the WebRTC transport: say plainly when it does not connect, and offer WebSocket WITHOUT ending the desktop ---------------------------------
    // The frame reports its connection state (selkies/0027); lib.createRtcWatch decides "did not connect". Nothing here ends, restarts or kills
    // anything on its own: the desktop and every application in it keep running until the user chooses the button, and the harder choice (end the
    // desktop) is a separate, confirmed one.
    var rtcToast = null;
    function closeRtcToast() { if (rtcToast) { rtcToast.close(); rtcToast = null; } }
    function rtcWhyText(code) {
        var T = (env.form && env.form.schema && env.form.schema["x-rtc"]) || {};
        return (T.why && T.why[code]) || "WebRTC did not connect.";
    }
    function showRtcFallback(code) {
        if (!isActive || intentional || !env.idleToast) return;
        var T = (env.form && env.form.schema && env.form.schema["x-rtc"]) || {};
        closeRtcToast();
        var text = (T.failed || "{why} Your desktop and everything running in it is still there and nothing has been closed.").replace("{why}", rtcWhyText(code));
        setBar(rtcWhyText(code));
        rtcToast = env.idleToast("webrtc-fallback", text, T.button || "Use WebSocket instead", switchToWebSocket);
    }
    // (a page whose selkies-client.js is an older cached copy has no watcher: then there is simply no fallback prompt, never an error)
    var rtcWatch = ((lib && lib.createRtcWatch) || function () { return { start: function () {}, state: function () {}, closed: function () {}, reset: function () {}, stop: function () {} }; })(
        { timeoutMs: 8000, lostMs: 10000, onFail: showRtcFallback, onUp: closeRtcToast });
    function switchToWebSocket() {
        closeRtcToast();
        var T = (env.form && env.form.schema && env.form.schema["x-rtc"]) || {};
        setBar(T.switching || "Switching to WebSocket…");
        ctl.switchTransport().then(function (r) {
            if (!r || !r.ok) throw new Error((r && r.reason) || "switch-failed");
            closeBridge(); rtcWatch.reset();
            ctl.setTransport("websocket");
            return ctl.begin().then(function () { if (isActive && !intentional) showFrame(); });
        }).catch(function () {
            // The desktop cannot be switched in place. Say so, and offer the one thing left: end it and start again over WebSocket, only on an explicit yes.
            var msg = T.cannotSwitch || "The desktop could not be switched to WebSocket while it runs. Its applications are still running. End the desktop and start it again over WebSocket? Unsaved work in it is lost.";
            if (global.confirm(msg)) {
                intentional = true;
                ctl.end().then(function () {
                    finish(false); closeRtcToast();
                    var sel = $("opt-transport"); if (sel) sel.value = "websocket";
                    ctl.setTransport("websocket");
                    connect();
                });
            } else {
                rtcToast = env.idleToast ? env.idleToast("webrtc-fallback", T.kept || "Still trying WebRTC. The desktop was not changed.", null, null) : null;
            }
        });
    }

    // The frame fell back to another encoder. Say so once; a reload follows a decoder crash, so the text is also the next "connected".
    function onFallback(m) {
        var text = fallbacks && fallbacks.report(m);
        if (!text) return;
        fallbackText = m.why === "crash" ? text : null;
        env.setStatus(text);
    }
    function onStreamOpen() {
        if (ctl.state().transport === "webrtc") rtcWatch.start();
        tries = 0;
        if (reconnectTimer) { global.clearTimeout(reconnectTimer); reconnectTimer = null; }
        env.setStatus(fallbackText || (reconnectLeft !== null && watcher ? watcher.reconnectedText(reconnectLeft) : W().connected));
        fallbackText = null;
        reconnectLeft = null;
        if (muted) toCap("mute", { on: true });                                // a reloaded frame starts unmuted
    }
    // The broker said a newer attach for this user's session took over (explicit control frame, surfaced by the
    // controller as a close with reason "superseded"). Tear the frame down so the Selkies client cannot reconnect
    // by itself, and wait for an explicit click.
    function showSuperseded() {
        if (superseded) return;
        superseded = true;
        if (reconnectTimer) { global.clearTimeout(reconnectTimer); reconnectTimer = null; }
        closeBridge();
        frame = null; capNonce = null; wrap = null;
        var box = $("display");
        box.innerHTML = "";
        var n = document.createElement("div"), p = document.createElement("p"), b = document.createElement("button");
        n.className = "selkies-superseded"; n.id = "selkies-superseded"; n.setAttribute("role", "status");
        p.textContent = supersededText() + ". It is shown there now; this page has stopped streaming so the two do not fight over it.";
        b.type = "button"; b.id = "selkies-takeback"; b.className = "sec"; b.textContent = "Take it back";
        b.addEventListener("click", takeBack);
        n.appendChild(p); n.appendChild(b); box.appendChild(n);
        setBar(supersededText() + ".");
        env.setStatus(supersededText() + ".");
    }
    function takeBack() {
        if (!isActive || !superseded) return;
        superseded = false; tries = 0;
        $("display").innerHTML = "";
        env.setStatus(W().takeBack);
        ctl.takeBack();
        var p = ctl.state().haveKey ? Promise.resolve() : ctl.begin();
        p.then(function () { if (isActive && !intentional) showFrame(); },
               function (e) { env.setStatus("Could not take it back: " + why(e && e.message), "err"); finish(false); });
    }
    function onStreamClose(info) {
        if (ctl && ctl.state().transport === "webrtc" && isActive && !intentional && !(info && (info.target || info.reason === "superseded"))) rtcWatch.closed();
        if (info && info.target && isActive && !intentional) { onTargetClosed(info.target); return; }      // the broker's explicit event, never a dropped connection
        if (info && info.reason === "superseded" && isActive && !intentional) { showSuperseded(); return; }
        if (!isActive || intentional || superseded) return;
        if (reconnectTimer) return;
        // grace period: the Selkies client reconnects by itself; only reload its frame when it does not
        reconnectTimer = global.setTimeout(function () {
            reconnectTimer = null;
            if (!isActive || intentional) return;
            ctl.sessionGone().then(function (gone) {
                if (!isActive || intentional) return;
                if (gone) { desktopGone(); return; }
                retry(info);
            });
        }, 3000);
    }
    // The broker has no session for this page any more (the user chose "Log off remote desktop" inside the
    // desktop, or it ended another way). Say so, stop every reconnect attempt, and give Connect back.
    function desktopGone() {
        var text = W().gone;
        setBar(text);
        finish(false);
        env.setStatus(text + W().goneHint);
    }
    function retry(info) {
        tries++;
        if (tries > MAX_TRIES) {
            setBar("Connection lost (" + (info && info.reason ? info.reason : "closed") + "). Press Connect to start again.");
            env.setStatus("Selkies connection lost.", "err");
            finish(false);
            return;
        }
        var delay = Math.min(30000, 1000 * Math.pow(2, tries - 1));
        setBar("Reconnecting (" + tries + "/" + MAX_TRIES + ")…");
        env.setStatus("Selkies connection dropped; reconnecting…");
        reconnectTimer = global.setTimeout(function () {
            reconnectTimer = null;
            if (!isActive || intentional) return;
            // never start a NEW desktop from a reconnect: if the broker no longer has ours, we are done
            ctl.sessionGone().then(function (gone) {
                if (!isActive || intentional) return;
                if (gone) { desktopGone(); return; }
                var p = ctl.state().haveKey ? Promise.resolve() : ctl.begin();
                p.then(function () { if (isActive && !intentional) showFrame(); },
                       function (e) { setBar("Could not reconnect: " + why(e && e.message)); onStreamClose(info); });
            });
        }, delay);
    }

    // ---- the target of this window ended (explicit `target-closed` event from the broker; docs/APPS.md) -------------------------------
    // The event is {event, sid, target: {sid, win?}, why}. A session end (the application exited or was force-quit, a timer, Stop from
    // another page, a logoff) closes an application pop-out: the opener (same origin only) is told first, then window.close(); a
    // browser that refuses (the URL was opened by hand) gets the ended view with "Launch again". A dropped connection never gets here: it
    // reconnects. Restart does not end the session, so it never gets here either. A per-window pop-out (phase A1.5c) closes the same way
    // when its X window is destroyed: the event then carries target.win.
    function whyText(code) {
        var T = barSchema && barSchema.whyText;
        return (T && T[code]) || code;
    }
    function notifyOpener(target, app) {
        var op = global.opener;
        if (!op || op.closed || !global.location || !global.location.origin) return false;
        try {
            op.postMessage({ edyRdp: "app-target-closed", sid: target.sid, win: target.win || null, why: target.why, app: app ? app.id : null, name: app ? app.name : "" },
                           global.location.origin);                            // the opener's own origin only
            return true;
        } catch (e) { return false; }
    }
    function onTargetClosed(target) {
        var app = curApp, po = env.popoutApp ? env.popoutApp() : null, name = app ? app.name : (po ? po.name || po.app : "");
        var info = { id: app ? app.id : po && po.app, name: name, mode: app ? app.mode : po && po.mode };
        lastTarget = { target: target, name: name };
        if (!target.win) notifyOpener(target, app || (po && { id: po.app, name: name }));     // one window going away is not the application ending
        unmountAppBar();
        stopWinWatch();
        finish(false);
        if (!po) {                                                             // not a pop-out: the page shows what happened
            var text = fill(barTexts().targetClosed || "{name} closed ({why}).", { name: name || "The session", why: whyText(target.why) });
            setBar(text); env.setStatus(text + (app ? " Start it again from the Applications tab." : ""));
            return;
        }
        if (target.keep) { appEnded(po, info, function () { PC().closeSelf({ sid: target.sid || "", onKept: function () { /* the window's own close control */ } }); }, true); return; }        // lifecycle on_end: keep-popout-with-message
        // The close ladder (top-level close, ask the opener, ended view) lives in popout-close.js, the one place that closes pop-outs.
        PC().closeSelf({ sid: target.sid || (po && po.sid) || (app && app.sid) || "", closeWindow: env.closeWindow, windowClosed: env.windowClosed,
            closeCheckMs: env.closeCheckMs, openerCloseMs: env.openerCloseMs, onKept: function (again) { appEnded(po, info, again); } });
    }
    function PC() { return global.GuacPopoutClose; }
    var lastTarget = null;
    function fill(tpl, vars) { return String(tpl == null ? "" : tpl).replace(/\{([A-Za-z0-9_.]+)\}/g, function (m, k) { return vars && vars[k] != null ? String(vars[k]) : ""; }); }
    // The opener side: a pop-out told us (same origin only) that its application ended, or asks for this application's settings.
    function onWindowMessage(ev) {
        if (!global.location || ev.origin !== global.location.origin) return;                 // same origin only, nothing else is read
        var d = ev.data;
        if (!d || typeof d !== "object") return;
        if (d.edyRdp === "app-target-closed" && typeof d.sid === "string" && typeof d.why === "string") {
            var name = typeof d.name === "string" ? d.name.slice(0, 64) : "", text = fill(barTexts().targetClosed || "{name} closed ({why}).", { name: name || "The application", why: whyText(d.why) });
            env.setStatus(text);
            if (env.appToast) env.appToast(text);
            if (ctl) ctl.probe().then(function (r) { if (r && r.ok) probeInfo = r; if (global.GuacAppsUI && global.GuacAppsUI.renderCatalog) global.GuacAppsUI.renderCatalog(); }, function () { /* the next poll */ });
            if (watcher) watcher.poll();
        } else if (d.edyRdp === "app-close-me") {
            PC().handleCloseRequest(d);
        } else if (d.edyRdp === "edit-app" && typeof d.app === "string" && /^[a-z0-9][a-z0-9-]{0,47}$/.test(d.app)) {
            if (env.showApps) env.showApps();
            if (global.GuacAppsUI && global.GuacAppsUI.editApp) global.GuacAppsUI.editApp(d.app);
        }
    }

    // ---- the application bar (appbar.js, schema/apps-page.json x-appbar): shown only in an APPLICATION pop-out -----------------------
    var barSchema = null, bar = null, barPollTimer = null, barTickTimer = null, sessRow = null, muted = false, barSeq = 0, menuOpen = false, barState = {};
    function barTexts() { return (barSchema && barSchema.texts) || {}; }
    function loadBarSchema() {
        if (barSchema) return Promise.resolve(barSchema);
        if (!env.appBarSchema && !(global.GuacSessionForm && global.GuacSessionForm.loadAll && typeof global.fetch === "function")) return Promise.reject(new Error("no schema loader"));
        var p = env.appBarSchema ? Promise.resolve(env.appBarSchema()) : global.GuacSessionForm.loadAll(["schema/apps-page.json"]).then(function (r) { return r["edy-rdp:schema:apps-page"]["x-appbar"]; });
        return p.then(function (sc) { barSchema = sc; return sc; });
    }
    function fitOn() { var r = $("resolution"); return !r || r.value === "window"; }
    function barFacts() {
        var a = curApp || {}, T = barTexts(), acct = T.account || {}, mi = probeInfo && probeInfo.modes && probeInfo.modes[a.mode || "login"];
        var audio = $("opt-audio");
        return { "app.name": a.name || "", "app.id": a.id || "", "app.icon": (sessRow && sessRow.app_icon) || "",
                 "app.account": a.mode === "companion" ? fill(acct.companion || "{name}", { name: companionName() }) : (acct.login || ""),
                 "session.known": !!sessRow, "session.keep": !!(sessRow && sessRow.keep), "keep.allowed": !mi || mi.allow_keep !== false,
                 "audio.on": !audio || !!audio.checked, "view.muted": muted, "view.fit": fitOn(),
                 "view.fullscreen": !!(global.document && (global.document.fullscreenElement || global.document.webkitFullscreenElement)) };
    }
    function barSay(text, err) { if (bar) bar.say(text, err); if (err && env.setStatus) env.setStatus(text, "err"); }
    function pollSession() {
        var sid = curApp && curApp.sid;
        if (!ctl || !sid || !bar) return Promise.resolve();
        return ctl.list().then(function (r) {
            if (!bar || !r || !r.ok) return;
            sessRow = (r.sessions || []).filter(function (x) { return x.public === sid; })[0] || null;
            bar.setFacts(barFacts());
            bar.setCountdown(sessRow);
        }, function () { /* the next poll */ });
    }
    function barEnv(transfer) {
        return {
            op: function (name, extra) { return ctl.appOp(name, extra); },
            say: barSay, texts: barTexts(), app: curApp, session: function () { return sessRow; },
            setTimers: function (t) { return ctl.setTimersOf(curApp.sid, t); },
            timersFromMinutes: timersFromMinutes,
            refresh: pollSession,
            view: {
                fullscreen: goFullscreen, capture: forceCapture,
                muted: function () { return muted; },
                setMuted: function (on) { muted = !!on; toCap("mute", { on: muted }); },
                fit: fitOn,
                setFit: function (on) {                                         // the session's own Resolution field; it applies when you connect again
                    var r = $("resolution"); if (!r) return;
                    var fixed = (r.getAttribute && r.getAttribute("data-fixed")) || "1920x1080";
                    if (!on && r.value !== "window") return;
                    if (!on) { r.value = fixed; } else { if (r.value !== "window" && r.setAttribute) r.setAttribute("data-fixed", r.value); r.value = "window"; }
                    if (global.Event && r.dispatchEvent) r.dispatchEvent(new global.Event("change"));
                }
            },
            settings: function () {
                var po = env.popoutApp ? env.popoutApp() : null, id = curApp && curApp.id, op = global.opener;
                if (op && !op.closed && global.location) {
                    try { op.postMessage({ edyRdp: "edit-app", app: id }, global.location.origin); if (op.focus) op.focus(); return; } catch (e) { /* fall through: edit here */ }
                }
                barSay(barTexts().noOpener || "");
                if (po && global.GuacAppsUI && global.GuacAppsUI.editApp) global.GuacAppsUI.editApp(id);
            },
            upload: function () { chooseAndUpload(transfer); }
        };
    }
    function chooseAndUpload(transfer) {
        var doc = global.document, inp = doc.createElement("input"), P = barSchema.groups.reduce(function (a, g) { return a.concat(g.items); }, []).filter(function (i) { return i.kind === "filepicker"; })[0];
        var T = (P && P.texts) || {};
        inp.type = "file"; inp.multiple = true; inp.style.display = "none";
        inp.addEventListener("change", function () {
            var files = Array.prototype.slice.call(inp.files || []), chain = Promise.resolve();
            files.forEach(function (f) {
                chain = chain.then(function () {
                    var go = function (overwrite) {
                        return transfer.upload(f, { dir: "", overwrite: overwrite, onProgress: function (pc) { barSay(fill(T.progress, { name: f.name, percent: pc })); } }).then(function () {
                            barSay(fill(T.uploaded, { name: f.name }));
                        }, function (e) {
                            if (e && e.code === "exists" && !overwrite) {
                                var ok = env.confirm ? env.confirm(fill(T.exists, { name: f.name })) : global.confirm(fill(T.exists, { name: f.name }));
                                return ok ? go(true) : barSay("");
                            }
                            barSay(e && e.code === "too-large" ? (e.message || fill(T.tooLarge, { name: f.name })) : fill(T.failedFile, { name: f.name, why: e && e.message ? e.message : e }), true);
                        });
                    };
                    return go(false);
                });
            });
            chain.then(function () { if (inp.parentNode) inp.parentNode.removeChild(inp); if (bar) bar.openPanel && bar.panel("download").forEach(function (p) { if (!p.hidden && p._load) p._load(); }); });
        });
        doc.body.appendChild(inp);
        inp.click();
    }
    function saveBlob(name, blob) {
        var doc = global.document, a = doc.createElement("a"), url = global.URL.createObjectURL(blob);
        a.href = url; a.download = name; a.style.display = "none"; doc.body.appendChild(a); a.click();
        global.setTimeout(function () { try { global.URL.revokeObjectURL(url); } catch (e) { /* gone */ } if (a.parentNode) a.parentNode.removeChild(a); }, 2000);
    }
    // Mount the bar for the application this window shows. Only in an application pop-out that has a host element for it.
    function mountAppBar() {
        var po = env && env.popoutApp ? env.popoutApp() : null, host = env && env.appBarHost ? env.appBarHost() : null, seq = ++barSeq;
        if (bar || !po || !host || !curApp || !ctl || !global.GuacAppBar) return Promise.resolve(null);
        return loadBarSchema().then(function (sc) {
            if (seq !== barSeq || bar || !curApp || !isActive) return null;
            var transfer = global.GuacAppBar.createTransfer(function (name, extra) { return ctl.appOp(name, extra, 60000); });
            var e = barEnv(transfer);
            bar = global.GuacAppBar.create({
                schema: sc, doc: global.document, host: host, S: global.GuacSessionForm, state: barState, actions: global.GuacAppBar.createActions(e), transfer: transfer, save: saveBlob,
                confirm: function (t) { return env.confirm ? env.confirm(t) : global.confirm(t); },
                iconNode: function (ic) { return global.GuacAppsUI && global.GuacAppsUI.iconNode ? global.GuacAppsUI.iconNode(ic) : null; },
                windows: { list: windowsList, focus: function (k) { return windowsOp("app-win-focus", k); }, close: function (k) { return windowsOp("app-win-close", k); },
                           popout: openWindowPopout },
                readLog: function (n) { return ctl.appOp("app-log", { lines: n }).then(function (r) { if (!r || !r.ok) throw new Error((r && (r.message || r.reason)) || "failed"); return r.lines || []; }); }
            });
            bar.setFacts(barFacts());
            bar.setMenuOpen(menuOpen);
            pollSession();
            startWinWatch(po);
            barPollTimer = global.setInterval(pollSession, 10000);
            barTickTimer = global.setInterval(function () { if (bar) bar.tick(); }, 1000);
            return bar;
        }, function (err) { env.setStatus("The application bar could not be loaded: " + (err && err.message ? err.message : err), "err"); return null; });
    }
    // ---- the session's windows (design 9.10): the bar's Windows list, "Open in new window", and the pop-out of ONE window ----------------------
    function windowsOp(op, key) {
        return ctl.appOp(op, key ? { key: key } : {}).then(function (r) { if (!r || !r.ok) { var e = new Error((r && (r.message || r.reason)) || "failed"); e.reply = r; throw e; } return r; });
    }
    function windowsList() { return windowsOp("app-windows").then(function (r) { return r.windows || []; }); }
    // A new browser window for ONE window of this session. Called from the click on "Open in new window" (the user's gesture), so no
    // pop-up blocker. Named <app window name>-<key>, registered in the central pop-out registry (popout-close.js).
    function openWindowPopout(key) {
        if (!curApp || !curApp.sid || typeof key !== "string" || !/^w[0-9a-f]{1,8}-[0-9]{1,9}$/.test(key) || typeof global.open !== "function") return null;
        var url = global.location.href.split("#")[0] + popoutHash({ id: curApp.id, name: curApp.name, mode: curApp.mode, sid: curApp.sid, win: key });
        var w = PC().get(appPopoutName(curApp.sid + "-" + key));
        if (w) { try { w.focus(); } catch (e) { /* ignore */ } return w; }
        w = PC().open(url, appPopoutName(curApp.sid + "-" + key), POPOUT_FEATURES);
        if (w) { try { w.focus(); } catch (e) { /* ignore */ } }
        return w;
    }
    var winWatchTimer = null, winSeen = false;
    function stopWinWatch() { if (winWatchTimer) { global.clearInterval(winWatchTimer); winWatchTimer = null; } winSeen = false; }
    // A pop-out of ONE window: raise that window when attached, and close the pop-out when the window closes (target-closed with target.win).
    // The window list comes from the launcher's tracker; a window that never shows up within the first looks is reported as already closed.
    function startWinWatch(po) {
        if (!po || !po.win || winWatchTimer || !curApp || !curApp.sid) return;
        var key = po.win, looks = 0, sid = curApp.sid;
        function look() {
            if (!curApp || !isActive) return;
            windowsList().then(function (list) {
                looks++;
                var here = list.some(function (w) { return w.key === key; });
                if (here) { if (!winSeen) { winSeen = true; windowsOp("app-win-focus", key).catch(function () { /* the next look decides */ }); } return; }
                if (winSeen || looks >= 3) onTargetClosed({ sid: sid, win: key, why: "window-closed" });
            }, function () { /* the next look */ });
        }
        winWatchTimer = global.setInterval(look, 2000);
        look();
    }
    function unmountAppBar() {
        barSeq++;
        stopWinWatch();
        if (barPollTimer) { global.clearInterval(barPollTimer); barPollTimer = null; }
        if (barTickTimer) { global.clearInterval(barTickTimer); barTickTimer = null; }
        if (bar) { bar.destroy(); bar = null; }
        sessRow = null;
    }

    function takeStreamSeed() { streamSeed = (env.streamDefaults && env.streamDefaults()) || []; }
    function wantedMode() { return companionWanted($("target").value) ? "companion" : "login"; }
    // is a desktop of the mode Connect would use running? (a saved timer default must not change a running one)
    function desktopRunning() { return !!(probeInfo && probeInfo.sessions && probeInfo.sessions[wantedMode()]); }
    function modeInfo() { return probeInfo && probeInfo.modes ? probeInfo.modes[wantedMode()] : null; }
    // the stored settings of the open desktop (null = none open in this page)
    function readStreamSettings() {
        if (!isActive || !bridge || superseded) return null;
        var seq = ++settingsSeq;
        return new Promise(function (ok, no) {
            var t = global.setTimeout(function () { delete settingsWait[seq]; no(new Error("no answer")); }, 3000);
            settingsWait[seq] = { ok: function (v) { global.clearTimeout(t); ok(v); } };
            bridge.post({ t: "settings-get", seq: seq });
        });
    }
    // the timer fields -> the start request; false = a field is wrong (said on the form)
    function sendTimers() {
        var tr = env.form.timersRequest(), bad = Object.keys(tr.errors)[0];
        if (bad) {
            var tn = $("timersnote"); if (tn) tn.textContent = tr.errors[bad];
            env.setStatus(tr.errors[bad], "err"); return false;
        }
        ctl.setTimers(tr.timers);
        return true;
    }
    function connect() {
        var po = !popoutUsed && env.popoutApp ? env.popoutApp() : null;      // a pop-out opened for a running application
        popoutUsed = true;
        if (po && !curApp) return connectFromPopout(po);
        curApp = null; ctl.setApp(null);
        var tgt = $("target").value;
        takeStreamSeed();
        if (companionWanted(tgt) && !companionMapped()) {          // the toggle is on but there is no account yet: set it up first
            refreshCompanion(tgt);
            env.setStatus("Set up the separate account first (Session window), then press Connect.", "err");
            var d0 = global.document && global.document.getElementById("sessioncard");
            if (d0 && !d0.open && d0.showModal) d0.showModal();
            return Promise.resolve();
        }
        ctl.setMode(companionWanted(tgt) ? "companion" : "login");
        curMode = companionWanted(tgt) ? "companion" : "login";
        var savedTimers = !timersTouched && !!(env.timerDefaults && env.timerDefaults());
        if (timersTouched && env.form.timersRequest) {              // send what the user typed (minutes -> seconds), validated here and again by the broker
            if (!sendTimers()) return Promise.resolve();
        }
        ctl.setConnection(env.connection ? env.connection() : null);     // the Connection profile: read when the desktop is started
        ctl.setTransport(env.transport ? env.transport() : null);        // the Transport: likewise (a running desktop keeps its own; the start reply says which)
        rtcWatch.reset(); closeRtcToast();
        reconnectLeft = watcher ? watcher.takeLeft(companionWanted(tgt) ? "companion" : "login") : null;
        intentional = false; isActive = true; tries = 0; superseded = false;
        var dlg = global.document && global.document.getElementById("sessioncard");   // get the Session modal out of the way
        if (dlg && dlg.open && dlg.close) dlg.close();
        env.setStatus("Starting your Selkies desktop… (the first start takes a few seconds)");
        $("selkies-bar").hidden = false; setBar("Starting…");
        env.setBusy(true);
        refresh("isolated");
        // Saved timer defaults go only to a NEW desktop: look first (a failed look sends nothing)
        var first = !savedTimers ? null : ctl.probe().then(function (r) {
            if (!r || !r.ok) return;
            probeInfo = r;
            if (isActive && !intentional && !desktopRunning()) { if (env.applyDefaults) env.applyDefaults(true); sendTimers(); }
        }, function () { /* nothing is sent */ });
        return (first ? first.then(function () { return isActive && !intentional ? ctl.begin() : Promise.reject(new Error("cancelled")); }) : ctl.begin()).then(function () {
            showFrame();
            if (!tickTimer) tickTimer = global.setInterval(tick, 1000);
            tick();
        }, function (e) {
            env.setStatus("Could not start Selkies: " + why(e && e.message), "err");
            finish(false);
        });
    }

    function finish(release) {
        isActive = false; intentional = true; superseded = false;
        if (tickTimer) { global.clearInterval(tickTimer); tickTimer = null; }
        if (reconnectTimer) { global.clearTimeout(reconnectTimer); reconnectTimer = null; }
        closeBridge();
        releaseCapture();
        if (wrap && wrap.parentNode) wrap.parentNode.removeChild(wrap);   // removing the fullscreen element also leaves fullscreen
        else if (frame && frame.parentNode) frame.parentNode.removeChild(frame);
        frame = null; capNonce = null; wrap = null;
        unmountAppBar();
        if (release !== false) ctl.release();
        curApp = null; ctl.setApp(null);
        var bar = $("selkies-bar"); if (bar) bar.hidden = true;
        env.setBusy(false);
        refresh($("target").value);
    }
    // ---- one application in a pop-out window of its own (session field open_in, docs/APPS.md) ---------------------------
    // The opener creates the window SYNCHRONOUSLY in the click handler (a pop-up blocker only allows that), named per application so a
    // second Launch/Connect focuses it, and does nothing else: the pop-out is a fresh page that issues its own key and starts or
    // re-attaches to the application (the same way the desktop pop-out connects itself). A launch (not a re-attach) leaves the full
    // request for the window in localStorage for a minute (read once, then removed): the profile never travels in a URL.
    var HANDOFF = "edy-rdp-app-launch-", HANDOFF_MS = 60000;
    var POPOUT_FEATURES = "popup=yes,menubar=no,toolbar=no,location=no,status=no,scrollbars=no,resizable=yes,width=1600,height=1000";
    function appPopoutName(id) { return "edy-rdp-app-" + id; }
    function appOpenIn(profile) { var v = profile && profile.session && profile.session.open_in; return v === "page" ? "page" : "popout"; }   // a profile saved before the field existed = pop-out
    function putHandoff(info, req) {
        try { global.localStorage.setItem(HANDOFF + info.id, JSON.stringify({ req: req, name: info.name, mode: info.mode, session: info.session || {}, ts: Date.now() })); } catch (e) { /* no storage: the window re-attaches only */ }
    }
    function takeHandoff(id) {
        try {
            var raw = global.localStorage.getItem(HANDOFF + id), h = raw ? JSON.parse(raw) : null;
            global.localStorage.removeItem(HANDOFF + id);
            return h && h.req && Date.now() - h.ts < HANDOFF_MS ? h : null;
        } catch (e) { return null; }
    }
    // A pop-out shows ONE session. A launch hand-over (the opener's request, read once) starts a new one; otherwise the window
    // re-attaches to exactly the session named by its sid (never to another instance, never starting anything). A window without a
    // sid (an old link) asks for the running session of that application. If that session is gone the window says so and offers
    // "Launch again": it does not start a new instance on its own.
    function connectFromPopout(po) {
        var h = takeHandoff(po.app);
        if (h) { po.sid = null; if (env.applySession) env.applySession(h.session || {}); }
        var info = { id: po.app, name: (h && h.name) || po.name || po.app, mode: (h && h.mode) || po.mode, sid: h ? undefined : po.sid || undefined };
        var req = h ? h.req : po.sid ? { resume: po.app, mode: po.mode, sid: po.sid } : { resume: po.app, mode: po.mode };
        return connectApp(req, info);
    }
    function appEnded(po, info, closeIt, kept) {             // closeIt: a close was tried and the browser kept the window open
        var text = "This " + (info.name || po.app) + " session has ended." + (closeIt && !kept ? " Your browser kept this window open: use Close window, or close it yourself." : "");
        if (env.appEnded) env.appEnded(text, function () { relaunch(po, info); }, closeIt || null); else env.setStatus(text, "err");
    }
    function relaunch(po, info) {
        var A = global.GuacAppsUI;
        if (!A || !A.launchRequest) { env.setStatus("Launch " + (info.name || po.app) + " again from the Applications page.", "err"); return Promise.resolve(); }
        return A.launchRequest(po.app).then(function (r) {
            if (!r) { env.setStatus((info.name || po.app) + " is not in your Applications any more.", "err"); return; }
            po.sid = null;
            if (env.applySession) env.applySession(r.session || {});
            return connectApp(r.req, r.info).catch(function () { /* reported in the status line */ });
        });
    }
    function popoutHash(info) {
        return "#seat&target=isolated&stream=selkies&app=" + encodeURIComponent(info.id) + "&appmode=" + (info.mode || "login")
            + "&appname=" + encodeURIComponent(String(info.name || info.id).slice(0, 64)) + (info.sid ? "&sid=" + encodeURIComponent(info.sid) : "") + (info.win ? "&win=" + encodeURIComponent(info.win) : "") + "&go=1";
    }
    // openIn: "popout" opens (or focuses) the application's window; anything else, and a call from inside a pop-out, connects in this page.
    // Returns a Promise; with a pop-out it resolves at once ({popout: window} or {blocked: true}), the window does the rest.
    function openApp(req, info, openIn) {
        if (openIn !== "popout" || (env.popoutApp && env.popoutApp()) || typeof global.open !== "function") return connectApp(req, info);
        // One window per SESSION: its name carries the session id, so a later Connect (the card, Active Sessions) focuses exactly
        // that window. A launch has no id yet: the window gets a provisional name and renames itself once the session exists.
        var sid = info.sid || null, wkey = sid || "launch-" + info.id, wname = appPopoutName(wkey), url = global.location.href.split("#")[0] + popoutHash(info);
        var w = PC().get(wname);
        if (!req.resume) putHandoff(info, req);               // a launch: a window that is already open picks it up from the storage event
        if (w && !w.closed) { try { w.focus(); } catch (e) { /* ignore */ } return Promise.resolve({ popout: w }); }
        if (sid) {                                           // an open window of that name (the map was lost by a reload) is focused, never navigated
            w = PC().open("", wname, POPOUT_FEATURES);
            var fresh = false;
            try { fresh = !!w && String(w.location.href) === "about:blank"; } catch (e) { fresh = false; }
            if (w && fresh) { try { w.location.href = url; } catch (e) { /* ignore */ } }
        } else {
            w = PC().open(url, wname, POPOUT_FEATURES);
        }
        if (!w) {
            try { global.localStorage.removeItem(HANDOFF + info.id); } catch (e) { /* ignore */ }
            var text = "Your browser blocked the window for " + (info.name || info.id) + ". Allow pop-ups for this site, or click Open window.";
            if (env.appBlocked) env.appBlocked(text, function () { openApp(req, info, openIn); }); else env.setStatus(text, "err");
            return Promise.resolve({ blocked: true });
        }
        PC().register(wname, w);
        try { w.focus(); } catch (e) { /* ignore */ }
        return Promise.resolve({ popout: w });
    }
    // a pop-out that is already open (a finished application, launched again from the page): the opener's storage write starts it
    function watchHandoff() {
        var po = env.popoutApp ? env.popoutApp() : null;
        if (!po || !global.addEventListener) return;
        global.addEventListener("storage", function (ev) {
            if (ev.key !== HANDOFF + po.app || !ev.newValue || isActive) return;
            connectFromPopout(po).catch(function () { /* reported in the status line */ });
        });
    }

    // ---- one application instead of the desktop (the Applications tab, docs/APPS.md) ------------------------
    // req: {app: <profile>} | {catalog: <id>} | {resume: <id>} (+ mode); info: {id, name, mode}. The same frame, bridge, key
    // renewal, reconnect and idle handling as the desktop; only the start request differs (selkies-client.js setApp).
    function connectApp(req, info) {
        if (!ctl || !usable()) { env.setStatus(why(probeInfo ? probeInfo.reason : "not-installed"), "err"); return Promise.reject(new Error("unavailable")); }
        if (isActive) finish(true);                                 // one stream per page: leave the desktop or the other application
        takeStreamSeed();
        curApp = { id: info.id, name: info.name || info.id, mode: info.mode || "login", sid: info.sid || null };
        curMode = curApp.mode;
        ctl.setMode(curMode); ctl.setApp(req);
        reconnectLeft = null; intentional = false; isActive = true; tries = 0; superseded = false;
        env.setStatus((req.resume ? "Connecting to " : "Starting ") + curApp.name + "\u2026");
        if (env.popoutApp && env.popoutApp() && global.document) global.document.title = curApp.name + " \u2014 Remote Desktop";
        $("selkies-bar").hidden = false; setBar("Starting\u2026");
        env.setBusy(true);
        return ctl.begin().then(function () {
            var st = ctl.state(), sid = st && typeof st.sid === "string" ? st.sid : null;
            if (curApp && sid) {                                        // the session exists: this window now belongs to exactly it
                curApp.sid = sid;
                if (env.popoutApp && env.popoutApp()) {
                    if (env.setSid) env.setSid(sid);
                    if (!(env.popoutApp() && env.popoutApp().win)) { try { global.name = appPopoutName(sid); } catch (e) { /* ignore */ } }   // a window pop-out keeps its own name
                }
            }
            showFrame();
            if (!tickTimer) tickTimer = global.setInterval(tick, 1000);
            tick();
            if (watcher) watcher.poll();
            mountAppBar();
        }, function (e) {
            var code = e && e.message, name = curApp ? curApp.name : "", po = env.popoutApp ? env.popoutApp() : null;
            if (code === "not-running" && req.resume && po) appEnded(po, info);   // the pop-out's session is gone: say so, no new start
            else env.setStatus(name + (req.resume ? " could not be reached: " : " could not be started: ") + why(code), "err");
            finish(false);
            throw e;
        });
    }
    function disconnect() {
        env.setStatus(W().disconnected);
        finish(true);
    }
    function endSession() {
        env.setStatus("Ending your Selkies session…");
        intentional = true;
        return ctl.end().then(function () { finish(false); env.setStatus(W().ended); });
    }

    function renderDeps(body) {
        if (!body) return;
        body.innerHTML = "";
        function row(k, v, warn) {
            var tr = document.createElement("tr"), a = document.createElement("td"), b = document.createElement("td");
            a.textContent = k; b.textContent = v; if (warn) b.className = "warn";
            tr.appendChild(a); tr.appendChild(b); body.appendChild(tr);
        }
        if (!probeInfo) { row("Selkies streaming", "not installed (deploy.sh --with-selkies)"); return; }
        row("Selkies streaming", probeInfo.installed ? "installed " + (probeInfo.version || "?") : "not installed (deploy.sh --with-selkies)", !probeInfo.installed);
        row("Pinned release", probeInfo.pinned || "?");
        row("Web client shipped", probeInfo.client || "none", probeInfo.installed && probeInfo.client !== probeInfo.version);
        row("Companion account (this user)", !companionInfo ? "unknown"
            : companionInfo.mapped ? companionInfo.name + " (set up, uid " + companionInfo.uid + ")"
            : companionInfo.disabled ? companionInfo.name + " (disabled; account and home kept)"
            : companionInfo.collision ? companionInfo.name + " exists but is not ours: it will not be used"
            : "not set up (" + (companionInfo.name || "no valid name") + ")", !!(companionInfo && companionInfo.collision));
        row("Offered in the Session modal", usable() ? "yes" : "no" + (probeInfo.reason ? " (" + probeInfo.reason + ")" : ""), !usable());
        // Applications tab (docs/APPS.md): the window manager that frames a single application. Selkies' own is built in; the others are
        // OPTIONAL host packages (shown, never required: an application that asks for one that is missing gets Selkies' own).
        var wms = probeInfo.app_wms || {};
        row("Applications: window manager (default)", (probeInfo.app_wm || "selkies") + (wms[probeInfo.app_wm || "selkies"] && !wms[probeInfo.app_wm || "selkies"].available ? " (not installed: Selkies' own is used)" : ""));
        Object.keys(wms).forEach(function (w) {
            if (!wms[w].binary) return;
            row("Applications: " + w + " (optional)", wms[w].available ? "installed" : "not installed (optional host package " + wms[w].binary + ")");
        });
        row("Applications per user (at most)", String(probeInfo.max_apps || "?"));
        renderShimDeps(body, row);
    }
    // docs/SHIMS.md: every loaded shim, the file it came from and its validation result (an invalid file is listed with why it was skipped)
    function renderShimDeps(body, row) {
        if (!ctl || !usable()) return;
        shimsReport().then(function (r) {
            if (!r || !r.ok) { row("Shims", "the broker did not answer", true); return; }
            if (r.engine === false) { row("Shims", "engine not available" + (r.yaml === false ? " (python3-yaml is missing)" : ""), true); return; }
            (r.files || []).forEach(function (f) {
                row("Shim file " + f.file.replace(/^.*\//, "") + " (" + f.source + ")", f.ok ? "valid" + (f.id ? ", id " + f.id : "") + (f.overrides ? ", overrides the shipped one" : "") : "SKIPPED: " + f.error, !f.ok);
            });
            if (!(r.files || []).length) row("Shims", "none found", true);
        }, function () { /* the rows above stay */ });
    }

    function init(e) {
        env = e;
        if (!lib || !global.cockpit) return;
        ctl = lib.create({ onstate: function (st) {
            if (st.phase !== lastPhase) { lastPhase = st.phase; tick(); }
        } });
        watchHandoff();
        loadBarSchema().then(null, function () { /* the bar texts are fetched again when a bar is mounted */ });
        if (global.addEventListener) global.addEventListener("message", onWindowMessage);
        var f = $("selkies-fullscreen"), en = $("selkies-end");
        if (f) f.addEventListener("click", goFullscreen);
        var cp = $("selkies-capture");
        if (cp) cp.addEventListener("click", forceCapture);
        global.document.addEventListener("fullscreenchange", onFsChange);
        global.document.addEventListener("webkitfullscreenchange", onFsChange);
        if (en) en.addEventListener("click", endSession);
        var oc = $("opt-clipboard");
        if (oc) oc.addEventListener("change", clipSettingChanged);
        var dc = $("selkies-disconnect");
        if (dc) dc.addEventListener("click", disconnect);
        // the Streaming and companion fields' change events are bound by the Session form (env.form.bind)
        ["opt-keep", "t-disc", "t-input", "t-life"].forEach(function (id) {
            var e = $(id);
            if (e) e.addEventListener(e.type === "checkbox" ? "change" : "input", function (ev) { if (ev.isTrusted !== false) timersTouched = true; });
        });
        var cs = $("companion-setup");
        if (cs) cs.addEventListener("click", setupCompanion);
        probed = ctl.probe().then(function (r) { probeInfo = r && r.ok ? r : null; startIdleWatcher(); refresh($("target").value); idleNote(); return loadCompanion(); },
                         function () { probeInfo = null; refresh($("target").value); }).then(function () { /* settled */ }, function () { /* settled */ });
        probed.then(function () { if (env.onProbe) env.onProbe(); });     // the Selkies tab and its saved defaults wait for this
    }
    // An application's pop-out ALWAYS connects through the Selkies application path (re-attach or start by id and mode), whatever the
    // Streaming/Source fields say, and only once the probe has answered. Selkies unusable: the reason is shown, nothing else is tried.
    function connectPopoutApp() {
        var po = env && env.popoutApp ? env.popoutApp() : null;
        if (!po) return Promise.resolve();
        return probed.then(function () {
            popoutUsed = true;
            if (!ctl || !usable()) {
                env.setStatus(why(probeInfo ? probeInfo.reason : "not-installed"), "err");
                if (env.setBusy) env.setBusy(false);
                return;
            }
            return connectFromPopout(po).catch(function () { /* reported in the status line */ });
        });
    }

    global.GuacSelkiesUI = { menuToggled: function (on) { menuOpen = !!on; if (bar) bar.setMenuOpen(menuOpen); }, whenProbed: function () { return probed; }, connectPopoutApp: connectPopoutApp, init: init, refresh: refresh, wants: wants, usable: usable, connect: connect, disconnect: disconnect,
                             active: function () { return isActive; }, _onCapEvent: onCapEvent, capture: forceCapture, renderDeps: renderDeps,
                             reprobe: function () { return ctl ? ctl.probe().then(function (r) { probeInfo = r && r.ok ? r : null; refresh($("target").value); return loadCompanion(); }) : Promise.resolve(); },
                             _wording: wording, _onStreamClose: onStreamClose, _seed: function (o) { if (o.curApp !== undefined) curApp = o.curApp; if (o.active !== undefined) { isActive = !!o.active; intentional = !o.active; } }, _onTargetClosed: onTargetClosed, _onWindowMessage: onWindowMessage, _openWindowPopout: openWindowPopout, _startWinWatch: startWinWatch, _popoutHash: popoutHash, whenBarSchema: loadBarSchema, mountAppBar: mountAppBar, unmountAppBar: unmountAppBar, appBar: function () { return bar; }, connectApp: connectApp, openApp: openApp, appOpenIn: appOpenIn, appPopoutName: appPopoutName, _takeHandoff: takeHandoff, stopSession: stopSession, currentApp: function () { return curApp; },
                             runningApps: function () { return probeInfo && probeInfo.apps ? probeInfo.apps : []; },
                             hostFacts: function () {
                                 var w = (probeInfo && probeInfo.app_wms) || {};
                                 return { "selkies.usable": usable(), "companion.mapped": companionMapped(),
                                          "wm.openbox": !!(w.openbox && w.openbox.available), "wm.matchbox": !!(w.matchbox && w.matchbox.available) };
                             },
                             installed: function () { return !!(probeInfo && probeInfo.installed); }, desktopRunning: desktopRunning, modeInfo: modeInfo, readStreamSettings: readStreamSettings,
                             companionWanted: companionWanted, listRows: listRows, shimsFor: shimsFor, shimsReport: shimsReport, setTimersOf: setTimersOf, timersFromMinutes: timersFromMinutes,
                             _state: function () { return ctl ? ctl.state() : null; } };
})(window);
