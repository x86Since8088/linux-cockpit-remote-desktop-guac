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
    var REASONS = {
        "not-installed": "Selkies is not installed on this host.",
        "client-version-mismatch": "The installed Selkies and the web client shipped with this plugin differ in version.",
        "unpinned-version": "The installed Selkies is not the release this plugin is built for.",
        "start-failed": "Your Selkies session could not be started.",
        "not-ready": "Your Selkies session did not come up in time.",
        "denied": "The session was refused (it ended or expired). Connect again.",
        "upstream": "The Selkies session did not answer."
    };
    function $(id) { return env.$(id); }
    function why(code) { return REASONS[code] || ("Selkies is unavailable (" + code + ")."); }

    function usable() { return !!(probeInfo && probeInfo.installed && probeInfo.usable); }

    // refresh the Streaming field for the currently selected Session target
    function refresh(target) {
        if (!env) return;
        var wrap = $("streamwrap"), sel = $("streaming"), note = $("streamnote");
        if (!wrap) return;
        if (!probeInfo || !probeInfo.installed) { wrap.hidden = true; return; }   // not installed: no choice at all
        wrap.hidden = false;
        var isolated = target === "isolated";
        sel.disabled = !isolated || !usable() || isActive;
        if (!isolated) note.textContent = "Selkies is only offered for the Isolated desktop; this session uses Guacamole.";
        else if (!usable()) note.textContent = why(probeInfo.reason);
        else note.textContent = sel.value === "selkies"
            ? "A separate private desktop (not GNOME), streamed over this Cockpit connection."
            : "";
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
        if (st.phase === "error") setBar("Session key problem: " + why(st.error));
        else setBar("Connected. Session key renews in " + fmt(Math.max(0, st.ttlMs / 2 - (st.ttlMs - st.expInMs)))
                    + " (renewed " + st.renewals + "x)");
    }

    function showFrame() {
        var box = $("display");
        box.innerHTML = "";
        frame = document.createElement("iframe");
        frame.className = "selkies-frame"; frame.id = "selkies-frame";
        frame.title = "Selkies desktop";
        frame.setAttribute("allow", "clipboard-read; clipboard-write; fullscreen");
        // socket_worker=false: the client would otherwise open its WebSocket in a Worker, where the shim cannot reach it.
        frame.src = "../guac-rdp-selkies/index.html?socket_worker=false";
        box.appendChild(frame);
    }

    function onStreamOpen() {
        tries = 0;
        if (reconnectTimer) { global.clearTimeout(reconnectTimer); reconnectTimer = null; }
        env.setStatus("Selkies desktop connected.");
    }
    function onStreamClose(info) {
        if (!isActive || intentional) return;
        if (reconnectTimer) return;
        // grace period: the Selkies client reconnects by itself; only reload its frame when it does not
        reconnectTimer = global.setTimeout(function () {
            reconnectTimer = null;
            if (!isActive || intentional) return;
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
                // a refused attach means the handle/key is gone: begin() mints new ones (and restarts a stopped unit)
                var st = ctl.state();
                var p = st.haveKey ? Promise.resolve() : ctl.begin();
                p.then(function () { if (isActive && !intentional) showFrame(); },
                       function (e) { setBar("Could not reconnect: " + why(e && e.message)); onStreamClose(info); });
            }, delay);
        }, 3000);
    }

    function connect() {
        intentional = false; isActive = true; tries = 0;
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
        isActive = false; intentional = true;
        if (tickTimer) { global.clearInterval(tickTimer); tickTimer = null; }
        if (reconnectTimer) { global.clearTimeout(reconnectTimer); reconnectTimer = null; }
        if (frame && frame.parentNode) frame.parentNode.removeChild(frame);
        frame = null;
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
        row("Offered in the Session modal", usable() ? "yes" : "no" + (probeInfo.reason ? " (" + probeInfo.reason + ")" : ""), !usable());
    }

    function init(e) {
        env = e;
        if (!lib || !global.cockpit) return;
        ctl = lib.create({ onstate: function (st) {
            if (st.phase !== lastPhase) { lastPhase = st.phase; tick(); }
        } });
        // The ONLY thing the Selkies iframe can reach: open a stream. No key, no handle, no state.
        global.GuacSelkies = Object.freeze({
            openStream: function (path, protocols, h) {
                return ctl.openStream(path, protocols, {
                    open: function () { onStreamOpen(); h.open(); },
                    message: h.message,
                    close: function (info) { h.close(info); onStreamClose(info); }
                });
            }
        });
        var f = $("selkies-fullscreen"), en = $("selkies-end");
        if (f) f.addEventListener("click", function () {
            if (frame && frame.requestFullscreen) frame.requestFullscreen().catch(function () {});
        });
        if (en) en.addEventListener("click", endSession);
        var dc = $("selkies-disconnect");
        if (dc) dc.addEventListener("click", disconnect);
        var sel = $("streaming");
        if (sel) sel.addEventListener("change", function () { refresh($("target").value); });
        ctl.probe().then(function (r) { probeInfo = r && r.ok ? r : null; refresh($("target").value); },
                         function () { probeInfo = null; refresh($("target").value); });
    }

    global.GuacSelkiesUI = { init: init, refresh: refresh, wants: wants, connect: connect, disconnect: disconnect,
                             active: function () { return isActive; }, renderDeps: renderDeps,
                             reprobe: function () { return ctl ? ctl.probe().then(function (r) { probeInfo = r && r.ok ? r : null; refresh($("target").value); }) : Promise.resolve(); },
                             _state: function () { return ctl ? ctl.state() : null; } };
})(window);
