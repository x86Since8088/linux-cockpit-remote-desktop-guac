// SPDX-License-Identifier: BSD-3-Clause
//
// selkies-client.js -- the page side of the optional "Streaming: Selkies" choice.
//
// Talks to the root broker (edy_rdp_selkies_broker.py) over a Cockpit `stream` channel to
// /run/edy-rdp/selkies.sock. Everything credential-like lives in a CLOSURE of this file:
//
//   * the session handle and the random per-session KEY are never written to a cookie,
//     localStorage/sessionStorage, a URL, the DOM, a log line or a global property. cockpit-ws
//     does not forward cookies to a bridge, so the key rides inside the channel instead.
//   * the Selkies client iframe never sees the key either: it asks this file to open a stream
//     (openStream) and receives only messages.
//   * the key is renewed at half its TTL, re-issued when a renew is refused, and dropped on
//     pagehide.
//
// Wire format (same as the broker): uint32 BE length(type+payload) | uint8 type | payload;
// type 0 = JSON control, 1 = WebSocket text, 2 = WebSocket binary.
//
// Loadable in node (tests/js/selkies_client.test.js): `channelFactory` and `timers` are
// injectable.
(function (global) {
    "use strict";

    var BROKER = "/run/edy-rdp/selkies.sock";
    var MAX_FRAME = 16 * 1024 * 1024;
    var enc = new TextEncoder(), dec = new TextDecoder();

    function frame(type, bytes) {
        var o = new Uint8Array(5 + bytes.length);
        new DataView(o.buffer).setUint32(0, bytes.length + 1);
        o[4] = type;
        o.set(bytes, 5);
        return o;
    }
    function ctrlFrame(obj) { return frame(0, enc.encode(JSON.stringify(obj))); }

    // Incremental frame parser. push(chunk) -> array of {type, payload}; throws on an oversize
    // or malformed length (the caller closes the channel).
    function Deframer() {
        var buf = new Uint8Array(0);
        this.push = function (chunk) {
            if (typeof chunk === "string") chunk = enc.encode(chunk);
            var nb = new Uint8Array(buf.length + chunk.length);
            nb.set(buf); nb.set(chunk, buf.length); buf = nb;
            var out = [];
            for (;;) {
                if (buf.length < 5) break;
                var n = new DataView(buf.buffer, buf.byteOffset).getUint32(0);
                if (n < 1 || n > MAX_FRAME) throw new Error("bad frame length");
                if (buf.length < 4 + n) break;
                out.push({ type: buf[4], payload: buf.slice(5, 4 + n) });
                buf = buf.subarray(4 + n);
            }
            return out;
        };
    }

    function defaultChannel() {
        return global.cockpit.channel({ payload: "stream", unix: BROKER, binary: true });
    }

    // create(opts) -> one streaming controller per page.
    //   opts.channelFactory  () -> cockpit-like channel (default: cockpit.channel to the broker)
    //   opts.setTimeout / clearTimeout / now   injectable clocks
    //   opts.onstate(state)  called on every phase change; state never contains a secret
    function create(opts) {
        opts = opts || {};
        var mkChannel = opts.channelFactory || defaultChannel;
        var setT = opts.setTimeout || function (f, ms) { return global.setTimeout(f, ms); };
        var clrT = opts.clearTimeout || function (t) { return global.clearTimeout(t); };
        var now = opts.now || function () { return Date.now(); };
        var onstate = opts.onstate || function () {};

        // ---- the secrets: closure variables only --------------------------------
        var handle = null, key = null, expMs = 0, ttlMs = 0;
        // ---- everything below is safe to expose ---------------------------------
        var phase = "idle", lastError = "", renewals = 0, reissues = 0, renewTimer = null, failStreak = 0;
        var streams = [];
        var refreshing = null;

        function setPhase(p, err) {
            phase = p;
            if (err !== undefined) lastError = err;
            try { onstate(state()); } catch (e) { /* a UI callback must not break the controller */ }
        }
        function state() {
            return { phase: phase, haveKey: !!key, expInMs: key ? Math.max(0, expMs - now()) : 0,
                     ttlMs: ttlMs, renewals: renewals, reissues: reissues, error: lastError,
                     streams: streams.length };
        }

        // ---- one request/response over a fresh short channel --------------------
        function rpc(req, timeoutMs) {
            return new Promise(function (resolve, reject) {
                var ch, done = false, d = new Deframer(), t;
                function finish(v, err) {
                    if (done) return;
                    done = true; clrT(t);
                    try { ch.close(); } catch (e) { /* already closed */ }
                    err ? reject(err) : resolve(v);
                }
                try { ch = mkChannel(); } catch (e) { reject(e); return; }
                t = setT(function () { finish(null, new Error("broker timeout")); }, timeoutMs || 60000);
                ch.addEventListener("message", function (ev, data) {
                    try {
                        d.push(data).forEach(function (f) {
                            if (f.type === 0) finish(JSON.parse(dec.decode(f.payload)));
                        });
                    } catch (e) { finish(null, e); }
                });
                ch.addEventListener("close", function (ev, o) {
                    finish(null, new Error("broker unreachable" + (o && o.problem ? " (" + o.problem + ")" : "")));
                });
                try { ch.send(ctrlFrame(req)); } catch (e) { finish(null, e); }
            });
        }

        function adopt(r) {                      // a successful issue/renew
            key = r.key; ttlMs = (r.ttl || 600) * 1000;
            expMs = now() + ttlMs;               // measured on OUR clock: the broker's wall clock is not ours
            failStreak = 0;
            scheduleRenew();
        }
        function scheduleRenew() {
            clrT(renewTimer);
            // Renew at half the TTL; the key is only checked when a stream (re)attaches, so a late
            // renew never drops a live stream.
            renewTimer = setT(function () { renewTimer = null; refresh().catch(function () {}); },
                              Math.max(5000, ttlMs / 2));
        }

        function probe() { return rpc({ op: "probe" }, 15000); }

        function begin() {
            setPhase("starting", "");
            return rpc({ op: "start" }, 90000).then(function (r) {
                if (!r || !r.ok) {
                    var why = (r && r.reason) || (r && r.error) || "unavailable";
                    setPhase("error", why); throw new Error(why);
                }
                handle = r.session;
                ttlMs = (r.ttl || 600) * 1000;
                return rpc({ op: "issue", session: handle }, 30000);
            }).then(function (r) {
                if (!r || !r.ok) { setPhase("error", "denied"); throw new Error("denied"); }
                adopt(r); setPhase("ready", "");
                return state();
            });
        }

        // renew; if refused, issue a fresh key from the handle; if THAT is refused the session is gone
        function refresh() {
            if (refreshing) return refreshing;
            if (!handle) return Promise.reject(new Error("no session"));
            var old = key;
            refreshing = (old ? rpc({ op: "renew", key: old }, 30000) : Promise.resolve({ ok: false }))
                .then(function (r) {
                    if (r && r.ok) { renewals++; adopt(r); return; }
                    return rpc({ op: "issue", session: handle }, 30000).then(function (r2) {
                        if (r2 && r2.ok) { reissues++; adopt(r2); return; }
                        throw new Error("denied");
                    });
                }).catch(function (e) {
                    failStreak++;
                    if (failStreak >= 3 || (e && e.message === "denied")) {
                        key = null; clrT(renewTimer);
                        setPhase("error", e && e.message === "denied" ? "denied" : "broker unreachable");
                    } else {
                        clrT(renewTimer); renewTimer = setT(function () { renewTimer = null; refresh().catch(function () {}); }, 5000);
                    }
                    throw e;
                }).then(function () { refreshing = null; setPhase(phase === "error" ? "ready" : phase); },
                        function (e) { refreshing = null; throw e; });
            return refreshing;
        }

        function ensureKey() {
            if (key && expMs - now() > 5000) return Promise.resolve(key);
            return refresh().then(function () { return key; });
        }

        // ---- the stream the Selkies client's WebSocket becomes ---------------------
        // h: {open(), message(type, payload), close({code, reason})}
        function openStream(path, protocols, h) {
            var ch = null, d = new Deframer(), opened = false, closed = false, timer = null;
            var self = {
                send: function (type, bytes) { if (ch && opened && !closed) ch.send(frame(type, bytes)); },
                close: function () { fin(1000, ""); }
            };
            function fin(code, reason) {
                if (closed) return;
                closed = true; clrT(timer);
                var i = streams.indexOf(self); if (i >= 0) streams.splice(i, 1);
                try { if (ch) ch.close(); } catch (e) { /* already closed */ }
                try { h.close({ code: opened ? code : 1006, reason: reason, wasClean: opened && code === 1000 }); } catch (e) { /* handler error */ }
            }
            streams.push(self);
            ensureKey().then(function (k) {
                if (closed) return;
                ch = mkChannel();
                timer = setT(function () { fin(1006, "handshake timeout"); }, 20000);
                ch.addEventListener("message", function (ev, data) {
                    var frames;
                    try { frames = d.push(data); } catch (e) { fin(1002, "protocol error"); return; }
                    frames.forEach(function (f) {
                        if (closed) return;
                        if (f.type === 0) {
                            var m; try { m = JSON.parse(dec.decode(f.payload)); } catch (e) { fin(1002, "protocol error"); return; }
                            if (m && m.ok && !opened) { opened = true; clrT(timer); try { h.open(); } catch (e) { /* handler error */ } }
                            else if (!opened) { fin(1006, (m && m.error) || "refused"); }
                        } else if (opened && (f.type === 1 || f.type === 2)) {
                            try { h.message(f.type, f.payload); } catch (e) { /* handler error */ }
                        }
                    });
                });
                ch.addEventListener("close", function (ev, o) { fin(1006, (o && o.problem) || "closed"); });
                ch.send(ctrlFrame({ op: "attach", key: k, path: path, protocols: protocols || "" }));
            }).catch(function (e) { fin(1006, (e && e.message) || "no key"); });
            return self;
        }

        // ---- ending ---------------------------------------------------------------
        function dropSecrets() {
            clrT(renewTimer); renewTimer = null;
            key = null; handle = null; expMs = 0;
            streams.slice().forEach(function (s) { s.close(); });
        }
        // Disconnect: close the streams and forget the credentials; the desktop keeps running
        // (the broker reaps it after EDY_RDP_SELKIES_IDLE_TTL with no stream).
        function release() { dropSecrets(); setPhase("idle", ""); }
        // End the session itself: the broker stops the unit and revokes everything.
        function end() {
            var h = handle;
            var p = h ? rpc({ op: "stop", session: h }, 60000).catch(function () { return null; }) : Promise.resolve(null);
            dropSecrets();
            return p.then(function (r) { setPhase("idle", ""); return r; });
        }

        if (global.addEventListener) {
            global.addEventListener("pagehide", function () { dropSecrets(); });
        }

        // NOTE: no accessor returns the key or the handle; openStream() is the only consumer.
        return { probe: probe, begin: begin, refresh: refresh, openStream: openStream,
                 release: release, end: end, state: state };
    }

    var api = { create: create, frame: frame, ctrlFrame: ctrlFrame, Deframer: Deframer, BROKER: BROKER };
    if (typeof module !== "undefined" && module.exports) module.exports = api;
    else global.GuacSelkiesLib = api;
})(typeof window !== "undefined" ? window : globalThis);
