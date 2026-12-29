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
        // A random id for THIS page (not a secret, not an authenticator): it lets the broker tell a second
        // page/tab of the same user from this page's own reconnects, so the newest attach can take over.
        var clientId = opts.clientId || (function () {
            var a = new Uint8Array(18);
            if (global.crypto && global.crypto.getRandomValues) global.crypto.getRandomValues(a);
            else for (var i = 0; i < a.length; i++) a[i] = Math.floor(Math.random() * 256);
            return Array.prototype.map.call(a, function (x) { return ("0" + x.toString(16)).slice(-2); }).join("");
        })();
        var mode = "login";          // "companion" runs the desktop as the user's separate account (setMode before begin)
        var app = null;              // see setApp
        var publicId = null;         // the public id of the session begin() reached (the pop-out's sid=)
        var superseded = false;      // the broker told us another page took the desktop: no attach until takeBack()
        var targetEnded = null;      // the broker's explicit `target-closed` event ({sid, win?, why}); never inferred from a dropped connection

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
                     streams: streams.length, superseded: superseded, sid: publicId, target: targetEnded,
                     transport: transport, transportWanted: transportWanted };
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

        function probe() { var h = hostHint(); return rpc(h ? { op: "probe", host: h } : { op: "probe" }, 15000); }
        // The caller's desktops with their timers (administrators: everyone's), and a change of one's timers.
        function list() { return rpc({ op: "list" }, 15000); }
        // The shims (docs/SHIMS.md) matching an application profile (the broker validates it) or the plain desktop of `mode`, and the
        // report of every loaded shim file (Dependencies / Self Tests).
        function shims(app, mode) { return rpc(app ? { op: "shims", app: app } : { op: "shims", mode: mode || "login" }, 15000); }
        function shimsReport() { return rpc({ op: "shims-report" }, 15000); }
        function stopPublic(publicHandle) { return rpc({ op: "stop", public: publicHandle }, 60000); }
        function setTimersOf(publicHandle, timers) { return rpc({ op: "set-timers", public: publicHandle, timers: timers }, 15000); }
        var startTimers = null;      // sent with the next `start` (seconds + keep), then forgotten
        function setTimers(t) { startTimers = t || null; }
        var startConnection = null;  // the Session window's Connection profile ("adaptive" | "lan"), sent with every desktop `start`; the broker allow-lists it
        function setConnection(c) { startConnection = c === "lan" || c === "adaptive" ? c : null; }
        // The Session window's Transport ("websocket" | "webrtc", docs/SELKIES.md "WebRTC transport"), sent with every desktop `start`; the broker allow-lists it
        // and decides (from the Cockpit login and the route, never from this page) whether WebRTC may be used. A running desktop keeps the transport it
        // started with: the reply says which ("transport"), and `transportWanted` when that is not what was asked for.
        var startTransport = null, transport = "websocket", transportWanted = null;
        function setTransport(t) { startTransport = t === "webrtc" || t === "websocket" ? t : null; }
        // The page's host name as a HINT for availability only (an IPv4 literal, else nothing is sent): the broker never takes an address from it.
        function hostHint() {
            var h = global.location && typeof global.location.hostname === "string" ? global.location.hostname : "";
            return /^[0-9.]{7,15}$/.test(h) ? h : "";
        }
        function switchTransport() { return publicId ? rpc({ op: "switch-transport", public: publicId }, 30000) : Promise.reject(new Error("no session")); }
        // The companion account (the broker acts only on the caller's own): status, set up (a few seconds), turn off.
        function companionStatus() { return rpc({ op: "companion-status" }, 15000); }
        function companionEnable() { return rpc({ op: "companion-enable" }, 120000); }
        function companionDisable() { return rpc({ op: "companion-disable" }, 60000); }
        function setMode(m) { mode = m === "companion" ? "companion" : "login"; }
        // One application instead of the desktop (docs/APPS.md): {app: <profile>} starts it from the page's full profile (the broker
        // validates it again), {catalog: <id>} from the administrator's catalog, {resume: <id>} re-attaches to one that is running.
        // null = the desktop. Set before begin(); begin() then asks for that one and everything after it is the same.
        function setApp(a) { app = a || null; }
        // The application bar's operations (docs/APPS.md): act on THIS window's own application session, by its sid (the broker checks the
        // owner). op is one of app-close | app-kill | app-restart | app-log | app-ls | app-get | app-put | app-windows | app-win-focus | app-win-close; the broker answers {ok, ...}.
        var APP_OPS = { "app-close": 1, "app-kill": 1, "app-restart": 1, "app-log": 1, "app-ls": 1, "app-get": 1, "app-put": 1, "app-windows": 1, "app-win-focus": 1, "app-win-close": 1 };
        function appOp(opName, extra, timeoutMs) {
            if (!has(APP_OPS, opName)) return Promise.reject(new Error("unknown operation"));
            if (!publicId) return Promise.reject(new Error("no session"));
            return rpc(Object.assign({}, extra || {}, { op: opName, public: publicId }), timeoutMs || 30000);
        }
        // `target-closed` events are generic: target = {sid, win?}. The page that owns the target decides what closing means.
        var TARGET_WHY = { "app-exited": 1, stopped: 1, idle: 1, lifetime: 1, logoff: 1, "last-window-closed": 1, "dbus-name-lost": 1, "window-closed": 1 };
        function targetOf(m) {
            var t = m && typeof m.target === "object" && m.target ? m.target : null, sid = t && typeof t.sid === "string" ? t.sid : (m && typeof m.sid === "string" ? m.sid : null);
            if (!sid || (publicId && sid !== publicId) || !has(TARGET_WHY, m.why)) return null;      // another session's event, or an unknown reason: ignored
            var out = { sid: sid, why: m.why };
            if (t && typeof t.win === "string") out.win = t.win;
            if (m.keep === true) out.keep = true;                  // the application's lifecycle says: keep the pop-out with the ended message
            return out;
        }

        function begin() {
            superseded = false;
            setPhase("starting", "");
            var req = mode === "companion" ? { op: "start", mode: "companion" } : { op: "start" };
            // {resume: <app id>, sid: <public session id>} re-attaches to EXACTLY that session (the broker checks the owner); without a sid
            // (an old link) it asks for the running session of that application. Never starts anything.
            if (app && app.resume) req = app.sid ? { op: "resume", mode: mode, app: app.resume, public: app.sid } : { op: "resume", mode: mode, app: app.resume };
            else if (app) { req.mode = mode; if (app.app) req.app = app.app; else req.catalog = app.catalog; }
            if (startConnection && !app && req.op === "start") req.connection = startConnection;
            if (startTransport && !app && req.op === "start") { req.transport = startTransport; if (startTransport === "webrtc" && hostHint()) req.host = hostHint(); }
            if (startTimers && !app) { req.timers = startTimers; startTimers = null; }
            return rpc(req, 90000).then(function (r) {
                if (!r || !r.ok) {
                    var why = (r && r.reason) || (r && r.error) || "unavailable";
                    setPhase("error", why); throw new Error(why);
                }
                handle = r.session;
                publicId = typeof r.public === "string" ? r.public : null;
                if (!app) { transport = r.transport === "webrtc" ? "webrtc" : "websocket"; transportWanted = r.transport_wanted === "webrtc" || r.transport_wanted === "websocket" ? r.transport_wanted : null; }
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
            function fin(code, reason, target) {
                if (closed) return;
                closed = true; clrT(timer);
                var i = streams.indexOf(self); if (i >= 0) streams.splice(i, 1);
                try { if (ch) ch.close(); } catch (e) { /* already closed */ }
                try { h.close({ code: opened ? code : 1006, reason: reason, wasClean: opened && code === 1000, target: target || null }); } catch (e) { /* handler error */ }
            }
            streams.push(self);
            if (superseded) {            // never auto-reattach after losing the desktop (that is the ping-pong)
                Promise.resolve().then(function () { fin(4001, "superseded"); });
                return self;
            }
            if (targetEnded) {           // the target is gone (explicit event): nothing to reconnect to
                Promise.resolve().then(function () { fin(4002, "target-closed", targetEnded); });
                return self;
            }
            ensureKey().then(function (k) {
                if (closed) return;
                if (superseded) { fin(4001, "superseded"); return; }
                ch = mkChannel();
                timer = setT(function () { fin(1006, "handshake timeout"); }, 20000);
                ch.addEventListener("message", function (ev, data) {
                    var frames;
                    try { frames = d.push(data); } catch (e) { fin(1002, "protocol error"); return; }
                    frames.forEach(function (f) {
                        if (closed) return;
                        if (f.type === 0) {
                            var m; try { m = JSON.parse(dec.decode(f.payload)); } catch (e) { fin(1002, "protocol error"); return; }
                            if (m && m.superseded === true && opened) {      // the broker's explicit signal
                                superseded = true; setPhase("superseded", "superseded");
                                fin(4001, "superseded"); return;
                            }
                            if (m && m.event === "target-closed" && opened) {     // the explicit signal: the session this stream shows has ended
                                var tg = targetOf(m);
                                if (tg) { targetEnded = tg; setPhase("ended", "target-closed"); fin(4002, "target-closed", tg); return; }
                            }
                            if (m && m.ok && !opened) { opened = true; clrT(timer); try { h.open(); } catch (e) { /* handler error */ } }
                            else if (!opened) { fin(1006, (m && m.error) || "refused"); }
                        } else if (opened && (f.type === 1 || f.type === 2)) {
                            try { h.message(f.type, f.payload); } catch (e) { /* handler error */ }
                        }
                    });
                });
                ch.addEventListener("close", function (ev, o) { fin(1006, (o && o.problem) || "closed"); });
                var areq = { op: "attach", key: k, path: path, protocols: protocols || "", client: clientId };
                if (/^\/api\/webrtc\/signaling\//.test(path) && hostHint()) areq.host = hostHint();      // the page's address, a hint the broker re-checks (never trusted)
                ch.send(ctrlFrame(areq));
            }).catch(function (e) { fin(1006, (e && e.message) || "no key"); });
            return self;
        }

        // ---- ending ---------------------------------------------------------------
        // Best-effort: tell the broker this key is dead (pagehide cannot wait for the answer).
        function revokeKey() {
            if (!key) return;
            var ch;
            try {
                ch = mkChannel();
                ch.send(ctrlFrame({ op: "revoke", key: key }));
                setT(function () { try { ch.close(); } catch (e) { /* gone */ } }, 1500);
            } catch (e) { /* the page is going away */ }
        }
        function dropSecrets(revoke) {
            if (revoke) revokeKey();
            clrT(renewTimer); renewTimer = null;
            key = null; handle = null; expMs = 0; superseded = false; targetEnded = null;
            streams.slice().forEach(function (s) { s.close(); });
        }
        // Disconnect: close the streams and forget the credentials; the desktop keeps running
        // (the broker reaps it after EDY_RDP_SELKIES_IDLE_TTL with no stream).
        function release() { dropSecrets(true); setPhase("idle", ""); }
        // End the session itself: the broker stops the unit and revokes everything.
        function end() {
            var h = handle;
            var p = h ? rpc({ op: "stop", session: h }, 60000).catch(function () { return null; }) : Promise.resolve(null);
            dropSecrets(false);
            return p.then(function (r) { setPhase("idle", ""); return r; });
        }

        if (global.addEventListener) {
            global.addEventListener("pagehide", function () { dropSecrets(true); });
        }

        // The user pressed "Take it back": allow attaching again. The caller then opens a fresh frame, whose
        // attach supersedes the other page the same way (newest wins).
        function takeBack() { superseded = false; setPhase("ready", ""); }

        // NOTE: no accessor returns the key or the handle; openStream() is the only consumer.
        // Is the desktop gone? The broker answers a fresh `issue` for our handle: refused = no such session any more
        // (logged off from inside the desktop, ended elsewhere, idle-stopped). A broker that cannot be reached is
        // NOT "gone" (the caller keeps its normal retry). Never starts anything.
        function sessionGone() {
            if (!handle) return Promise.resolve(true);
            return rpc({ op: "issue", session: handle }, 15000).then(function (r) {
                if (r && r.ok) { adopt(r); return false; }
                return true;
            }, function () { return false; });
        }
        return { probe: probe, list: list, shims: shims, shimsReport: shimsReport, stopPublic: stopPublic, setTimersOf: setTimersOf, appOp: appOp, setTimers: setTimers, setConnection: setConnection, setTransport: setTransport, switchTransport: switchTransport, companionStatus: companionStatus, companionEnable: companionEnable,
                 companionDisable: companionDisable, setMode: setMode, setApp: setApp, begin: begin, refresh: refresh, openStream: openStream,
                 release: release, end: end, state: state, takeBack: takeBack, sessionGone: sessionGone };
    }

    // ---- cleanup warnings (one watcher per page) --------------------------------------------------
    // Polls the broker's `probe` (modes.<mode>: idle_left / warn for the DISCONNECTED timer, input_left / input_warn for
    // the NO-INPUT timer while connected, life_left / life_warn for the MAX LIFETIME; keep = Keep Running, which makes the
    // broker report no idle or disconnected warnings) and tells the page, ONCE per desktop per warning period, through
    // opts.toast(key, text, actionLabel|null, onAction) -> {update(text), close()}. Texts come from schema x-idle.
    //   opts.probe()      -> Promise<probe answer>        opts.text   the schema's x-idle object
    //   opts.reconnect(mode)  runs the page's Connect for that mode     opts.onPoll({keep: {mode: bool}})  optional
    //   opts.setTimeout / clearTimeout  injectable
    function createIdleWatcher(opts) {
        var T = opts.text, setT = opts.setTimeout || function (f, ms) { return global.setTimeout(f, ms); };
        var clrT = opts.clearTimeout || function (t) { return global.clearTimeout(t); };
        var timer = null, stopped = true, toasts = {}, lastLeft = {};
        function minutes(sec) { return Math.max(1, Math.ceil(sec / 60)); }
        function fill(tpl, vars) { return String(tpl).replace(/\{(\w+)\}/g, function (m, k) { return vars[k] == null ? "" : String(vars[k]); }); }
        function label(mode) { return (T.modes[mode] || {}).label || mode; }
        function discText(mode, left) {
            return fill(T.toast, { label: label(mode), minutes: minutes(left) }) + ((T.modes[mode] || {}).lostOnCleanup ? T.lost : "");
        }
        // one toast per key: open it, update it in place, close it when the warning ends
        function show(key, on, text, action, run) {
            if (on) { if (toasts[key]) toasts[key].update(text); else toasts[key] = opts.toast(key, text, action, run); }
            else if (toasts[key]) { toasts[key].close(); delete toasts[key]; }
        }
        function apply(r) {
            var warning = false, keep = {};
            Object.keys(T.modes).forEach(function (m) {
                var info = r && r.modes && r.modes[m], live = !!(r && r.sessions && r.sessions[m]);
                if (!info || !live) { delete lastLeft[m]; show(m, false); show(m + ":input", false); show(m + ":life", false); return; }
                keep[m] = !!info.keep;
                var left = typeof info.idle_left === "number" ? info.idle_left : null;
                if (left === null) delete lastLeft[m]; else lastLeft[m] = left;
                var d = left !== null && info.warn, i = typeof info.input_left === "number" && info.input_warn,
                    l = typeof info.life_left === "number" && info.life_warn;
                show(m, d, d ? discText(m, left) : "", "Reconnect", function () { opts.reconnect(m); });
                show(m + ":input", i, i ? fill(T.inputToast, { label: label(m), idle: Math.max(1, Math.floor((info.input_ttl - info.input_left) / 60)),
                                                                 minutes: minutes(info.input_left) }) : "", null, null);
                show(m + ":life", l, l ? fill(T.lifeToast, { label: label(m), minutes: minutes(info.life_left) }) : "", null, null);
                if (d || i || l) warning = true;
            });
            if (applyApps(r, keep)) warning = true;
            if (opts.onPoll) { try { opts.onPoll({ keep: keep }); } catch (e) { /* UI callback */ } }
            return warning;
        }
        // One-application sessions (probe.apps: the same timer fields as a mode, plus app/name/mode): the same three warnings, the
        // label is the application's name, Reconnect runs opts.reconnectApp(entry). Entries that disappeared close their toasts.
        var seenApps = {};
        function applyApps(r, keep) {
            var now = {}, warning = false;
            ((r && r.apps) || []).forEach(function (a) {
                var k = "app:" + a.app + ":" + a.mode, lbl = a.name || a.app;
                now[k] = true; keep[k] = !!a.keep;
                var left = typeof a.idle_left === "number" ? a.idle_left : null, d = left !== null && a.warn,
                    i = typeof a.input_left === "number" && a.input_warn, l = typeof a.life_left === "number" && a.life_warn;
                show(k, d, d ? fill(T.appToast || T.toast, { label: lbl, minutes: minutes(left) }) : "", "Reconnect", function () { if (opts.reconnectApp) opts.reconnectApp(a); });
                show(k + ":input", i, i ? fill(T.appInputToast || T.inputToast, { label: lbl, idle: Math.max(1, Math.floor((a.input_ttl - a.input_left) / 60)), minutes: minutes(a.input_left) }) : "", null, null);
                show(k + ":life", l, l ? fill(T.appLifeToast || T.lifeToast, { label: lbl, minutes: minutes(a.life_left) }) : "", null, null);
                if (d || i || l) warning = true;
            });
            Object.keys(seenApps).forEach(function (k) { if (!now[k]) { show(k, false); show(k + ":input", false); show(k + ":life", false); } });
            seenApps = now;
            return warning;
        }
        function poll() {
            return Promise.resolve().then(opts.probe).then(function (r) { return apply(r); }, function () { return false; });
        }
        function loop() {
            if (stopped) return;
            poll().then(function (warning) {
                if (stopped) return;
                timer = setT(loop, warning ? T.warnPollMs : T.pollMs);
            });
        }
        return {
            start: function () { if (!stopped) return; stopped = false; loop(); },
            stop: function () { stopped = true; if (timer !== null) clrT(timer); timer = null; },
            poll: poll,
            // seconds the disconnected desktop of `mode` had left when last seen (null: not known); forgets it
            takeLeft: function (mode) { var v = has(lastLeft, mode) ? lastLeft[mode] : null; delete lastLeft[mode]; return v; },
            reconnectedText: function (left) { return fill(T.reconnected, { minutes: minutes(left) }); },
            idleDuration: function (sec) { return minutes(sec) + " min"; },
            minutes: minutes, fill: fill
        };
    }
    function has(o, k) { return Object.prototype.hasOwnProperty.call(o, k); }

    // ---- the MessagePort bridge to the SANDBOXED Selkies frame -------------------------------------
    // The frame is untrusted (it runs a third-party client under a relaxed CSP). It can ask for exactly
    // three things over its port: open a stream to /api/websockets, send bytes on a stream it opened, close
    // it. Everything else, and anything malformed, is dropped; a protocol violation closes the whole bridge.
    var PATH_RE = /^\/api\/(websockets|webrtc\/signaling\/)(\?[A-Za-z0-9_.=&%~-]{0,256})?$/;     // the media/input WebSocket, or a WebRTC desktop's signalling one (the broker allows the one of the session's transport)
    var RTC_STATES = { "": 1, "new": 1, connecting: 1, connected: 1, checking: 1, completed: 1, disconnected: 1, failed: 1, closed: 1 };
    var PROTO_RE = /^[A-Za-z0-9_.=+\/, -]{0,512}$/;
    var MAX_MSG = 8 * 1024 * 1024;
    var CLIP_MAX = 1024 * 1024;        // bytes of clipboard text forwarded either way (a pop-out's clipboard bridge)

    // ctl: a controller from create() (only .openStream is used). port: a MessagePort-like {postMessage,
    // onmessage, close}. opts.maxStreams, opts.onStream{Open,Close}(info).
    function createPortBridge(ctl, port, opts) {
        opts = opts || {};
        var maxStreams = opts.maxStreams || 4, streams = {}, count = 0, dead = false;
        function kill(why, quiet) {
            if (dead) return;
            dead = true;
            Object.keys(streams).forEach(function (id) { try { streams[id].close(); } catch (e) { /* closed */ } });
            streams = {}; count = 0;
            try { port.onmessage = null; port.close(); } catch (e) { /* closed */ }
            if (opts.onViolation && !quiet) opts.onViolation(why);     // a close by the page itself is not a violation
        }
        function bad(why) { kill(why); }
        port.onmessage = function (ev) {
            if (dead) return;
            var m = ev && ev.data;
            if (!m || typeof m !== "object" || typeof m.t !== "string") return bad("not a message");
            var id = m.id;
            if (m.t === "open") {
                if (typeof id !== "number" || id !== (id | 0) || id < 1 || id > 1e9 || streams[id]) return bad("bad stream id");
                if (typeof m.path !== "string" || !PATH_RE.test(m.path)) return bad("bad path");
                if (typeof m.protocols !== "string" || !PROTO_RE.test(m.protocols)) return bad("bad protocols");
                if (count >= maxStreams) return bad("too many streams");
                count++;
                var s = ctl.openStream(m.path, m.protocols, {
                    open: function () { if (!dead) port.postMessage({ t: "open", id: id }); if (opts.onStreamOpen) opts.onStreamOpen(); },
                    message: function (type, payload) {
                        if (dead) return;
                        if (type === 1) port.postMessage({ t: "msg", id: id, kind: 1, data: dec.decode(payload) });
                        else { var b = payload.slice().buffer; port.postMessage({ t: "msg", id: id, kind: 2, data: b }, [b]); }
                    },
                    close: function (info) {
                        if (streams[id]) { delete streams[id]; count--; }
                        if (!dead) port.postMessage({ t: "close", id: id, code: info.code, reason: String(info.reason || ""), wasClean: !!info.wasClean });
                        if (opts.onStreamClose) opts.onStreamClose(info);
                    }
                });
                streams[id] = s;
            } else if (m.t === "send") {
                var st = streams[id];
                if (!st) return;                                   // a late send for a closed stream is harmless
                if (m.kind === 1 && typeof m.data === "string" && m.data.length <= MAX_MSG) st.send(1, enc.encode(m.data));
                else if (m.kind === 2 && m.data instanceof ArrayBuffer && m.data.byteLength <= MAX_MSG) st.send(2, new Uint8Array(m.data));
                else return bad("bad send");
            } else if (m.t === "rtc") {
                // The frame reports its WebRTC connection's state (selkies/0027): fixed words only, never data. The page decides what a state means.
                if (typeof m.state !== "string" || typeof m.ice !== "string" || !has(RTC_STATES, m.state) || !has(RTC_STATES, m.ice)) return bad("bad rtc state");
                if (opts.onRtc) opts.onRtc(m.state, m.ice);
            } else if (m.t === "fallback") {
                // The frame's decoder fallback (selkies/0031): encoder names, a fixed reason and a count, nothing else.
                if (!validFallback(m)) return bad("bad fallback");
                if (opts.onFallback) opts.onFallback({ use: m.use, failed: m.failed, why: m.why, crashes: m.crashes });
            } else if (m.t === "settings") {
                // The frame's answer to "settings-get" (selkies/0029, "Copy from the open desktop"): short [name, value] text pairs only.
                if (typeof m.seq !== "number" || !Array.isArray(m.values) || m.values.length > 64 || !m.values.every(function (p) {
                    return Array.isArray(p) && p.length === 2 && p.every(function (x) { return typeof x === "string" && x.length <= 64; });
                })) return bad("bad settings");
                if (opts.onSettings) opts.onSettings(m.seq, m.values);
            } else if (m.t === "close") {
                if (streams[id]) streams[id].close();
            } else if (opts.onClip && (m.t === "clip-out" || m.t === "clip-need" || m.t === "clip-gesture")) {
                // The pop-out clipboard bridge (createClipboardSync): fixed message types, text only, size-capped; a bigger text is
                // dropped, not a violation (the session may legitimately hold more than the bridge forwards).
                if (m.t === "clip-out") { if (typeof m.text !== "string") return bad("bad clip"); if (m.text.length > CLIP_MAX) return; }
                else if (m.t === "clip-need") { if (typeof m.seq !== "number" || m.seq !== (m.seq | 0) || m.seq < 1) return bad("bad clip"); }
                opts.onClip(m.t.slice(5), m);
            } else {
                return bad("unknown message type");
            }
        };
        return { close: function () { kill("closed by the page", true); }, streams: function () { return count; },
                 post: function (m) { if (!dead) { try { port.postMessage(m); } catch (e) { /* closed */ } } } };
    }

    // ---- the decoder fallback this window remembers (selkies/0031) -----------------------------------------
    // Page memory only: a new window starts from the saved defaults again.
    var ENCODER_NAMES = { h264enc: "H.264", h265enc: "H.265", vp8enc: "VP8", vp9enc: "VP9", av1enc: "AV1", jpeg: "JPEG" };
    function validFallback(m) {
        if (!m) return false;
        if (m.why === "healthy") return m.use === "" && m.failed === "" && m.crashes === 0;
        return has(ENCODER_NAMES, m.use) && (m.failed === "" || has(ENCODER_NAMES, m.failed)) && (m.why === "crash" || m.why === "no-decoder") &&
            typeof m.crashes === "number" && m.crashes === Math.floor(m.crashes) && m.crashes >= 0 && m.crashes <= 99;
    }
    function createFallbackMemory() {
        var use = null, failed = [], crashes = 0, told = {};
        return {
            // -> the status line text, the first time this window meets this outcome; else null
            report: function (m) {
                if (!validFallback(m)) return null;
                if (m.why === "healthy") { crashes = 0; return null; }
                use = m.use; crashes = m.crashes;
                if (m.failed && failed.indexOf(m.failed) < 0) failed.push(m.failed);
                if (failed.indexOf(use) >= 0) failed.splice(failed.indexOf(use), 1);
                var key = m.why + " " + m.failed + " " + use;
                if (has(told, key)) return null;
                told[key] = true;
                // (after a crash `failed` is the encoder first chosen, not always the one that was running, so no name is given)
                return "This window streams with the " + ENCODER_NAMES[use] + " encoder: " +
                    (m.why === "crash" ? "this browser's video decoder failed." : "this browser cannot decode " + ENCODER_NAMES[m.failed || use] + ".");
            },
            // the boot message of the next frame: always with `fallback`, which is what lets that frame report
            apply: function (boot) { return Object.assign({}, boot, { fallback: { use: use, failed: failed.slice(), crashes: crashes } }); }
        };
    }

    // ---- the pop-out clipboard bridge (page side) ------------------------------------------------------
    // The Selkies client runs in a sandboxed frame that has no clipboard access; this page (the Cockpit origin) does. The frame's shell
    // (selkies-shell.js, patch selkies/0016) forwards the session's clipboard text here ("out") and asks for the browser's clipboard on paste
    // intent ("need"); this object does the navigator.clipboard I/O and answers over the port ({t:"clip-set"|"clip-none", seq}).
    //   o.enabled()    the session's Clipboard setting (off = nothing moves either way)
    //   o.nav          navigator.clipboard (readText/writeText), o.perms navigator.permissions (optional)
    //   o.hasFocus()   document.hasFocus(): the browser refuses clipboard I/O to an unfocused document, so a write waits for focus
    //   o.post(m)      to the frame;   o.onState(s)   "on" | "off" | "denied" | "unsupported", on change
    // Clipboard CONTENTS are never logged, traced or put in an error message here (only lengths are looked at).
    function utf8Len(t) { return enc.encode(t).length; }
    function createClipboardSync(o) {
        var max = o.max || CLIP_MAX, last = null, lastAt = -1e12, pending = null, denied = false, state = null, needBusy = false, now = o.now || Date.now;
        function eff() {
            if (!o.enabled()) return "off";
            if (!o.nav || typeof o.nav.readText !== "function" || typeof o.nav.writeText !== "function") return "unsupported";
            return denied ? "denied" : "on";
        }
        function refresh() { var s = eff(); if (s !== state) { state = s; if (o.onState) o.onState(s); } return s; }
        function big(t) { return t.length > max || utf8Len(t) > max; }
        function isDenial(e) { return !!e && (e.name === "NotAllowedError" || e.name === "SecurityError"); }
        function flush(gesture) {
            if (pending === null || !o.enabled() || state === "unsupported" || !o.hasFocus()) return Promise.resolve(false);
            var t = pending;
            return Promise.resolve().then(function () { return o.nav.writeText(t); }).then(function () {
                if (pending === t) pending = null;
                return true;
            }, function (e) {
                if (isDenial(e) && gesture && o.hasFocus()) { denied = true; pending = null; refresh(); }   // refused even inside a gesture: permission
                return false;                                                                             // else kept for the next focus / click
            });
        }
        function out(text) {                                  // the session's clipboard changed
            if (!o.enabled() || typeof text !== "string" || text === "" || big(text)) return Promise.resolve(false);
            // the session repeats its clipboard after each "set" we send (the acknowledgement round trip): the same text again, soon, is that echo
            if (text === last && pending === null && now() - lastAt < 3000) return Promise.resolve(false);
            last = text; lastAt = now(); pending = text;
            return flush(false);
        }
        function none(seq, why) { o.post({ t: "clip-none", seq: seq, why: why || "" }); }
        function need(seq) {                                  // the frame wants the browser's clipboard (paste intent / focus)
            if (!o.enabled()) { none(seq, "off"); return Promise.resolve(); }
            if (state === "unsupported" || needBusy) { none(seq, state === "unsupported" ? "unsupported" : "busy"); return Promise.resolve(); }
            needBusy = true;
            return Promise.resolve().then(function () { return o.nav.readText(); }).then(function (text) {
                needBusy = false;
                if (denied) { denied = false; refresh(); }
                if (typeof text !== "string" || text === "" || big(text) || text === last) { none(seq, "same"); return; }
                last = text; lastAt = now();
                o.post({ t: "clip-set", seq: seq, text: text });
            }, function (e) {
                needBusy = false;
                if (isDenial(e) && o.hasFocus()) { denied = true; refresh(); none(seq, "denied"); }
                else none(seq, "unfocused");
            });
        }
        function watchPermission() {                          // the browser's clipboard-read state, when it can be asked
            if (!o.perms || typeof o.perms.query !== "function") return;
            try {
                o.perms.query({ name: "clipboard-read" }).then(function (st) {
                    function upd() { denied = st.state === "denied"; refresh(); if (st.state === "granted") flush(false); }
                    upd(); st.onchange = upd;
                }, function () { /* no such permission name (Firefox) */ });
            } catch (e) { /* not supported */ }
        }
        return { onFrame: function (kind, m) { if (kind === "out") out(m.text); else if (kind === "need") need(m.seq); else if (kind === "gesture") flush(true); },
                 out: out, need: need, focus: function () { return flush(true); }, refresh: refresh, watchPermission: watchPermission,
                 state: function () { return state; }, pending: function () { return pending !== null; } };
    }

    // ---- the WebRTC fallback decision (docs/SELKIES.md, "WebRTC transport"), pure so it is testable ----------------------------------------------
    // Fed by the page: start() when the signalling stream opens, state() with every connection state the frame reports, closed() when a stream
    // closes. It calls onFail(reason) at most once per start(): "failed" (ICE failed), "timeout" (not connected within timeoutMs of the stream opening),
    // "signalling" (the stream closed twice and never connected) or "lost" (connected once, then failed or stayed disconnected). onUp() fires when connected.
    // It decides nothing about the desktop: it never closes, switches or ends anything.
    function createRtcWatch(o) {
        var timer = null, up = false, failed = false, closes = 0, lostTimer = null;
        var setT = o.setT || function (f, ms) { return global.setTimeout(f, ms); }, clrT = o.clrT || function (t) { global.clearTimeout(t); };
        var timeoutMs = o.timeoutMs || 8000, lostMs = o.lostMs || 10000;
        function fail(why) { if (failed) return; failed = true; clrT(timer); clrT(lostTimer); timer = lostTimer = null; o.onFail(why); }
        return {
            start: function () { failed = false; clrT(timer); if (!up) timer = setT(function () { timer = null; if (!up) fail("timeout"); }, timeoutMs); },
            state: function (st, ice) {
                if (st === "connected" || ((st === "" || st === "new") && (ice === "connected" || ice === "completed"))) {
                    clrT(timer); clrT(lostTimer); timer = lostTimer = null; failed = false;
                    if (!up) { up = true; if (o.onUp) o.onUp(); }
                    return;
                }
                if (st === "failed" || ice === "failed") { fail(up ? "lost" : "failed"); return; }
                if (st === "disconnected" && up && !lostTimer) lostTimer = setT(function () { lostTimer = null; fail("lost"); }, lostMs);
            },
            closed: function () { if (!up) { closes++; if (closes >= 2) fail("signalling"); } },
            stop: function () { clrT(timer); clrT(lostTimer); timer = lostTimer = null; },
            connected: function () { return up; },
            reset: function () { clrT(timer); clrT(lostTimer); timer = lostTimer = null; up = false; failed = false; closes = 0; }
        };
    }

    var api = { create: create, createRtcWatch: createRtcWatch, createIdleWatcher: createIdleWatcher, createPortBridge: createPortBridge, createFallbackMemory: createFallbackMemory, createClipboardSync: createClipboardSync, CLIP_MAX: CLIP_MAX, frame: frame, ctrlFrame: ctrlFrame, Deframer: Deframer, BROKER: BROKER };
    if (typeof module !== "undefined" && module.exports) module.exports = api;
    else global.GuacSelkiesLib = api;
})(typeof window !== "undefined" ? window : globalThis);
