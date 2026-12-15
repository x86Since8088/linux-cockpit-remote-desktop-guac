// SPDX-License-Identifier: BSD-3-Clause
//
// popout-close.js -- the ONE place that knows how a pop-out window closes (1.20.2). Every pop-out kind (an application window
// "edy-rdp-app-<sid>", the desktop mirror "edy-seat-*", a virtual monitor "edy-monitor-*") is opened through GuacPopoutClose.open() so
// that its opener keeps a handle by name in one registry, and a pop-out whose target ended asks GuacPopoutClose.closeSelf() to close it.
// The ladder, stopping at the first step that works:
//   1. close the TOP-LEVEL browsing context (window.top when it is same-origin, else this window; window.close() inside an iframe is
//      a no-op, and a browser may refuse a close it does not consider script-closable);
//   2. ask whoever holds the window handle (the opener; after the opener page was reloaded window.opener is null, so any other
//      same-origin plugin page over a BroadcastChannel) to close it: a window.open handle can always close its own window. Same origin
//      only, and only the plugin's own window names are touched;
//   3. only then the caller's "ended" view (it offers Close window and Launch again).
// Nothing else in the plugin calls window.close() on a pop-out.
(function (global) {
    "use strict";
    var NAME_RE = /^(edy-rdp-app|edy-seat|edy-monitor)-[A-Za-z0-9_-]{1,80}$/, APP_PREFIX = "edy-rdp-app-", CHANNEL = "edy-rdp-popout-ctl";
    var windows = {}, channel = null, installed = false, isPopout = false;

    // ---- the registry: every pop-out this page opened, by name ---------------------------------------------------------------
    function open(url, name, features) {
        var w = global.open(url, name, features);
        if (w) windows[name] = w;
        return w;
    }
    function register(name, w) { if (name && w) windows[name] = w; return w; }
    function get(name) { var w = windows[name]; if (w && w.closed) { delete windows[name]; return null; } return w || null; }
    function forget(name) { delete windows[name]; }

    // ---- step 1 ----------------------------------------------------------------------------------------------------------
    function topWindow() {
        try {
            var t = global.top;
            if (t && t !== global && t.location && global.location && t.location.origin === global.location.origin) return t;
        } catch (e) { /* cross-origin top: this window */ }
        return global;
    }
    function closeTopLevel() { topWindow().close(); }
    function isClosed() { var t = topWindow(); return !!t.closed || !!global.closed; }

    // ---- step 2: the asking side (a pop-out) -------------------------------------------------------------------------------
    function askHolder(sid) {
        var msg = { edyRdp: "app-close-me", sid: String(sid || ""), name: String(global.name || "") };
        var op = global.opener;
        try {
            if (op && !op.closed && global.location && global.location.origin) { op.postMessage(msg, global.location.origin); return true; }   // the opener's own origin only
        } catch (e) { /* fall through to the channel */ }
        try {
            if (typeof global.BroadcastChannel === "function") { var ch = new global.BroadcastChannel(CHANNEL); ch.postMessage(msg); ch.close(); return true; }
        } catch (e) { /* nobody to ask */ }
        return false;
    }

    // ---- the whole ladder --------------------------------------------------------------------------------------------------
    // o: {sid, closeWindow (override of step 1), windowClosed, closeCheckMs, openerCloseMs, onKept(askAgain)}: onKept runs when the
    // browser kept the window (step 3); its argument closes again (step 1 and 2 once more, e.g. from a button click).
    function closeSelf(o) {
        o = o || {};
        var closed = o.windowClosed || isClosed, wait = o.closeCheckMs != null ? o.closeCheckMs : 400, wait2 = o.openerCloseMs != null ? o.openerCloseMs : 500;
        var again = function () { try { (o.closeWindow || closeTopLevel)(); } catch (e) { /* refused */ } askHolder(o.sid); };
        try { (o.closeWindow || closeTopLevel)(); } catch (e) { /* refused: the next step */ }
        global.setTimeout(function () {
            if (closed()) return;
            if (!askHolder(o.sid)) { if (o.onKept) o.onKept(again); return; }
            global.setTimeout(function () { if (!closed() && o.onKept) o.onKept(again); }, wait2);
        }, wait);
    }

    // ---- step 2: the holding side (any non-pop-out plugin page) ------------------------------------------------------------
    // Returns true when a window was closed. A name that is not a plugin pop-out name, or a sid that does not belong to it, is ignored.
    function handleCloseRequest(d) {
        if (!d || typeof d.name !== "string" || !NAME_RE.test(d.name) || (d.sid != null && typeof d.sid !== "string")) return false;
        if (d.name.indexOf(APP_PREFIX) === 0 && d.sid) {
            var key = d.name.slice(APP_PREFIX.length);
            if (key !== d.sid && key.indexOf(d.sid + "-") !== 0 && key.indexOf("launch-") !== 0) return false;     // <sid> or <sid>-<window key>
        }
        try {
            var w = get(d.name);
            if (w) { w.close(); forget(d.name); return true; }
            if (isPopout) return false;                        // a pop-out closes only the windows it opened itself (its registry), never re-acquires by name
            if (typeof global.open !== "function") return false;
            w = global.open("", d.name);                       // the same name: the existing window (a reload lost the handle), never a navigation
            if (!w) return false;
            var existing = false;
            try { existing = String(w.location.href) !== "about:blank"; } catch (e) { existing = true; }   // cross-origin = a real page
            w.close();                                         // the real pop-out, or the blank one this call just created
            return existing;
        } catch (e) { return false; }
    }
    function onMessage(ev) {
        if (!global.location || !ev || ev.origin !== global.location.origin) return;       // same origin only
        var d = ev.data;
        if (d && typeof d === "object" && d.edyRdp === "app-close-me") handleCloseRequest(d);
    }
    // popout: this page is itself a pop-out (it never closes other windows).
    function install(o) {
        if (installed) return;
        installed = true; isPopout = !!(o && o.popout);
        if (isPopout) return;
        if (global.addEventListener) global.addEventListener("message", onMessage);
        try {
            if (typeof global.BroadcastChannel === "function") {
                channel = new global.BroadcastChannel(CHANNEL);
                if (typeof channel.unref === "function") channel.unref();              // (a test runner must be able to exit)
                channel.onmessage = function (ev) { var d = ev && ev.data; if (d && d.edyRdp === "app-close-me") handleCloseRequest(d); };
            }
        } catch (e) { channel = null; }
    }
    function reset() { windows = {}; installed = false; isPopout = false; if (channel) { try { channel.close(); } catch (e) { /* gone */ } channel = null; } }

    global.GuacPopoutClose = { open: open, register: register, get: get, forget: forget, topWindow: topWindow, closeTopLevel: closeTopLevel,
        askHolder: askHolder, closeSelf: closeSelf, handleCloseRequest: handleCloseRequest, onMessage: onMessage, install: install, _reset: reset, NAME_RE: NAME_RE };
})(typeof window !== "undefined" ? window : globalThis);
