// SPDX-License-Identifier: BSD-3-Clause
//
// selkies-shell.js -- the ONE inline script of selkies-web/index.html (the Selkies client's own
// iframe document). edy-rdp-selkies-client-refresh.py inlines this file verbatim and pins its SHA-256
// in the package's Content-Security-Policy, so nothing else can run as a script here except what
// this file loads from blob: URLs.
//
// The frame is SANDBOXED: <iframe sandbox="allow-scripts"> with NO allow-same-origin. Its origin is
// opaque, so it cannot touch window.parent / window.top / cockpit, cookies or real storage, and
// cockpit-ws's Cross-Origin-Resource-Policy: same-origin blocks every subresource it would load by
// URL. So everything arrives through ONE MessageChannel port the parent page hands over:
//
//   1. this script posts {selkiesReady: <nonce from #fragment>} to the parent (target origin pinned
//      to the document URL's real origin);
//   2. the parent answers with a port; only a message whose event.source is window.parent and whose
//      origin is that real origin is accepted, once;
//   3. the parent sends {t:"boot", modules, styles, entry}: the (hash-verified) client files. Each
//      module is rewritten so its relative imports point at blob: URLs of its dependencies, then
//      imported in order; stylesheets become <style> elements;
//   4. window.WebSocket for the client's one URL (/api/websockets) is replaced by an object that
//      speaks {open, send, close} over the port. The key, the session handle, the cockpit channel
//      and the broker stay in the parent. The upstream password never leaves the root broker.
//
// Real localStorage/sessionStorage/document.cookie throw in an opaque origin, and the client uses
// them for its settings, so in-memory stand-ins are installed first (nothing persists, nothing leaks).
(function () {
    "use strict";

    var enc = new TextEncoder(), dec = new TextDecoder();
    var MAX_MSG = 8 * 1024 * 1024;

    // ---- pure helpers (unit-tested in node: tests/js/selkies_shell.test.js) ------------------------
    function memStorage() {
        var m = Object.create(null);
        return {
            getItem: function (k) { k = String(k); return k in m ? m[k] : null; },
            setItem: function (k, v) { m[String(k)] = String(v); },
            removeItem: function (k) { delete m[String(k)]; },
            clear: function () { m = Object.create(null); },
            key: function (i) { return Object.keys(m)[i] === undefined ? null : Object.keys(m)[i]; },
            get length() { return Object.keys(m).length; }
        };
    }
    function dirname(p) { var i = p.lastIndexOf("/"); return i < 0 ? "" : p.slice(0, i + 1); }
    function resolve(from, rel) {            // "assets/main.js" + "./x.js" -> "assets/x.js" (no ".." escape)
        var parts = (dirname(from) + rel).split("/"), out = [];
        parts.forEach(function (s) {
            if (s === "" || s === ".") return;
            if (s === "..") { if (!out.length) throw new Error("path escapes the client root"); out.pop(); return; }
            out.push(s);
        });
        return out.join("/");
    }
    var IMPORT_RE = /(\bfrom\s*|\bimport\s*\(?\s*)(["'`])(\.{1,2}\/[^"'`\n]+)\2/g;
    function depsOf(name, text) {
        var deps = [], m;
        IMPORT_RE.lastIndex = 0;
        while ((m = IMPORT_RE.exec(text)) !== null) deps.push(resolve(name, m[3]));
        return deps;
    }
    // Dependencies first. Throws on a cycle (blob URLs cannot be cyclic) or a missing file.
    function order(modules, entry) {
        var out = [], state = {};
        function visit(n, chain) {
            if (state[n] === 2) return;
            if (state[n] === 1) throw new Error("import cycle: " + chain.concat(n).join(" > "));
            if (!(n in modules)) throw new Error("missing module " + n);
            state[n] = 1;
            depsOf(n, modules[n]).forEach(function (d) { if (d in modules) visit(d, chain.concat(n)); });
            state[n] = 2; out.push(n);
        }
        entry.forEach(function (e) { visit(e, []); });
        return out;
    }
    function rewrite(name, text, urls) {      // replace each relative specifier we know with its blob: URL
        return text.replace(IMPORT_RE, function (all, pre, q, spec) {
            var t = resolve(name, spec);
            return t in urls ? pre + q + urls[t] + q : all;
        });
    }
    var PATH_OK = /^\/api\/websockets(\?[A-Za-z0-9_.=&%~-]{0,256})?$/;

    var api = { memStorage: memStorage, resolve: resolve, depsOf: depsOf, order: order, rewrite: rewrite,
                PATH_OK: PATH_OK };
    if (typeof window === "undefined") {
        if (typeof module !== "undefined" && module.exports) module.exports = api;
        return;
    }

    // ---- 1. storage stand-ins (the real ones throw SecurityError in an opaque origin) -------------
    function defineAll(name, value) {
        try { Object.defineProperty(window, name, { value: value, configurable: true }); } catch (e) { /* keep going */ }
    }
    defineAll("localStorage", memStorage());
    defineAll("sessionStorage", memStorage());
    try {
        Object.defineProperty(document, "cookie", { get: function () { return ""; }, set: function () {}, configurable: true });
    } catch (e) { /* keep going */ }

    // ---- 2. the port, and the WebSocket replacement ------------------------------------------------
    var port = null, nextId = 1, sockets = {};
    var Native = window.WebSocket;

    function send(m, transfer) { if (port) port.postMessage(m, transfer || []); }

    class BrokerWebSocket extends EventTarget {
        constructor(url, protocols) {
            super();
            this.url = String(url); this.binaryType = "blob"; this.readyState = 0;
            this.bufferedAmount = 0; this.protocol = ""; this.extensions = "";
            var u = new URL(this.url);
            var protos = protocols === undefined ? [] : (Array.isArray(protocols) ? protocols : [protocols]);
            this._id = nextId++;
            sockets[this._id] = this;
            var self = this;
            if (!port) { setTimeout(function () { self._closed(1006, "no-broker", false); }, 0); return; }
            send({ t: "open", id: this._id, path: "/api/websockets" + u.search, protocols: protos.join(", ") });
        }
        _emit(type, init) {
            var e = new Event(type);
            if (init) Object.keys(init).forEach(function (k) { e[k] = init[k]; });
            var h = this["on" + type];
            if (typeof h === "function") { try { h.call(this, e); } catch (x) { setTimeout(function () { throw x; }); } }
            this.dispatchEvent(e);
        }
        _closed(code, reason, clean) {
            if (this.readyState === 3) return;
            var wasOpen = this.readyState === 1 || this.readyState === 2;
            this.readyState = 3;
            delete sockets[this._id];
            if (!wasOpen) this._emit("error");
            this._emit("close", { code: code || 1006, reason: reason || "", wasClean: !!clean });
        }
        send(d) {
            if (this.readyState === 0) throw new DOMException("not open", "InvalidStateError");
            if (this.readyState !== 1) return;
            var id = this._id;
            if (typeof d === "string") { send({ t: "send", id: id, kind: 1, data: d }); return; }
            var buf = null;
            if (d instanceof ArrayBuffer) buf = d.slice(0);
            else if (ArrayBuffer.isView(d)) buf = d.buffer.slice(d.byteOffset, d.byteOffset + d.byteLength);
            else if (typeof Blob !== "undefined" && d instanceof Blob) {
                var self = this;
                d.arrayBuffer().then(function (b) { if (self.readyState === 1) send({ t: "send", id: id, kind: 2, data: b }, [b]); });
                return;
            }
            if (buf) send({ t: "send", id: id, kind: 2, data: buf }, [buf]);
        }
        close() {
            if (this.readyState >= 2) return;
            var wasOpen = this.readyState === 1;
            this.readyState = 2;
            send({ t: "close", id: this._id });
            if (!wasOpen) this._closed(1000, "", true);
        }
    }
    [["CONNECTING", 0], ["OPEN", 1], ["CLOSING", 2], ["CLOSED", 3]].forEach(function (p) {
        BrokerWebSocket[p[0]] = p[1]; BrokerWebSocket.prototype[p[0]] = p[1];
    });
    function Shim(url, protocols) {
        var u;
        try { u = new URL(url, window.location.href); } catch (e) { u = null; }
        // the document's REAL host (location.href keeps it even though location.origin is "null")
        if (u && u.host === new URL(window.location.href).host && /\/api\/websockets$/.test(u.pathname))
            return new BrokerWebSocket(url, protocols);
        return protocols === undefined ? new Native(url) : new Native(url, protocols);   // blocked by connect-src anyway
    }
    Shim.prototype = Native.prototype;
    ["CONNECTING", "OPEN", "CLOSING", "CLOSED"].forEach(function (k) { Shim[k] = Native[k]; });
    window.WebSocket = Shim;

    function onPortMessage(ev) {
        var m = ev.data;
        if (!m || typeof m !== "object") return;
        if (m.t === "boot") { boot(m).catch(function (e) { fail("could not start the client: " + (e && e.message)); }); return; }
        var s = sockets[m.id];
        if (!s) return;
        if (m.t === "open") { s.readyState = 1; s._emit("open"); }
        else if (m.t === "msg" && s.readyState === 1) {
            if (m.kind === 1) s._emit("message", { data: String(m.data) });
            else {
                var copy = new Uint8Array(m.data);                       // make it a buffer of THIS realm
                s._emit("message", { data: s.binaryType === "arraybuffer" ? copy.buffer : new Blob([copy]) });
            }
        } else if (m.t === "close") s._closed(m.code, m.reason, m.wasClean);
    }

    // ---- 3. boot: modules and styles from the parent -----------------------------------------------
    function fail(msg) {
        var d = document.createElement("pre");
        d.style.cssText = "color:#f88;background:#111;margin:0;padding:1em;font:13px monospace";
        d.textContent = msg;
        document.body.appendChild(d);
    }
    async function boot(m) {
        if (booted) return;
        booted = true;
        var modules = m.modules, entry = m.entry;
        if (!modules || typeof modules !== "object" || !Array.isArray(entry)) throw new Error("bad boot message");
        (m.styles || []).forEach(function (css) {
            var st = document.createElement("style"); st.textContent = String(css); document.head.appendChild(st);
        });
        document.title = "Selkies";
        window.__SELKIES_DEFER_INITIALIZATION = true;           // what the client's own index.html sets inline
        var urls = {};
        order(modules, entry).forEach(function (n) {
            urls[n] = URL.createObjectURL(new Blob([rewrite(n, String(modules[n]), urls)], { type: "text/javascript" }));
        });
        for (var i = 0; i < entry.length; i++) await import(urls[entry[i]]);
    }

    // ---- 4. the handshake: one port, from the parent only -----------------------------------------
    var booted = false, accepted = false;
    var parentOrigin = new URL(window.location.href).origin;     // the REAL origin of this document's URL
    var nonce = window.location.hash.slice(1);
    window.addEventListener("message", function (ev) {
        if (accepted || ev.source !== window.parent || ev.origin !== parentOrigin) return;
        if (!ev.data || ev.data.selkiesInit !== 1 || !ev.ports || ev.ports.length !== 1) return;
        accepted = true;
        port = ev.ports[0];
        port.onmessage = onPortMessage;
        port.onmessageerror = function () { fail("message error from the parent"); };
    });
    if (/^[A-Za-z0-9_-]{16,64}$/.test(nonce) && window.parent !== window) {
        window.parent.postMessage({ selkiesReady: nonce }, parentOrigin);
    } else {
        fail("This page is only meant to run inside the Remote Desktop plugin.");
    }
})();
