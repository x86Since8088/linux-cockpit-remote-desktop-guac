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
//
// POP-OUT ADAPTERS (1.23.0). A pop-out window (an application's or the desktop's own window) tells the shell so in the boot message
// ({popout: true, hidePauseAfter: <seconds>}); the adapters below marked "pop-out" do nothing otherwise, so the in-page view behaves
// exactly as before: server-settings seeding (0006), the hide debounce (0013), the classic clipboard worker (0014), the local
// /api/status answer (0008), the deferred focus and the quiet self-posts (0015), and the clipboard bridge (0016: the sandboxed frame has
// no clipboard access, so the page does the navigator.clipboard I/O; this file moves text and holds a paste keystroke until the page's
// clipboard has reached the session).
(function () {
    "use strict";

    var enc = new TextEncoder(), dec = new TextDecoder();
    var MAX_MSG = 8 * 1024 * 1024;

    // ---- pure helpers (unit-tested in node: tests/js/selkies_shell.test.js) ------------------------
    // upstream-patch: selkies/0006
    function memStorage() {
        var m = Object.create(null), shown = Object.create(null);    // shown: keys also visible as own properties (selkies/0029)
        function hide(s, k) { if (shown[k]) { delete shown[k]; delete s[k]; } }
        return {
            getItem: function (k) { k = String(k); return k in m ? m[k] : null; },
            setItem: function (k, v) { m[String(k)] = String(v); },
            removeItem: function (k) { delete m[String(k)]; hide(this, String(k)); },
            clear: function () { var s = this; Object.keys(shown).forEach(function (k) { hide(s, k); }); m = Object.create(null); },
            // upstream-patch: selkies/0029
            show: function (k) { var s = this; shown[k] = true; Object.defineProperty(s, k, { enumerable: true, configurable: true, get: function () { return s.getItem(k); } }); },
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
    // upstream-patch: selkies/0001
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
    // The client's Opus decoder/encoder workers (blob: workers) `import()` a codec by an absolute URL the client
    // builds from document.baseURI, e.g. new URL(`codecs/libopus-wasm/index.js`, document.baseURI).href. A real URL
    // is refused (script-src allows only the shell hash and blob:), so such an expression is replaced with the
    // blob: URL of that shipped codec file; the codec's own relative imports are rewritten like any module's.
    // upstream-patch: selkies/0002
    var CODEC_URL_RE = /new URL\(\s*([`"'])(codecs\/[A-Za-z0-9_.\/-]+)\1\s*,\s*document\.baseURI\s*\)\.href/g;
    function rewriteCodecUrls(text, urls) {
        return text.replace(CODEC_URL_RE, function (all, q, name) {
            return name in urls ? JSON.stringify(urls[name]) : all;
        });
    }
    function codecNames(modules) {           // the shipped codec modules (not reachable from the entry scripts)
        return Object.keys(modules).filter(function (n) { return /^codecs\//.test(n); });
    }
    // The client's "decoder produced no output" watchdog learns of decoded frames from its video worker's once-a-second `wireStats`
    // message, and the worker starts that timer only when it reads the socket itself. Here the page reads it (socket_worker=false:
    // the shim cannot reach a Worker's WebSocket) and posts chunks, so a browser that decodes in that worker (Firefox) never hears
    // of an output: software retry at 8 s and 15 s, then socket closed and reload at 22 s, forever, with a decoder that works.
    // present() (the worker's one full-frame output) therefore reports it, at most once a second, in the message the client already reads.
    // upstream-patch: selkies/0030
    var PRESENT_ANCHOR = "presentedFrames++;\n  if (statsOpen) noteDecoded(f);";
    var PRESENT_ALIVE = "presentedFrames++;\n  if (!wirePort && !(performance.now() - self.__edyAliveAt < 1000)) { self.__edyAliveAt = performance.now(); "
        + "self.postMessage({ type: 'wireStats', gen: -1, chunks: 0, frames: 0, lastId: -1, presents: 1, rows: null }); }\n  if (statsOpen) noteDecoded(f);";
    function reportDecoderOutput(text) { return text.indexOf(PRESENT_ANCHOR) < 0 ? text : text.split(PRESENT_ANCHOR).join(PRESENT_ALIVE); }

    function rewrite(name, text, urls, opts) {      // replace each relative specifier we know with its blob: URL
        var out = rewriteCodecUrls(reportDecoderOutput(text).replace(IMPORT_RE, function (all, pre, q, spec) {
            var t = resolve(name, spec);
            return t in urls ? pre + q + urls[t] + q : all;
        }), urls);
        return opts && opts.popout ? classicInlineWorkers(out) : out;
    }
    var PATH_OK = /^\/api\/websockets(\?[A-Za-z0-9_.=&%~-]{0,256})?$/;

    // The package CSP (connect-src blob: data:) refuses every network fetch, and each refusal is a console error.
    // These requests are known to be refused and harmless, so the shim fails them locally, the same way the
    // browser would (a rejected fetch), without ever reaching the network layer: no CSP report, no console noise.
    // /api/status is deliberately NOT listed: it is the documented, expected probe refusal.
    //   * <doc dir>/manifest.json   the client's title lookup (it ignores a failure)
    //   * the document's own URL    the client's "was the page updated" HEAD probe (a failure means "no")
    //   * /api/websockets           the client's pre-reconnect endpoint probe (a failure means "retry"; the page
    //                               reloads the frame itself when the stream is really gone)
    // upstream-patch: selkies/0008
    function selfFetchDenied(input, docUrl) {
        try {
            var raw = typeof input === "string" ? input : (input && typeof input.url === "string" ? input.url : String(input));
            var u = new URL(raw, docUrl), d = new URL(docUrl);
            if (u.protocol !== d.protocol || u.host !== d.host) return false;
            return u.pathname === d.pathname || /\/manifest\.json$/.test(u.pathname) || /\/api\/websockets$/.test(u.pathname);
        } catch (e) { return false; }
    }
    // The client's @font-face rules point at Inter font files that are not shipped (and could not be loaded: the
    // frame cannot fetch subresources, and font-src is data: only). Dropping them lets the client's own font stack
    // fall back to system fonts and silences one CSP refusal per font file.
    // upstream-patch: selkies/0003
    function stripFontFaces(css) { return String(css).replace(/@font-face\s*\{[^{}]*\}/g, ""); }
    // The client builds its audio worklets from data:text/javascript URLs, which script-src (hash + blob:) refuses
    // ("Unable to load a worklet's module"). Decode such a URL to its source text so the shim can load it from a
    // blob: URL instead (same code, no CSP widening). null = not that kind of URL.
    // upstream-patch: selkies/0004
    var DATA_JS = /^data:text\/javascript(?:;charset=utf-8)?,/i;
    function dataJsText(url) {
        var u = String(url);
        if (!DATA_JS.test(u)) return null;
        try { return decodeURIComponent(u.replace(DATA_JS, "")); } catch (e) { return null; }
    }

    // ---- pop-out helpers (pure; unit-tested in node: tests/js/selkies_popout.test.js) --------------------------------------------
    // 1. Server settings the client would "sanitize" and send back (each send restarts the encoder: a PIPELINE_RESETTING and a blank
    //    until the next keyframe). The client keeps its settings in localStorage under `<origin+pathname with [^A-Za-z0-9._-] -> _>_<name>`;
    //    when the server announces a boolean that is `locked` or `overridden` and nothing is stored, it counts that as "the client disagrees"
    //    and sends the whole settings object back. Storing the announced value first makes the client agree from the start. The stand-in
    //    storage lives only in this frame, so nothing persists. Values come from the server's own message, never from a constant here.
    // upstream-patch: selkies/0006
    var SERVER_TO_STORAGE = { use_css_scaling: "useCssScaling" };      // the client's only server-name != storage-name settings
    function storagePrefix(origin, pathname) { return (String(origin) + String(pathname)).replace(/[^a-zA-Z0-9._-]/g, "_"); }
    function settingsSeeds(text, prefix) {          // -> [[storageKey, "true"|"false"], ...] ([] when this is not the server_settings message)
        if (typeof text !== "string" || text.charCodeAt(0) !== 123 || text.indexOf("\"server_settings\"") < 0) return [];
        var m;
        try { m = JSON.parse(text); } catch (e) { return []; }
        if (!m || m.type !== "server_settings" || !m.settings || typeof m.settings !== "object") return [];
        var out = [];
        Object.keys(m.settings).forEach(function (k) {
            var v = m.settings[k];
            if (!v || typeof v !== "object" || typeof v.value !== "boolean" || !(v.locked === true || v.overridden === true)) return;
            out.push([prefix + "_" + (Object.prototype.hasOwnProperty.call(SERVER_TO_STORAGE, k) ? SERVER_TO_STORAGE[k] : k), String(v.value)]);
        });
        return out;
    }
    function seedSettings(storage, text, prefix) {  // only where nothing is stored; returns how many it stored
        var n = 0;
        settingsSeeds(text, prefix).forEach(function (kv) { if (storage.getItem(kv[0]) === null) { storage.setItem(kv[0], kv[1]); n++; } });
        return n;
    }

    // 1b. The user's saved stream defaults (the Selkies tab, selkies-defaults.js). The parent sends [[name, value], ...] in the boot
    //     message; they are stored under the client's own names BEFORE the client is imported, so it reads them as its settings and
    //     sends them with its first SETTINGS message. A change in the client's side panel overwrites them until the frame goes away.
    //     This list is the whole of what may be written: the parent's values are checked here again (tests keep it in step with
    //     schema/selkies-defaults.json).
    // upstream-patch: selkies/0029
    var NUM = /^[0-9]{1,7}$/, BOOL = /^(true|false)$/, MARK = /^true$/;
    var DEFAULT_KEYS = {
        encoder: /^(h264enc|h265enc|vp8enc|vp9enc|av1enc|jpeg)$/, framerate: NUM, rate_control_mode: /^(cbr|crf)$/, rate_control_mode_explicit_choice: MARK,
        video_bitrate: NUM, video_crf: NUM, video_fullcolor: BOOL, video_10bit: BOOL, video_streaming_mode: BOOL, use_cpu: BOOL,
        cpu_encode_threading: BOOL, cpu_encode_threading_explicit_choice: MARK, use_paint_over_quality: BOOL, use_paint_over_quality_explicit_choice: MARK,
        video_paintover_crf: NUM, video_paintover_burst_frames: NUM, jpeg_quality: NUM, paint_over_jpeg_quality: NUM, audio_bitrate: NUM,
        manual_resolution: BOOL, manual_width: NUM, manual_height: NUM, scaling_dpi: NUM, useCssScaling: BOOL, useCssScaling_explicit_choice: MARK,
        force_aligned_resolution: BOOL
    };
    function applyDefaults(storage, list, prefix) {             // returns how many it stored
        var n = 0;
        (Array.isArray(list) ? list.slice(0, 64) : []).forEach(function (p) {
            if (!Array.isArray(p) || typeof p[0] !== "string" || typeof p[1] !== "string") return;
            if (!Object.prototype.hasOwnProperty.call(DEFAULT_KEYS, p[0]) || !DEFAULT_KEYS[p[0]].test(p[1])) return;
            var key = prefix + "_" + p[0];
            storage.setItem(key, p[1]); n++;
            // The client gathers its FIRST settings message with `for (k in localStorage)` + hasOwnProperty, which the stand-in does not
            // show: without an own property a saved encoder or bitrate would never be sent (a pop-out sends nothing afterwards).
            // Only the saved names are exposed, so a desktop with no saved defaults behaves exactly as before.
            storage.show(key);
        });
        return n;
    }
    // the other direction, for "Copy from the open desktop": only the listed settings, only well-formed values
    function readDefaults(storage, prefix) {
        var out = [];
        Object.keys(DEFAULT_KEYS).forEach(function (k) {
            var v = storage.getItem(prefix + "_" + k);
            if (typeof v === "string" && DEFAULT_KEYS[k].test(v)) out.push([k, v]);
        });
        return out;
    }

    // 2. The hide debounce. The client stops the video (STOP_VIDEO, then a PIPELINE_RESETTING and a blank) 250 ms after the page
    //    becomes hidden and starts it again when it is shown. A pop-out that is hidden for a moment (Alt-Tab, another window in front)
    //    should not cost a stream restart. wrap(handler) wraps ONE visibilitychange listener of the client:
    //      secs null  not a pop-out: the client's own behaviour;   0  as upstream (immediate);   -1  never pause;
    //      N > 0      the client hears about "hidden" only when the page has stayed hidden for N seconds.
    //    "Visible" always reaches the client (it re-acquires the wake lock and asks for a keyframe; with nothing paused it sends no START).
    // upstream-patch: selkies/0013
    function createHideDebounce(getSecs, isHidden, setTimer, clearTimer) {
        return function wrap(handler) {
            var timer = null;
            return function (ev) {
                var secs = getSecs(), self = this, args = arguments;
                if (secs === null || secs === 0) { if (timer !== null) { clearTimer(timer); timer = null; } return handler.apply(self, args); }
                if (isHidden()) {
                    if (secs < 0 || timer !== null) return;
                    timer = setTimer(function () { timer = null; if (isHidden()) handler.apply(self, args); }, secs * 1000);
                    return;
                }
                if (timer !== null) { clearTimer(timer); timer = null; }
                return handler.apply(self, args);
            };
        };
    }
    function isHideHandler(fn) { return typeof fn === "function" && String(fn).indexOf("STOP_VIDEO") >= 0; }

    // 3. The client asks "which streaming mode does this server run?" with fetch(`${base}/api/status`) and the package CSP refuses the
    //    request ("Error detecting initial mode"). Our server runs websockets with dual mode off (edy-rdp-selkies-start.sh), so the
    //    shell answers it locally and never touches the network.
    // upstream-patch: selkies/0008
    var STATUS_BODY = JSON.stringify({ current_mode: "websockets", enable_dual_mode: false });
    // The WebRTC transport (docs/SELKIES.md, "WebRTC transport"): the page's boot message says {transport: "webrtc"} for a desktop that runs it; then the
    // client is told so (the mode switcher stays hidden: the page offers its own, deliberate fallback), its WebSocket is the SIGNALLING one, and its
    // /api/turn request is answered here with a configuration that has NO ICE server (the server's own default would name Google, Cloudflare and OpenRelay).
    // upstream-patch: selkies/0027
    var STATUS_BODY_RTC = JSON.stringify({ current_mode: "webrtc", enable_dual_mode: false });
    function statusBodyFor(transport) { return transport === "webrtc" ? STATUS_BODY_RTC : STATUS_BODY; }
    var TURN_BODY = JSON.stringify({ iceServers: [], iceTransportPolicy: "all", blockStatus: "NOT_BLOCKED", lifetimeDuration: "86400s" });
    var SIGNAL_PATH = "/api/webrtc/signaling/";
    function isTurnRequest(input, docUrl) {
        try {
            var raw = typeof input === "string" ? input : (input && typeof input.url === "string" ? input.url : String(input));
            var u = new URL(raw, docUrl), d = new URL(docUrl);
            return u.protocol === d.protocol && u.host === d.host && /\/api\/turn$/.test(u.pathname);
        } catch (e) { return false; }
    }
    // The ICE configuration a client may build a connection with: never a STUN or TURN server (a third party would learn the user's address and
    // could be handed media), never relay-only. Whatever the client passes, the connection is made with host candidates only.
    function sanitizeRtcConfig(c) {
        var o = {};
        if (c && typeof c === "object") Object.keys(c).forEach(function (k) { if (k !== "iceServers" && k !== "iceTransportPolicy") o[k] = c[k]; });
        o.iceServers = []; o.iceTransportPolicy = "all";
        return o;
    }
    // a signalling or media WebSocket URL of THIS document: which path is ours depends on the transport
    function wsPathKind(pathname, transport) {
        if (transport === "webrtc") return /\/api\/webrtc\/signaling\/?$/.test(pathname) ? "signal" : null;
        return /\/api\/websockets$/.test(pathname) ? "ws" : null;
    }
    function isStatusRequest(input, docUrl) {
        try {
            var raw = typeof input === "string" ? input : (input && typeof input.url === "string" ? input.url : String(input));
            var u = new URL(raw, docUrl), d = new URL(docUrl);
            return u.protocol === d.protocol && u.host === d.host && /\/api\/status$/.test(u.pathname);
        } catch (e) { return false; }
    }

    // 4. The clipboard Web Worker is built from an inline source string as a MODULE worker whose first line is
    //    `URL.revokeObjectURL(import.meta.url);` (the bundler's inline-worker helper), with a data: URL fallback. In the sandboxed frame
    //    a module worker script is fetched in cors mode from an opaque origin; some browsers refuse that ("Refused to cross-origin
    //    redirects of the top-level worker script") and the client then runs the codec on the page. The source has no import/export,
    //    so it is started as a classic worker from the same blob: URL (no import.meta, no module fetch).
    // upstream-patch: selkies/0014
    var WORKER_PRELUDE = "[`URL.revokeObjectURL(import.meta.url);`,";
    var WORKER_MODULE_OPT = /\{type:`module`,name:([A-Za-z_$][\w$]*)\?\.name\}/g;
    function classicInlineWorkers(text) {
        if (text.indexOf(WORKER_PRELUDE) < 0) return text;
        return text.split(WORKER_PRELUDE).join("[").replace(WORKER_MODULE_OPT, "{name:$1?.name}");
    }

    // 5. The client posts to ITSELF with the URL's origin as the target (window.postMessage(msg, location.origin)): the UI -> core
    //    channel (serverSettings, setUseCssScaling, setColorScheme, appsEvent, clipboardContentUpdate, the setting changes ...). In an
    //    opaque origin (window.origin is "null") the browser refuses every one of them and drops the message, and the listeners
    //    additionally require e.origin === location.origin (some also e.source === window), so a plain delivery would still be ignored.
    //    Such a post is therefore delivered locally: asynchronously (setTimeout 0, like postMessage), as a MessageEvent on this window
    //    with origin = location.origin and source = window, data = structuredClone(msg). A transfer list is not needed: nothing is
    //    detached or moved between realms (the receiver is the same window), so it is ignored and the cloned data is used.
    //    Posts from other windows keep origin "null"/the parent's and are still rejected by the client's own origin checks.
    // upstream-patch: selkies/0015
    function isRefusedSelfPost(targetOrigin, ownOrigin) {
        return typeof targetOrigin === "string" && targetOrigin !== "*" && targetOrigin !== "/" && targetOrigin === ownOrigin;
    }
    // win: the window (or a stand-in); returns true when the post was a self-post with location.origin as the target and was scheduled.
    function deliverSelfPost(win, msg, target, schedule, EventCtor) {
        var t = typeof target === "string" ? target : (target && target.targetOrigin);
        var own = String(win.location.origin);
        if (!isRefusedSelfPost(t, own)) return false;
        var data = structuredClone(msg);                       // clone now (postMessage clones at call time); a throw reaches the caller like the native DataCloneError
        (schedule || setTimeout)(function () {
            win.dispatchEvent(new (EventCtor || MessageEvent)("message", { data: data, origin: own, source: win }));
        }, 0);
        return true;
    }
    // The client's _focusCompositionHost() focuses its input element when input attaches, before any click: a sandboxed cross-origin
    // frame is not allowed to ("focus-without-user-activation is not allowed", an origin-trial feature that cannot be delegated with
    // allow=). Such a call is parked and done on the first user click/key inside the frame instead.
    function createFocusGate(hasActivation) {
        var parked = null;
        return {
            park: function (el) { if (hasActivation()) return false; parked = el; return true; },          // true = parked, do not focus now
            activated: function (doFocus) { var el = parked; parked = null; if (el) doFocus(el); return !!el; },
            parked: function () { return parked; }
        };
    }

    // 6. The clipboard bridge (pop-out). The session's clipboard protocol (Selkies 2.3.0, text/plain only here):
    //      server -> client   `clipboard,<base64>`                                  one message
    //                         `clipboard_start,<mime>,<bytes>` `clipboard_data,<b64>`... `clipboard_finish`   chunked
    //      client -> server   `cw,<base64>`                                        one message
    //                         `cws,<id>,<bytes>` `cwd,<id>,<b64>`... `cwe,<id>`      chunked
    //                         `cr` -> `clipboard_reply,cr` (answered after everything sent before it: used as the "set" acknowledgement)
    //    Everything else (images, `clipboard_binary`) is left to the client alone. Contents are never logged.
    // upstream-patch: selkies/0016
    var CLIP_MAX = 1024 * 1024, CLIP_CHUNK = 192 * 1024;        // bytes of text per direction / raw bytes per chunk (a multiple of 3)
    function b64ToBytes(b64) {
        try {
            var bin = atob(b64), u = new Uint8Array(bin.length);
            for (var i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
            return u;
        } catch (e) { return null; }
    }
    function bytesToText(u) { try { return new TextDecoder("utf-8", { fatal: true }).decode(u); } catch (e) { return null; } }
    function b64ToText(b64) { var u = b64ToBytes(b64); return u === null ? null : bytesToText(u); }
    function bytesToB64(u8) {
        var s = "";
        for (var i = 0; i < u8.length; i += 8192) s += String.fromCharCode.apply(null, u8.subarray(i, i + 8192));
        return btoa(s);
    }
    // text -> the messages that set the session's clipboard ([] when empty or over the cap)
    function clipSetMessages(text, tid) {
        if (typeof text !== "string" || text === "") return [];
        var u = new TextEncoder().encode(text);
        if (u.length > CLIP_MAX) return [];
        if (u.length < CLIP_CHUNK) return ["cw," + bytesToB64(u)];
        var out = ["cws," + tid + "," + u.length];
        for (var o = 0; o < u.length; o += CLIP_CHUNK) out.push("cwd," + tid + "," + bytesToB64(u.subarray(o, o + CLIP_CHUNK)));
        out.push("cwe," + tid);
        return out;
    }
    // Feed every server text message; returns the clipboard text when one has just completed, else null. Tracks only text/plain.
    function createClipAssembler() {
        var cur = null;                                            // {parts: [Uint8Array...], len}
        return {
            feed: function (t) {
                if (typeof t !== "string") return null;
                if (t.indexOf("clipboard,") === 0) { cur = null; var x = t.length > CLIP_MAX * 2 ? null : b64ToText(t.slice(10)); return x === null || x === "" ? null : x; }
                if (t.indexOf("clipboard_start,") === 0) {
                    var f = t.split(","), n = parseInt(f[2], 10);
                    cur = f[1] === "text/plain" && n >= 0 && n <= CLIP_MAX ? { parts: [], len: 0 } : null;
                    return null;
                }
                if (t.indexOf("clipboard_data,") === 0) {
                    if (cur) {
                        var b = b64ToBytes(t.slice(15));                  // each chunk on its own (a chunk need not end on a base64 quantum boundary)
                        if (b === null) cur = null;
                        else { cur.len += b.length; if (cur.len > CLIP_MAX) cur = null; else cur.parts.push(b); }
                    }
                    return null;
                }
                if (t === "clipboard_finish") {
                    var c = cur; cur = null;
                    if (!c) return null;
                    var all = new Uint8Array(c.len), at = 0;
                    c.parts.forEach(function (b) { all.set(b, at); at += b.length; });
                    var y = bytesToText(all);
                    return y === null || y === "" ? null : y;
                }
                return null;
            }
        };
    }
    // WebRTC desktops speak JSON on the data channel instead of the WebSocket's text protocol: a clipboard from the session arrives as
    // {"type":"clipboard-msg","data":{"content":<base64>,"mime_type":"text/plain","total_size":N}} or, large, as clipboard-msg-start / -data / -end.
    // This maps each to the WebSocket text the assembler above already understands, so one assembler (and its size cap) serves both transports.
    // Binary (image) clipboards and every other message type are not clipboard text: null. upstream-patch: selkies/0016, selkies/0027
    function rtcClipToWs(txt) {
        var j;
        try { j = JSON.parse(txt); } catch (e) { return null; }
        if (!j || typeof j !== "object" || typeof j.type !== "string") return null;
        var d = j.data && typeof j.data === "object" ? j.data : {};
        if (d.is_binary_data === true) return null;
        if (j.type === "clipboard-msg") return typeof d.content === "string" ? "clipboard," + d.content : null;
        if (j.type === "clipboard-msg-start") {
            var n = parseInt(d.total_size, 10);
            return String(d.mime_type || "text/plain") === "text/plain" && n >= 0 ? "clipboard_start,text/plain," + n : "clipboard_start,x,-1";
        }
        if (j.type === "clipboard-msg-data") return typeof d.content === "string" ? "clipboard_data," + d.content : null;
        if (j.type === "clipboard-msg-end") return "clipboard_finish";
        return null;
    }

    // Paste intent: Ctrl/Cmd+V (Shift allowed) or Shift+Insert, never with Alt.
    function isPasteKey(ev) {
        if (!ev || ev.type !== "keydown" || ev.altKey) return false;
        if (ev.code === "KeyV") return !!(ev.ctrlKey || ev.metaKey);
        return ev.code === "Insert" && !!ev.shiftKey && !ev.ctrlKey && !ev.metaKey;
    }
    // Holds a paste keystroke (and the key events behind it, in order) until the browser's clipboard has reached the session, or maxMs.
    //   o.request()   -> Promise settled when the clipboard (if changed) is in the session; o.replay(ev) delivers one held event
    //   o.now(), o.setTimer(fn, ms), o.clearTimer(t)
    // A request already running (started by a modifier key or the window focus: prefetch()) is simply waited for; one that finished
    // within freshMs lets the keystroke straight through.
    function createPasteGate(o) {
        var holding = false, queue = [], inflight = null, lastDone = -1e12, timer = null, freshMs = o.freshMs || 400, maxMs = o.maxMs || 400;
        function start() {
            if (inflight) return inflight;
            var first;
            try { first = o.request(); } catch (e) { first = Promise.reject(e); }                  // asked at once: the page's answer is the only wait
            var p = inflight = Promise.resolve(first).catch(function () { /* the key goes through */ }).then(function () {
                if (inflight === p) inflight = null;
                lastDone = o.now();
            });
            return p;
        }
        function release() {
            if (!holding) return;
            holding = false;
            if (timer !== null) { o.clearTimer(timer); timer = null; }
            var q = queue; queue = [];
            q.forEach(function (ev) { o.replay(ev); });
        }
        return {
            prefetch: function () { if (!inflight && o.now() - lastDone >= 150) start(); },
            // true = the event is held (the caller stops it); false = let it through
            key: function (ev) {
                if (holding) { queue.push(ev); return true; }
                if (!isPasteKey(ev)) return false;
                if (!inflight && o.now() - lastDone < freshMs) return false;
                var p = start();
                holding = true; queue = [ev];
                timer = o.setTimer(release, maxMs);
                p.then(release);
                return true;
            },
            holding: function () { return holding; }
        };
    }

    // ---- mouse capture helpers (pure; unit-tested in node: tests/js/mouse_capture.test.js) ----------
    // The server's `cursor,<json>` message carries the remote cursor image; no image (or handle 0) = the
    // remote cursor is HIDDEN, which is what an application does when it grabs the pointer (games, 3D tools).
    // Selkies has no explicit "pointer grabbed" message, so a hidden cursor is the only signal there is.
    // upstream-patch: selkies/0010
    function cursorHidden(text) {
        if (typeof text !== "string" || text.indexOf("cursor,") !== 0) return null;      // not a cursor message
        try {
            var c = JSON.parse(text.slice(7));
            if (!c || typeof c !== "object") return null;
            return !c.curdata || parseInt(String(c.handle), 10) === 0;
        } catch (e) { return null; }
    }
    // Edge-triggered auto-capture: fires once when the remote cursor turns hidden while fullscreen, and not again
    // until it has been visible in between (so releasing the mouse by hand is not undone by the next hidden message).
    function createAutoGrab(onGrab, delayMs, setTimer, clearTimer) {
        var wasHidden = false, fullscreen = false, timer = null, suppressed = false;
        function cancel() { if (timer !== null) { clearTimer(timer); timer = null; } }
        function arm() {
            if (timer !== null || !fullscreen) return;
            timer = setTimer(function () { timer = null; if (fullscreen && wasHidden) onGrab(); }, delayMs);
        }
        return {
            cursor: function (hidden) {
                if (hidden === null) return;
                if (hidden && !wasHidden) { wasHidden = true; if (!suppressed) arm(); }
                else if (!hidden) { wasHidden = false; suppressed = false; cancel(); }
            },
            fullscreen: function (on) { fullscreen = !!on; if (!fullscreen) cancel(); else if (wasHidden && !suppressed) arm(); },
            suppress: function () { suppressed = true; cancel(); }   // wait until the cursor shows, then hides, again
        };
    }
    // Esc ladder (docs/INPUT.md): a short Esc is left alone (the client passes it to the remote); holding it runs each stage once
    // when its time is reached (stage 1 = release the mouse, stage 2 = leave fullscreen). A repeat keydown past a stage's time runs it
    // even if the timer was late. Key up (or reset) cancels whatever has not run yet.
    // upstream-patch: selkies/0011
    var ESC_RELEASE_MOUSE_MS = 4000, ESC_EXIT_FULLSCREEN_MS = 6000;
    function createEscLadder(stages, now, setTimer, clearTimer) {
        var t0 = null, timers = [], done = [];
        function stop() { timers.forEach(function (t) { clearTimer(t); }); timers = []; done = []; t0 = null; }
        function run(i) { if (t0 === null || done[i]) return false; done[i] = true; stages[i].run(); return true; }
        return {
            down: function (repeat) {
                if (t0 === null) {
                    t0 = now(); done = []; timers = stages.map(function (st, i) { return setTimer(function () { run(i); }, st.ms); });
                    return false;
                }
                var fired = false, el = now() - t0;
                for (var i = 0; i < stages.length && t0 !== null; i++) if (el >= stages[i].ms && run(i)) fired = true;
                return fired;
            },
            up: stop, reset: stop,
            held: function () { return t0 !== null; },
            elapsed: function () { return t0 === null ? 0 : now() - t0; }
        };
    }
    // One stage: the old single-threshold hold (kept for the callers and tests that only need "hold N ms, then release").
    function createEscHold(holdMs, now, setTimer, clearTimer, onRelease) {
        var h = createEscLadder([{ ms: holdMs, run: function () { h.reset(); onRelease(); } }], now, setTimer, clearTimer);   // one shot: done = not held
        return h;
    }
    // What Esc will really do, built from the values in force (same text as the page's copy in guac-rdp.js; a test keeps them equal).
    //   c = { captured, fullscreen, escLocked (Keyboard Lock took Esc), forcedMs (the browser's own hold, or null), releaseMs, exitFsMs }
    // Chromium: with the Esc key locked, ITS press-and-hold (1.5 s, exclusive_access_manager.cc kHoldEscapeTime) leaves fullscreen and
    // drops the pointer lock together, before and independent of our timers; without the lock one Esc does both at once.
    function escSeconds(ms) { return (Math.round(ms / 100) / 10) + " s"; }
    // Advice appended to an instant, browser-forced release: a delayed release (hold Esc) exists only with Keyboard Lock = a Chromium
    // browser in a FULLSCREEN pop-out. tip: "chrome" (no navigator.keyboard.lock: Firefox, Safari), "fullscreen" (Chromium, but windowed or framed), else none.
    function escTipText(tip) {
        return tip === "chrome" ? " \u2014 use Chrome (fullscreen pop-out) to hold Esc instead"
             : tip === "fullscreen" ? " \u2014 go fullscreen in a pop-out to hold Esc instead" : "";
    }
    function escPlan(c) {
        var rel = c.releaseMs, fs = c.exitFsMs, forced = c.forcedMs > 0 ? c.forcedMs : null, cap = !!c.captured, full = !!c.fullscreen;
        if (!cap && !full) return { mode: "none", text: "", barMs: 0 };
        if (!c.escLocked) return { mode: "browser-instant", text: (cap ? "Esc released the mouse (browser)" : "Esc leaves fullscreen at once (browser)") + escTipText(c.tip), barMs: 0 };
        if (cap && full && forced !== null && forced <= rel)
            return { mode: "browser-limited", text: "Hold Esc ~" + escSeconds(forced) + " to release the mouse and leave fullscreen (browser-controlled)", barMs: forced };
        var parts = [], bar = 0;
        if (cap) { parts.push(escSeconds(rel) + " to release the mouse"); bar = rel; }
        if (full) {
            var br = forced !== null && forced < fs;
            parts.push((br ? "~" + escSeconds(forced) : escSeconds(fs)) + " to leave fullscreen" + (br ? " (browser)" : ""));
            bar = br ? forced : fs;
        }
        return { mode: "hold", text: "Hold Esc " + parts.join(" \u00b7 "), barMs: bar };
    }

    // Client-side mute (the application bar's Mute button): the audio keeps streaming, this page just stops playing it. Every
    // AudioContext the client makes is suspended while muted (and kept suspended if the client tries to resume it), <audio>/<video>
    // elements are muted, and unmuting resumes them. Nothing about the session or the host changes.
    // upstream-patch: selkies/0005
    function createMuter() {
        var muted = false, ctxs = [];
        return {
            track: function (ctx) { ctxs.push(ctx); if (muted) { try { ctx.suspend(); } catch (e) { /* closed */ } } return ctx; },
            set: function (on) {
                muted = !!on;
                ctxs.forEach(function (c) { try { if (muted) c.suspend(); else c.resume(); } catch (e) { /* closed */ } });
                return muted;
            },
            muted: function () { return muted; }
        };
    }

    // Every audio/video element the client makes, whenever it makes it: a WebRTC audio track is attached to an element created AFTER the user pressed
    // Mute (or to a detached `new Audio()`), which a one-time sweep of the document misses. remember() mutes it at once if mute is on; apply() sets all.
    // upstream-patch: selkies/0005
    function createMediaTracker(isMuted) {
        var seen = [];
        return {
            remember: function (el) {
                if (!el) return el;
                if (seen.indexOf(el) < 0) { seen.push(el); if (seen.length > 64) seen.shift(); }
                if (isMuted()) el.muted = true;
                return el;
            },
            apply: function (on) { seen.forEach(function (el) { el.muted = !!on; }); },
            count: function () { return seen.length; }
        };
    }

    // 1c. The client's decoder fallback lives in its storage, which a reload of this frame (and the page's new frame) wipes: it would
    //     take the saved encoder again and fail again, without end. So the frame tells the page what it fell back to, and the page
    //     hands it to the next frame in the boot message. Both directions carry fixed words and a small count, checked on both sides,
    //     and nothing is stored outside the page's memory. A frame only reports when the boot message has `fallback` (a page that
    //     would treat an unknown message as a violation never gets one).
    // upstream-patch: selkies/0031
    var ENCODER = /^(h264enc|h265enc|vp8enc|vp9enc|av1enc|jpeg)$/;
    function fallbackState(local, session, prefix) {          // -> the report, or null
        var use = local.getItem(prefix + "_encoder"), failed = local.getItem(prefix + "_encoder_pick"), crashes = Number(local.getItem(prefix + "_crash_count")) || 0;
        if (!ENCODER.test(String(use))) return null;
        return { t: "fallback", use: use, failed: ENCODER.test(String(failed)) && failed !== use ? failed : "",
                 why: /decoder crash/.test(String(session.getItem(prefix + "_encoder_pick_tab"))) ? "crash" : "no-decoder",
                 crashes: crashes >= 0 && crashes <= 99 && crashes === Math.floor(crashes) ? crashes : 0 };
    }
    function watchFallback(local, session, prefix, send, later) {
        var queued = false;
        function queue() {                        // after the client's whole fallback has written its keys
            if (queued) return;
            queued = true;
            later(function () { queued = false; var m = fallbackState(local, session, prefix); if (m) send(m); });
        }
        function hook(store, method, key) {
            var real = store[method];
            store[method] = function (k) { var r = real.apply(this, arguments); if (String(k) === prefix + key) queue(); return r; };
        }
        hook(session, "setItem", "_encoder_pick_tab");          // the client switched encoders by itself
        hook(local, "setItem", "_crash_count");                 // its decoder "crashed" (the last write before it reloads)
        var remove = local.removeItem;                          // a minute of healthy picture clears the count: the page forgets it too
        local.removeItem = function (k) { var r = remove.apply(this, arguments); if (String(k) === prefix + "_crash_count") send({ t: "fallback", use: "", failed: "", why: "healthy", crashes: 0 }); return r; };
    }
    // Before the client starts, after the saved defaults: an encoder that just failed in this window is not taken again.
    function applyFallback(storage, fb, prefix) {             // returns the encoder it forced, or null
        if (!fb || typeof fb !== "object") return null;
        if (typeof fb.crashes === "number" && fb.crashes > 0 && fb.crashes <= 99 && fb.crashes === Math.floor(fb.crashes)) storage.setItem(prefix + "_crash_count", String(fb.crashes));
        if (typeof fb.use !== "string" || !ENCODER.test(fb.use) || !Array.isArray(fb.failed)) return null;
        var saved = storage.getItem(prefix + "_encoder");
        if (saved !== null && fb.failed.indexOf(saved) < 0) return null;       // the saved encoder has not failed here
        storage.setItem(prefix + "_encoder", fb.use);
        storage.show(prefix + "_encoder");                    // as applyDefaults: the first SETTINGS message must carry it
        return fb.use;
    }

    var api = { createMuter: createMuter, createMediaTracker: createMediaTracker, cursorHidden: cursorHidden, createAutoGrab: createAutoGrab, createEscHold: createEscHold, createEscLadder: createEscLadder, escPlan: escPlan, ESC_RELEASE_MOUSE_MS: ESC_RELEASE_MOUSE_MS, ESC_EXIT_FULLSCREEN_MS: ESC_EXIT_FULLSCREEN_MS, memStorage: memStorage, resolve: resolve, depsOf: depsOf, order: order, rewrite: rewrite,
                rewriteCodecUrls: rewriteCodecUrls, codecNames: codecNames,
                storagePrefix: storagePrefix, settingsSeeds: settingsSeeds, seedSettings: seedSettings, createHideDebounce: createHideDebounce,
                isHideHandler: isHideHandler, isStatusRequest: isStatusRequest, STATUS_BODY: STATUS_BODY, statusBodyFor: statusBodyFor, isTurnRequest: isTurnRequest,
                TURN_BODY: TURN_BODY, sanitizeRtcConfig: sanitizeRtcConfig, wsPathKind: wsPathKind, SIGNAL_PATH: SIGNAL_PATH, classicInlineWorkers: classicInlineWorkers,
                isRefusedSelfPost: isRefusedSelfPost, deliverSelfPost: deliverSelfPost, createFocusGate: createFocusGate,
                createClipAssembler: createClipAssembler, rtcClipToWs: rtcClipToWs, clipSetMessages: clipSetMessages, isPasteKey: isPasteKey, createPasteGate: createPasteGate, b64ToText: b64ToText, CLIP_MAX: CLIP_MAX,
                applyDefaults: applyDefaults, readDefaults: readDefaults, DEFAULT_KEYS: DEFAULT_KEYS,
                reportDecoderOutput: reportDecoderOutput, PRESENT_ANCHOR: PRESENT_ANCHOR, fallbackState: fallbackState, watchFallback: watchFallback, applyFallback: applyFallback,
                PATH_OK: PATH_OK, selfFetchDenied: selfFetchDenied, stripFontFaces: stripFontFaces, dataJsText: dataJsText };
    if (typeof window === "undefined") {
        if (typeof module !== "undefined" && module.exports) module.exports = api;
        return;
    }

    // upstream-patch: selkies/0006
    // ---- 1. storage stand-ins (the real ones throw SecurityError in an opaque origin) -------------
    function defineAll(name, value) {
        try { Object.defineProperty(window, name, { value: value, configurable: true }); } catch (e) { /* keep going */ }
    }
    var cfg = { popout: false, hidePauseAfter: 10, clip: false, transport: "websocket" };       // set by the boot message; every pop-out adapter reads it when it runs
    var stand = memStorage(), tabStand = memStorage();
    defineAll("localStorage", stand);
    defineAll("sessionStorage", tabStand);
    try {
        Object.defineProperty(document, "cookie", { get: function () { return ""; }, set: function () {}, configurable: true });
    } catch (e) { /* keep going */ }

    // ---- 1b. quiet the CSP-refused self requests and the data: worklets (see the helpers above) -----
    // upstream-patch: selkies/0008
    if (typeof window.fetch === "function") {
        var nativeFetch = window.fetch;
        window.fetch = function (input, init) {
            // upstream-patch: selkies/0008, selkies/0027
            if ((cfg.popout || cfg.transport === "webrtc") && isStatusRequest(input, window.location.href))
                return Promise.resolve(new Response(statusBodyFor(cfg.transport), { status: 200, headers: { "Content-Type": "application/json" } }));
            if (cfg.transport === "webrtc" && isTurnRequest(input, window.location.href))
                return Promise.resolve(new Response(TURN_BODY, { status: 200, headers: { "Content-Type": "application/json" } }));
            if (selfFetchDenied(input, window.location.href))
                return Promise.reject(new TypeError("Failed to fetch (not available inside the sandboxed frame)"));
            return nativeFetch.apply(window, arguments);
        };
    }
    // upstream-patch: selkies/0004
    try {
        if (window.AudioWorklet && window.AudioWorklet.prototype && window.AudioWorklet.prototype.addModule) {
            var nativeAddModule = window.AudioWorklet.prototype.addModule;
            window.AudioWorklet.prototype.addModule = function (url, options) {
                var text = dataJsText(url);
                if (text === null) return nativeAddModule.call(this, url, options);
                var blobUrl = URL.createObjectURL(new Blob([text], { type: "text/javascript" }));
                var done = function () { try { URL.revokeObjectURL(blobUrl); } catch (e) { /* gone */ } };
                var p = nativeAddModule.call(this, blobUrl, options);
                p.then(done, done);
                return p;
            };
        }
    } catch (e) { /* no AudioWorklet here: nothing to patch */ }


    // ---- 1c. pop-out adapters (cfg.popout, set by the boot message; inert otherwise) -----------------------------------------
    // upstream-patch: selkies/0013
    try {
        var hideWrap = createHideDebounce(
            function () { return cfg.popout ? cfg.hidePauseAfter : null; },
            function () { return document.hidden; },
            function (f, ms) { return setTimeout(f, ms); }, function (t) { clearTimeout(t); });
        var hideWrapped = new WeakMap();
        var nativeAdd = document.addEventListener, nativeRemove = document.removeEventListener;
        document.addEventListener = function (type, fn) {
            if (type === "visibilitychange" && isHideHandler(fn)) {
                var w = hideWrapped.get(fn);
                if (!w) { w = hideWrap(fn); hideWrapped.set(fn, w); }
                var a = Array.prototype.slice.call(arguments); a[1] = w;
                return nativeAdd.apply(this, a);
            }
            return nativeAdd.apply(this, arguments);
        };
        document.removeEventListener = function (type, fn) {
            var a = Array.prototype.slice.call(arguments);
            if (type === "visibilitychange" && hideWrapped.has(fn)) a[1] = hideWrapped.get(fn);
            return nativeRemove.apply(this, a);
        };
    } catch (e) { /* no document.addEventListener to wrap: the client keeps its own behaviour */ }
    // upstream-patch: selkies/0015
    try {
        var nativePost = window.postMessage;
        window.postMessage = function (msg, target) {
            if (this === window && deliverSelfPost(window, msg, target)) return;
            return nativePost.apply(this, arguments);
        };
        var focusGate = createFocusGate(function () { return !!(navigator.userActivation && navigator.userActivation.hasBeenActive); });
        var nativeFocus = HTMLElement.prototype.focus;
        var doFocus = function (el) { try { nativeFocus.call(el, { preventScroll: true }); } catch (e) { /* gone */ } };
        HTMLElement.prototype.focus = function () {
            if (cfg.popout && focusGate.park(this)) return;
            return nativeFocus.apply(this, arguments);
        };
        ["pointerdown", "keydown"].forEach(function (t) {
            window.addEventListener(t, function () { focusGate.activated(doFocus); }, true);
        });
    } catch (e) { /* keep going */ }

    // upstream-patch: selkies/0005
    var muter = createMuter();
    try {
        var NativeAC = window.AudioContext || window.webkitAudioContext;
        if (NativeAC) {
            var MutableAC = class extends NativeAC {
                constructor(a, b) { super(a, b); muter.track(this); }
                resume() { return muter.muted() ? Promise.resolve() : super.resume(); }
            };
            window.AudioContext = MutableAC;
            if (window.webkitAudioContext) window.webkitAudioContext = MutableAC;
        }
    } catch (e) { /* no AudioContext: nothing to mute */ }
    var media = createMediaTracker(function () { return muter.muted(); });
    try {
        var nativePlay = window.HTMLMediaElement.prototype.play;
        window.HTMLMediaElement.prototype.play = function () { media.remember(this); return nativePlay.apply(this, arguments); };
        new MutationObserver(function (recs) {
            recs.forEach(function (r) {
                Array.prototype.forEach.call(r.addedNodes, function (n) {
                    if (n.nodeType !== 1) return;
                    if (n.tagName === "AUDIO" || n.tagName === "VIDEO") media.remember(n);
                    else if (n.querySelectorAll) Array.prototype.forEach.call(n.querySelectorAll("audio,video"), function (el) { media.remember(el); });
                });
            });
        }).observe(document, { childList: true, subtree: true });
    } catch (e) { /* no media elements to follow */ }
    function setMuted(on) {
        muter.set(on);
        media.apply(on);
        try { Array.prototype.forEach.call(document.querySelectorAll("audio,video"), function (el) { el.muted = !!on; }); } catch (e) { /* none */ }
    }

    // ---- 2. the port, and the WebSocket replacement ------------------------------------------------
    var port = null, nextId = 1, sockets = {};
    var Native = window.WebSocket;

    function send(m, transfer) { if (port) port.postMessage(m, transfer || []); }

    // upstream-patch: selkies/0007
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
            send({ t: "open", id: this._id, path: (cfg.transport === "webrtc" ? SIGNAL_PATH : "/api/websockets") + u.search, protocols: protos.join(", ") });   // upstream-patch: selkies/0027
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
        if (u && u.host === new URL(window.location.href).host && wsPathKind(u.pathname, cfg.transport))          // upstream-patch: selkies/0027
            return new BrokerWebSocket(url, protocols);
        return protocols === undefined ? new Native(url) : new Native(url, protocols);   // blocked by connect-src anyway
    }
    Shim.prototype = Native.prototype;
    ["CONNECTING", "OPEN", "CLOSING", "CLOSED"].forEach(function (k) { Shim[k] = Native[k]; });
    window.WebSocket = Shim;

    // ---- 2b. RTCPeerConnection (upstream-patch: selkies/0027) ------------------------------------------------------------------------
    // The package CSP cannot close the UDP path (connect-src does not govern WebRTC, and Chromium 151 does not honour a `webrtc 'block'` directive:
    // docs/SELKIES.md), so the shell does what it can. A WebSocket desktop has no use for WebRTC: the constructor throws. A WebRTC desktop gets a
    // connection with no ICE server at all, and the page is told every state change (to show the fallback when it never connects). This is a
    // defence in depth against a mistake or a changed upstream default, NOT a boundary against hostile code inside the frame (docs/SELKIES.md).
    // The session's data channels (WebRTC): where its clipboard messages arrive and where ours go. Our listener is registered when the connection is made,
    // before the client assigns its own handler, so it sees every message first; it only LOOKS (the client still gets everything).
    var dataChannels = [];
    function hookChannel(ch) {
        if (!ch || ch.label === "pointer") return;                    // the pointer channel only carries motion to the session
        dataChannels.push(ch);
        ch.addEventListener("close", function () { var i = dataChannels.indexOf(ch); if (i >= 0) dataChannels.splice(i, 1); });
        ch.addEventListener("message", function (ev) {
            if (!(cfg.popout && cfg.clip)) return;                   // the session's Clipboard setting: off = nothing leaves the frame
            if (typeof ev.data === "string") {
                var w = rtcClipToWs(ev.data);
                if (w === null) return;
                if (clipGz > 0) clipChain = clipChain.then(function () { clipFeed(w); });     // keep the order: compressed chunks are still being inflated
                else clipFeed(w);
                return;
            }
            if (!(ev.data instanceof ArrayBuffer)) return;
            var u8 = new Uint8Array(ev.data.slice(0));                  // a message of 512 characters or more arrives gzipped (measured: a bare gzip stream, 1f 8b)
            if (u8.length < 3 || u8[0] !== 0x1f || u8[1] !== 0x8b || typeof DecompressionStream === "undefined") return;
            clipGz++;
            clipChain = clipChain.then(function () {
                return new Response(new Blob([u8]).stream().pipeThrough(new DecompressionStream("gzip"))).text();
            }).then(function (t) { var w2 = rtcClipToWs(t); if (w2 !== null) clipFeed(w2); }, function () { /* not ours to report */ }).then(function () { clipGz--; });
        });
    }
    (function () {
        var Native = window.RTCPeerConnection;
        if (typeof Native !== "function") return;
        function Guard(config, constraints) {
            if (cfg.transport !== "webrtc") throw new DOMException("WebRTC is not used by this session", "NotSupportedError");
            var pc = new Native(sanitizeRtcConfig(config), constraints);
            var report = function () { send({ t: "rtc", state: String(pc.connectionState || ""), ice: String(pc.iceConnectionState || "") }); };
            pc.addEventListener("connectionstatechange", report);
            pc.addEventListener("iceconnectionstatechange", report);
            pc.addEventListener("datachannel", function (ev) { hookChannel(ev.channel); });
            return pc;
        }
        Guard.prototype = Native.prototype;
        if (typeof Native.generateCertificate === "function") Guard.generateCertificate = Native.generateCertificate.bind(Native);
        var nativeSet = Native.prototype.setConfiguration;
        if (typeof nativeSet === "function") Native.prototype.setConfiguration = function (c) { return nativeSet.call(this, sanitizeRtcConfig(c)); };
        defineAll("RTCPeerConnection", Guard);
        defineAll("webkitRTCPeerConnection", Guard);
    })();

    function onPortMessage(ev) {
        var m = ev.data;
        if (!m || typeof m !== "object") return;
        if (m.t === "boot") { boot(m).catch(function (e) { fail("could not start the client: " + (e && e.message)); }); return; }
        if (m.t === "clip-state" || m.t === "clip-set" || m.t === "clip-none") { onClipMessage(m); return; }      // upstream-patch: selkies/0016
        // upstream-patch: selkies/0029
        if (m.t === "settings-get") { send({ t: "settings", seq: m.seq, values: readDefaults(stand, storagePrefix(window.location.origin, window.location.pathname)) }); return; }
        var s = sockets[m.id];
        if (!s) return;
        if (m.t === "open") { s.readyState = 1; s._emit("open"); }
        else if (m.t === "msg" && s.readyState === 1) {
            if (m.kind === 1) {
                var txt = String(m.data);
                if (cap) cap.cursor(cursorHidden(txt));
                // upstream-patch: selkies/0016
                if (cfg.popout && cfg.clip && clipIn(txt)) return;                // our own "cr" answer: not the client's
                // upstream-patch: selkies/0006
                if (cfg.popout) seedSettings(stand, txt, storagePrefix(window.location.origin, window.location.pathname));
                s._emit("message", { data: txt });
            }
            else {
                var copy = new Uint8Array(m.data);                       // make it a buffer of THIS realm
                if (cfg.popout && cfg.clip) clipInBinary(copy);          // upstream-patch: selkies/0016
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
        if (m.transport === "webrtc") cfg.transport = "webrtc";    // upstream-patch: selkies/0027 (set once, before the client starts)
        if (m.popout === true) {                                  // a pop-out window (selkies-ui.js): the pop-out adapters switch on
            cfg.popout = true;
            cfg.clip = m.clip === true;
            // The frame has no clipboard (the page owns it, selkies/0016). With none exposed the client's own clipboard engine takes its
            // "no clipboard" branch quietly instead of failing (and logging) on every focus, copy and paste.
            try { Object.defineProperty(navigator, "clipboard", { get: function () { return undefined; }, configurable: true }); } catch (e) { /* keep it */ }
            if (typeof m.hidePauseAfter === "number" && m.hidePauseAfter >= -1 && m.hidePauseAfter <= 86400 && m.hidePauseAfter === Math.floor(m.hidePauseAfter)) cfg.hidePauseAfter = m.hidePauseAfter;
        }
        if (!modules || typeof modules !== "object" || !Array.isArray(entry)) throw new Error("bad boot message");
        (m.styles || []).forEach(function (css) {
            var st = document.createElement("style"); st.textContent = stripFontFaces(css); document.head.appendChild(st);
        });
        document.title = "Selkies";
        // upstream-patch: selkies/0029
        applyDefaults(stand, m.defaults, storagePrefix(window.location.origin, window.location.pathname));
        // upstream-patch: selkies/0031
        if (m.fallback && typeof m.fallback === "object") {
            var prefix = storagePrefix(window.location.origin, window.location.pathname);
            applyFallback(stand, m.fallback, prefix);
            watchFallback(stand, tabStand, prefix, send, function (f) { setTimeout(f, 0); });
        }
        // upstream-patch: selkies/0012
        window.__SELKIES_DEFER_INITIALIZATION = true;           // what the client's own index.html sets inline
        var urls = {};
        // codecs first: the client modules refer to them by URL (rewriteCodecUrls); nothing imports them
        order(modules, codecNames(modules)).concat(order(modules, entry)).forEach(function (n) {
            if (n in urls) return;
            urls[n] = URL.createObjectURL(new Blob([rewrite(n, String(modules[n]), urls, { popout: cfg.popout })], { type: "text/javascript" }));
        });
        for (var i = 0; i < entry.length; i++) await import(urls[entry[i]]);
    }

    // ---- 3a. the clipboard bridge (pop-out; cfg.clip = the session's Clipboard setting, kept current by the page) -------------------
    // The page (selkies-ui.js, selkies-client.js createClipboardSync) owns navigator.clipboard. Here: (remote -> local) every text clipboard
    // message of the session is forwarded to the page as {t:"clip-out", text}; the client still receives it unchanged. (local -> remote) on
    // paste intent the page is asked for the browser's clipboard ({t:"clip-need", seq}); an answer {t:"clip-set", text} is sent to the
    // session as `cw,...`, then `cr` is sent and its `clipboard_reply,cr` (or 150 ms) counts as "the session has it"; only then is the
    // held paste keystroke delivered (replayed as a copy the client accepts: the same flag its own paste hold uses).
    // upstream-patch: selkies/0016
    var clipAsm = createClipAssembler(), clipSeq = 0, clipWait = {}, clipAcks = [], clipTid = 900000, clipGesture = 0;
    var CLIP_READ_MAX = 300, CLIP_ACK_MS = 150;
    function openSocket() {
        var k, i;
        // a WebRTC desktop's only WebSocket is the SIGNALLING one, which must never be handed a session command: its text commands (cw, cws, cwd, cwe, cr) go
        // over the session's data channel, the same strings
        if (cfg.transport === "webrtc") {
            for (i = 0; i < dataChannels.length; i++) if (dataChannels[i].readyState === "open") return dataChannels[i];
            return null;
        }
        for (k in sockets) if (sockets[k].readyState === 1) return sockets[k];
        return null;
    }
    // The session gzips a text message of 512 characters or more when the client announced `_gz,1`: a binary frame, byte 5 then gzip.
    // Those are inflated here (in order with the plain ones) only to look for clipboard text; the client still gets the original frame.
    var clipChain = Promise.resolve(), clipGz = 0;
    function clipFeed(txt) {
        var text = clipAsm.feed(txt);
        if (text !== null) send({ t: "clip-out", text: text });
    }
    function clipIn(txt) {                                       // true = swallow (our acknowledgement)
        if (txt === "clipboard_reply,cr" && clipAcks.length) { var a = clipAcks.shift(); a(); return true; }
        if (clipGz > 0) clipChain = clipChain.then(function () { clipFeed(txt); });
        else clipFeed(txt);
        return false;
    }
    function clipInBinary(u8) {
        if (u8.length < 2 || u8[0] !== 5 || typeof DecompressionStream === "undefined") return;
        var body = u8.slice(1);
        clipGz++;
        clipChain = clipChain.then(function () {
            return new Response(new Blob([body]).stream().pipeThrough(new DecompressionStream("gzip"))).text();
        }).then(function (t) { clipFeed(t); }, function () { /* not ours to report */ }).then(function () { clipGz--; });
    }
    function clipToSession(text) {                               // -> Promise: settled when the session has acknowledged (or 150 ms)
        var s = openSocket(), msgs = clipSetMessages(text, ++clipTid);
        if (!s || !msgs.length) return Promise.resolve();
        return new Promise(function (resolve) {
            var done = false;
            function fin() { if (!done) { done = true; resolve(); } }
            msgs.forEach(function (x) { s.send(x); });
            clipAcks.push(fin); s.send("cr");
            setTimeout(function () { var i = clipAcks.indexOf(fin); if (i >= 0) clipAcks.splice(i, 1); fin(); }, CLIP_ACK_MS);
        });
    }
    function clipRequest() {                                     // -> Promise: the page answered and any new text is in the session
        if (!cfg.popout || !cfg.clip || !port) return Promise.resolve();
        return new Promise(function (resolve) {
            var seq = ++clipSeq;
            clipWait[seq] = resolve;
            send({ t: "clip-need", seq: seq });
            setTimeout(function () { if (clipWait[seq]) { delete clipWait[seq]; resolve(); } }, CLIP_READ_MAX);
        });
    }
    function onClipMessage(m) {
        if (m.t === "clip-state") { cfg.clip = m.on === true; return; }
        var w = clipWait[m.seq];
        if (m.t === "clip-none") { if (w) { delete clipWait[m.seq]; w(); } return; }
        if (!cfg.clip || typeof m.text !== "string") { if (w) { delete clipWait[m.seq]; w(); } return; }
        clipToSession(m.text).then(function () { delete clipWait[m.seq]; if (w) w(); });
    }
    var pasteGate = createPasteGate({
        request: clipRequest, now: function () { return performance.now(); },
        setTimer: function (f, ms) { return setTimeout(f, ms); }, clearTimer: function (t) { clearTimeout(t); }, maxMs: 450, freshMs: 300,
        replay: function (ev) {
            try {
                var c = new KeyboardEvent(ev.type, ev);
                c.__selkiesClipReplay = true; c.__edyClipReplay = true;     // the client's own paste hold ignores it; so does this gate
                (ev.target && ev.target.dispatchEvent ? ev.target : window).dispatchEvent(c);
            } catch (e) { /* the page is gone */ }
        }
    });
    function setupClipboard() {
        window.addEventListener("keydown", function (ev) {
            if (!cfg.popout || !cfg.clip || ev.__edyClipReplay || !ev.isTrusted) return;
            if (!ev.repeat && (ev.code === "ControlLeft" || ev.code === "ControlRight" || ev.code === "MetaLeft" || ev.code === "MetaRight")) pasteGate.prefetch();
            if (pasteGate.key(ev)) { ev.preventDefault(); ev.stopImmediatePropagation(); }
        }, true);
        window.addEventListener("keyup", function (ev) {
            if (!cfg.popout || !cfg.clip || ev.__edyClipReplay || !ev.isTrusted) return;
            if (pasteGate.holding() && pasteGate.key(ev)) { ev.preventDefault(); ev.stopImmediatePropagation(); }
        }, true);
        window.addEventListener("focus", function () { if (cfg.popout && cfg.clip) pasteGate.prefetch(); });
        // a click or key inside the frame is the user gesture the page may need to finish a write the browser deferred
        ["pointerdown", "keydown"].forEach(function (t) {
            window.addEventListener(t, function (ev) {
                var n = performance.now();
                if (!cfg.popout || !cfg.clip || !ev.isTrusted || n - clipGesture < 500) return;
                clipGesture = n; send({ t: "clip-gesture" });
            }, true);
        });
    }

    // ---- 3b. mouse capture (Pointer Lock) inside the frame ------------------------------------------
    // The parent page cannot lock the pointer for us (the lock must be requested by the document that owns the
    // element), so it sends {selkiesCapture: nonce, cmd} over window.postMessage (checked: source is the parent,
    // origin is the real origin, nonce matches) and this code calls requestPointerLock on the client's input
    // element. Replies go back the same way: {selkiesCapture: nonce, ev}. No data crosses but fixed words.
    var cap = null, capFullscreen = false, overlay = null, pending = false;
    // upstream-patch: selkies/0009
    function capTarget() {
        return document.getElementById("overlayInput") || document.getElementById("videoCanvas")
            || document.getElementById("videoWorkerCanvas") || document.querySelector("canvas") || document.documentElement;
    }
    function tellParent(ev) { try { window.parent.postMessage({ selkiesCapture: nonce, ev: ev }, parentOrigin); } catch (e) { /* gone */ } }
    function removeOverlay() { if (overlay && overlay.parentNode) overlay.parentNode.removeChild(overlay); overlay = null; }
    function lockNow(el, onOk, onFail) {
        var done = false;
        function fail(e) { if (!done) { done = true; onFail(e); } }
        function ok() { if (!done) { done = true; onOk(); } }
        function plain() {
            var p; try { p = el.requestPointerLock(); } catch (e) { fail(e); return; }
            if (p && typeof p.then === "function") p.then(ok, fail);
            else setTimeout(function () { if (document.pointerLockElement) ok(); else fail(new Error("no lock")); }, 300);
        }
        var p;
        try { p = el.requestPointerLock({ unadjustedMovement: true }); } catch (e) { plain(); return; }
        if (p && typeof p.then === "function") p.then(ok, function (e) { if (e && e.name === "NotSupportedError") plain(); else fail(e); });
        else setTimeout(function () { if (document.pointerLockElement) ok(); else plain(); }, 300);
    }
    function keyLockEscape() {
        try { if (capFullscreen && navigator.keyboard && navigator.keyboard.lock) navigator.keyboard.lock(["Escape"]).then(
            function () { tellParent("keylock"); }, function () { tellParent("nokeylock"); }); } catch (e) { tellParent("nokeylock"); }
    }
    function keyUnlock() { try { if (navigator.keyboard && navigator.keyboard.unlock) navigator.keyboard.unlock(); } catch (e) { /* ignore */ } }
    // Show "click to capture" over the frame; the click is a user gesture INSIDE this document, which always
    // satisfies Pointer Lock's user-activation rule.
    function showOverlay(auto) {
        if (overlay) return;
        var o = document.createElement("div");
        o.setAttribute("role", "button");
        o.style.cssText = "position:fixed;inset:0;z-index:2147483647;display:flex;align-items:center;justify-content:center;"
            + "background:rgba(0,0,0,.35);color:#fff;font:600 16px system-ui,sans-serif;cursor:pointer;text-align:center";
        o.textContent = "Click to capture the mouse";
        o.addEventListener("click", function (ev) {
            ev.preventDefault(); ev.stopPropagation(); removeOverlay();
            lockNow(capTarget(), function () {}, function () { tellParent("failed"); });
        }, true);
        document.body.appendChild(o); overlay = o;
        tellParent(auto ? "needclick-auto" : "needclick");
    }
    function capture(auto) {
        if (document.pointerLockElement) return;
        if (pending) return;
        pending = true;
        lockNow(capTarget(), function () { pending = false; }, function () { pending = false; showOverlay(!!auto); });
    }
    var esc = null, selfRelease = false, relPending = false;
    // What the parent told us about the Esc key (the lock result lives in the TOP document: Keyboard Lock is refused in this frame).
    var escCfg = { lock: false, tip: null, forcedMs: null, releaseMs: ESC_RELEASE_MOUSE_MS, exitFsMs: ESC_EXIT_FULLSCREEN_MS };
    function releaseMouse() {
        selfRelease = true;
        try { if (document.pointerLockElement) document.exitPointerLock(); } catch (e) { /* ignore */ }
        removeOverlay();
        if (cap) cap.suppress();
    }
    // ---- the floating Esc toast (inside the frame, top centre of the stream; never takes focus or pointer events) ----
    var escToast = null, escBar = null, escToastTimer = null;
    function escCtx() {
        return { captured: !!document.pointerLockElement, fullscreen: capFullscreen, escLocked: escCfg.lock, forcedMs: escCfg.forcedMs,
                 releaseMs: escCfg.releaseMs, exitFsMs: escCfg.exitFsMs, tip: escCfg.tip };
    }
    function escToastShow(text, barMs) {
        if (!text) return;
        if (!escToast) {
            var t = document.createElement("div");
            t.setAttribute("role", "status"); t.setAttribute("aria-live", "polite");
            t.style.cssText = "position:fixed;left:50%;top:12px;transform:translateX(-50%);z-index:2147483646;pointer-events:none;"
                + "max-width:calc(100vw - 2rem);box-sizing:border-box;padding:.6rem 1rem .75rem;font:13px system-ui,sans-serif;color:#fff;"
                + "background:rgba(20,20,24,.92);border:1px solid rgba(255,255,255,.25);border-radius:6px;box-shadow:0 8px 32px rgba(0,0,0,.5);"
                + "text-align:center;overflow:hidden";
            var msg = document.createElement("div");
            var track = document.createElement("div");
            track.style.cssText = "position:absolute;left:0;right:0;bottom:0;height:4px;background:rgba(255,255,255,.15)";
            var bar = document.createElement("div");
            bar.style.cssText = "height:100%;width:0;background:#6cf";
            track.appendChild(bar); t.appendChild(msg); t.appendChild(track);
            (document.body || document.documentElement).appendChild(t);
            escToast = t; escBar = bar;
        }
        escToast.firstChild.textContent = text;
        escToast.style.display = "block";
        escBar.style.transition = "none"; escBar.style.width = "0";
        if (barMs > 0) { void escBar.offsetWidth; escBar.style.transition = "width " + barMs + "ms linear"; escBar.style.width = "100%"; }
        if (escToastTimer) clearTimeout(escToastTimer);
        escToastTimer = null;
    }
    function escToastHide(afterMs) {
        if (escToastTimer) clearTimeout(escToastTimer);
        escToastTimer = setTimeout(function () { escToastTimer = null; if (escToast) escToast.style.display = "none"; }, afterMs || 0);
    }
    function escOnDown() {
        var p = escPlan(escCtx());
        if (p.mode === "none" || p.mode === "browser-instant") return;
        escToastShow(p.text, p.barMs);
    }
    function setupCapture() {
        cap = createAutoGrab(function () { capture(true); }, 250,
            function (f, ms) { return setTimeout(f, ms); }, function (t) { clearTimeout(t); });
        esc = makeEsc();
        document.addEventListener("pointerlockchange", function () {
            if (document.pointerLockElement) { removeOverlay(); selfRelease = false; relPending = false; tellParent("locked"); keyLockEscape(); }
            else {
                var mine = selfRelease; selfRelease = false;
                cap.suppress();
                // while the Esc key is still held the lock must stay (the parent drops it on "released"): a release at 4 s must
                // not become a fullscreen exit at once; "released" follows on key up
                if (esc.held()) relPending = true; else { keyUnlock(); tellParent("released"); }
                // no keyboard lock = the browser's own Esc handling released the mouse (it never reaches this page): say so
                if (!mine && !escCfg.lock && document.hasFocus()) escToastShowNow("Esc released the mouse (browser)" + escTipText(escCfg.tip));
            }
        });
        document.addEventListener("pointerlockerror", function () { /* capture() decides via the request's promise */ });
        // Esc reaches this page only while Keyboard Lock holds it (the browser then still forces its own hold, escCfg.forcedMs) or in
        // a browser that does not take it; without the lock the browser releases the lock on a plain Esc by itself (nothing to do).
        document.addEventListener("keydown", function (ev) {
            if (ev.code !== "Escape" || !(document.pointerLockElement || capFullscreen)) return;
            if (!ev.repeat) escOnDown();
            esc.down(ev.repeat);
        }, true);
        document.addEventListener("keyup", function (ev) {
            if (ev.code !== "Escape") return;
            esc.up(); escToastHide(0);
            if (relPending) { relPending = false; keyUnlock(); tellParent("released"); }
        }, true);
    }
    function escToastShowNow(text) { escToastShow(text, 0); escToastHide(escCfg.tip ? 4500 : 2500); }
    function makeEsc() {
        if (esc) esc.reset();
        return createEscLadder([
            { ms: escCfg.releaseMs, run: function () {                       // stage 1: the mouse, and nothing else
                if (document.pointerLockElement) { releaseMouse(); escToastShow("Mouse released · keep holding Esc to leave fullscreen", capFullscreen ? Math.max(0, escCfg.exitFsMs - escCfg.releaseMs) : 0); }
            } },
            { ms: escCfg.exitFsMs, run: function () { if (capFullscreen) tellParent("esc-exit-fs"); } }   // stage 2: the page leaves fullscreen
        ], function () { return performance.now(); }, function (f, ms) { return setTimeout(f, ms); }, function (t) { clearTimeout(t); });
    }
    function escMs(v, dflt) { return typeof v === "number" && isFinite(v) && v >= 100 && v <= 120000 ? Math.round(v) : dflt; }
    function onCapMessage(ev) {
        if (ev.source !== window.parent || ev.origin !== parentOrigin) return;
        var d = ev.data;
        if (!d || typeof d !== "object" || d.selkiesCapture !== nonce) return;
        if (d.cmd === "capture") capture(false);
        else if (d.cmd === "mute") setMuted(d.on === true);
        else if (d.cmd === "release") releaseMouse();
        else if (d.cmd === "esc-policy") {      // fixed shape: booleans and bounded numbers only
            escCfg = { lock: d.lock === true, tip: d.tip === "chrome" || d.tip === "fullscreen" ? d.tip : null, forcedMs: d.forcedMs === null || d.forcedMs === undefined ? null : escMs(d.forcedMs, null),
                       releaseMs: escMs(d.releaseMs, ESC_RELEASE_MOUSE_MS), exitFsMs: escMs(d.exitFsMs, ESC_EXIT_FULLSCREEN_MS) };
            esc = makeEsc();
        }
        else if (d.cmd === "fullscreen") {
            capFullscreen = !!d.on;
            cap.fullscreen(capFullscreen);
            if (capFullscreen) { if (document.pointerLockElement) keyLockEscape(); }
            else { releaseMouse(); keyUnlock(); }
        }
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
        setupCapture();
        setupClipboard();
        window.addEventListener("message", onCapMessage);
        window.parent.postMessage({ selkiesReady: nonce }, parentOrigin);
    } else {
        fail("This page is only meant to run inside the Remote Desktop plugin.");
    }
})();
