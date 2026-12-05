// SPDX-License-Identifier: BSD-3-Clause
//
// selkies-shim.js -- runs INSIDE the Selkies web client's iframe (package guac-rdp-selkies).
//
// The Selkies client builds its own WebSocket URL (wss://<host><dir>/api/websockets) and has no
// setting for another transport. This replaces window.WebSocket for exactly that URL with an
// object that streams through the plugin page's broker stream (window.parent.GuacSelkies), which
// holds the per-session key. The client files are otherwise used unmodified.
//
// This file never sees the key, the session handle or the upstream password: it only hands the
// client's messages to the parent and the parent's messages to the client. Every other
// WebSocket (none today) is left native.
(function () {
    "use strict";
    var Native = window.WebSocket;
    var enc = new TextEncoder(), dec = new TextDecoder();

    function parentApi() {
        try { return window.parent !== window && window.parent.GuacSelkies; } catch (e) { return null; }
    }

    class BrokerWebSocket extends EventTarget {
        constructor(url, protocols) {
            super();
            var self = this;
            this.url = String(url); this.binaryType = "blob"; this.readyState = 0;
            this.bufferedAmount = 0; this.protocol = ""; this.extensions = "";
            this._queue = [];
            var u = new URL(this.url);
            var protos = protocols === undefined ? [] : (Array.isArray(protocols) ? protocols : [protocols]);
            var api = parentApi();
            if (!api) { setTimeout(function () { self._fail("no-broker"); }, 0); return; }
            this._s = api.openStream("/api/websockets" + u.search, protos.join(", "), {
                open: function () { self.readyState = 1; self._emit("open"); self._flush(); },
                message: function (type, payload) {
                    if (self.readyState !== 1) return;
                    if (type === 1) self._emit("message", { data: dec.decode(payload) });
                    else {
                        // The payload was built in the PARENT realm. Copy it into this realm's buffer type:
                        // the client tests `data instanceof ArrayBuffer`, which is false across realms.
                        var copy = new Uint8Array(payload.length);
                        copy.set(payload);
                        self._emit("message", { data: self.binaryType === "arraybuffer" ? copy.buffer : new Blob([copy]) });
                    }
                },
                close: function (info) { self._closed(info); }
            });
            // pagehide: close the stream so the broker drops the connection at once
            window.addEventListener("pagehide", function () { self.close(); });
        }
        _emit(type, init) {
            var e = new Event(type);
            if (init) Object.keys(init).forEach(function (k) { e[k] = init[k]; });
            var h = this["on" + type];
            if (typeof h === "function") { try { h.call(this, e); } catch (x) { setTimeout(function () { throw x; }); } }
            this.dispatchEvent(e);
        }
        _fail(reason) { this._closed({ code: 1006, reason: reason, wasClean: false }); }
        _closed(info) {
            if (this.readyState === 3) return;
            var wasOpen = this.readyState === 1 || this.readyState === 2;
            this.readyState = 3;
            if (!wasOpen) this._emit("error");
            this._emit("close", { code: info.code || 1006, reason: info.reason || "", wasClean: !!info.wasClean });
        }
        _flush() {
            var q = this._queue; this._queue = [];
            for (var i = 0; i < q.length; i++) this._send(q[i]);
        }
        _send(d) {
            var s = this._s;
            if (typeof d === "string") s.send(1, enc.encode(d));
            else if (d instanceof ArrayBuffer) s.send(2, new Uint8Array(d));
            else if (ArrayBuffer.isView(d)) s.send(2, new Uint8Array(d.buffer, d.byteOffset, d.byteLength));
            else if (typeof Blob !== "undefined" && d instanceof Blob) {
                var self = this;
                d.arrayBuffer().then(function (b) { if (self.readyState === 1) s.send(2, new Uint8Array(b)); });
            }
        }
        send(d) {
            if (this.readyState === 0) throw new DOMException("not open", "InvalidStateError");
            if (this.readyState !== 1) return;
            this._send(d);
        }
        close() {
            if (this.readyState >= 2) return;
            var wasOpen = this.readyState === 1;
            this.readyState = 2;
            try { if (this._s) this._s.close(); } catch (e) { /* already closed */ }
            if (!wasOpen) this._closed({ code: 1000, reason: "", wasClean: true });
        }
    }
    [["CONNECTING", 0], ["OPEN", 1], ["CLOSING", 2], ["CLOSED", 3]].forEach(function (p) {
        BrokerWebSocket[p[0]] = p[1]; BrokerWebSocket.prototype[p[0]] = p[1];
    });

    function Shim(url, protocols) {
        var u;
        try { u = new URL(url, window.location.href); } catch (e) { u = null; }
        if (u && u.host === window.location.host && /\/api\/websockets$/.test(u.pathname))
            return new BrokerWebSocket(url, protocols);
        return protocols === undefined ? new Native(url) : new Native(url, protocols);
    }
    Shim.prototype = Native.prototype;
    ["CONNECTING", "OPEN", "CLOSING", "CLOSED"].forEach(function (k) { Shim[k] = Native[k]; });
    window.WebSocket = Shim;
})();
