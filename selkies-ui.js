// SPDX-License-Identifier: BSD-3-Clause
//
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
    var superseded = false;      // another window/tab of this user took the desktop; we do NOT re-attach on our own
    var SUPERSEDED_TEXT = "This Selkies desktop was opened in another window or tab";
    var REASONS = {
        "not-installed": "Selkies is not installed on this host.",
        "client-version-mismatch": "The installed Selkies and the web client shipped with this plugin differ in version.",
        "unpinned-version": "The installed Selkies is not the release this plugin is built for.",
        "start-failed": "Your Selkies session could not be started.",
        "not-ready": "Your Selkies session did not come up in time.",
        "denied": "The session was refused (it ended or expired). Connect again.",
        "upstream": "The Selkies session did not answer.",
        "no-companion": "The separate account is not set up yet. Use Set up separate account in the Session window."
    };
    function $(id) { return env.$(id); }
    function why(code) { return REASONS[code] || ("Selkies is unavailable (" + code + ")."); }

    function usable() { return !!(probeInfo && probeInfo.installed && probeInfo.usable); }

    // What Guacamole does for each Session target (the option text names it), and which targets Selkies can serve.
    var GUAC_LABEL = {
        isolated: "Guacamole \u2014 GNOME Remote Login (RDP)",
        virtual: "Guacamole (RDP)", console: "Guacamole (RDP)", greeter: "Guacamole (RDP)", remote: "Guacamole (RDP)",
        "wayland-vnc": "Guacamole (VNC)", vnc: "Guacamole (VNC)"
    };
    var chosen = {};      // the engine picked per Session target, kept while this page is open
    // refresh the Streaming field for the currently selected Session target. The select is never disabled as a
    // whole: Guacamole is always selectable, Selkies only where it can run (its option says why when it cannot).
    function refresh(target) {
        if (!env) return;
        var wrap = $("streamwrap"), sel = $("streaming"), note = $("streamnote");
        if (!wrap) return;
        if (!probeInfo || !probeInfo.installed) { wrap.hidden = true; return; }   // not installed: no choice at all
        wrap.hidden = false;
        var isolated = target === "isolated", ok = isolated && usable();
        if (!Object.prototype.hasOwnProperty.call(chosen, target)) chosen[target] = sel.value;
        var og = sel.querySelector('option[value="guac"]'), os = sel.querySelector('option[value="selkies"]');
        og.disabled = false;
        og.textContent = GUAC_LABEL[target] || "Guacamole";
        os.disabled = !ok;
        os.textContent = ok ? "Selkies \u2014 separate private desktop"
            : !isolated ? "Selkies \u2014 Isolated session only"
            : "Selkies \u2014 unavailable: " + why(probeInfo.reason).replace(/\.$/, "");
        sel.disabled = false;
        sel.value = (chosen[target] === "selkies" && ok) ? "selkies" : "guac";    // a disabled choice falls back to Guacamole
        var text = !isolated ? "" : (!ok ? why(probeInfo.reason)
            : sel.value === "selkies" ? "A separate private desktop (not GNOME), streamed over this Cockpit connection." : "");
        if (isActive && text) text += " ";
        if (isActive) text += "A change applies on the next Connect.";
        note.textContent = text;
        refreshCompanion(target);
    }

    // ---- "Use companion account" (a separate account <you>-selkies; the broker maps your uid to it) -------------------
    function companionName() { return companionInfo && companionInfo.name ? companionInfo.name : "<you>-selkies"; }
    function companionMapped() { return !!(companionInfo && companionInfo.mapped); }
    // the toggle is ON and applies to this target + engine: the desktop will run as the companion
    function companionWanted(target) {
        var cb = env && $("opt-companion"), sel = env && $("streaming");
        return !!cb && cb.checked && lib.companionApplies(target, sel ? sel.value : "guac").ok;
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
    function refreshCompanion(target) {
        var wrap = env && $("companionwrap");
        if (!wrap) return;
        var cb = $("opt-companion"), note = $("companionnote"), setup = $("companionsetup");
        if (!probeInfo || !probeInfo.installed) { wrap.hidden = true; setup.hidden = true; return; }
        wrap.hidden = false;
        var sel = $("streaming"), ap = lib.companionApplies(target, sel ? sel.value : "guac");
        cb.disabled = !ap.ok || isActive;
        note.textContent = ap.ok ? "(" + companionName() + ", isolated from your session)" : ap.reason;
        var need = ap.ok && cb.checked && !companionMapped();
        setup.hidden = !need;
        if (need) {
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
        if (superseded) setBar(SUPERSEDED_TEXT + ".");
        else if (st.phase === "error") setBar("Session key problem: " + why(st.error));
        else setBar("Connected. Session key renews in " + fmt(Math.max(0, st.ttlMs / 2 - (st.ttlMs - st.expInMs)))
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
    function randomNonce() {
        var a = new Uint8Array(24); global.crypto.getRandomValues(a);
        return btoa(String.fromCharCode.apply(null, a)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");
    }
    function closeBridge() {
        if (msgListener) { global.removeEventListener("message", msgListener); msgListener = null; }
        if (bridge) { bridge.close(); bridge = null; }
    }
    // ---- mouse capture (Pointer Lock inside the frame; see selkies-shell.js) --------------------------
    var capNonce = null, CAP_EVENTS = { locked: 1, released: 1, "esc-hold": 1, needclick: 1, "needclick-auto": 1, failed: 1, keylock: 1, nokeylock: 1 };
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
        if (ev === "locked") { if (cap.locked) cap.locked(); else { cap.captured(); cap.keyLock(); } }
        else if (ev === "released" || ev === "esc-hold") cap.keyUnlock();
        else if (ev === "needclick-auto") cap.toast(cap.CLICK_TEXT);
        else if (ev === "needclick") cap.toast("Click the desktop to capture the mouse");
        else if (ev === "failed") cap.toast("The browser refused to capture the mouse", "err");
    }
    function onFsChange() {
        var fe = global.document.fullscreenElement || global.document.webkitFullscreenElement;   // the wrapper, or the whole page in a pop-out
        toCap("fullscreen", { on: !!(fe && frame && (fe === frame || fe.contains(frame))) });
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
        bar.appendChild(fsBtn("selkies-fs-disconnect", "Disconnect", "Close the stream; your Selkies desktop keeps running for the idle limit", false, disconnect));
        bar.appendChild(fsBtn("selkies-fs-end", "End session", "Stop your Selkies desktop and everything running in it", true, endSession));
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
        f.title = "Selkies desktop";
        f.setAttribute("sandbox", "allow-scripts allow-pointer-lock");
        f.setAttribute("allow", "clipboard-read; clipboard-write; fullscreen; autoplay");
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
                    onStreamOpen: onStreamOpen, onStreamClose: onStreamClose,
                    onViolation: function (why) { setBar("The Selkies frame misbehaved (" + why + "); connection closed."); env.setStatus("Selkies frame closed: " + why, "err"); }
                });
                f.contentWindow.postMessage({ selkiesInit: 1 }, "*", [ch.port2]);   // "*": an opaque origin cannot be named
                ch.port1.postMessage(boot);
            }).catch(function (e) { env.setStatus("Could not load the Selkies client: " + (e && e.message), "err"); finish(true); });
        };
        global.addEventListener("message", msgListener);
        // socket_worker=false: the client would otherwise open its WebSocket in a Worker, where the shim cannot reach it.
        f.src = "../guac-rdp-selkies/index.html?socket_worker=false#" + nonce;
        wrap = buildWrap(f);
        box.appendChild(wrap);
    }

    function onStreamOpen() {
        tries = 0;
        if (reconnectTimer) { global.clearTimeout(reconnectTimer); reconnectTimer = null; }
        env.setStatus("Selkies desktop connected.");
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
        p.textContent = SUPERSEDED_TEXT + ". It is shown there now; this page has stopped streaming so the two do not fight over it.";
        b.type = "button"; b.id = "selkies-takeback"; b.className = "sec"; b.textContent = "Take it back";
        b.addEventListener("click", takeBack);
        n.appendChild(p); n.appendChild(b); box.appendChild(n);
        setBar(SUPERSEDED_TEXT + ".");
        env.setStatus(SUPERSEDED_TEXT + ".");
    }
    function takeBack() {
        if (!isActive || !superseded) return;
        superseded = false; tries = 0;
        $("display").innerHTML = "";
        env.setStatus("Taking this Selkies desktop back…");
        ctl.takeBack();
        var p = ctl.state().haveKey ? Promise.resolve() : ctl.begin();
        p.then(function () { if (isActive && !intentional) showFrame(); },
               function (e) { env.setStatus("Could not take it back: " + why(e && e.message), "err"); finish(false); });
    }
    function onStreamClose(info) {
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
        var text = "Your Selkies desktop was logged off.";
        setBar(text);
        finish(false);
        env.setStatus(text + " Press Connect to start it again.");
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

    function connect() {
        var tgt = $("target").value;
        if (companionWanted(tgt) && !companionMapped()) {          // the toggle is on but there is no account yet: set it up first
            refreshCompanion(tgt);
            env.setStatus("Set up the separate account first (Session window), then press Connect.", "err");
            var d0 = global.document && global.document.getElementById("sessioncard");
            if (d0 && !d0.open && d0.showModal) d0.showModal();
            return Promise.resolve();
        }
        ctl.setMode(companionWanted(tgt) ? "companion" : "login");
        intentional = false; isActive = true; tries = 0; superseded = false;
        var dlg = global.document && global.document.getElementById("sessioncard");   // get the Session modal out of the way
        if (dlg && dlg.open && dlg.close) dlg.close();
        env.setStatus("Starting your Selkies desktop… (the first start takes a few seconds)");
        $("selkies-bar").hidden = false; setBar("Starting…");
        env.setBusy(true);
        refresh("isolated");
        return ctl.begin().then(function () {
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
        if (release !== false) ctl.release();
        var bar = $("selkies-bar"); if (bar) bar.hidden = true;
        env.setBusy(false);
        refresh($("target").value);
    }
    function disconnect() {
        env.setStatus("Disconnected. Your Selkies desktop keeps running; it is stopped after the idle limit, or press End session.");
        finish(true);
    }
    function endSession() {
        env.setStatus("Ending your Selkies session…");
        intentional = true;
        return ctl.end().then(function () { finish(false); env.setStatus("Selkies session ended."); });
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
    }

    function init(e) {
        env = e;
        if (!lib || !global.cockpit) return;
        ctl = lib.create({ onstate: function (st) {
            if (st.phase !== lastPhase) { lastPhase = st.phase; tick(); }
        } });
        var f = $("selkies-fullscreen"), en = $("selkies-end");
        if (f) f.addEventListener("click", goFullscreen);
        var cp = $("selkies-capture");
        if (cp) cp.addEventListener("click", forceCapture);
        global.document.addEventListener("fullscreenchange", onFsChange);
        global.document.addEventListener("webkitfullscreenchange", onFsChange);
        if (en) en.addEventListener("click", endSession);
        var dc = $("selkies-disconnect");
        if (dc) dc.addEventListener("click", disconnect);
        var sel = $("streaming");
        if (sel) sel.addEventListener("change", function () { chosen[$("target").value] = sel.value; refresh($("target").value); });
        var cb = $("opt-companion"), cs = $("companion-setup");
        if (cb) cb.addEventListener("change", function () { refreshCompanion($("target").value); });
        if (cs) cs.addEventListener("click", setupCompanion);
        ctl.probe().then(function (r) { probeInfo = r && r.ok ? r : null; refresh($("target").value); return loadCompanion(); },
                         function () { probeInfo = null; refresh($("target").value); });
    }

    global.GuacSelkiesUI = { init: init, refresh: refresh, wants: wants, usable: usable, connect: connect, disconnect: disconnect,
                             active: function () { return isActive; }, _onCapEvent: onCapEvent, capture: forceCapture, renderDeps: renderDeps,
                             reprobe: function () { return ctl ? ctl.probe().then(function (r) { probeInfo = r && r.ok ? r : null; refresh($("target").value); return loadCompanion(); }) : Promise.resolve(); },
                             companionWanted: companionWanted,
                             _state: function () { return ctl ? ctl.state() : null; } };
})(window);
