// SPDX-License-Identifier: BSD-3-Clause
//
// cockpit-guac-rdp frontend.
//
// Opens a Cockpit stream channel to the edy-rdp relay's AF_UNIX socket (NOT a
// TCP port — guacd is never on the host), speaks the Guacamole protocol to it,
// and renders with guacamole-common-js. The relay authenticates the peer
// (SO_PEERCRED), binds the session UUID to that user, enforces the console gate,
// and keepalives guacd. The browser never sees guacd, never sees a TCP port, and
// (in automatic mode) never sees the RDP gate key.
(function () {
    "use strict";

    var SOCK = "/run/edy-rdp/guacd.sock";     // relay ingress (bind-mounted)
    var RDP_HOST = "127.0.0.1"; // guacd runs in the host netns (nft-gated), so grd is on loopback

    // scenario -> { port, mode, admin } . The relay independently enforces the
    // admin gate; the marker below lets it identify the scenario authoritatively.
    // Connection plumbing only: the Session form (labels, notes, fields, options) is schema/session-types.json,
    // and a test keeps port/mode/managed/admin/remote/vnc here equal to its x-connection and flags.
    var TARGETS = {
        isolated: { port: "3390", mode: null, managed: true },
        virtual:  { port: "3389", mode: "extend" },
        console:  { port: "3389", mode: "mirror-primary", admin: true },
        greeter:  { port: "3390", mode: null, admin: true },
        "wayland-vnc": { port: "", mode: null, managed: true },
        vnc:      { port: "5900", mode: null, remote: true, vnc: true },
        remote:   { port: "3389", mode: null, remote: true }
    };
    var CONTROL = "/run/edy-rdp/control.sock";
    // grd refuses console/virtual outright while the seat is locked ("Session
    // creation inhibited"). Matching that refusal lets the panel explain what to
    // do about it. It deliberately does NOT redirect to the greeter: the greeter
    // starts a NEW session and cannot attach to the locked one, so it resets the
    // login rather than resuming it.
    var LOCKED_SEAT_RE = /physical screen is locked/i;
    var KEEPALIVE_MS = 4000;
    var currentUuid = null;

    // One request/response over the relay's control socket (newline-delimited JSON).
    function controlRequest(obj) {
        return new Promise(function (resolve, reject) {
            var ch, buf = "", done = false;
            try { ch = cockpit.channel({ payload: "stream", unix: CONTROL }); }
            catch (e) { reject(e); return; }
            function finish(v, err) { if (done) return; done = true; try { ch.close(); } catch (e) {} err ? reject(err) : resolve(v); }
            ch.addEventListener("message", function (ev, payload) {
                buf += (typeof payload === "string") ? payload : new TextDecoder("utf-8").decode(payload);
                var nl = buf.indexOf("\n");
                if (nl >= 0) { try { finish(JSON.parse(buf.slice(0, nl))); } catch (e) { finish(null, e); } }
            });
            ch.addEventListener("close", function (ev, options) {
                if (!done) { if (buf.trim()) { try { return finish(JSON.parse(buf.trim())); } catch (e) {} }
                             finish(null, (options && options.problem) || "control channel closed"); }
            });
            ch.send(JSON.stringify(obj) + "\n");
        });
    }

    function $(id) { return document.getElementById(id); }
    // guacd VNC parameters. Both the clipboard and the audio channels are ALWAYS
    // negotiated with guacd so the Clipboard/Sound toggles can gate them LIVE in
    // the browser -- with no reconnect -- rather than only at connect:
    //   * clipboard: client.onclipboard (remote->browser) and a focus reader
    //     (browser->remote) honour the live clipboardOn flag; the browser's own
    //     clipboard is only ever touched while the toggle is on.
    //   * sound: playback is gated by suspending/resuming the shared Guacamole
    //     AudioContext (instant, mid-stream). guacd simply produces silence when
    //     the deployment has no audio source, so always offering it is harmless.
    // We deliberately do NOT set disable-copy/disable-paste here: those are fixed
    // at connect and would defeat a live toggle. The gate lives in the browser.
    function guacdValues(scenario) {
        var v = {};
        // I73: wayvnc speaks UTF-8 clipboard text but guacd's VNC default is ISO-8859-1,
        // which turned CJK/emoji (and any non-Latin-1) into mojibake in both directions.
        // Only the wayland-vnc scenario: the x11vnc bridge and a direct `vnc` host speak Latin-1.
        var enc = clipboardEncodingParam(scenario);
        if (enc) v["clipboard-encoding"] = enc;
        // Negotiate the audio channel ONLY when Sound is on at connect. Forcing it
        // on unconditionally made guacd attempt (and log a failed) PulseAudio
        // connection on every session and was implicated in a login-screen
        // regression, so it is opt-in again. Live mute/unmute via the shared
        // AudioContext still applies while connected; turning Sound on from off
        // takes effect on the next connect.
        if ($("opt-audio") && $("opt-audio").checked) v["enable-audio"] = "true";
        trace("sound", "connect: enable-audio=" + (v["enable-audio"] || "false"));
        return v;
    }

    // Live gate flags for the Sound/Clipboard toggles (mirrored from the checkboxes).
    var clipboardOn = true, soundOn = false, traceOn = false, clipReadHandler = null;
    var keyboardBlurHandler = null;   // releases stuck keys on focus loss -- see its own setup below
    var lastRemoteClip = null;   // newest text the session put on its clipboard (for the "Receive clipboard" button)
    // I76: per-scenario Clipboard auto-sync choice, remembered in localStorage.
    var CLIP_PREFS_LS_KEY = "edy-rdp-clip-prefs";
    function loadClipPrefs() {
        try { return JSON.parse(localStorage.getItem(CLIP_PREFS_LS_KEY) || "{}") || {}; } catch (e) { return {}; }
    }
    function saveClipPref(scenario, on) {
        if (!scenario) return;
        var p = loadClipPrefs(); p[scenario] = !!on;
        try { localStorage.setItem(CLIP_PREFS_LS_KEY, JSON.stringify(p)); } catch (e) { /* ignore */ }
    }
    function applyClipboardDefault(scenario) {
        var cb = $("opt-clipboard");
        if (!cb || !scenario) return;
        if (defaultsLayer) defaultsLayer.forget("clip");
        // edy-rdp:schema session-types -- the per-target default is declared in the schema; a remembered choice beats it
        cb.checked = clipboardAutoDefault(scenario, loadClipPrefs(), sessionForm ? sessionForm.defaultFor(scenario, "clipboard") : false);
        applyDefaultsToForm();   // a saved Selkies default beats the remembered choice (selkies-defaults.js)
        syncPassthroughFlags();
    }
    function syncPassthroughFlags() {
        clipboardOn = !$("opt-clipboard") || $("opt-clipboard").checked;
        soundOn = !!($("opt-audio") && $("opt-audio").checked);
        traceOn = !!($("opt-trace") && $("opt-trace").checked);
        xmouseOn = !$("opt-xmouse") || $("opt-xmouse").checked;
    }
    // Opt-in diagnostic logging for clipboard and sound specifically -- the two
    // paths this project's own history shows get reported as "just doesn't
    // work" with nothing to go on (see docs/KNOWN_ISSUES.md's clipboard
    // investigation, root-caused only by adding ad hoc console.log calls by
    // hand). Every decision point these two features actually make --
    // negotiated at connect, gated on/off, blocked by the browser, byte counts
    // -- goes to the browser console under one prefix, off by default so it
    // adds zero console noise for anyone not actively debugging one of these
    // two things. Trace lines are diagnostic text only, never the clipboard
    // CONTENTS themselves (byte counts, not the text) -- this toggle is meant
    // to be left on during a support session without exposing what was copied.
    // Kept in memory (not just printed) so the "Logs…" viewer (see
    // addViewLogsButton() below) can show it as a filterable table, not just
    // whatever happens to still be in the DevTools console scrollback. Same
    // opt-in gate as the console line itself (traceOn) -- this project's own
    // stated policy is byte counts/categories only, never clipboard CONTENTS,
    // which trace()'s callers already honor; capturing to this array adds no
    // new exposure beyond what already goes to the console. Capped so a
    // long-running session's trace can't grow this without bound.
    var traceLog = [];
    var TRACE_LOG_MAX = 2000;
    function trace(category, msg) {
        if (!traceOn) return;
        try {
            traceLog.push({ time: Date.now(), category: category, message: String(msg) });
            if (traceLog.length > TRACE_LOG_MAX) traceLog.shift();
        } catch (e) { /* ignore */ }
        try {
            (console.debug || console.log).call(console, "[guac-rdp:" + category + "] " + msg);
        } catch (e) { /* no console in this context */ }
    }
    // Sound gate: suspend/resume Guacamole's shared AudioContext. suspend() mutes
    // playback instantly, mid-stream; resume() is driven from the toggle's own
    // click (a user gesture), which satisfies browser autoplay policy.
    function applySoundGate() {
        try {
            var f = Guacamole.AudioContextFactory;
            var ctx = f && f.getAudioContext && f.getAudioContext();
            if (!ctx) { trace("sound", "gate: no AudioContext in this browser/context"); return; }
            if (soundOn) {
                if (ctx.state === "suspended" && ctx.resume) { trace("sound", "gate: resuming (state was " + ctx.state + ")"); ctx.resume(); }
                else trace("sound", "gate: on, already " + ctx.state);
            } else if (ctx.state === "running" && ctx.suspend) { trace("sound", "gate: suspending"); ctx.suspend(); }
            else trace("sound", "gate: off, already " + ctx.state);
        } catch (e) { trace("sound", "gate: threw " + e); }
    }
    // ---- audio + clipboard permission: unlock on a gesture, ask up front -----------
    // Browsers have NO permission prompt for autoplay: a page's AudioContext starts
    // only after a user gesture in that document (or the site setting "Sound: Allow").
    // A pop-out auto-connects from location.hash with no click of its own, so its
    // context stays suspended ("The AudioContext was not allowed to start"). Clipboard
    // READ does have a prompt, shown when navigator.clipboard.readText() runs during a
    // gesture. So: a one-shot gesture listener resumes the shared context, and a small
    // non-modal banner asks for one click that does both.
    // TESTHOOK:MEDIAUNLOCK:BEGIN -- tests/js/media_unlock.test.js extracts this block verbatim.
    var GESTURE_EVENTS = ["pointerdown", "keydown", "touchstart"];
    // audio is blocked when the context exists and is not running; with no context yet,
    // when the document has never had a user gesture (hasBeenActive === false).
    function audioBlocked(state, hasBeenActive) {
        return typeof state === "string" ? state !== "running" : hasBeenActive === false;
    }
    // o: { wantSound, audioState, hasBeenActive, clipOn, clipPerm } -> what the banner must ask for
    function mediaUnlockNeeds(o) {
        var audio = !!o.wantSound && audioBlocked(o.audioState, o.hasBeenActive);
        var clip = !!o.clipOn && o.clipPerm === "prompt";
        return { audio: audio, clip: clip, any: audio || clip };
    }
    // Run fn once, on the first pointerdown/keydown/touchstart in `target` (capture phase, so
    // nothing in the page can swallow it), then remove every listener. Returns a canceller.
    function onFirstGesture(target, fn) {
        var done = false;
        function remove() { GESTURE_EVENTS.forEach(function (t) { target.removeEventListener(t, handler, true); }); }
        function handler(ev) { if (done) return; done = true; remove(); fn(ev); }
        GESTURE_EVENTS.forEach(function (t) { target.addEventListener(t, handler, true); });
        return function cancel() { done = true; remove(); };
    }
    var MEDIA_BANNER_TEXT = "Click to enable sound and clipboard";
    var MEDIA_BANNER_NOTE = "In Chrome, Site settings \u2192 Sound \u2192 Allow for this address removes the click.";
    // TESTHOOK:MEDIAUNLOCK:END
    var clipPerm = null;          // "granted" | "denied" | "prompt" | null (unknown / not supported)
    function trackClipboardPermission() {
        try {
            if (!navigator.permissions || !navigator.permissions.query) return;
            navigator.permissions.query({ name: "clipboard-read" }).then(function (st) {
                clipPerm = st.state;
                st.onchange = function () { clipPerm = st.state; };
            }, function () { clipPerm = null; });   // e.g. Firefox: no such permission name
        } catch (e) { /* ignore */ }
    }
    function selkiesActive() { return !!(window.GuacSelkiesUI && window.GuacSelkiesUI.active && window.GuacSelkiesUI.active()); }
    function sharedAudioContext() {
        try { var f = Guacamole.AudioContextFactory; return f && f.getAudioContext && f.getAudioContext(); } catch (e) { return null; }
    }
    // Call from inside a user gesture. Resumes (creating, if need be) the shared context.
    function resumeSharedAudio() {
        if (!soundOn) return;
        var ctx = sharedAudioContext();
        if (!ctx) return;
        if (ctx.state !== "running" && ctx.resume) {
            trace("sound", "gesture: resuming (state was " + ctx.state + ")");
            try { var p = ctx.resume(); if (p && p.catch) p.catch(function () {}); } catch (e) { /* ignore */ }
        }
    }
    // Call from inside a user gesture: shows the browser's clipboard-read prompt when it has not
    // been answered. The text read is discarded at once; only the permission matters.
    function requestClipboardPermission() {
        if (!clipboardOn || clipPerm !== "prompt" || !navigator.clipboard || !navigator.clipboard.readText) return;
        trace("clipboard", "gesture: asking the browser for clipboard-read");
        try { navigator.clipboard.readText().then(function () { clipPerm = "granted"; }, function () { /* denied or dismissed */ }); }
        catch (e) { /* ignore */ }
    }
    function unlockMediaFromGesture() { resumeSharedAudio(); requestClipboardPermission(); }
    function currentMediaNeeds() {
        var state = null;
        if (soundOn && Guacamole.AudioContextFactory.singleton) state = Guacamole.AudioContextFactory.singleton.state;
        return mediaUnlockNeeds({
            wantSound: soundOn || selkiesActive(),
            audioState: selkiesActive() ? null : state,
            hasBeenActive: navigator.userActivation ? navigator.userActivation.hasBeenActive : undefined,
            clipOn: clipboardOn, clipPerm: clipPerm });
    }
    var mediaBanner = null;
    function refreshMediaBanner() {
        var need = currentMediaNeeds();
        if (!need.any) { if (mediaBanner) mediaBanner.hidden = true; return; }
        if (!mediaBanner) {
            mediaBanner = document.createElement("div");
            mediaBanner.id = "mediabanner"; mediaBanner.setAttribute("role", "status");
            var b = document.createElement("button"); b.type = "button"; b.id = "mediabanner-go";
            b.textContent = MEDIA_BANNER_TEXT;
            b.addEventListener("click", function () { unlockMediaFromGesture(); window.setTimeout(refreshMediaBanner, 300); });
            var n = document.createElement("span"); n.className = "note"; n.textContent = MEDIA_BANNER_NOTE;
            mediaBanner.appendChild(b); mediaBanner.appendChild(n);
            document.body.appendChild(mediaBanner);
        }
        mediaBanner.hidden = false;
    }
    // A pop-out window has no click of its own before it connects: arm the one-shot resume and
    // keep the banner in step with the audio/clipboard state while the window is open.
    function startPopoutMedia() {
        trackClipboardPermission();
        onFirstGesture(document, function () { resumeSharedAudio(); window.setTimeout(refreshMediaBanner, 300); });
        window.setInterval(refreshMediaBanner, 1500);
        window.setTimeout(refreshMediaBanner, 400);
    }
    // Read and drop a text stream we will not use (clipboard toggled off).
    function discardTextStream(stream) {
        try { var r = new Guacamole.StringReader(stream); r.ontext = function () {}; r.onend = function () {}; }
        catch (e) { /* ignore */ }
    }
    // ---- explicit clipboard transfer -----------------------------------------
    // The Send/Receive buttons are the RELIABLE clipboard path: they run on a
    // click, so navigator.clipboard read/write rides the browser's transient user
    // activation (the checkbox's gesture-less auto-sync is often blocked). "Send"
    // pushes the local clipboard into the session; "Receive" pulls the session's
    // last clipboard into the browser.
    // TESTHOOK:CLIPPOLICY:BEGIN -- tests/js/clipboard_policy.test.js extracts this
    // block verbatim and runs it standalone (no outer-scope dependencies).
    // I73: wayvnc is UTF-8; guacd's VNC default (ISO-8859-1) is right for the
    // x11vnc bridge and for a plain `vnc` host, so only wayland-vnc overrides it.
    function clipboardEncodingParam(scenario) { return scenario === "wayland-vnc" ? "UTF-8" : null; }
    // I76: scenarios whose remote end this project manages have clipboard auto-sync on by default;
    // `remote` and `vnc` point at arbitrary hosts, where a focus-triggered push of the local clipboard and a
    // remote->local overwrite are a leak and a clobber: off by default, the user can tick it. That default now
    // lives in schema/session-types.json (field clipboard, per type) and arrives as `dflt`; here only the rule
    // that a remembered per-scenario choice wins.
    function clipboardAutoDefault(scenario, prefs, dflt) {
        if (prefs && typeof prefs[scenario] === "boolean") return prefs[scenario];
        return dflt === true;
    }
    // I74: guacd truncates VNC clipboard text at 256 KiB; Latin-1 scenarios (the
    // x11vnc bridge, direct vnc) cannot carry characters above U+00FF.
    var CLIP_SEND_MAX_BYTES = 262144;
    function utf8Length(text) {
        var n = 0;
        for (var i = 0; i < text.length; i++) {
            var c = text.charCodeAt(i);
            if (c < 0x80) n += 1; else if (c < 0x800) n += 2;
            else if (c >= 0xD800 && c <= 0xDBFF && i + 1 < text.length) { n += 4; i++; }
            else n += 3;
        }
        return n;
    }
    function analyzeSendClipboard(text, scenario) {
        var r = { chars: text.length, bytes: utf8Length(text), tooBig: false, nonLatin1: 0, warnings: [] };
        r.tooBig = r.bytes > CLIP_SEND_MAX_BYTES;
        if (r.tooBig) r.warnings.push("it is over 256 KiB, which guacd truncates");
        if (clipboardEncodingParam(scenario) === null) {
            for (var i = 0; i < text.length; i++) if (text.charCodeAt(i) > 0xFF) r.nonLatin1++;
            if (r.nonLatin1) r.warnings.push(r.nonLatin1 + " character" + (r.nonLatin1 === 1 ? "" : "s")
                + " outside Latin-1 will be garbled or lost (this session's clipboard is Latin-1)");
        }
        return r;
    }
    function sendClipboardMessage(r) {
        var m = "Sent " + r.chars + " characters (the session may not accept it \u2014 if paste does not work, use Type Clipboard)";
        if (r.warnings.length) m += ". Warning: " + r.warnings.join("; and ");
        return m + ".";
    }
    // I75: guacd/libvncclient abort the whole session with upstream error 515 when
    // the guest clipboard exceeds ~1 MiB. Page code cannot prevent it; explain it.
    var UPSTREAM_ERROR = 515;
    function upstream515Hint(code, hadClipboardActivity, wasConnected) {
        if (code !== UPSTREAM_ERROR) return "";
        if (!hadClipboardActivity && !wasConnected) return "";   // a connect-time 515 is something else
        return "  Likely cause: a very large clipboard on the remote side (over about 1 MiB) makes the VNC library abort"
            + " the session. Clear the clipboard in the remote session, then reconnect.";
    }
    // TESTHOOK:CLIPPOLICY:END
    var lastClipActivity = 0;   // ms timestamp of the newest clipboard traffic (for the 515 explanation)
    var sessionWasOpen = false;
    function sendClipboardToSession() {
        if (!client || !currentUuid) {
            trace("clipboard", "send: refused, no live session");
            setStatus("Connect a session first, then Send clipboard.", "err"); return;
        }
        if (!(navigator.clipboard && navigator.clipboard.readText)) {
            trace("clipboard", "send: no navigator.clipboard.readText in this browser/context");
            setStatus("This browser will not let the page read the clipboard.", "err"); return;
        }
        navigator.clipboard.readText().then(function (text) {
            if (!client) return;
            if (!text) { trace("clipboard", "send: local clipboard is empty"); setStatus("Your clipboard is empty."); return; }
            try {
                var w = new Guacamole.StringWriter(client.createClipboardStream("text/plain"));
                w.sendText(text); w.sendEnd();
                lastClipActivity = Date.now();
                var rep_ = analyzeSendClipboard(text, activeKey);
                trace("clipboard", "send: wrote " + text.length + " chars to the session clipboard stream (" + rep_.bytes + " bytes, " + rep_.warnings.length + " warnings)");
                setStatus(sendClipboardMessage(rep_), rep_.warnings.length ? "err" : "");
            } catch (e) { trace("clipboard", "send: stream write threw " + e); setStatus("Could not reach the session clipboard.", "err"); }
        }).catch(function (e) {
            trace("clipboard", "send: readText() rejected " + e);
            setStatus("Clipboard read was blocked — click inside the page, then press Send clipboard again.", "err");
        });
    }
    function receiveClipboardFromSession() {
        if (lastRemoteClip == null) {
            trace("clipboard", "receive: nothing captured from the session yet");
            setStatus("Nothing captured yet — copy something INSIDE the session first, then Receive clipboard.", "err"); return;
        }
        if (!(navigator.clipboard && navigator.clipboard.writeText)) {
            trace("clipboard", "receive: no navigator.clipboard.writeText in this browser/context");
            setStatus("This browser will not let the page write the clipboard.", "err"); return;
        }
        navigator.clipboard.writeText(lastRemoteClip).then(function () {
            trace("clipboard", "receive: wrote " + lastRemoteClip.length + " chars to the OS clipboard");
            setStatus("Copied " + lastRemoteClip.length + " characters from the session — paste locally.");
        }).catch(function (e) {
            trace("clipboard", "receive: writeText() rejected " + e);
            setStatus("Clipboard write was blocked by the browser.", "err");
        });
    }
    // ---- "Type Clipboard": keystroke-injection clipboard workaround -----------
    // guacd/x11vnc's own VNC clipboard channel silently drops browser->remote
    // pushes on this bridge (confirmed upstream bug, not this project's --
    // see docs/KNOWN_ISSUES.md and memory cockpit-guac-rdp-send-clip-investigation):
    // the wire instruction is accepted with no error, but the guest's clipboard
    // never actually changes, so "Send clip" LOOKS like it worked (browser trace
    // shows bytes written to the stream) while nothing arrives. This button
    // sidesteps that whole path: instead of asking the guest to receive a
    // clipboard update, it TYPES the local clipboard's text into the session one
    // keysym at a time over the same key-event channel real keystrokes already
    // use reliably (sendGuestKeyEvent). Its KEYCODE_FIX/SHIFT_LEVEL corrections
    // (I45) apply to typed punctuation/digits; LETTERS are handled here instead
    // (I65): the I45 table exempts letters because a physical keyboard's own
    // Shift already makes them the right case, but an injected keystroke has no
    // physical Shift, so typeOneCodePoint passes the wanted Shift state
    // explicitly (sendGuestKeyEvent's third argument).
    //
    // Character -> keysym mirrors the vendored Guacamole.Keyboard's own (unused
    // here) codepoint-to-keysym function (EXCEPT controls, see I70 below) EXACTLY -- extracted from
    // guacamole-common-js/all.min.js and diffed against this implementation
    // over code points 0-0x400 before shipping, after an adversarial review
    // caught an earlier draft treating 0x7F-0x9F (DEL + the C1 control range --
    // easy to miss, and real: it's what a Windows-1252-as-Latin-1 mis-decode or
    // a terminal copy can leave behind) as direct-value keysyms instead of the
    // "function key" convention the vendored function actually uses for them.
    // ONE deliberate deviation from that vendored function, kept from the first
    // draft: LF and CR are forced to the real Return keysym (0xFF0D) instead of
    // Linefeed (0xFF0A, what the vendored function -- and its own built-in
    // .type() -- produces for "\n"), which has no key on the Xvfb "us" keymap
    // at all (verified with a standalone vm probe: typing a bare LF through it
    // silently does nothing). x11vnc's -add_keysyms (this build's own default
    // -- confirmed via `x11vnc -help`: "Default: -add_keysyms") dynamically
    // adds an unused keycode for any keysym -- including the Unicode-plane
    // ones below -- Xvfb's static "us" keymap doesn't already have one for.
    //
    // Note for anyone pasting TSV/spreadsheet data or indented code: an
    // embedded Tab becomes a REAL guest keypress (focus-next, indent, ...) --
    // this button types the text, it doesn't paste it as inert data. Every
    // other control character is dropped and reported (I70, see below).
    //
    // TESTHOOK:TYPECLIP:BEGIN -- tests/js/type_clipboard.test.js extracts this
    // exact block (verbatim) and exercises it standalone; keep it self-contained
    // (only `sendGuestKeyEvent` from the outer scope, stubbed in the test).
    // I70: control characters are DROPPED, not typed. The vendored function's
    // "|0xFF00" convention (kept as parity before I70) turns DEL (0x7F) into
    // Num_Lock, 0x13/0x14 into Pause/Scroll_Lock, 0x1B into Escape and the C1
    // block (0x80-0x9F) into keypad/navigation keys -- so a stray control byte in
    // clipboard text toggled lock keys or hit Escape in the guest. Only Tab and
    // LF/CR (Return) are real keys here; every other C0/C1 control and DEL is
    // skipped and counted (keysymForCodePoint returns 0 for them).
    function isDroppedControl(cp) {
        if (cp === 0x09 || cp === 0x0A || cp === 0x0D) return false;
        return cp <= 0x1F || (cp >= 0x7F && cp <= 0x9F);
    }
    function keysymForCodePoint(cp) {
        if (cp === 0x0A || cp === 0x0D) return 0xFF0D;                 // LF or CR -> Return
        if (cp === 0x09) return 0xFF09;                                // Tab
        if (isDroppedControl(cp)) return 0;                            // I70: never a keysym
        if (cp <= 0xFF) return cp;                                     // Latin-1: direct
        return 0x01000000 | cp;                                        // Unicode keysym plane
    }
    // Presses and releases exactly one keysym via sendGuestKeyEvent directly --
    // deliberately NOT keyboard.press()/keyboard.release(). Those route through
    // the SAME Guacamole.Keyboard instance real physical keystrokes drive,
    // sharing its `pressed` map and a single (not per-keysym) key-repeat timer
    // pair: injecting a keysym that happens to collide with one the user is
    // physically holding (e.g. holding Enter while a newline in the pasted
    // text also wants Return) is silently swallowed on the injected press
    // (Guacamole.Keyboard.prototype.press no-ops when already pressed) while
    // the immediately-following injected release DOES fire and tells the
    // guest the physical key was released while the user is still holding it
    // -- confirmed against the real vendored library and reproduced live by
    // adversarial review, which also found it can permanently kill a real
    // key's auto-repeat-to-guest stream even with no keysym collision at all,
    // via the same shared timer. sendGuestKeyEvent(down, ks) called directly
    // -- the same direct-injection approach the one-shot sendKeysymTap() helper
    // uses -- never touches keyboard.pressed or its repeat timers, so injected
    // typing cannot desync from concurrent real physical typing, while still
    // getting the same KEYCODE_FIX/SHIFT_LEVEL corrections (I45).
    //
    // Case (I65): x11vnc -nomodtweak resolves a keysym to the lowest-shift-level
    // keycode and presses it with whatever modifiers the client holds, so the
    // keysym 'A' arrives as the unshifted 'a' key -> "a". Real typing gets its
    // case from the physical Shift; injected text has none. letterShift() says
    // what Shift state a character needs: true for an upper-case letter, false
    // for a lower-case one, undefined for everything else (digits/punctuation
    // keep the I45 SHIFT_LEVEL table, controls are untouched). It is passed to
    // sendGuestKeyEvent, which then forces Shift ON/OFF around the key regardless
    // of the user's real Shift, and restores the real state afterwards with the
    // same shiftAdjust bookkeeping I45 uses. Covers ASCII and Latin-1 letters
    // (A-Z, U+00C0-DE except the multiplication sign; a-z, U+00DF-FF except
    // the division sign). Letters above Latin-1 are deliberately NOT touched:
    // x11vnc -add_keysyms gives them a keycode of their own whose columns all
    // carry the exact keysym, so the case already survives (verified under
    // Xvfb + x11vnc -nomodtweak, I65) and an extra Shift is not needed there.
    // Caps Lock on the GUEST inverts the result (Shift+key under Caps Lock is
    // lower case) -- deliberately not compensated: the guest's lock state is
    // not observable from here.
    function letterShift(cp) {
        if (cp < 0x41 || cp > 0xFF || cp === 0xD7 || cp === 0xF7) return undefined;
        var ch = String.fromCodePoint(cp), lo = ch.toLowerCase(), up = ch.toUpperCase();
        if (lo !== ch && up === ch) return true;     // upper-case letter
        if (up !== ch && lo === ch) return false;    // lower-case letter
        if (cp === 0xDF) return false;               // sharp s: upper form is "SS", still a lower-case key
        return undefined;
    }
    function typeOneCodePoint(cp) {
        var ks = keysymForCodePoint(cp);
        var sh = letterShift(cp);
        sendGuestKeyEvent(true, ks, sh);
        sendGuestKeyEvent(false, ks, sh);
    }
    // Types `text`; returns the number of keystrokes typed (CRLF = one Return).
    // stats (optional) is filled with { typed, controls, unsupported }: control
    // characters dropped by I70 and characters in `blocked` (a {codepoint:true}
    // map from analyzeTypeText -- things this session cannot type, I71).
    function typeTextIntoSession(text, stats, blocked) {
        var i = 0, n = 0;
        if (stats) { stats.typed = 0; stats.controls = 0; stats.unsupported = 0; }
        while (i < text.length) {
            var cp = text.codePointAt(i);
            i += (cp > 0xFFFF) ? 2 : 1;                        // advance past a surrogate pair too
            if (cp === 0x0D && text.charCodeAt(i) === 0x0A) i += 1;   // CRLF: one Return, not two
            if (isDroppedControl(cp)) { if (stats) stats.controls++; continue; }
            if (blocked && blocked[cp]) { if (stats) stats.unsupported++; continue; }
            typeOneCodePoint(cp);
            n++;
            if (stats) stats.typed++;
        }
        return n;
    }

    // ---- I71: what can this session actually type? ----------------------------
    // x11vnc (the FreeRDP3 bridge, and a direct `vnc` host that is x11vnc) gets a
    // keysym its keymap lacks via -add_keysyms: a POOL of spare keycodes (17
    // distinct keysyms), never reset until the bridge restarts. Past the pool the
    // key press is silently ignored. wayvnc has no such mechanism: every non-ASCII
    // keysym is ignored. analyzeTypeText pre-scans so the user is told BEFORE text
    // is silently lost. `used` = {codepoint:true} already added to the bridge's
    // pool this session (page-side bookkeeping; reset at connect/teardown).
    var CLIP_TYPE_POOL = 17;
    function analyzeTypeText(chars, key, used) {
        var a = { total: chars.length, controls: 0, blocked: {}, blockedList: [], blockedCount: 0, newPool: [] };
        var pool = {}, poolN = 0, k;
        for (k in (used || {})) { pool[k] = true; poolN++; }
        var asciiOnly = (key === "wayland-vnc");
        for (var i = 0; i < chars.length; i++) {
            var cp = chars[i].codePointAt(0);
            if (cp === 0x0D && chars[i + 1] === "\n") { continue; }         // CRLF: the CR types the one Return
            if (isDroppedControl(cp)) { a.controls++; continue; }
            if (cp <= 0x7E) continue;                                       // ASCII: always on the keymap
            var bad;
            if (cp >= 0xD800 && cp <= 0xDFFF) bad = true;                   // lone surrogate: not a character
            else if (asciiOnly) bad = true;
            else if (pool[cp]) bad = false;
            else if (poolN < CLIP_TYPE_POOL) { pool[cp] = true; poolN++; a.newPool.push(cp); bad = false; }
            else bad = true;
            if (bad) {
                a.blockedCount++;
                if (!a.blocked[cp]) { a.blocked[cp] = true; a.blockedList.push(cp); }
            }
        }
        return a;
    }
    function cpLabel(cp) {
        var h = cp.toString(16).toUpperCase(); while (h.length < 4) h = "0" + h;
        var shown = (cp >= 0xD800 && cp <= 0xDFFF) ? "?" : String.fromCodePoint(cp);
        return "'" + shown + "' (U+" + h + ")";
    }
    function typeWarnMessage(a, key) {
        var first = a.blockedList.slice(0, 5).map(cpLabel).join(", ");
        var why = (key === "wayland-vnc")
            ? "This Wayland (wayvnc) session accepts ASCII keystrokes only."
            : "This session's VNC server can add only " + CLIP_TYPE_POOL + " distinct non-keyboard characters, and that room is used up.";
        return a.blockedCount + " character" + (a.blockedCount === 1 ? "" : "s") + " in the clipboard cannot be typed reliably into this session"
            + " (" + a.blockedList.length + " distinct, e.g. " + first + (a.blockedList.length > 5 ? ", …" : "") + "). " + why
            + "\n\nOK = type the rest and skip those characters.  Cancel = type nothing.";
    }
    function typeResultMessage(st, completed) {
        var skipped = st.controls + st.unsupported;
        var parts = [];
        if (st.controls) parts.push(st.controls + " control character" + (st.controls === 1 ? "" : "s"));
        if (st.unsupported) parts.push(st.unsupported + " the session cannot type");
        var tail = skipped ? "; skipped " + skipped + " (" + parts.join(", ") + ")" : "";
        if (!completed) return "Typing stopped before the end (" + st.typed + " characters typed" + tail + ").";
        return "Typed " + st.typed + " character" + (st.typed === 1 ? "" : "s") + tail + ".";
    }

    // Session generation (I72): bumped at every connect and teardown. A paste-by-
    // typing run captures it at start and aborts when it changes, so a reconnect
    // mid-run never continues into the NEW session.
    var clipSessionGen = 0;
    function bumpClipSession() { clipSessionGen++; }
    var CLIP_TYPE_CHUNK = 200;   // characters per synchronous burst
    // Types `chars` (an ARRAY of code-point strings -- from Array.from(text), so
    // each element is already surrogate-pair-safe) CLIP_TYPE_CHUNK at a time,
    // yielding to the browser between chunks via setTimeout so a large
    // paste-by-typing cannot freeze the tab or block a mid-paste disconnect. If
    // the chunk boundary would split a CRLF pair, it is pushed one character
    // later. When the tab is hidden the run PAUSES (browsers throttle timers in
    // background tabs to ~1/s or worse, which made 200 chars/s crawl) and resumes
    // on visibilitychange. doneCb(stats, state): state is "done", "ended" (session
    // gone) or "replaced" (a different session is now live: touch nothing).
    function typeClipboardChunked(chars, blocked, doneCb) {
        var pos = 0, gen = clipSessionGen;
        var st = { typed: 0, controls: 0, unsupported: 0 };
        function hidden() { return typeof document !== "undefined" && !!document.hidden; }
        function step() {
            if (gen !== clipSessionGen) { doneCb(st, "replaced"); return; }
            if (!client || !keyboard) { doneCb(st, "ended"); return; }
            if (hidden()) {
                setStatus("Paused at " + pos + " of " + chars.length + " characters — return to this tab to continue typing.");
                var onVis = function () {
                    if (hidden()) return;
                    document.removeEventListener("visibilitychange", onVis);
                    step();
                };
                document.addEventListener("visibilitychange", onVis);
                return;
            }
            var end = Math.min(pos + CLIP_TYPE_CHUNK, chars.length);
            if (end < chars.length && chars[end - 1] === "\r" && chars[end] === "\n") end += 1;
            var part = {};
            typeTextIntoSession(chars.slice(pos, end).join(""), part, blocked);
            st.typed += part.typed; st.controls += part.controls; st.unsupported += part.unsupported;
            pos = end;
            if (pos < chars.length) {
                setStatus("Typing… " + pos + " of " + chars.length + " characters.");
                setTimeout(step, 0);
            } else { doneCb(st, "done"); }
        }
        step();
    }
    // TESTHOOK:TYPECLIP:END
    var clipTypeBusy = false;
    var clipTypeUsed = {};   // I71: non-ASCII code points already added to x11vnc's keysym pool this session
    function typeClipboardIntoSession() {
        if (clipTypeBusy) {
            trace("clipboard", "type: refused, a previous Type Clipboard run is still in progress");
            setStatus("Still typing the last clipboard — wait for it to finish.", "err"); return;
        }
        if (!client || !currentUuid || !keyboard) {
            trace("clipboard", "type: refused, no live session");
            setStatus("Connect a session first, then Type clipboard.", "err"); return;
        }
        if (!(navigator.clipboard && navigator.clipboard.readText)) {
            trace("clipboard", "type: no navigator.clipboard.readText in this browser/context");
            setStatus("This browser will not let the page read the clipboard.", "err"); return;
        }
        clipTypeBusy = true;
        var gen0 = clipSessionGen;
        navigator.clipboard.readText().then(function (text) {
            if (gen0 !== clipSessionGen || !client || !keyboard) { clipTypeBusy = false; return; }
            if (!text) {
                trace("clipboard", "type: local clipboard is empty"); setStatus("Your clipboard is empty.");
                clipTypeBusy = false; return;
            }
            try {
                var chars = Array.from(text);
                var plan = analyzeTypeText(chars, activeKey, clipTypeUsed);
                if (plan.blockedCount) {
                    trace("clipboard", "type: pre-scan found " + plan.blockedCount + " untypeable characters (" + plan.blockedList.length + " distinct)");
                    if (!window.confirm(typeWarnMessage(plan, activeKey))) {
                        clipTypeBusy = false;
                        setStatus("Type clipboard cancelled — nothing was typed.");
                        return;
                    }
                }
                plan.newPool.forEach(function (cp) { clipTypeUsed[cp] = true; });
                typeClipboardChunked(chars, plan.blocked, function (st, state) {
                    if (state === "replaced") {
                        trace("clipboard", "type: aborted, the session changed mid-run (" + st.typed + " typed)");
                        return;   // the new session owns clipTypeBusy and the status line
                    }
                    clipTypeBusy = false;
                    trace("clipboard", "type: injected " + st.typed + " keystrokes for " + chars.length + " chars, skipped "
                        + st.controls + " control + " + st.unsupported + " unsupported (" + state + ")");
                    setStatus(typeResultMessage(st, state === "done"), (state === "done" && !st.unsupported) ? "" : "err");
                });
            } catch (e) {
                clipTypeBusy = false;
                trace("clipboard", "type: threw " + e); setStatus("Could not type into the session.", "err");
            }
        }).catch(function (e) {
            clipTypeBusy = false;
            trace("clipboard", "type: readText() rejected " + e);
            setStatus("Clipboard read was blocked — click inside the page, then press Type clipboard again.", "err");
        });
    }
    // Append the "Send clipboard" / "Receive clipboard" / "Type clipboard" buttons
    // to a bar (the main connect bar and each pop-out's control strip). Pop-outs
    // are separate windows/documents, so the ids never collide across them.
    function addClipboardButtons(bar) {
        if (!bar) return;
        var mk = function (id, label, title, fn) {
            var b = document.createElement("button");
            b.id = id; b.type = "button"; b.className = "sec";
            b.textContent = label; b.title = title;
            b.addEventListener("click", fn);
            bar.appendChild(b);
        };
        mk("clip-send", "Send clip", "Send YOUR clipboard to the session (then paste inside the session).", sendClipboardToSession);
        mk("clip-recv", "Receive clip", "Copy the SESSION's clipboard into your browser (then paste locally).", receiveClipboardFromSession);
        mk("clip-type", "Type Clipboard", "Type YOUR clipboard into the session as keystrokes -- a workaround for when the session's own clipboard paste doesn't take. An embedded Tab acts as a real key; other control characters are skipped; characters the session cannot type are reported before typing.", typeClipboardIntoSession);
    }

    // ---- "Add Monitor": a virtual monitor in its own chromeless window --------
    // Re-opens THIS Cockpit page in a minimal pop-up (no tabs, toolbar or address
    // bar) that auto-connects a fresh "virtual" monitor and fills the window. The
    // pop-up carries its OWN Cockpit transport (shared session cookie), so closing
    // it drops that transport -> the relay reaps the bridge and grd removes the
    // virtual (extend) monitor; an explicit terminate on close makes that instant.
    var MONITOR_MODE = /(?:^|[#&?])monitor\b/.test(location.hash);
    var monitorSeq = 0;
    function openMonitorWindow() {
        monitorSeq += 1;
        var suf = controlHashSuffix();   // inherit the current toggle/selector choices
        var url = location.href.split("#")[0] + "#monitor=" + monitorSeq + (suf ? "&" + suf : "");
        var feat = "popup=yes,menubar=no,toolbar=no,location=no,status=no,scrollbars=no,resizable=yes,width=1440,height=900";
        var w = window.GuacPopoutClose.open(url, "edy-monitor-" + monitorSeq + "-" + Date.now(), feat);
        if (!w) { setStatus("The browser blocked the monitor window — allow pop-ups for this site, then click Add Monitor again.", "err"); return; }
        try { w.focus(); } catch (e) { /* ignore */ }
    }
    function monitorTeardown() {
        // Close the virtual desktop when the window closes. The transport drop
        // reaps it on its own; terminate makes the removal immediate and explicit.
        try { if (currentUuid) controlRequest({ op: "terminate", uuid: currentUuid }); } catch (e) { /* best effort */ }
        try { teardown(true); } catch (e) { /* ignore */ }
    }
    // Move a control's whole .f wrapper out of the (hidden) main bar into the
    // chromeless top strip, so the pop-out windows can drive it. Each pop-out is
    // its own window/DOM, so this never affects the main window.
    function moveField(bar, id) {
        var el = $(id); if (!el || !bar) return;
        var f = (el.closest && el.closest(".f")) || el.parentNode;
        if (f) bar.appendChild(f);
    }
    // ---- "Special keys" toggle (pop-out windows only) -------------------------
    // Route system/browser shortcuts -- Alt+Tab, Super/Win, Ctrl+W, Ctrl+T, Esc,
    // F11, etc. -- INTO the session instead of letting the local browser/OS eat
    // them. The web mechanism is the Keyboard Lock API, which only actually
    // captures the OS-reserved keys while the page is FULLSCREEN (and needs a
    // Chromium browser + secure context). Ctrl+Alt+Del is OS-level and can NEVER
    // be captured. Off by default: it grabs the WHOLE keyboard, and turning it on
    // needs the fullscreen user gesture, so it is not auto-restored on load.
    function specialKeysSupported() {
        return !!(navigator.keyboard && navigator.keyboard.lock);
    }
    function applySpecialKeys(on) {
        var el = document.documentElement;
        if (on) {
            var lock = function () {
                try { if (navigator.keyboard && navigator.keyboard.lock) navigator.keyboard.lock().catch(function () {}); }
                catch (e) { /* ignore */ }
            };
            // Fullscreen FIRST (rides the click gesture); lock once it settles.
            if (el.requestFullscreen) {
                var p; try { p = el.requestFullscreen(); } catch (e) { p = null; }
                var settled = function () { lock(); focusStream(); };
                if (p && p.then) p.then(settled, settled); else settled();
            } else { lock(); }
        } else {
            try { if (navigator.keyboard && navigator.keyboard.unlock) navigator.keyboard.unlock(); } catch (e) { /* ignore */ }
            try { if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen(); } catch (e) { /* ignore */ }
        }
    }
    function addSpecialKeysToggle(bar) {
        var wrap = document.createElement("div"); wrap.className = "f";
        var b = document.createElement("button");
        b.id = "specialkeys"; b.type = "button"; b.className = "sec toggle";
        b.textContent = "Special keys"; b.setAttribute("aria-pressed", "false");
        b.title = specialKeysSupported()
            ? "Send system shortcuts (Alt+Tab, Super, Ctrl+W, Esc, F11…) to the session. Goes fullscreen; Ctrl+Alt+Del stays local."
            : "This browser can only go fullscreen; capturing system keys needs a Chromium browser.";
        b.addEventListener("click", function () {
            var on = b.getAttribute("aria-pressed") !== "true";
            applySpecialKeys(on);
            b.setAttribute("aria-pressed", on ? "true" : "false");
            b.classList.toggle("on", on);
            focusStream();   // the Selkies frame (or #display for Guacamole), not the button just clicked
        });
        wrap.appendChild(b); bar.appendChild(wrap);
        // If fullscreen is left by ANY route (Esc, F11, the WM), the browser auto-
        // releases the keyboard lock -- reflect that so the toggle never lies.
        document.addEventListener("fullscreenchange", function () {
            if (!document.fullscreenElement && b.getAttribute("aria-pressed") === "true") {
                try { if (navigator.keyboard && navigator.keyboard.unlock) navigator.keyboard.unlock(); } catch (e) { /* ignore */ }
                b.setAttribute("aria-pressed", "false"); b.classList.remove("on");
            }
        });
        return b;
    }
    // A plain Fullscreen toggle -- fill the screen WITHOUT grabbing the keyboard.
    // (System-key capture genuinely needs fullscreen, so "Special keys" still goes
    // fullscreen on its own; this is for people who just want the bigger picture and
    // keep their local shortcuts.) State is driven by fullscreenchange, so it also
    // lights up when Special keys takes the window fullscreen.
    function addFullscreenButton(bar) {
        var b = document.createElement("button");
        b.id = "fullscreen"; b.type = "button"; b.className = "sec toggle";
        b.textContent = "Fullscreen"; b.setAttribute("aria-pressed", "false");
        b.title = "Fill the screen (does NOT grab keys). 'Special keys' also goes fullscreen "
                + "because capturing system keys like Alt+Tab / Super requires it.";
        b.addEventListener("click", function () {
            if (!document.fullscreenElement) {   // the whole page: the pop-out's own top strip stays inside fullscreen
                try { var p = document.documentElement.requestFullscreen && document.documentElement.requestFullscreen();
                      if (p && p.catch) p.catch(function () {}); } catch (e) { /* ignore */ }
            } else {
                try { if (document.exitFullscreen) document.exitFullscreen(); } catch (e) { /* ignore */ }
            }
            focusStream();
        });
        bar.appendChild(b);
        document.addEventListener("fullscreenchange", function () {
            var fs = !!document.fullscreenElement;
            b.setAttribute("aria-pressed", fs ? "true" : "false"); b.classList.toggle("on", fs);
        });
        return b;
    }
    // ---- Fullscreen scroll lock + mouse capture (Pointer Lock) ------------------------------------
    // While ANY element of ours is fullscreen (the Guacamole display, the Selkies frame; main page or pop-out) the
    // outer document must not scroll: html and body get the class below (CSS: overflow hidden) and wheel / page keys
    // are swallowed. A class toggle, so leaving fullscreen restores exactly what was there (no inline style written).
    // TESTHOOK:FSCAPTURE:BEGIN -- tests/js/fullscreen_capture.test.js extracts this block verbatim (pure helpers only).
    var FS_SCROLL_CLASS = "fs-noscroll";
    // Esc hold times (owner 2026-12-18; docs/INPUT.md). Constants, not session settings: they are one product-wide rule, not a per-session
    // choice. esc_release_mouse_ms: holding Esc this long releases the captured mouse and nothing else; esc_exit_fullscreen_ms: this long also
    // leaves fullscreen. CHROMIUM_ESC_HOLD_MS is Chromium's own press-and-hold (kHoldEscapeTime) that applies while Keyboard Lock holds Esc in
    // fullscreen: it is shorter than ours, it leaves fullscreen AND drops the pointer lock together, and no page can change it.
    var ESC_RELEASE_MOUSE_MS = 4000, ESC_EXIT_FULLSCREEN_MS = 6000, CHROMIUM_ESC_HOLD_MS = 1500;
    var FS_SCROLL_KEYS = { ArrowUp: 1, ArrowDown: 1, ArrowLeft: 1, ArrowRight: 1, PageUp: 1, PageDown: 1, Home: 1, End: 1, Space: 1 };
    function fsActive(doc) { return !!(doc.fullscreenElement || doc.webkitFullscreenElement); }
    function fsScrollApply(doc) {
        var on = fsActive(doc);
        [doc.documentElement, doc.body].forEach(function (el) { if (el && el.classList) el.classList.toggle(FS_SCROLL_CLASS, on); });
        return on;
    }
    // true = this key would scroll the outer page (and is not meant for a form control), so swallow it
    function fsScrollKeyBlocked(ev) {
        if (!FS_SCROLL_KEYS[ev.code]) return false;
        if (ev.ctrlKey || ev.altKey || ev.metaKey) return false;
        var t = ev.target, tag = t && t.tagName ? String(t.tagName).toUpperCase() : "";
        if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || tag === "BUTTON" || (t && t.isContentEditable)) return false;
        return true;
    }
    // Esc ladder: a short Esc is left alone (it goes on to the remote application); holding it runs each stage once when its time is
    // reached (stage 1 = release the mouse, stage 2 = leave fullscreen). A repeat keydown past a stage's time runs it even if the timer was
    // late. Key up (or reset) cancels whatever has not run yet. (selkies/selkies-shell.js carries the same code for the sandboxed frame.)
    function createEscLadder(stages, now, setTimer, clearTimer) {
        var t0 = null, timers = [], done = [];
        function stop() { timers.forEach(function (t) { clearTimer(t); }); timers = []; done = []; t0 = null; }
        function run(i) { if (t0 === null || done[i]) return false; done[i] = true; stages[i].run(); return true; }
        return {
            down: function () {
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
    function createEscHold(holdMs, now, setTimer, clearTimer, onRelease) {
        var h = createEscLadder([{ ms: holdMs, run: function () { h.reset(); onRelease(); } }], now, setTimer, clearTimer);   // one shot: done = not held
        return h;
    }
    // What Esc will really do, from the values in force; the text the toast shows. (Same function as selkies-shell.js escPlan.)
    //   c = { captured, fullscreen, escLocked (Keyboard Lock took Esc), forcedMs (the browser's own hold, or null), releaseMs, exitFsMs }
    // mode: "hold" (our times apply), "browser-limited" (the browser's hold ends both at once, before ours), "browser-instant"
    // (no Esc lock: one Esc and the browser releases / leaves at once, the page never sees the key), "none".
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
    // A measured browser hold is believable only inside a sane window; anything else falls back to the Chromium default.
    function escForcedValid(ms) { return typeof ms === "number" && isFinite(ms) && ms >= 300 && ms <= 10000 ? Math.round(ms / 50) * 50 : null; }
    // Relative pointer for Guacamole while the pointer is locked: add the movement, keep it inside the display.
    function plMove(pos, dx, dy, w, h) {
        var x = Math.max(0, Math.min(Math.max(0, w - 1), pos.x + (dx || 0)));
        var y = Math.max(0, Math.min(Math.max(0, h - 1), pos.y + (dy || 0)));
        return { x: x, y: y };
    }
    // Keyboard Lock is only granted to a PRIMARY top-level browsing context. A pop-out (window.open of this very page URL,
    // which Cockpit serves directly, not through the shell's frames) is one; the main page inside Cockpit's shell iframe is not,
    // and neither is the sandboxed Selkies frame. true = this window is not framed.
    function isTopLevelContext(win) { try { return !!win && win.top === win; } catch (e) { return false; } }
    // The toast must say what the browser will really do: with the Escape key locked it takes a long press to leave
    // fullscreen / release the mouse and a short Esc goes to the remote; without the lock one Esc releases at once.
    var CAPTURE_TEXT_ESC = "Mouse captured for fullscreen app support \u2014 press Esc to release the mouse";
    function captureToastText(escLocked, forcedMs) {
        if (!escLocked) return CAPTURE_TEXT_ESC;
        var t = escPlan({ captured: true, fullscreen: true, escLocked: true, forcedMs: forcedMs, releaseMs: ESC_RELEASE_MOUSE_MS, exitFsMs: ESC_EXIT_FULLSCREEN_MS }).text;
        return "Mouse captured for fullscreen app support \u2014 " + t.charAt(0).toLowerCase() + t.slice(1);
    }
    // TESTHOOK:FSCAPTURE:END
    var CAPTURE_TEXT = CAPTURE_TEXT_ESC;
    var CAPTURE_CLICK_TEXT = "Click to capture the mouse for this app";
    var plActive = false, plPos = { x: 0, y: 0 }, escHold = null;
    // Esc state: escLockedNow = Keyboard Lock holds Esc right now; escForcedMs = the browser's own press-and-hold (Chromium's, measured
    // below when it happens, remembered in localStorage; the default until then); escSelfRelease marks a release WE made so it is not
    // reported as "the browser released it"; escUnlockPending defers the keyboard unlock while Esc is still down (see kbUnlockAfterEsc).
    var escLockedNow = false, escForcedMs = CHROMIUM_ESC_HOLD_MS, escSelfRelease = false, escUnlockPending = false, escDown = null, escToastEl = null, escToastTimer = null;
    try { var storedForced = escForcedValid(parseInt(window.localStorage.getItem("edyEscForcedMs"), 10)); if (storedForced) escForcedMs = storedForced; } catch (e) { /* no storage */ }

    // Resolves true when Escape is now locked (top-level pop-out in fullscreen), false otherwise (framed, not fullscreen,
    // refused): then the browser releases the mouse on a plain Esc and the toast says so.
    function kbLockEscape() {
        function done(ok) { escLockedNow = ok; return ok; }
        // A held "Special keys" toggle already locks EVERY key (a superset); never narrow it.
        var sk = document.getElementById("specialkeys");
        if (sk && sk.getAttribute("aria-pressed") === "true") return Promise.resolve(done(isTopLevelContext(window) && fsActive(document)));
        if (!isTopLevelContext(window) || !fsActive(document) || !navigator.keyboard || !navigator.keyboard.lock) return Promise.resolve(done(false));
        try { return navigator.keyboard.lock(["Escape"]).then(function () { return done(true); }, function () { return done(false); }); }
        catch (e) { return Promise.resolve(done(false)); }   // insecure context etc.
    }
    function captureLocked() { return kbLockEscape().then(function (ok) { showToast(captureToastText(ok, escForcedMs)); return ok; }); }
    function kbUnlock() {
        var sk = document.getElementById("specialkeys");
        if (sk && sk.getAttribute("aria-pressed") === "true" && fsActive(document)) return;
        escLockedNow = false;
        try { if (navigator.keyboard && navigator.keyboard.unlock) navigator.keyboard.unlock(); } catch (e) { /* ignore */ }
    }
    // Unlocking Esc while it is still held would turn the next key-repeat into the browser's instant "leave fullscreen": a release of the mouse
    // at 4 s must not also leave fullscreen. So the unlock waits for the key up.
    function kbUnlockAfterEsc() {
        if (escHold && escHold.held()) escUnlockPending = true; else kbUnlock();
    }
    // The values in force, for the toast text and the Selkies frame (selkies-ui.js env.capture.esc()).
    // Which advice goes with an instant release (see escTipText): feature detection, not UA sniffing.
    function escTip() {
        if (!navigator.keyboard || !navigator.keyboard.lock) return "chrome";
        return isTopLevelContext(window) && fsActive(document) ? null : "fullscreen";
    }
    function escValues() { return { releaseMs: ESC_RELEASE_MOUSE_MS, exitFsMs: ESC_EXIT_FULLSCREEN_MS, forcedMs: escLockedNow ? escForcedMs : null, tip: escTip() }; }
    function escContext() {
        var v = escValues();
        return { captured: plActive, fullscreen: fsActive(document), escLocked: escLockedNow, forcedMs: v.forcedMs, releaseMs: v.releaseMs, exitFsMs: v.exitFsMs, tip: v.tip };
    }
    // ---- the floating Esc toast: centred just above the Guacamole display, pointer-events none, never focused ----
    function escToastPlace(el) {
        var box = $("display"), r = box && box.getBoundingClientRect ? box.getBoundingClientRect() : null, h = el.offsetHeight || 40;
        var top = r && r.top - h - 8 >= 4 ? r.top - h - 8 : (r ? Math.max(4, r.top) + 8 : 12);   // above the canvas when there is room, else over its top edge
        el.style.top = top + "px";
        el.style.left = (r && r.width ? r.left + r.width / 2 : window.innerWidth / 2) + "px";
    }
    function escToastShow(text, barMs) {
        if (!text) return;
        if (!escToastEl) {
            var el = document.createElement("div"); el.id = "esc-toast";
            el.setAttribute("role", "status"); el.setAttribute("aria-live", "polite");
            var msg = document.createElement("div"), track = document.createElement("div"), bar = document.createElement("div");
            msg.className = "esc-toast-text"; track.className = "esc-toast-track"; bar.className = "esc-toast-bar";
            track.appendChild(bar); el.appendChild(msg); el.appendChild(track); document.body.appendChild(el);
            escToastEl = el;
        }
        var el2 = escToastEl, bar2 = el2.querySelector(".esc-toast-bar");
        if (escToastTimer) { clearTimeout(escToastTimer); escToastTimer = null; }
        el2.firstChild.textContent = text;
        var host = document.querySelector("dialog[open]") || document.body; if (el2.parentNode !== host) host.appendChild(el2);
        el2.classList.add("show"); escToastPlace(el2);
        bar2.style.transition = "none"; bar2.style.width = "0";
        if (barMs > 0) { void bar2.offsetWidth; bar2.style.transition = "width " + barMs + "ms linear"; bar2.style.width = "100%"; }
    }
    function escToastHide(afterMs) {
        if (!escToastEl) return;
        if (escToastTimer) clearTimeout(escToastTimer);
        escToastTimer = setTimeout(function () { escToastTimer = null; if (escToastEl) escToastEl.classList.remove("show"); }, afterMs || 0);
    }
    function escOnDown() {
        escDown = { t: Date.now(), fs: fsActive(document), locked: escLockedNow };
        var p = escPlan(escContext());
        if (p.mode !== "none" && p.mode !== "browser-instant") escToastShow(p.text, p.barMs);
    }
    // The browser left fullscreen while Esc was still down with the Esc lock on: that is its own press-and-hold, and the time since the key
    // went down is its real value. Remember it, so the next toast shows what this browser really does.
    function escLearnForced() {
        if (!escDown || !escDown.fs || !escDown.locked) return;
        var ms = escForcedValid(Date.now() - escDown.t);
        if (!ms || ms >= ESC_RELEASE_MOUSE_MS) return;   // longer than our own times is ours (or noise), not a browser limit
        escForcedMs = ms;
        try { window.localStorage.setItem("edyEscForcedMs", String(ms)); } catch (e) { /* no storage */ }
    }
    // Stage 1: the mouse, and nothing else (Esc stays locked until the key is up; fullscreen stays).
    function escReleaseMouse() {
        if (!plActive) return;
        escSelfRelease = true;
        try { if (document.pointerLockElement && document.exitPointerLock) document.exitPointerLock(); } catch (e) { /* ignore */ }
        if (fsActive(document)) escToastShow("Mouse released \u00b7 keep holding Esc to leave fullscreen", Math.max(0, ESC_EXIT_FULLSCREEN_MS - ESC_RELEASE_MOUSE_MS));
        else escToastHide(600);
    }
    // Stage 2: fullscreen.
    function escExitFullscreen() {
        if (!fsActive(document)) return;
        try { var d = document, p = (d.exitFullscreen || d.webkitExitFullscreen).call(d); if (p && p.catch) p.catch(function () {}); } catch (e) { /* ignore */ }
    }
    function requestLockPrefRaw(el, onOk, onFail) {
        function plain() {
            var p; try { p = el.requestPointerLock(); } catch (e) { onFail(e); return; }
            if (p && p.then) p.then(onOk, onFail);
        }
        var p; try { p = el.requestPointerLock({ unadjustedMovement: true }); } catch (e) { plain(); return; }
        if (p && p.then) p.then(onOk, function (e) { if (e && e.name === "NotSupportedError") plain(); else onFail(e); });
    }
    function guacEl() {
        try { return client && client.getDisplay ? client.getDisplay().getElement() : null; } catch (e) { return null; }
    }
    function guacCapture() {
        var el = guacEl();
        if (!el || !el.requestPointerLock) { showToast(el ? "This browser cannot capture the mouse." : "Connect to a desktop first.", "err"); return; }
        if (document.pointerLockElement === el) return;
        requestLockPrefRaw(el, function () {}, function () { showToast("The browser refused to capture the mouse", "err"); });
        try { $("display").focus(); } catch (e) { /* keep keys landing in the session */ }
    }
    function guacReleaseCapture() {
        if (escHold) escHold.reset();
        escSelfRelease = true; escUnlockPending = false;
        plActive = false;
        try { if (document.pointerLockElement && document.exitPointerLock) document.exitPointerLock(); } catch (e) { /* ignore */ }
        kbUnlock();
    }
    function plFix(st) {          // while locked the browser's x/y are frozen: substitute the relative position
        if (!plActive) return st;
        return new Guacamole.Mouse.State(plPos.x, plPos.y, st.left, st.middle, st.right, st.up, st.down);
    }
    function installCaptureListeners() {
        escHold = createEscLadder([{ ms: ESC_RELEASE_MOUSE_MS, run: escReleaseMouse }, { ms: ESC_EXIT_FULLSCREEN_MS, run: escExitFullscreen }],
            function () { return Date.now(); }, function (f, ms) { return window.setTimeout(f, ms); }, function (t) { window.clearTimeout(t); });
        function onFs() {
            fsScrollApply(document);
            if (!fsActive(document)) { escLearnForced(); escToastHide(0); guacReleaseCapture(); }
        }
        document.addEventListener("fullscreenchange", onFs);
        document.addEventListener("webkitfullscreenchange", onFs);
        document.addEventListener("pointerlockchange", function () {
            var el = guacEl();
            if (el && document.pointerLockElement === el) {
                var st = xmLastState || { x: 0, y: 0 };
                plPos = { x: st.x, y: st.y }; plActive = true; escSelfRelease = false;
                captureLocked();
            } else if (plActive) {
                var mine = escSelfRelease; escSelfRelease = false;
                plActive = false;
                if (!escHold.held()) escHold.reset();       // keep the ladder running when WE released at stage 1: stage 2 is still due
                kbUnlockAfterEsc();
                // no Esc lock = the browser's own Esc handling released the mouse and the key never reached the page: say so
                if (!mine && !escLockedNow && document.hasFocus()) { escToastShow("Esc released the mouse (browser)" + escTipText(escTip()), 0); escToastHide(escTip() ? 4500 : 2500); }
            }
        });
        document.addEventListener("wheel", function (e) { if (fsActive(document)) e.preventDefault(); }, { passive: false });
        document.addEventListener("keydown", function (e) {
            if (fsActive(document) && fsScrollKeyBlocked(e)) e.preventDefault();
            if (e.code === "Escape" && client && (plActive || fsActive(document))) { if (!e.repeat) escOnDown(); escHold.down(); }
        }, true);
        document.addEventListener("keyup", function (e) {
            if (e.code !== "Escape") return;
            escHold.up(); escToastHide(0); escDown = null;
            if (escUnlockPending) { escUnlockPending = false; kbUnlock(); }
        }, true);
        var box = $("display");
        if (box) box.addEventListener("mousemove", function (e) {
            if (!plActive || !client) return;
            e.stopPropagation();       // Guacamole.Mouse only knows absolute (frozen) positions; feed it relative ones instead
            var d = client.getDisplay(), s = curScale || 1;
            plPos = plMove(plPos, e.movementX, e.movementY, d.getWidth() * s, d.getHeight() * s);
            var b = xmLastState || {};
            xmNoteState({ x: plPos.x, y: plPos.y, left: b.left, middle: b.middle, right: b.right });
            client.sendMouseState(guestMouseState(new Guacamole.Mouse.State(plPos.x, plPos.y, !!b.left, !!b.middle, !!b.right, false, false)));
        }, true);
        fsScrollApply(document);       // already fullscreen at load
    }
    function addCaptureButton(bar) {
        var b = document.createElement("button");
        b.id = "capture"; b.type = "button"; b.className = "sec";
        b.textContent = "Capture mouse";
        b.title = "Capture the mouse (Pointer Lock) for an application that needs it, e.g. a fullscreen game. Press and hold Esc to release.";
        b.addEventListener("click", function () {
            if (selkiesActive() && window.GuacSelkiesUI.capture) window.GuacSelkiesUI.capture(); else guacCapture();
        });
        bar.appendChild(b);
        return b;
    }
    // A one-shot key TAP into the session (press then release), for keys the local
    // OS refuses to hand the browser -- above all the Windows/Super key, which
    // GNOME/Wayland (mutter) and Windows both reserve at the compositor/OS level
    // BELOW any web page, so the Keyboard Lock API cannot capture it. This injects
    // the keysym straight down the Guacamole channel, so the guest receives it no
    // matter what the local OS does with the physical key.
    function sendKeysymTap(keysym) {
        if (!client) return;
        try { client.sendKeyEvent(1, keysym); client.sendKeyEvent(0, keysym); } catch (e) { /* ignore */ }
        try { $("display").focus(); } catch (e) { /* keep focus in the session */ }
    }
    // Keysym fix-ups on the way to the guest. All are needed because the bridge
    // runs x11vnc in -nomodtweak (which preserves the modifiers the browser sends,
    // so Ctrl+Shift / Alt+Shift combos are not stripped -- x11vnc itself never adds
    // or removes a modifier, it just picks an Xvfb keycode for the keysym it's given
    // and trusts whatever is already held):
    //   * Windows/Super key: Guacamole maps keyCode 91/92 to Meta_L/Meta_R
    //     (0xFFE7/0xFFE8), but remotes want Super_L/R -- GNOME's overview overlay-key
    //     is Super_L and a Windows host's Start menu is LWin (= Super_L's scancode).
    //     Meta_L lands elsewhere (the guest sees an Alt-ish key) and opens neither.
    //   * Mac Option/Alt: the Guacamole bundle rewrites a Mac's Alt to
    //     ISO_Level3_Shift (0xFE03), which reaches the guest as AltGr -- so a Mac
    //     client can never send a plain Left Alt and Alt-combos break. On a Mac ONLY,
    //     send Alt_L instead. Genuine AltGr from a non-Mac international keyboard
    //     arrives by a different path and must keep flowing, so this is Mac-gated.
    // TESTHOOK:KEYREMAP:BEGIN -- tests/js/keyboard_remap.test.js extracts this
    // exact block (verbatim) and exercises it standalone; keep it self-contained
    // (only `client`, `keyboard`, `navigator` from the outer scope).
    var IS_MAC = /mac/i.test((typeof navigator !== "undefined" && (navigator.platform || navigator.userAgent)) || "");
    function remapKeysym(ks) {
        switch (ks) {
            case 0xFFE7: return 0xFFEB;                 // Meta_L     -> Super_L
            case 0xFFE8: return 0xFFEC;                 // Meta_R     -> Super_R
            case 0xFE03: return IS_MAC ? 0xFFE9 : ks;   // Mac Option: ISO_Level3_Shift -> Alt_L
            default:     return ks;
        }
    }
    // x11vnc (-nomodtweak) resolves a keysym to an Xvfb keycode the same way
    // Xlib's XKeysymToKeycode does: the LOWEST shift-level column that carries the
    // keysym, tie-broken by the LOWEST keycode number -- then presses that keycode
    // AS-IS, trusting whatever real modifier the browser already has held. That
    // is correct only when the browser's real modifier state happens to match
    // what THAT keycode's level needs. Two ways it doesn't:
    //   * KEYCODE_FIX -- the keysym itself is ambiguous and Xlib's rule picks the
    //     WRONG keycode outright: parenleft/parenright's lowest-column location is
    //     a phantom multimedia keycode (187/188) xfreerdp3 cannot scancode --
    //     dropped silently. less's lowest-column location is an ISO-only compat
    //     key (keycode 94, "less greater bar brokenbar", no physical key on a real
    //     US keyboard) at its UNSHIFTED level -- but a US client always holds real
    //     Shift to type "<", and Shift + that same keycode's level 1 is "greater",
    //     so "<" silently arrives as ">" (I45). All three have one other,
    //     unambiguous location (digit row 9/0, the comma key) that IS scancode-able.
    //   * SHIFT_LEVEL -- the resolved keycode is fine, but its needed Shift state
    //     doesn't match what produced the keysym on the CLIENT's layout. This cuts
    //     both ways and affects far more than five keys: a US client always holds
    //     Shift for "(" and never for ",", but French AZERTY holds Shift for NEITHER
    //     -- "(" is unshifted there -- and German holds Shift to type "." (it's an
    //     unshifted key on AZERTY, done via a different key with Shift on German).
    //     Trusting the client's real modifier is exactly backwards: what matters is
    //     what the FIXED Xvfb "us" keymap needs for the keysym Guacamole reports,
    //     which is layout-independent since it depends only on the keysym, not on
    //     how the client produced it. SHIFT_LEVEL is that lookup, computed once
    //     from the Xvfb "us" keymap for every digit/punctuation keysym that isn't
    //     ambiguous (letters are exempt: unshifted-lower/shifted-upper is universal
    //     across layouts, so they need no correction).
    // sendGuestKeyEvent applies KEYCODE_FIX first, then makes Shift match
    // SHIFT_LEVEL[target] -- adding a synthetic Shift when the client didn't hold
    // one but the keycode needs it, or SUPPRESSING the client's real Shift when the
    // keycode needs none -- and undoes exactly that adjustment on keyup, rechecked
    // against the CURRENT real Shift state (not the state at keydown) so a real
    // Shift press/release that happens to overlap a managed key is never clobbered.
    // A real Shift (or an unrelated modifier like AltGr) the user is genuinely
    // holding for something else is never touched. Only digits and ASCII
    // punctuation are managed -- Tab/arrows/F-keys/letters/modifiers all pass
    // through untouched, so this cannot reintroduce the Ctrl+Shift+Tab-style
    // breakage -nomodtweak (see above) was chosen to avoid. Verified with
    // x11vnc -debug_keyboard for the Shift-holding (US) and no-Shift
    // (international-layout) input shapes of parenleft/parenright/less/greater/bar.
    var KEYCODE_FIX = {
        0x28: 0x39,   // parenleft  -> 9      (ambiguous: phantom keycode 187)
        0x29: 0x30,   // parenright -> 0      (ambiguous: phantom keycode 188)
        0x3c: 0x2c    // less       -> comma  (ambiguous: ISO compat keycode 94)
    };
    var SHIFT_LEVEL = {   // needsShift, from the Xvfb "us" keymap; digits/punctuation only
        0x21: true,  0x22: true,  0x23: true,  0x24: true,  0x25: true,  0x26: true,
        0x27: false, /* apostrophe */          0x2a: true,  0x2b: true, /* *  + */
        0x2c: false, 0x2d: false, 0x2e: false, 0x2f: false, /* , - . / */
        0x30: false, 0x31: false, 0x32: false, 0x33: false, 0x34: false,
        0x35: false, 0x36: false, 0x37: false, 0x38: false, 0x39: false, /* 0-9 */
        0x3a: true,  0x3b: false, /* : ; */    0x3d: false, /* = */
        0x3e: true,  0x3f: true,  0x40: true,  /* > ? @ */
        0x5b: false, 0x5c: false, 0x5d: false, /* [ \ ] */
        0x5e: true,  0x5f: true,  0x60: false, /* ^ _ ` */
        0x7b: true,  0x7c: true,  0x7d: true,  0x7e: true  /* { | } ~ */
    };
    var GUAC_SHIFT_L = 0xFFE1, GUAC_SHIFT_R = 0xFFE2;
    var shiftAdjust = {};   // original keysym -> 'add' | 'remove' | null, while its press is active
    function realShiftDown() {
        return !!(keyboard && keyboard.pressed &&
                  (keyboard.pressed[GUAC_SHIFT_L] || keyboard.pressed[GUAC_SHIFT_R]));
    }
    // forceShift (optional boolean, injected text only -- see letterShift, I65):
    // the Shift state this keysym needs, overriding the SHIFT_LEVEL lookup so
    // letters (which SHIFT_LEVEL exempts) can be corrected independent of the
    // user's real Shift. Ignored for KEYCODE_FIX keysyms. Real keystrokes never
    // pass it.
    function sendGuestKeyEvent(down, ks, forceShift) {
        if (!client) return;
        var target = KEYCODE_FIX[ks];
        var needsShift;
        if (target !== undefined) {
            // A KEYCODE_FIX substitution always relies on the SUBSTITUTE's
            // shifted level by construction (9's Shift level is parenleft, not
            // 9's own unshifted meaning) -- this is NOT the substitute's own
            // natural SHIFT_LEVEL entry.
            needsShift = true;
        } else {
            target = ks;
            needsShift = (typeof forceShift === "boolean") ? forceShift : SHIFT_LEVEL[ks];
        }
        if (needsShift === undefined) { client.sendKeyEvent(down ? 1 : 0, remapKeysym(ks)); return; }
        if (down) {
            if (!(ks in shiftAdjust)) {
                var shiftIsDown = realShiftDown();
                if (needsShift && !shiftIsDown) {
                    client.sendKeyEvent(1, GUAC_SHIFT_L); shiftAdjust[ks] = 'add';
                } else if (!needsShift && shiftIsDown) {
                    client.sendKeyEvent(0, GUAC_SHIFT_L); shiftAdjust[ks] = 'remove';
                } else {
                    shiftAdjust[ks] = null;
                }
            }
            client.sendKeyEvent(1, target);
        } else {
            client.sendKeyEvent(0, target);
            var adj = shiftAdjust[ks]; delete shiftAdjust[ks];
            // Recheck the REAL state now, not what it was at keydown: if a real
            // Shift press/release happened to overlap this key's hold, respect it
            // instead of fighting it.
            if (adj === 'add' && !realShiftDown()) client.sendKeyEvent(0, GUAC_SHIFT_L);
            else if (adj === 'remove' && realShiftDown()) client.sendKeyEvent(1, GUAC_SHIFT_L);
        }
    }
    function resetShiftAdjust() { shiftAdjust = {}; }
    // TESTHOOK:KEYREMAP:END
    function addWinKeyButton(bar) {
        var wrap = document.createElement("div"); wrap.className = "f";
        var b = document.createElement("button");
        b.type = "button"; b.className = "sec"; b.id = "winkey";
        b.textContent = "⊞ Win";   // squared-plus glyph
        b.title = "Send the Windows/Super key to the session. Use this for Super — the "
                + "local OS/compositor reserves the physical key and the browser cannot capture it.";
        b.addEventListener("click", function () { sendKeysymTap(0xFFEB); });   // Super_L
        wrap.appendChild(b); bar.appendChild(wrap);
        return b;
    }
    // ---- "Session…" modal -------------------------------------------------------
    // Packs the full connect controls (Session target, host/port, Sign-in +
    // credentials, Resolution, Scale, Clipboard, Sound, Connect/Disconnect) into
    // a modal dialog opened by a "Session…" button -- used on the main Connect
    // panel AND both pop-out types, so a pop-out (console mirror or virtual
    // monitor) can pick a DIFFERENT scenario and (re)connect entirely on its
    // own. Without this, a pop-out could only ever show the one scenario it
    // auto-connected to on open, with no way to recover if that session ended
    // except closing the window -- and since a pop-out is a fresh, independent
    // page load (window.open to the same URL, not a shared JS context with the
    // opener), it was never actually TIED to the opener tab except by this
    // missing UI. Every field here KEEPS its existing id and event listeners
    // (target/authmode change -> refreshUi; go/stop clicks ->
    // connect()/teardown(); URL_CONTROLS -> saveControls()) -- this only
    // reparents the existing DOM nodes, it does not rewire anything.
    // A native <dialog> IS the universal modal wrapper here (checked: this
    // project has no modal/overlay component of its own -- only ad hoc
    // hidden/shown fields like #deskui-confirm-wrap). showModal()/close() give
    // us backdrop dimming (::backdrop, styled in CSS), Escape-to-close, and
    // focus handling for free, so there is no hand-rolled backdrop element,
    // keydown listener, or open/closed class to maintain.
    function buildSessionCard() {
        var card = document.createElement("dialog"); card.id = "sessioncard";
        var head = document.createElement("div"); head.className = "row";
        var title = document.createElement("strong"); title.textContent = "Session";
        title.style.flex = "1";
        var closeBtn = document.createElement("button");
        closeBtn.type = "button"; closeBtn.id = "sessionclose"; closeBtn.className = "sec";
        closeBtn.textContent = "✕"; closeBtn.title = "Close";
        closeBtn.addEventListener("click", function () { card.close(); });
        head.appendChild(title); head.appendChild(closeBtn);
        card.appendChild(head);
        moveField(card, "target");
        if (!MONITOR_MODE) {
            // who is signed in on this computer's screen, and which session that recommends
            var sh = document.createElement("p"); sh.id = "sessionhint"; sh.className = "hint";
            sh.setAttribute("role", "status"); sh.setAttribute("aria-live", "polite");
            sh.textContent = sessionSourceHint(seatAdvice, seatAdviceSettled);
            card.appendChild(sh);
        }
        [ "streamwrap", "companionwrap", "companionsetup", "timersgroup", "hostwrap", "portwrap", "authwrap", "credwrap", "passwrap",
          "resolution", "scale", "opt-clipboard", "opt-audio", "opt-xmouse", "opt-trace" ].forEach(function (id) {
            moveField(card, id);
        });
        var btns = document.createElement("div"); btns.className = "row";
        btns.appendChild($("go")); btns.appendChild($("stop"));
        card.appendChild(btns);
        // Clicking the backdrop (a real <dialog>'s ::backdrop, which showModal()
        // creates): a click that lands on the <dialog> element itself rather
        // than any of its content is exactly that -- the standard idiom, since
        // ::backdrop isn't a separately targetable node.
        card.addEventListener("click", function (e) { if (e.target === card) card.close(); });
        document.body.appendChild(card);
        return card;
    }
    function addSessionButton(bar, card) {
        var b = document.createElement("button");
        b.id = "sessionbtn"; b.type = "button"; b.className = "sec";
        b.textContent = "Session…";
        b.title = "Choose a different session (Isolated / Console / Virtual monitor / "
                + "a remote host…), sign in, or change Resolution/Scale/Clipboard/Sound "
                + "— all without needing the tab this window was opened from.";
        b.addEventListener("click", function () { card.showModal(); if (!MONITOR_MODE) refreshSeatAdvice(); });
        bar.appendChild(b);
        return b;
    }

    // ---- "Logs…": a fullscreen dialog over the browser trace log and the
    // server-side relay/guacd journal, filtered with selectable columns -----
    // Same <dialog> idiom as buildSessionCard() above (see its own comment for
    // why: no hand-rolled backdrop/Escape/focus handling needed), just sized
    // near-viewport instead of a fixed width, since a log table needs room.
    //
    // The server journal read reuses stSpawn2's superuser:"require" (defined
    // with the Self Tests below, hoisted so the declaration order here does
    // not matter): reading a root-run systemd unit's journal needs the SAME
    // PolicyKit elevation the Self Tests panel's own guacd checks already
    // require, for EITHER scope -- "this session" is not a lower privilege
    // tier than "all sessions", just a more heavily filtered result once
    // elevated, since journalctl itself gates read access to a root-run
    // unit's log the same way regardless of what the caller filters for
    // afterward. "All sessions" is additionally disabled in the UI for a
    // non-admin (cosmetic, matching this project's existing isAdmin-gated
    // UI elsewhere) -- the actual enforcement is superuser:"require" itself,
    // which Cockpit/PolicyKit refuses for a real non-admin regardless of
    // what the (bypassable) client-side option state says.
    var LOG_COLUMNS = {
        trace:  [ { key: "time", label: "Time" }, { key: "category", label: "Category" },
                  { key: "message", label: "Message" } ],
        server: [ { key: "time", label: "Time" }, { key: "unit", label: "Unit" },
                  { key: "message", label: "Message" } ]
    };
    var LOGS_LS_KEY = "edy-rdp-logs-columns";
    var logsColumns = {};   // {source: {key: bool}} -- which columns show, persisted
    function loadLogColumns() {
        var stored = {};
        try { stored = JSON.parse(localStorage.getItem(LOGS_LS_KEY) || "{}") || {}; }
        catch (e) { stored = {}; }
        Object.keys(LOG_COLUMNS).forEach(function (src) {
            if (!stored[src]) {
                stored[src] = {};
                LOG_COLUMNS[src].forEach(function (c) { stored[src][c.key] = true; });
            }
        });
        logsColumns = stored;
    }
    function saveLogColumns() {
        try { localStorage.setItem(LOGS_LS_KEY, JSON.stringify(logsColumns)); } catch (e) { /* ignore */ }
    }

    var logsDialog = null, logsData = [], logsSource = "trace";
    // journalctl's own --grep does the filtering server-side -- cockpit.spawn
    // execs an argv array (never a shell), so there is no pipeline to build and
    // no injection risk even though currentUuid ends up as one of that array's
    // elements. Because the relay mints the session uuid and hands it to guacd
    // as the connection id verbatim (both directions round-trip the same bare
    // hex string unchanged -- confirmed against edy_rdp_relay.py's own ready/
    // select handling), the SAME --grep value finds a session's lines in BOTH
    // the relay's own unit and guacd's container log.
    // "-6 hours" for "all sessions": journalctl with no --since would happily
    // return the ENTIRE unit history, which for a long-lived host is a lot to
    // pull through a privileged spawn and render in one table. The window is
    // disclosed in the scope <option>'s own label (buildLogsDialog(), below)
    // and in the status line whenever a fetch actually completes empty, so an
    // operator never has to guess whether "0 entries" means "nothing
    // happened" or "it happened outside the window" -- found missing (a
    // silent cap) by adversarial review; both disclosures were added because
    // of that finding, not just the CHANGELOG/KNOWN_ISSUES mention.
    function fetchServerLogs(scope) {
        var args = ["-o", "short-iso", "--no-pager"];
        if (scope === "all") {
            args = args.concat(["--since", "-6 hours"]);
        } else {
            if (!currentUuid) return Promise.reject("connect a session first");
            args = args.concat(["--grep", currentUuid]);
        }
        // Each unit's failure (most plausibly the superuser:"require"
        // elevation itself being refused) is captured, not discarded: a
        // caller-visible {rows, error} beats silently resolving to an empty
        // array, which would make a genuine auth/availability failure
        // indistinguishable from "this session really has no log lines" --
        // exactly the one piece of error-reporting an earlier draft of this
        // function lost, found by adversarial review.
        function tryUnit(spawnArgs, unit) {
            return stSpawn2(spawnArgs).then(
                function (out) { return { rows: parseJournal(out, unit), error: null }; },
                function (e) { return { rows: [], error: unit + ": " + e }; }
            );
        }
        return Promise.all([
            tryUnit(["journalctl", "-u", "edy-rdp-relay"].concat(args), "relay"),
            tryUnit(["journalctl", "CONTAINER_NAME=edy-rdp-guacd"].concat(args), "guacd")
        ]).then(function (parts) {
            var rows = parts[0].rows.concat(parts[1].rows);
            rows.sort(function (a, b) { return b.time - a.time; });   // newest first
            var errors = parts.map(function (p) { return p.error; }).filter(Boolean);
            return { rows: rows, error: errors.length ? errors.join("; ") : null };
        });
    }
    // TESTHOOK:PARSEJOURNAL:BEGIN -- tests/js/view_logs.test.js extracts this
    // exact block (verbatim) and exercises it standalone; keep it self-contained
    // (no outer-scope references at all).
    //
    // journalctl -o short-iso lines start "<iso-timestamp> host proc[pid]: rest",
    // but that timestamp is only printed once PER JOURNAL ENTRY -- an entry
    // whose own message contains a literal newline (e.g. a Python traceback
    // logged in one write) spans several physical lines, and only the first
    // carries a real timestamp. An earlier draft matched "the first
    // whitespace-delimited token" against EVERY split line indiscriminately,
    // which (found by adversarial review, reproduced) fragmented one entry
    // into several bogus, wrongly-time-sorted rows and silently swallowed a
    // continuation line's own leading word into the discarded "timestamp"
    // capture. Fixed by matching an ACTUAL ISO-8601-shaped prefix specifically
    // (not just any token), and appending any line that does not match one to
    // the PREVIOUS row's message instead of starting a new row for it. \r is
    // stripped up front so CRLF-style output (which made the old regex's `$`
    // fail to match at all, dumping the whole raw line including its real
    // timestamp into an unparsed, wrongly-sorted message) can't reach the
    // per-line regex in the first place.
    function parseJournal(out, unit) {
        var lines = String(out || "").replace(/\r/g, "").split("\n");
        var rows = [];
        lines.forEach(function (line) {
            if (!line) return;
            var m = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:?\d{2})\s(.*)$/.exec(line);
            if (m) {
                var t = Date.parse(m[1]);
                rows.push({ time: isNaN(t) ? 0 : t, unit: unit, message: m[2] });
            } else if (rows.length) {
                rows[rows.length - 1].message += "\n" + line;
            } else {
                // no timestamp match AND nothing yet to attach to (the very
                // first line itself is unparseable) -- keep the whole line
                // rather than silently dropping it.
                rows.push({ time: 0, unit: unit, message: line });
            }
        });
        return rows;
    }
    // TESTHOOK:PARSEJOURNAL:END

    function fmtLogCell(key, val) {
        if (key === "time") return val ? new Date(val).toLocaleString() : "";
        return val == null ? "" : String(val);
    }
    function renderLogsTable() {
        var cols = LOG_COLUMNS[logsSource].filter(function (c) { return logsColumns[logsSource][c.key]; });
        var thead = $("logs-thead"), tbody = $("logs-tbody");
        thead.innerHTML = "";
        var htr = document.createElement("tr");
        cols.forEach(function (c) { var th = document.createElement("th"); th.textContent = c.label; htr.appendChild(th); });
        thead.appendChild(htr);

        // Search matches against EVERY column this source has, not just the
        // ones currently checked visible -- otherwise toggling a column
        // checkbox silently changes which rows an unchanged query matches.
        var allCols = LOG_COLUMNS[logsSource];
        var q = ($("logs-search") ? $("logs-search").value : "").toLowerCase();
        tbody.innerHTML = "";
        var shown = 0;
        logsData.forEach(function (row) {
            if (q) {
                var searchText = allCols.map(function (c) { return fmtLogCell(c.key, row[c.key]); }).join(" ").toLowerCase();
                if (searchText.indexOf(q) < 0) return;
            }
            shown++;
            var tr = document.createElement("tr");
            cols.forEach(function (c) { var td = document.createElement("td"); td.textContent = fmtLogCell(c.key, row[c.key]); tr.appendChild(td); });
            tbody.appendChild(tr);
        });
        var sum = $("logs-summary");
        if (sum) sum.textContent = shown + " of " + logsData.length + " entries" + (q ? " (filtered)" : "");
    }
    function renderLogColumnPicker() {
        var wrap = $("logs-columns"); wrap.innerHTML = "";
        LOG_COLUMNS[logsSource].forEach(function (c) {
            var lbl = document.createElement("label"); lbl.className = "colpick";
            var cb = document.createElement("input"); cb.type = "checkbox";
            cb.checked = !!logsColumns[logsSource][c.key];
            cb.addEventListener("change", function () {
                logsColumns[logsSource][c.key] = cb.checked; saveLogColumns(); renderLogsTable();
            });
            lbl.appendChild(cb); lbl.appendChild(document.createTextNode(" " + c.label));
            wrap.appendChild(lbl);
        });
    }
    function refreshLogsData() {
        var status = $("logs-status");
        if (logsSource === "trace") {
            status.textContent = ""; status.className = "muted";
            logsData = traceLog.slice().reverse();   // newest first, matching the server view
            renderLogsTable();
            return;
        }
        var scope = $("logs-scope") ? $("logs-scope").value : "session";
        status.textContent = "Loading…"; status.className = "muted";
        fetchServerLogs(scope).then(function (result) {
            logsData = result.rows;
            if (result.error) {
                // A partial (one unit ok, one failed) or total failure is
                // shown even though rows may still be non-empty -- never
                // silently downgrade "could not read X" into a plain count.
                status.textContent = "Could not read the full journal (" + result.error + ")";
                status.className = "muted err-text";
            } else if (!result.rows.length && scope === "all") {
                status.textContent = "No matching entries in the last 6 hours.";
                status.className = "muted";
            } else {
                status.textContent = "";
                status.className = "muted";
            }
            renderLogsTable();
        }, function (e) {
            logsData = [];
            status.textContent = "Could not read the server journal: " + e;
            status.className = "muted err-text";
            renderLogsTable();
        });
    }
    function buildLogsDialog() {
        var dlg = document.createElement("dialog"); dlg.id = "logsdialog";
        var head = document.createElement("div"); head.className = "row";
        var title = document.createElement("strong"); title.textContent = "Logs"; title.style.flex = "1";
        var closeBtn = document.createElement("button");
        closeBtn.type = "button"; closeBtn.className = "sec"; closeBtn.textContent = "✕"; closeBtn.title = "Close";
        closeBtn.addEventListener("click", function () { dlg.close(); });
        head.appendChild(title); head.appendChild(closeBtn);
        dlg.appendChild(head);

        var controls = document.createElement("div"); controls.className = "row";
        var srcSel = document.createElement("select"); srcSel.id = "logs-source";
        [["trace", "Browser Trace"], ["server", "Server Journal"]].forEach(function (o) {
            var opt = document.createElement("option"); opt.value = o[0]; opt.textContent = o[1]; srcSel.appendChild(opt);
        });
        var scopeSel = document.createElement("select"); scopeSel.id = "logs-scope";
        scopeSel.style.display = "none";   // trace (the default source) has no scope
        [["session", "This session"], ["all", "All sessions (admin, last 6h)"]].forEach(function (o) {
            var opt = document.createElement("option"); opt.value = o[0]; opt.textContent = o[1]; scopeSel.appendChild(opt);
        });
        var refreshBtn = document.createElement("button");
        refreshBtn.type = "button"; refreshBtn.className = "sec"; refreshBtn.textContent = "Refresh";
        refreshBtn.addEventListener("click", refreshLogsData);
        controls.appendChild(srcSel); controls.appendChild(scopeSel); controls.appendChild(refreshBtn);
        dlg.appendChild(controls);

        var colsBar = document.createElement("div"); colsBar.className = "row"; colsBar.id = "logs-columns";
        dlg.appendChild(colsBar);

        var searchWrap = document.createElement("div"); searchWrap.className = "row";
        var search = document.createElement("input"); search.type = "search"; search.id = "logs-search";
        search.placeholder = "Filter…"; search.style.flex = "1";
        search.addEventListener("input", renderLogsTable);
        searchWrap.appendChild(search);
        dlg.appendChild(searchWrap);

        var tableWrap = document.createElement("div"); tableWrap.id = "logs-tablewrap";
        var table = document.createElement("table"); table.className = "sessions";
        var thead = document.createElement("thead"); thead.id = "logs-thead";
        var tbody = document.createElement("tbody"); tbody.id = "logs-tbody";
        table.appendChild(thead); table.appendChild(tbody);
        tableWrap.appendChild(table);
        dlg.appendChild(tableWrap);

        var footer = document.createElement("div"); footer.className = "row";
        var summary = document.createElement("span"); summary.id = "logs-summary"; summary.className = "muted";
        var status = document.createElement("span"); status.id = "logs-status"; status.className = "muted";
        footer.appendChild(summary); footer.appendChild(status);
        dlg.appendChild(footer);

        srcSel.addEventListener("change", function () {
            logsSource = srcSel.value;
            scopeSel.style.display = (logsSource === "server") ? "" : "none";
            renderLogColumnPicker();
            refreshLogsData();
        });
        scopeSel.addEventListener("change", refreshLogsData);
        dlg.addEventListener("click", function (e) { if (e.target === dlg) dlg.close(); });
        // isAdmin can change live (see the cockpit.permission "changed"
        // listener elsewhere in this file) while this dialog sits closed, so
        // re-sync the "All sessions" option's availability every time it
        // opens rather than only once at build time.
        dlg.syncAdminGating = function () {
            var allOpt = scopeSel.querySelector('option[value="all"]');
            if (allOpt) allOpt.disabled = !isAdmin;
            if (!isAdmin && scopeSel.value === "all") scopeSel.value = "session";
        };
        document.body.appendChild(dlg);
        return dlg;
    }
    function addViewLogsButton(bar) {
        var b = document.createElement("button");
        b.id = "viewlogs";
        b.type = "button"; b.className = "sec"; b.textContent = "Logs…";
        b.title = "View the browser's clipboard/sound/keyboard trace log, or the "
                + "server-side relay/guacd journal, in a filterable table.";
        b.addEventListener("click", function () {
            if (!logsDialog) { loadLogColumns(); logsDialog = buildLogsDialog(); renderLogColumnPicker(); }
            logsDialog.syncAdminGating();
            refreshLogsData();
            logsDialog.showModal();
        });
        bar.appendChild(b);
        return b;
    }

    // The pop-out's control bar is a floating, movable hamburger (hamburger.js): #seatbar is its panel. Applies to every pop-out; the
    // position is remembered per kind (a desktop or an application). Closing the panel gives the keyboard back to the stream.
    var seatMenu = null;
    // TESTHOOK:FOCUSSTREAM:BEGIN
    // Selkies: the keyboard must land in the sandboxed frame (the client listens there); the parent's #display is a plain div
    // that cannot take focus, so $("display").focus() alone leaves the key on the button that was just clicked (see 1.20.1).
    function focusStream() {
        var f = document.getElementById("selkies-frame");
        try { if (f && f.focus) { f.focus(); return; } } catch (e) { /* no frame */ }
        var d = $("display"); if (d && d.focus) { try { d.focus(); } catch (e) { /* not focusable */ } }
    }
    // TESTHOOK:FOCUSSTREAM:END
    function makeSeatMenu(bar) {
        if (!window.GuacHamburger) return null;
        seatMenu = window.GuacHamburger.create({ win: window, doc: document, storage: window.localStorage, kind: POPOUT_APP ? "app" : "desktop", panel: bar, returnFocus: focusStream,
            onToggle: function (on) { if (window.GuacSelkiesUI && window.GuacSelkiesUI.menuToggled) window.GuacSelkiesUI.menuToggled(on); } });
        return seatMenu;
    }

    function enterMonitorMode() {
        document.documentElement.classList.add("monitor");
        var m = location.hash.match(/monitor=(\d+)/);
        document.title = "Virtual Monitor" + (m ? " " + m[1] : "") + " — " + location.hostname;
        window.addEventListener("pagehide", monitorTeardown);
        window.addEventListener("beforeunload", monitorTeardown);
        // top control strip, moved out of the hidden main bar. The full connect
        // controls (Resolution/Scale/Sound included) live in the "Session…" card
        // so this pop-out can switch scenario and reconnect on its own.
        var bar = document.createElement("div"); bar.id = "seatbar";
        document.body.appendChild(bar);
        makeSeatMenu(bar);
        var card = buildSessionCard();
        addSessionButton(bar, card);
        addFullscreenButton(bar);
        addCaptureButton(bar);
        addSpecialKeysToggle(bar);
        addWinKeyButton(bar);
        addClipboardButtons(bar);
        addViewLogsButton(bar);
        bar.appendChild($("numlock"));   // flip the REMOTE NumLock from the pop-out
        bar.appendChild($("addmon"));     // open another virtual monitor window
        $("target").value = "virtual";
        refreshUi();
        startPopoutMedia();
        connect("virtual");
    }

    // ---- "Pop-out": the mirrored physical seat in its own chromeless window ----
    // Like Add Monitor, but for the CONSOLE mirror, with a picker of the seat's
    // physical monitors. Closing the window only DISCONNECTS this view; it never
    // terminates the physical desktop.
    var SEAT_MODE = /(?:^|[#&?])seat\b/.test(location.hash);
    // A pop-out opened for an application (#seat&...&app=<id>&appmode=<login|companion>): it re-attaches to that RUNNING application
    // (selkies-ui.js connect -> env.popoutApp) instead of the desktop. Ids are validated here; the broker validates again.
    var POPOUT_APP = (function () {
        var a = (location.hash.match(/[#&]app=([a-z0-9][a-z0-9-]{0,47})(?=&|$)/) || [])[1], m = (location.hash.match(/[#&]appmode=(login|companion)(?=&|$)/) || [])[1],
            n = (location.hash.match(/[#&]appname=([^&]{1,200})(?=&|$)/) || [])[1], nm = null;
        try { nm = n ? decodeURIComponent(n).slice(0, 64) : null; } catch (e) { nm = null; }
        var sid = (location.hash.match(/[#&]sid=([0-9a-f]{16})(?=&|$)/) || [])[1];     // the session this window shows (its public id)
        var win = (location.hash.match(/[#&]win=(w[0-9a-f]{1,8}-[0-9]{1,9})(?=&|$)/) || [])[1];     // ONE window of the session (design 9.10), else the whole application
        return a ? { app: a, mode: m || "login", name: nm, sid: sid || null, win: win || null } : null;
    })();
    // edy-rdp:schema apps-page -- the profile's session fields (the same ones the Session window has) applied to that window's fields when an application is launched.
    function applyAppSession(sess) {
        sess = sess || {};
        // what an application's profile says is a choice of this visit: the saved defaults do not overwrite it
        [["clipboard", "clip"], ["hide_pause_after", "hp"]].forEach(function (p) { if (defaultsLayer && sess[p[0]] !== undefined) defaultsLayer.choose(p[1]); });
        [["resolution", "resolution", "value"], ["scale", "scale", "value"], ["opt-clipboard", "clipboard", "checked"], ["opt-audio", "audio", "checked"], ["opt-hidepause", "hide_pause_after", "value"]].forEach(function (f) {
            var e = $(f[0]);
            if (!e || sess[f[1]] === undefined) return;
            if (f[2] === "checked") e.checked = !!sess[f[1]]; else e.value = sess[f[1]];
            e.dispatchEvent(new Event("change"));
        });
    }
    function wantsDesktopPopout() {
        return $("target").value === "isolated" && $("streaming") && $("streaming").value === "selkies" && $("opt-openin") && $("opt-openin").value === "popout";
    }
    function desktopPopoutClick() {         // true when it opened the pop-out (window.open, synchronously in the click) instead of connecting here
        if (SEAT_MODE || !wantsDesktopPopout()) return false;
        var dlg = $("sessioncard"); if (dlg && dlg.open) dlg.close();
        openSeatWindow();
        return true;
    }
    function openSeatWindow() {
        var suf = controlHashSuffix();   // inherit the current toggle/selector choices
        // carry the chosen source (target=) into the pop-out; remote/vnc need host fields, so those open the
        // console mirror (no target= means console too). The pop-out's own Source picker switches it.
        var cur = $("target").value;
        var cs = seatSourceFromHash(cur, $("streaming") ? $("streaming").value : null, true);
        suf = suf.split("&").filter(function (x) { return x.indexOf("target=") !== 0; }).concat(["target=" + encodeURIComponent(seatSourceParts(cs).target)]).join("&");
        var ap = window.GuacSelkiesUI && window.GuacSelkiesUI.currentApp ? window.GuacSelkiesUI.currentApp() : null;
        if (ap && selkiesActive()) {          // pop out the application that is streaming now: it re-attaches to it
            suf = suf.split("&").filter(function (x) { return x.indexOf("target=") !== 0 && x.indexOf("streaming=") !== 0 && x.indexOf("stream=") !== 0; })
                .concat(["target=isolated", "stream=selkies", "app=" + encodeURIComponent(ap.id), "appmode=" + ap.mode].concat(ap.sid ? ["sid=" + encodeURIComponent(ap.sid)] : []).concat(["go=1"])).join("&").replace(/^&/, "");
        }
        var url = location.href.split("#")[0] + "#seat" + (suf ? "&" + suf : "");
        var feat = "popup=yes,menubar=no,toolbar=no,location=no,status=no,scrollbars=no,resizable=yes,width=1600,height=1000";
        var w = window.GuacPopoutClose.open(url, "edy-seat-" + Date.now(), feat);   // registered by name: popout-close.js can close it
        if (!w) { setStatus("The browser blocked the pop-out window — allow pop-ups for this site, then click Pop-out again.", "err"); return; }
        try { w.focus(); } catch (e) { /* ignore */ }
    }
    function seatTeardown() {
        // The mirror IS the physical seat: never terminate it, just drop this view.
        try { teardown(true); } catch (e) { /* ignore */ }
    }
    function populateSeatMonitors(sel) {
        if (!sel || typeof cockpit === "undefined") return;
        cockpit.spawn(["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.DisplayConfig",
                       "--object-path", "/org/gnome/Mutter/DisplayConfig",
                       "--method", "org.gnome.Mutter.DisplayConfig.GetCurrentState"], { err: "message" })
        .then(function (out) {
            // Physical connectors read as 'HDMI-3' / 'DP-1' / 'eDP-1'; grd's own
            // outputs read as 'Virtual remote monitor' (spaces) and are skipped.
            var names = [], re = /'([A-Za-z]+-[0-9]+(?:-[0-9]+)?)'/g, m;
            while ((m = re.exec(out))) { if (names.indexOf(m[1]) < 0) names.push(m[1]); }
            sel.innerHTML = "";
            (names.length ? names : ["(single monitor)"]).forEach(function (n) {
                var o = document.createElement("option"); o.value = n; o.textContent = n; sel.appendChild(o);
            });
        }, function () {
            sel.innerHTML = ""; var o = document.createElement("option");
            o.textContent = "(monitor list unavailable)"; sel.appendChild(o);
        });
    }
    // ---- pop-out source choice: lives in the existing Session... modal (#target) ----
    var seatAdvice = null;            // last localLoginAdvice() result
    var seatAdviceSeq = 0;
    var seatAdviceSettled = false;    // the deskui-status probe has answered, failed or timed out
    var seatSyncUi = null;            // set by enterSeatMode: monitor picker visibility + Connect-as-switch
    var seatTargetTouched = false;    // the user changed #target themselves: a late probe answer must not override it
    var seatFresh = false;            // fresh pop-out whose modal is open and nothing connected yet
    var seatMediaStarted = false;
    var seatMonSel = null;
    var SEAT_CHOSEN_KEY = "edy-seat-chosen";
    function currentSeatSource() {
        // selkiesOk=true: show the engine the user chose even before the Selkies probe has answered
        return seatSourceFromHash($("target").value, $("streaming") ? $("streaming").value : null, true);
    }
    // The source of the live session (null when nothing is connected).
    function liveSeatSource() {
        if (selkiesActive()) return "isolated-selkies";
        if (client && activeKey) return seatSourceFromHash(activeKey, $("streaming") ? $("streaming").value : null, true);
        return null;
    }
    function seatSwitchPending() { var live = liveSeatSource(); return !!live && live !== currentSeatSource(); }
    // Remember (per window) that this pop-out's source was chosen, so a reload connects without asking.
    function rememberSeatChoice() {
        var m = seatSourceParts(currentSeatSource());
        var mon = seatMonSel && $("target").value === "console" && seatMonSel.value ? seatMonSel.value : null;
        try { sessionStorage.setItem(SEAT_CHOSEN_KEY, JSON.stringify({ target: m.target, stream: m.stream, monitor: mon })); } catch (e) { /* ignore */ }
    }
    function readSeatChoice() {
        try { return sessionStorage.getItem(SEAT_CHOSEN_KEY); } catch (e) { return null; }
    }
    // Put a source into the Session fields (what the modal's #target/#streaming show).
    function applySeatSource(value) {
        var m = seatSourceParts(value);
        $("target").value = m.target;
        if (m.stream && $("streaming")) {
            $("streaming").value = m.stream;
            $("streaming").dispatchEvent(new Event("change"));   // selkies-ui remembers the engine per target
        }
        applyClipboardDefault(m.target);
        refreshUi();
        controlHold = null;                 // an explicit choice of source
        saveControls();                     // the hash now names the source: a reload keeps it
    }
    // Who is signed in on the physical console right now? Best effort: unknown = no advice.
    function refreshSeatAdvice() {
        var seq = ++seatAdviceSeq;
        var timeout = new Promise(function (resolve) { setTimeout(function () { resolve(null); }, CONSOLE_PROBE_MS); });
        return Promise.race([controlRequest({ op: "deskui-status" }), timeout]).catch(function () { return null; })
            .then(function (r) {
                if (seq !== seatAdviceSeq) return;
                seatAdvice = localLoginAdvice(r);
                seatAdviceSettled = true;
                // a fresh pop-out preselects the recommendation, unless the user already picked something
                if (SEAT_MODE && seatFresh && !seatTargetTouched && !client) {
                    var offered = Array.prototype.map.call($("target").options, function (o) { return o.value; });
                    var cur = seatSourceParts(currentSeatSource()).target;
                    var pre = seatPreselect(seatAdvice, cur, offered);
                    if (pre.value !== cur) applySeatSource(pre.value);
                }
                syncSessionHint();
            });
    }
    // The hint + "(recommended)" marks inside the Session modal (main page and pop-outs).
    function syncSessionHint() {
        var h = $("sessionhint");
        if (h) h.textContent = sessionSourceHint(seatAdvice, seatAdviceSettled);
        Array.prototype.forEach.call($("target").options, function (o) {
            if (o.dataset.baseLabel === undefined) o.dataset.baseLabel = o.textContent;
            o.textContent = recommendedLabel(o.dataset.baseLabel, o.value, seatAdvice);
        });
        if (seatSyncUi) seatSyncUi();
    }
    function switchSeatSource(value) {
        applySeatSource(value);
        rememberSeatChoice();
        greeterFollowArmed = false;
        if (selkiesActive()) window.GuacSelkiesUI.disconnect();
        if (client) teardown(true);
        setStatus("Switching source…");
        window.setTimeout(function () { connect(seatSourceParts(value).target); }, 80);
        refreshSeatAdvice();
    }
    function enterSeatMode() {
        document.documentElement.classList.add("monitor", "seat");
        document.title = POPOUT_APP ? (POPOUT_APP.name || POPOUT_APP.app) + " \u2014 Remote Desktop" : "Physical Monitor — " + location.hostname;
        window.addEventListener("pagehide", seatTeardown);
        window.addEventListener("beforeunload", seatTeardown);
        // a slim bar over the mirror; the source choice (Session, Streaming, sign-in, Connect) and the
        // Physical monitor picker live in the "Session..." modal.
        var bar = document.createElement("div"); bar.id = "seatbar";
        document.body.appendChild(bar);
        makeSeatMenu(bar);
        if (POPOUT_APP) { var abh = document.createElement("div"); abh.id = "appbar-host"; abh.className = "appbar-host"; bar.appendChild(abh); }   // appbar.js fills it
        var monWrap = document.createElement("div"); monWrap.className = "f"; monWrap.id = "seatmonwrap";
        var lbl = document.createElement("label"); lbl.htmlFor = "seatmon"; lbl.textContent = "Physical monitor";
        var sel = document.createElement("select"); sel.id = "seatmon"; seatMonSel = sel;
        var o0 = document.createElement("option"); o0.textContent = "Detecting…"; sel.appendChild(o0);
        monWrap.appendChild(lbl); monWrap.appendChild(sel);
        var card = buildSessionCard();
        card.insertBefore(monWrap, card.lastChild);   // above Connect/Disconnect
        seatSyncUi = function () {
            monWrap.hidden = $("target").value !== "console";   // the monitor picker only means something for the mirror
            // connected and the source was changed: Connect reconnects to the new source
            if ((client || selkiesActive()) && seatSwitchPending()) $("go").disabled = false;
        };
        $("target").addEventListener("change", function () { seatTargetTouched = true; seatSyncUi(); });
        if ($("streaming")) $("streaming").addEventListener("change", function () { seatSyncUi(); });
        sel.addEventListener("change", function () {
            // grd mirrors the PRIMARY monitor, so reconnect to reflect the current
            // seat. (Mirroring a specific non-primary output needs a grd capability
            // that does not exist yet; the picker is here for when it does.)
            if (client) { setStatus("Switching monitor…"); rememberSeatChoice(); teardown(true); window.setTimeout(function () { connect("console"); }, 80); }
        });
        populateSeatMonitors(sel);
        addSessionButton(bar, card);
        addFullscreenButton(bar);
        addCaptureButton(bar);
        addSpecialKeysToggle(bar);
        addWinKeyButton(bar);
        addClipboardButtons(bar);
        addViewLogsButton(bar);
        bar.appendChild($("numlock"));   // flip the REMOTE NumLock from the pop-out
        bar.appendChild($("addmon"));     // open another virtual monitor window
        // The window's own earlier choice (sessionStorage, per window) beats the URL: a reload does not ask again.
        var chosen = null, raw = readSeatChoice();
        try { chosen = raw ? JSON.parse(raw) : null; } catch (e) { chosen = null; }
        var hp = hashParam("target"), hs = hashParam("stream");
        if (chosen && typeof chosen.target === "string") { hp = chosen.target; hs = chosen.stream || null; }
        var first = seatSourceFromHash(hp, hs, true), fp = seatSourceParts(first);
        $("target").value = fp.target;
        if (fp.stream && $("streaming")) { $("streaming").value = fp.stream; $("streaming").dispatchEvent(new Event("change")); }
        applyClipboardDefault(fp.target);
        refreshUi();
        if (controlHold) { controlHold.target = fp.target; if (fp.stream) controlHold.stream = fp.stream; else delete controlHold.stream; }
        if (chosen && chosen.monitor) {
            var mo = document.createElement("option"); mo.value = chosen.monitor; mo.textContent = chosen.monitor; sel.appendChild(mo); sel.value = chosen.monitor;
        }
        // Auto-connect (no Session modal) when this window already chose (reload) or Reconnect set go=1.
        var auto = seatShouldAutoConnect(hashParam("go"), raw, !!POPOUT_APP);
        if (hashParam("go") !== null) writeHash(withoutGoFlag(location.hash));   // consumed
        syncSessionHint();
        refreshSeatAdvice();
        // An application's pop-out connects through the Selkies application path; a desktop pop-out waits for the Selkies probe
        // first (the Streaming choice cannot be applied before it) -- both chain on the probe, no timers.
        if (auto) { startPopoutMedia(); seatMediaStarted = true; if (POPOUT_APP) connectAppPopout(); else { setConnButtons("busy"); probeReady().then(function () { connect(fp.target); }); } return; }
        // A brand-new pop-out: open the existing Session modal; nothing connects until its Connect.
        seatFresh = true;
        document.title = "Choose a session — " + location.hostname;
        card.showModal();
    }

    // ---- the main Connect panel -------------------------------------------------
    // Same consolidation as the pop-outs: the full connect controls move into the
    // "Session…" modal, leaving the bar to just Session… + the quick-access
    // action buttons (Num Lock, Add Monitor, Pop-out, Send/Receive clip).
    function enterConnectMode() {
        var bar = document.querySelector("#panel-connect .bar");
        var card = buildSessionCard();
        var sessionBtn = addSessionButton(bar, card);
        bar.insertBefore(sessionBtn, bar.firstChild);   // the primary entry point now; lead with it
        addCaptureButton(bar);
        addClipboardButtons(bar);
        addViewLogsButton(bar);
        // Restore the active tab from the URL (?tab=sessions etc.), same as a
        // shared/bookmarked link; default to Connect. Skipped by the pop-out
        // modes entirely -- they never show tabs and enterConnectMode() only
        // runs on the plain page.
        var wantTab = hashParam("tab");
        if (wantTab === "selkies") pendingTab = wantTab;     // shown once the Selkies probe says it is installed
        selectTab("tab-" + (TAB_NAMES.indexOf(wantTab) >= 0 ? wantTab : "connect"));
        // Seed the Update tab's badge on load -- a plain read of the cached
        // status, never a live GitHub call (see refreshUpdateBadge()) -- so an
        // available update is visible before the operator ever opens the tab.
        // Skipped in the pop-out modes entirely, same as the tab restore above:
        // they never show tabs (html.monitor .tabs is display:none).
        refreshUpdateBadge();
    }

    // Display scale. "fit" recomputes on resize; a fixed factor does not, which is
    // the point -- an operator pinning 100% wants pixel-exact, not helpfully resized.
    var scaleMode = "fit";
    var activeKey = null;   // scenario of the live session, for reconnect-on-change
    // The factor currently applied via display.scale(). The bundled
    // Guacamole.Mouse maps pointer events through the display element's LAYOUT
    // box (offsetLeft/offsetParent) WITHOUT dividing by the scale, and
    // display.scale(f) sets that element's layout size to guest*f -- so the mouse
    // state arrives in RENDERED pixels (0..guest*f). We divide by curScale before
    // sendMouseState to get guest pixels, keeping the pointer aligned at any zoom
    // and after every resize. curScale MUST track exactly what we pass to scale().
    var curScale = 1;

    function applyScale() {
        if (!client) return;
        var d = client.getDisplay();
        if (!d || !d.getWidth()) return;
        var s;
        if (scaleMode === "fit") {
            var box = $("display");
            var w = box.clientWidth || d.getWidth();
            var h = box.clientHeight || d.getHeight();
            s = Math.min(w / d.getWidth(), h / d.getHeight()) || 1;
        } else {
            s = parseFloat(scaleMode) || 1;
        }
        curScale = s;
        d.scale(s);
    }

    // ---- Extra mouse controls (I87): thumb wheel + back/forward buttons -------
    // The Guacamole mouse state carries only left/middle/right/up/down, so a
    // horizontal wheel (MX Master thumb wheel) and browser buttons 3/4 (back /
    // forward) cannot reach the guest, and in the main Cockpit window a back
    // click or horizontal swipe navigates the PAGE away. This block translates
    // them page-side: horizontal wheel -> Shift + vertical wheel clicks (the
    // common convention), back/forward -> Alt+Left / Alt+Right. Keys go through
    // sendGuestKeyEvent directly, never keyboard.press (see the TYPECLIP block's
    // comment: keyboard.press shares state with real keystrokes).
    // TESTHOOK:XMOUSE:BEGIN -- tests/js/extra_mouse.test.js extracts this block
    // (verbatim); outer scope needed: client, keyboard, sendGuestKeyEvent,
    // realShiftDown, guestMouseState (all stubbed in the test).
    // Direction convention: browsers scroll RIGHT on Shift+wheel-DOWN, so
    // deltaX > 0 (scroll right) -> wheel DOWN (button 5) under Shift, and
    // deltaX < 0 -> wheel UP (button 4). Flip this one constant to invert.
    var XM_RIGHT_IS_WHEEL_DOWN = true;
    var XM_STEP_PX = 50;           // accumulated horizontal pixels per wheel click
    var XM_PX_PER_LINE = 40;       // deltaMode 1 (lines)
    var XM_PX_PER_PAGE = 800;      // deltaMode 2 (pages)
    var XM_MAX_STEPS = 8;          // clicks per single event (a fling cannot flood the guest)
    var XM_SHIFT_L = 0xFFE1, XM_ALT_L = 0xFFE9, XM_LEFT = 0xFF51, XM_RIGHT = 0xFF53;
    var xmouseOn = true;           // the "Extra mouse buttons" option
    var xmWheelAccum = 0;
    var xmLastState = null;        // newest pointer state seen by Guacamole.Mouse (x, y, buttons)
    var xmInstalledOn = [];
    function xmNoteState(st) {
        xmLastState = { x: st.x, y: st.y, left: !!st.left, middle: !!st.middle, right: !!st.right };
    }
    function xmReady() { return !!(client && xmouseOn); }
    function xmDeltaXPx(e) {
        var dx = e.deltaX || 0;
        if (e.deltaMode === 1) return dx * XM_PX_PER_LINE;
        if (e.deltaMode === 2) return dx * XM_PX_PER_PAGE;
        return dx;
    }
    function xmAltHeld() {
        var p = keyboard && keyboard.pressed;
        return !!(p && (p[0xFFE9] || p[0xFFEA] || p[0xFE03]));
    }
    function xmWheelClick(goDown) {
        var st = xmLastState;
        if (!client || !st) return;
        client.sendMouseState(guestMouseState({ x: st.x, y: st.y, left: st.left, middle: st.middle, right: st.right, up: !goDown, down: goDown }));
        client.sendMouseState(guestMouseState({ x: st.x, y: st.y, left: st.left, middle: st.middle, right: st.right, up: false, down: false }));
    }
    function xmHandleWheel(e) {
        var dx = e.deltaX || 0;
        if (!dx) return;                       // pure vertical: Guacamole.Mouse handles it untouched
        e.preventDefault();                    // never let the browser swipe back/forward
        // Pure horizontal: Guacamole.Mouse would read wheelDelta as VERTICAL (its
        // deltaY is 0), so hide the event from it. Diagonal events still reach it
        // and it uses only deltaY, so the vertical part is sent exactly once.
        if (!e.deltaY) e.stopPropagation();
        if (!xmReady() || !xmLastState) { xmWheelAccum = 0; return; }
        var px = xmDeltaXPx(e);
        if (xmWheelAccum && (xmWheelAccum > 0) !== (px > 0)) xmWheelAccum = 0;   // direction change
        xmWheelAccum += px;
        var whole = Math.floor(Math.abs(xmWheelAccum) / XM_STEP_PX);
        if (!whole) return;
        var right = xmWheelAccum > 0;
        xmWheelAccum -= (right ? 1 : -1) * whole * XM_STEP_PX;
        var steps = Math.min(XM_MAX_STEPS, whole);
        var goDown = (right === XM_RIGHT_IS_WHEEL_DOWN);
        var shiftHeld = realShiftDown();       // a Shift the user physically holds stays untouched
        if (!shiftHeld) sendGuestKeyEvent(true, XM_SHIFT_L);
        for (var i = 0; i < steps; i++) xmWheelClick(goDown);
        if (!shiftHeld) sendGuestKeyEvent(false, XM_SHIFT_L);
    }
    function xmHandleButton(e) {
        if (e.button !== 3 && e.button !== 4) return;
        e.preventDefault();                    // the browser/Cockpit must not navigate (Chromium: on mouseup)
        e.stopPropagation();
        if (e.type !== "mousedown" || !xmReady()) return;
        var arrow = (e.button === 3) ? XM_LEFT : XM_RIGHT;
        var altHeld = xmAltHeld();
        if (!altHeld) sendGuestKeyEvent(true, XM_ALT_L);
        sendGuestKeyEvent(true, arrow);
        sendGuestKeyEvent(false, arrow);
        if (!altHeld) sendGuestKeyEvent(false, XM_ALT_L);
    }
    // Capture phase on the display's container: runs before Guacamole.Mouse's own
    // listeners on the display element. Idempotent per container.
    function installExtraMouse(box) {
        if (!box || xmInstalledOn.indexOf(box) >= 0) return;
        xmInstalledOn.push(box);
        box.addEventListener("wheel", xmHandleWheel, { capture: true, passive: false });
        ["mousedown", "mouseup", "auxclick"].forEach(function (t) { box.addEventListener(t, xmHandleButton, true); });
    }
    // TESTHOOK:XMOUSE:END

    // Translate a Guacamole.Mouse.State from rendered pixels to guest pixels using
    // the live scale, preserving buttons and scroll. See curScale above.
    function guestMouseState(st) {
        var s = curScale || 1;
        return new Guacamole.Mouse.State(
            Math.round(st.x / s), Math.round(st.y / s),
            st.left, st.middle, st.right, st.up, st.down);
    }

    // The native framebuffer resolution grd mirrors (mirror-primary = the primary
    // monitor's current mode). We request THIS as the RDP geometry for the mirror
    // so the whole internal path (grd -> xfreerdp -> Xvfb -> x11vnc -> guacd) runs
    // 1:1 at native resolution with NO server-side scaling, and the browser does
    // all the scaling. Resolves to {w,h}, or null (fall back to the window size)
    // if it cannot be determined -- so a parse miss never blocks a connect.
    function queryNativeGeom() {
        return cockpit.spawn(["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.DisplayConfig",
                              "--object-path", "/org/gnome/Mutter/DisplayConfig",
                              "--method", "org.gnome.Mutter.DisplayConfig.GetCurrentState"], { err: "message" })
            .then(function (out) {
                // Mode ids read '1920x1080@60.000'; the active one is tagged
                // 'is-current': <true>. Take the last mode id before that marker.
                var cur = out.search(/'is-current':\s*<true>/);
                if (cur < 0) return null;
                var re = /'(\d+)x(\d+)@[\d.]+'/g, m, best = null;
                while ((m = re.exec(out)) && m.index < cur) best = m;
                return best ? { w: parseInt(best[1], 10), h: parseInt(best[2], 10) } : null;
            })
            .catch(function () { return null; });
    }

    // Resolution the session should render at, from the toolbar selector.
    //   "Window size" -> the mirror uses the native-capped policy (start() downscales
    //                    below native); other scenarios use the window size.
    //   a fixed WxH   -> pin the guest framebuffer to exactly that (browser scales it).
    function chosenGeom(key) {
        // grd's mirror-primary ALWAYS streams the primary at its native resolution
        // and ignores a smaller requested size, so the Xvfb must be native or the
        // frame is clipped (right/bottom cut off). The console mirror therefore
        // always requests native (exact) and the browser scales it. The Resolution
        // selector applies to the virtual monitor (grd honours it there) and remote.
        if (key === "console")
            return queryNativeGeom().then(function (g) { return g ? { w: g.w, h: g.h, exact: true } : null; });
        var sel = $("resolution"), m = /^(\d+)x(\d+)$/.exec(sel ? sel.value : "window");
        return cockpit.resolve(m ? { w: parseInt(m[1], 10), h: parseInt(m[2], 10), exact: true } : null);
    }

    function setStatus(msg, kind) { var e = $("status"); e.textContent = msg; e.className = "status" + (kind ? " " + kind : ""); }

    // A transient notice for something the panel did ON ITS OWN (e.g. quietly
    // switching scenario), as distinct from setStatus(), the persistent
    // connection-state line: it fades out by itself and takes no pointer events,
    // so it can neither be missed as "the current state" nor get in the way of
    // a click. A second toast while one is showing restarts the clock.
    var TOAST_MS = 5000, toastTimer = null;
    function showToast(msg, kind) {
        var el = $("toast");
        if (!el) {
            el = document.createElement("div"); el.id = "toast";
            el.setAttribute("role", "status"); el.setAttribute("aria-live", "polite");
            document.body.appendChild(el);
            void el.offsetWidth;   // commit the initial (hidden) style BEFORE .show is ever
                                    // added, so the very first toast of a page load actually
                                    // transitions instead of just appearing at full opacity.
        }
        // A native <dialog> opened with showModal() (the Session… card) makes
        // everything OUTSIDE it inert -- removed from the accessibility tree, not
        // merely dimmed -- so a toast left parented to <body> while that dialog is
        // open would be both visually stuck under the backdrop AND silently
        // unannounced to assistive tech, exactly when this feature most needs to
        // say why the scenario changed. Reparent into whichever dialog is
        // currently open (or back to <body> once none is) so it stays live either
        // way -- position:fixed keeps it viewport-anchored regardless of parent.
        var host = document.querySelector("dialog[open]") || document.body;
        if (el.parentNode !== host) host.appendChild(el);
        el.removeAttribute("aria-hidden");
        el.textContent = msg;
        el.className = (kind ? kind + " " : "") + "show";
        if (toastTimer) clearTimeout(toastTimer);
        toastTimer = setTimeout(function () {
            toastTimer = null;
            el.classList.remove("show");
            // opacity:0 alone leaves the node (and its stale text) in the
            // accessibility tree indefinitely; aria-hidden actually removes it.
            el.setAttribute("aria-hidden", "true");
        }, TOAST_MS);
    }

    // A persistent toast with a button, for the idle-cleanup warning (selkies-ui.js): one per key, stays until close(),
    // text updated in place. Lives in #idle-toasts (a role=status region), so it is announced and never stacks twice.
    function showActionToast(key, text, actionLabel, onAction) {
        var box = $("idle-toasts");
        if (!box) {
            box = document.createElement("div"); box.id = "idle-toasts";
            box.setAttribute("role", "status"); box.setAttribute("aria-live", "polite");
            document.body.appendChild(box);
        }
        var el = document.createElement("div"), msg = document.createElement("span"), b = document.createElement("button");
        el.className = "idle-toast"; el.setAttribute("data-key", key);
        msg.textContent = text;
        el.appendChild(msg);
        if (actionLabel) {
            b.type = "button"; b.className = "sec"; b.textContent = actionLabel;
            b.addEventListener("click", function () { onAction(); });
            el.appendChild(b);
        }
        box.appendChild(el);
        return {
            update: function (t) { if (msg.textContent !== t) msg.textContent = t; },
            close: function () { if (el.parentNode) el.parentNode.removeChild(el); }
        };
    }

    // Unlocking the seat is the ONLY way to resume the session the user left.
    // The greeter starts a new one; Wayland VNC and Isolated are separate
    // desktops; grd refuses console/virtual outright while locked. So when that
    // refusal appears, put the action next to the message instead of describing
    // a command and leaving the operator to go find a terminal.
    function offerUnlock(retryKey) {
        if (!isAdmin) return;                     // the relay refuses it anyway
        var bar = $("status");
        if (bar.querySelector(".unlock-retry")) return;   // one button, not one per failure
        var b = document.createElement("button");
        b.className = "unlock-retry";
        b.style.marginLeft = "0.6rem";
        b.textContent = "Unlock the physical session and retry";
        b.addEventListener("click", function () {
            b.disabled = true;
            setStatus("Unlocking the physical session\u2026");
            controlRequest({ op: "unlock" }).then(function (r) {
                if (r && r.ok) {
                    setStatus("Unlocked. Reconnecting\u2026");
                    window.setTimeout(function () { connect(retryKey); }, 500);
                } else {
                    var why = (r && (r.detail || r.error)) || "the server refused";
                    setStatus("Could not unlock: " + why, "err");
                }
            }, function (e) {
                setStatus("Could not unlock: " + e, "err");
            });
        });
        bar.appendChild(b);
    }
    var enc = GuacProto.enc, drain = GuacProto.drain;

    // ---- a Guacamole.Tunnel over a Cockpit unix stream channel --------------
    function CockpitRelayTunnel(params) {
        Guacamole.Tunnel.call(this);
        var self = this, channel = null, buffer = "", ready = false, keepalive = null;
        var decoder = new TextDecoder("utf-8");

        function raw(str) { if (channel) { try { channel.send(str); } catch (e) { /* closed */ } } }

        function handle(elements) {
            var op = elements[0];
            if (!ready) {
                if (op === "args") {
                    var names = elements.slice(1);
                    raw(enc("size", params.width, params.height, params.dpi));
                    raw(enc("audio")); raw(enc("video")); raw(enc("image"));
                    var vals = names.map(function (n) {
                        if (/^VERSION_/.test(n)) return n;
                        return params.values[n] !== undefined ? params.values[n] : "";
                    });
                    // Append the scenario marker (relay strips + gates on it) and,
                    // for non-managed scenarios, the RDP gate credential as rdpcred
                    // (relay strips it and hands it to the FreeRDP3 bridge, never guacd).
                    var extra = ["scenario=" + params.scenario];
                    if (params.rdpcred) extra.push("rdpcred=" + params.rdpcred);
                    if (params.remotehost) extra.push("remotehost=" + params.remotehost);
                    if (params.sessiontoken) extra.push("sessiontoken=" + params.sessiontoken);
                    raw(enc.apply(null, ["connect"].concat(vals).concat(extra)));
                    return;
                }
                if (op === "ready") {
                    ready = true; self.setUUID(elements[1]);
                    self.setState(Guacamole.Tunnel.State.OPEN);
                    keepalive = setInterval(function () { raw(enc("nop")); }, KEEPALIVE_MS);
                    return;
                }
            }
            if (op === "error") {
                if (self.onerror) self.onerror({ message: elements.slice(1).join(" "), code: 0 });
                self.setState(Guacamole.Tunnel.State.CLOSED);
                return;
            }
            if (self.oninstruction) self.oninstruction(op, elements.slice(1));
        }

        this.connect = function () {
            buffer = ""; ready = false;
            self.setState(Guacamole.Tunnel.State.CONNECTING);
            channel = cockpit.channel({ payload: "stream", unix: SOCK });  // text mode (NOT binary:"raw")
            channel.addEventListener("message", function (ev, payload) {
                buffer += (typeof payload === "string") ? payload : decoder.decode(payload);
                try { buffer = drain(buffer, handle); }
                catch (e) { if (self.onerror) self.onerror({ message: "protocol error: " + e, code: 0 }); }
            });
            channel.addEventListener("close", function (ev, options) {
                if (keepalive) { clearInterval(keepalive); keepalive = null; }
                if (options && options.problem && self.onerror)
                    self.onerror({ message: "relay channel closed (" + options.problem + ")", code: 0 });
                self.setState(Guacamole.Tunnel.State.CLOSED);
            });
            raw(enc("select", "vnc"));  // guacd VNC plugin -> the relay's FreeRDP3 bridge
        };
        this.sendMessage = function () { if (ready) raw(enc.apply(null, Array.prototype.slice.call(arguments))); };
        this.disconnect = function () {
            if (keepalive) { clearInterval(keepalive); keepalive = null; }
            try { if (channel) channel.close(); } catch (e) { /* gone */ }
            channel = null; self.setState(Guacamole.Tunnel.State.CLOSED);
        };
    }
    CockpitRelayTunnel.prototype = new Guacamole.Tunnel();

    // ---- credential fetch (server-side; never rendered) ---------------------
    function fetchGateKey(port) {
        if (port === "3389") {
            // 3389 lives in this user's own keyring; plain grdctl does NOT pkexec.
            return cockpit.spawn(["grdctl", "status", "--show-credentials"], { err: "message" })
                .then(function (out) {
                    var u = /^\s*Username:\s*(.+)$/m.exec(out), p = /^\s*Password:\s*(.+)$/m.exec(out);
                    if (!u || !p || u[1].trim() === "(null)" || p[1].trim() === "(null)")
                        throw new Error("no gate credential set for port 3389");
                    return { username: u[1].trim(), password: p[1].trim() };
                });
        }
        // 3390 gate key is root-owned; read the file via the privileged bridge
        // (deliberately NOT `grdctl --system`, which re-execs through pkexec).
        return cockpit.file("/var/lib/gnome-remote-desktop/.local/share/gnome-remote-desktop/credentials.ini",
                            { superuser: "require" }).read()
            .then(function (text) {
                var u = /'username':\s*<'([^']*)'>/.exec(text || ""), p = /'password':\s*<'([^']*)'>/.exec(text || "");
                if (!u || !p) throw new Error("could not read the stored gate credential");
                return { username: u[1], password: p[1] };
            });
    }

    // ---- connect flow -------------------------------------------------------
    var client = null, tunnel = null, keyboard = null, isAdmin = false;

    // Lock-key (NumLock/CapsLock/ScrollLock) sync state. remoteLocks models the
    // lock state the SESSION currently has (baseline all-off, a fresh bridge);
    // browserLocks is the last-seen browser state (null until first observed);
    // lockSyncHandler is the capture-phase keydown listener. See the keyboard
    // block for how they interact with the on-screen Num Lock toggle.
    var remoteLocks = null, browserLocks = null, lockSyncHandler = null;
    var LOCK_KEYSYM = { NumLock: 0xFF7F, CapsLock: 0xFFE5, ScrollLock: 0xFF14 };

    // Send a lock key (press+release) into the session. It rides the normal key
    // path (guacd -> x11vnc XTEST -> Xvfb -> xfreerdp3 -> grd), toggling the lock
    // at every hop, including grd's own RDP lock sync.
    function sendLockKeysym(name) {
        if (!client || !LOCK_KEYSYM[name]) return;
        client.sendKeyEvent(1, LOCK_KEYSYM[name]);
        client.sendKeyEvent(0, LOCK_KEYSYM[name]);
    }
    // Reflect the session's NumLock state on the on-screen toggle button.
    function updateLockButtons() {
        var b = $("numlock");
        if (!b) return;
        var on = !!(remoteLocks && remoteLocks.NumLock);
        b.classList.toggle("on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
    }
    // Toggle a session lock from the on-screen control, independent of the
    // physical keyboard (for laptops/keyboards without a numpad, or browsers that
    // will not forward NumLock). It moves the SESSION but NOT browserLocks, and
    // the auto-sync only mirrors CHANGES to the browser's locks, so a manual
    // toggle is never reverted by the next keystroke.
    function toggleSessionLock(name) {
        if (!client || !remoteLocks) return;
        sendLockKeysym(name);
        remoteLocks[name] = !remoteLocks[name];
        updateLockButtons();
        try { $("display").focus(); } catch (e) {}   // keep typing landing in the session
    }

    var disposing = false;

    // Graceful: send the Guacamole "disconnect" to the backend (relay -> guacd ->
    // grd) and let it tear the RDP session down, THEN dispose the browser side.
    // immediate=true skips the wait (used when the backend already closed / errored).
    function teardown(immediate) {
        if (disposing) return;
        disposing = true;
        // reset() BEFORE nulling onkeyup/onkeydown, not after: it fires a real
        // onkeyup for every keysym still tracked as pressed (releasing them
        // properly, same as the focus-loss fix below) and -- load-bearing, not
        // just hygiene -- clears the vendored library's own internal key-repeat
        // timers. Without this, disconnecting while a key was mid-autorepeat
        // left that timer running against a keyboard whose onkeyup/onkeydown
        // had just been nulled, throwing "onkeyup is not a function" on every
        // tick, indefinitely (found while verifying the focus-loss fix below,
        // pre-existing, not introduced by it).
        if (keyboard) { keyboard.reset(); keyboard.onkeydown = keyboard.onkeyup = null; keyboard = null; }
        guacReleaseCapture();   // pointer lock + Escape keyboard lock end with the session
        resetShiftAdjust();   // a mid-press disconnect must not leak a stale add/remove into the next session
        var lockBox = $("display");
        if (lockBox && lockSyncHandler) lockBox.removeEventListener("keydown", lockSyncHandler, true);
        if (lockBox && clipReadHandler) lockBox.removeEventListener("focus", clipReadHandler, true);
        // TESTHOOK:KEYBLUR_TEARDOWN:BEGIN -- tests/js/keyboard_blur.test.js
        // extracts this verbatim too, alongside TESTHOOK:KEYBLUR above.
        if (keyboardBlurHandler) {
            if (lockBox) lockBox.removeEventListener("blur", keyboardBlurHandler, true);
            window.removeEventListener("blur", keyboardBlurHandler);
            document.removeEventListener("visibilitychange", keyboardBlurHandler);
        }
        keyboardBlurHandler = null;
        // TESTHOOK:KEYBLUR_TEARDOWN:END
        lockSyncHandler = null; clipReadHandler = null;
        remoteLocks = null; browserLocks = null;
        if ($("numlock")) {
            $("numlock").disabled = true;
            $("numlock").classList.remove("on");
            $("numlock").setAttribute("aria-pressed", "false");
        }

        function dispose() {
            try { if (tunnel) tunnel.disconnect(); } catch (e) { /* ignore */ }
            client = null; tunnel = null; disposing = false; currentUuid = null;
            lastRemoteClip = null;   // I77: never hand the NEXT session the previous one's clipboard
            bumpClipSession(); clipTypeUsed = {}; clipTypeBusy = false; sessionWasOpen = false;
            // Reload the guac web element: tear the old canvas out so a fresh
            // connect starts clean (the display is re-created on next connect).
            var box = $("display"); if (box) box.innerHTML = "";
            setConnButtons("idle");
            if ($("pass")) $("pass").value = "";
        }

        if (immediate || !client) { dispose(); return; }

        // client.disconnect() emits the "disconnect" instruction to the backend.
        try { client.disconnect(); } catch (e) { /* ignore */ }
        // dispose once the tunnel confirms CLOSED, or after a short grace period.
        var done = false;
        function finish() { if (done) return; done = true; dispose(); }
        if (tunnel) tunnel.onstatechange = function (st) {
            if (st === Guacamole.Tunnel.State.CLOSED) finish();
        };
        setTimeout(finish, 800);
    }

    // Register into the relay's session table (SO_PEERCRED-bound). Returns a strong
    // desktop-session token that travels end-to-end (correlation id + gate). For an
    // admin scenario we PROVE administrator mode SERVER-SIDE: read a root-only
    // challenge over a superuser Cockpit channel (only an elevated session can) and
    // echo it back via "elevate" — closing the cosmetic client-check (I4).
    function registerSession(needAdmin) {
        return controlRequest({ op: "register" }).then(function (r) {
            if (!r || !r.ok || !r.token) return { token: null, admin: false };
            if (!needAdmin || !r.challenge_path) return { token: r.token, admin: false };
            return cockpit.file(r.challenge_path, { superuser: "require" }).read()
                .then(function (c) {
                    c = (c || "").trim();
                    if (!c) return { token: r.token, admin: false };
                    return controlRequest({ op: "elevate", token: r.token, challenge: c })
                        .then(function (e) { return { token: r.token, admin: !!(e && e.admin) }; });
                })
                .catch(function () { return { token: r.token, admin: false }; });  // not elevated
        }).catch(function () { return { token: null, admin: false }; });
    }

    // Pre-login there is no desktop for grd to mirror, so the console scenario
    // can only fail until someone signs in on the physical seat -- and the
    // greeter is the one thing that CAN render before that. When nobody is
    // logged in locally at all (zero active graphical seat sessions) there is
    // no session to preserve, so switching to the greeter loses nothing. This
    // is deliberately NOT the LOCKED_SEAT_RE case: a locked seat still holds a
    // session worth resuming, and that path stays a manual choice. Resolves to
    // the key to actually connect. Best-effort and FAIL-OPEN, like the relay's
    // physical_session_locked(): a probe error, non-answer or timeout means
    // "connect to console as asked" -- it never blocks a normal connect.
    var CONSOLE_PROBE_MS = 4000;
    // TESTHOOK:GREETERFOLLOW:BEGIN -- tests/js/greeter_follow.test.js extracts
    // this verbatim. A greeter connection that drops on its own (the handover
    // onto the desktop, or the relay being restarted under it) is followed by
    // one fresh connection to the same sign-in door. That is the reconnect
    // that lands on the desktop the user just signed into. A Disconnect click
    // disarms it, an explained error does not follow, and a second drop before
    // the new connection has been up for a while does not loop.
    function shouldFollowGreeterDrop(scenario, errored, armed, follows) {
        return scenario === "greeter" && !errored && !!armed && follows < 1;
    }
    // TESTHOOK:GREETERFOLLOW:END
    // TESTHOOK:SECDECIDE:BEGIN
    // Redirect a console connect to the greeter only on a POSITIVE "nobody is
    // signed in": a number that is exactly 0. null/undefined/missing (the relay's
    // "could not determine", a failed probe) must keep the console.
    function consoleShouldFallBackToGreeter(r) {
        return !!r && !!r.ok && typeof r.active_graphical_sessions === "number"
            && r.active_graphical_sessions === 0;
    }
    // Administrator proof is requested for every admin-only target and, when the
    // Cockpit session is already elevated, for the two operator-gated ones
    // (remote RDP and remote VNC): the relay requires it for both when
    // EDY_RDP_REMOTE_ADMIN_ONLY=1.
    function connectNeedsAdminProof(t, key, isAdmin) {
        return !!t.admin || ((key === "remote" || key === "vnc") && !!isAdmin);
    }
    // TESTHOOK:SECDECIDE:END
    // TESTHOOK:SOURCEPICK:BEGIN -- tests/js/popout_source.test.js extracts this block (with SECDECIDE).
    // The sources a pop-out can switch between without host/credential fields. remote/vnc stay in
    // the Session... card (they need an address). "isolated-selkies" is Isolated delivered by Selkies.
    var SEAT_SOURCES = [
        { value: "isolated", label: "Isolated session" },
        { value: "isolated-selkies", label: "Isolated session (Selkies stream)", selkies: true },
        { value: "virtual", label: "My desktop \u2014 virtual monitor" },
        { value: "console", label: "Console \u2014 mirrored screen" },
        { value: "greeter", label: "Login screen (GDM greeter)" },
        { value: "wayland-vnc", label: "Wayland desktop (VNC)" }
    ];
    // The pop-out's first source: the URL names one (target=, stream=) or it is the console mirror.
    function seatSourceFromHash(target, stream, selkiesOk) {
        if (target === "isolated") return (stream === "selkies" && selkiesOk) ? "isolated-selkies" : "isolated";
        for (var i = 0; i < SEAT_SOURCES.length; i++)
            if (!SEAT_SOURCES[i].selkies && SEAT_SOURCES[i].value === target) return target;
        return "console";
    }
    function seatSourceParts(value) {
        return value === "isolated-selkies" ? { target: "isolated", stream: "selkies" }
             : value === "isolated" ? { target: "isolated", stream: "guac" }
             : { target: value, stream: null };
    }
    // Who is on the physical screen? From the relay's deskui-status answer: a positive count of 0 =
    // nobody (the same test the console failover uses); a positive count = someone (named when the
    // relay says who); anything else = unknown, no advice.
    function localLoginAdvice(r) {
        if (consoleShouldFallBackToGreeter(r))
            return { signedIn: false, recommend: ["greeter", "isolated"], user: null,
                     text: "Nobody is signed in on this computer\u2019s screen \u2014 the Login screen or Isolated is recommended." };
        if (r && r.ok && typeof r.active_graphical_sessions === "number" && r.active_graphical_sessions > 0) {
            var u = r.active_graphical_users && r.active_graphical_users.length ? String(r.active_graphical_users[0]) : "";
            return { signedIn: true, recommend: ["console"], user: u || null,
                     text: (u || "Someone") + " is signed in on this computer\u2019s screen \u2014 Console (mirror) is recommended" };
        }
        return { signedIn: null, recommend: [], user: null, text: "" };
    }
    // A #target option's label with " (recommended)" when the local-login advice names its value.
    function recommendedLabel(base, value, advice) {
        var rec = advice && advice.recommend && advice.recommend.indexOf(value) >= 0;
        return base + (rec ? " (recommended)" : "");
    }
    // TESTHOOK:SOURCEPICK:END
    // TESTHOOK:SESSIONHINT:BEGIN -- tests/js/popout_chooser.test.js extracts this block (pure helpers only).
    // A brand-new pop-out opens the Session modal and connects only on its Connect click. A window that already
    // chose (its sessionStorage "edy-seat-chosen" is set, so a refresh does not ask again) or that the I88
    // Reconnect button reloaded with go=1 in its hash connects at once, without the modal.
    // An application's pop-out (#...&app=<id>) has no source to choose: it always connects at once, also after a refresh.
    function seatShouldAutoConnect(goParam, chosenRaw, isApp) { return goParam === "1" || !!chosenRaw || !!isApp; }
    function _hashSegsWithoutGo(hash) {
        return String(hash || "").replace(/^#/, "").split("&").filter(function (x) { return x && x !== "go" && x.indexOf("go=") !== 0; });
    }
    function withGoFlag(hash) { return "#" + _hashSegsWithoutGo(hash).concat(["go=1"]).join("&"); }
    function withoutGoFlag(hash) { return "#" + _hashSegsWithoutGo(hash).join("&"); }
    // advice: localLoginAdvice() result (or null); requested: the source the main page had (hash); offered: values in the list.
    // The first recommended source that is offered wins; with no advice the main page's choice stands.
    function seatPreselect(advice, requested, offered) {
        var req = offered.indexOf(requested) >= 0 ? requested : "console";
        var rec = advice && advice.recommend ? advice.recommend : [];
        for (var i = 0; i < rec.length; i++)
            if (offered.indexOf(rec[i]) >= 0) return { value: rec[i], requested: req, differs: rec[i] !== req };
        return { value: req, requested: req, differs: false };
    }
    // The Session modal's hint line: the advice when there is some; otherwise "checking" until the probe has settled
    // (answered, failed or timed out), then a settled message so it never says "Checking" forever.
    var SEAT_HINT_CHECKING = "Checking who is signed in on this computer\u2019s screen\u2026";
    var SEAT_HINT_UNKNOWN = "Couldn\u2019t tell who is signed in on this computer\u2019s screen \u2014 pick the source you want.";
    function sessionSourceHint(advice, settled) {
        if (advice && advice.text) return advice.text;
        return settled ? SEAT_HINT_UNKNOWN : SEAT_HINT_CHECKING;
    }
    // What the hash/localStorage snapshot says for one control. An application's pop-out always names target=isolated and
    // stream=selkies (a refresh reconnects to the application, never to the desktop path); until the Selkies probe has answered,
    // the value the page was LOADED with is kept (the form cannot offer Selkies before then and would snap to Guacamole).
    function hashControlValue(key, live, hold, isApp) {
        if (isApp && key === "target") return "isolated";
        if (isApp && key === "stream") return "selkies";
        if (hold && Object.prototype.hasOwnProperty.call(hold, key) && hold[key] !== null && hold[key] !== undefined) return hold[key];
        return live;
    }
    // TESTHOOK:SESSIONHINT:END
    var greeterFollowArmed = false;
    var greeterFollows = 0;
    var greeterStableTimer = null;
    function resolveConsoleFallback(key) {
        if (key !== "console") return cockpit.resolve(key);
        setStatus("Checking who is signed in on the physical console…");
        var timeout = new Promise(function (resolve) { setTimeout(function () { resolve(null); }, CONSOLE_PROBE_MS); });
        return Promise.race([controlRequest({ op: "deskui-status" }), timeout])
            .then(function (r) {
                if (!consoleShouldFallBackToGreeter(r)) return key;
                $("target").value = "greeter";
                refreshUi();
                showToast("No one is signed in on the physical console — opening the sign-in screen instead.");
                return "greeter";
            })
            .catch(function () { return key; });
    }

    // ---- pop-out "disconnected" modal (I88) ------------------------------------
    // When a session that WAS up ends unexpectedly in a pop-out window (relay
    // channel closed, tunnel/guacd/RDP error, or a bare unexpected disconnect), a
    // full-viewport, undismissable alertdialog says so and offers Reconnect. It
    // stays until the page is reloaded: Reconnect immediately calls
    // location.reload() (the hash keeps the auto-connect parameters and, in a seat pop-out, gains go=1 so the
    // reload skips the Session modal; it holds no secrets). If the page somehow reconnects on its own the modal is hidden.
    // Never shown for a deliberate Disconnect/window close (teardown() is then
    // already running: `disposing`) nor for a failure before the first success.
    // TESTHOOK:DCMODAL:BEGIN -- tests/js/popout_reconnect_modal.test.js extracts this block
    var dcEl = null, dcReasonEl = null, dcBtn = null;
    var dcShown = false, dcReconnecting = false;
    function dcIsPopout() { return !!(MONITOR_MODE || SEAT_MODE); }
    function dcKeyBlock(ev) {
        if (!dcShown) return;
        var k = ev.key;
        if (k === "Tab") {   // focus trap: the only focusable thing is the button
            ev.preventDefault(); ev.stopPropagation();
            if (dcBtn && !dcBtn.disabled) dcBtn.focus();
            return;
        }
        // Enter/Space activate the focused Reconnect button; everything else
        // (incl. Escape) is swallowed so nothing reaches the remote session.
        if (ev.target === dcBtn && (k === "Enter" || k === " ") && !dcBtn.disabled) return;
        ev.preventDefault(); ev.stopPropagation();
        if (ev.stopImmediatePropagation) ev.stopImmediatePropagation();
    }
    function dcBuild() {
        dcEl = document.createElement("div");
        dcEl.id = "dcmodal";
        dcEl.setAttribute("role", "alertdialog");
        dcEl.setAttribute("aria-modal", "true");
        dcEl.setAttribute("aria-labelledby", "dcmodal-title");
        dcEl.setAttribute("aria-describedby", "dcmodal-reason");
        var card = document.createElement("div"); card.className = "dc-card";
        var h = document.createElement("h2"); h.id = "dcmodal-title";
        h.textContent = "Disconnected from the remote session";
        dcReasonEl = document.createElement("p"); dcReasonEl.id = "dcmodal-reason";
        dcBtn = document.createElement("button"); dcBtn.id = "dcmodal-reconnect";
        dcBtn.type = "button"; dcBtn.textContent = "Reconnect";
        dcBtn.addEventListener("click", dcReconnect);
        card.appendChild(h); card.appendChild(dcReasonEl); card.appendChild(dcBtn);
        dcEl.appendChild(card);
        // The backdrop is part of the overlay: clicks anywhere do nothing.
        ["mousedown", "mouseup", "click", "dblclick", "contextmenu", "wheel", "auxclick"].forEach(function (t) {
            dcEl.addEventListener(t, function (ev) {
                if (ev.target === dcBtn) return;
                ev.preventDefault(); ev.stopPropagation();
            }, true);
        });
        dcEl.addEventListener("focusin", function (ev) {
            if (dcShown && ev.target !== dcBtn && dcBtn && !dcBtn.disabled) dcBtn.focus();
        });
    }
    function dcShow(reason) {
        if (dcShown) return;
        if (!dcEl) dcBuild();
        dcReasonEl.textContent = reason || "The connection to the remote session was lost.";
        dcBtn.disabled = false; dcBtn.textContent = "Reconnect";
        document.body.appendChild(dcEl);
        dcShown = true;
        document.addEventListener("keydown", dcKeyBlock, true);
        document.addEventListener("keyup", dcKeyBlock, true);
        document.addEventListener("keypress", dcKeyBlock, true);
        try { if (keyboard) keyboard.reset(); } catch (e) { /* ignore */ }
        dcBtn.focus();
    }
    function dcHide() {
        dcReconnecting = false;
        if (!dcShown) return;
        dcShown = false;
        document.removeEventListener("keydown", dcKeyBlock, true);
        document.removeEventListener("keyup", dcKeyBlock, true);
        document.removeEventListener("keypress", dcKeyBlock, true);
        if (dcEl && dcEl.parentNode) dcEl.parentNode.removeChild(dcEl);
    }
    // Called on every unexpected end of a session. Returns true if it took the
    // event (modal shown, or a reload is already under way).
    function dcOnDrop(wasUp, reason) {
        if (!dcIsPopout()) return false;
        if (dcReconnecting) return true;                   // reload already requested; the page is going away
        if (!wasUp) return false;                          // initial-connect failure: today's behaviour
        dcShow(reason);
        return true;
    }
    function dcOnConnected() { if (dcShown) dcHide(); }   // page reconnected on its own
    function dcReconnect() {
        if (!dcShown || dcReconnecting) return;            // double-click / concurrent guard
        dcReconnecting = true;
        dcBtn.disabled = true; dcBtn.textContent = "Reconnecting…";
        // fresh page, same hash parameters; a seat pop-out also gets go=1 so it reconnects without the Session modal
        if (SEAT_MODE) { try { history.replaceState(history.state, "", withGoFlag(location.hash)); } catch (e) { /* ignore */ } }
        location.reload();
    }
    // TESTHOOK:DCMODAL:END

    // ONE place for Connect (#go) / Disconnect (#stop). Rule: never both disabled. Idle = Connect enabled,
    // Disconnect disabled; busy (connecting, connected, reconnecting) = Connect disabled, Disconnect enabled
    // (it cancels whatever is in progress).
    function setConnButtons(state) {
        var busy = state === "busy";
        $("go").disabled = busy; $("stop").disabled = !busy;
        if (seatSyncUi) seatSyncUi();   // pop-out: a changed source can be connected while another is live
    }
    // The pop-out of an application never uses the Guacamole or Isolated-headless paths: Selkies or the reason it is unusable.
    function connectAppPopout() {
        setConnButtons("busy");
        if (!window.GuacSelkiesUI || !window.GuacSelkiesUI.connectPopoutApp) {
            setStatus("Selkies streaming is not available on this host.", "err"); setConnButtons("idle"); return;
        }
        setStatus("Checking Selkies\u2026");
        window.GuacSelkiesUI.connectPopoutApp();
    }
    function connect(forceKey) {
        if (POPOUT_APP) { connectAppPopout(); return; }
        setConnButtons("busy");
        resolveConsoleFallback(forceKey || $("target").value).then(connectAs);
    }

    function connectAs(key) {
        // Optional streaming engine (selkies-ui.js): the Isolated desktop, delivered by Selkies instead
        // of Guacamole, when Selkies is installed and chosen. Everything else is unchanged.
        if (window.GuacSelkiesUI && window.GuacSelkiesUI.wants(key)) { window.GuacSelkiesUI.connect(); return; }
        var t = TARGETS[key];
        // Remote is admin-gated only if the server sets EDY_RDP_REMOTE_ADMIN_ONLY;
        // prove admin when the Cockpit session is already elevated (no polkit prompt
        // for non-admins), otherwise register a plain token and let the relay decide.
        var needAdmin = connectNeedsAdminProof(t, key, isAdmin);
        setStatus(needAdmin ? "Proving administrator mode…" : "Registering session…");
        registerSession(needAdmin).then(function (reg) {
            if (t.admin && !reg.admin) {
                setStatus((key === "console" ? "Console" : "This session")
                    + " needs administrative access — turn on Administrative access "
                    + "in Cockpit's header, then retry.", "err");
                setConnButtons("idle");
                return;
            }
            var creds;
            if (t.managed) {
                // Isolated: the relay injects THIS user's own headless-session target
                // and an ephemeral credential from the SO_PEERCRED identity. The
                // browser supplies nothing and never sees a credential.
                setStatus("Starting your isolated session… (the first connect can take ~20s)");
                creds = cockpit.resolve({ username: "", password: "" });
            } else if (key === "vnc") {
                var vh = $("host").value.trim();
                var vp = ($("port").value || "").toString().trim();
                var vpw = $("pass").value;
                if (!/^\d{1,3}(\.\d{1,3}){3}$/.test(vh)) { setStatus("Enter the VNC host as an IPv4 address (e.g. 192.0.2.20).", "err"); setConnButtons("idle"); return; }
                if (vp && !/^\d{1,5}$/.test(vp)) { setStatus("Port must be a number between 1 and 65535.", "err"); setConnButtons("idle"); return; }
                // A password is optional: a VNC server may have auth disabled.
                creds = cockpit.resolve({ username: "", password: vpw });
            } else if (key === "remote") {
                // Remote host RDP: user supplies target + their own credential for that
                // host. Client-side validation is a hint; the relay authoritatively
                // validates the IPv4:port and enforces the remote allow-list.
                var rh = $("host").value.trim();
                var rp = ($("port").value || "").toString().trim();
                var ru = $("user").value.trim(), rpw = $("pass").value;
                if (!/^\d{1,3}(\.\d{1,3}){3}$/.test(rh)) { setStatus("Enter the remote host as an IPv4 address (e.g. 192.0.2.20).", "err"); setConnButtons("idle"); return; }
                if (rp && !/^\d{1,5}$/.test(rp)) { setStatus("Port must be a number between 1 and 65535.", "err"); setConnButtons("idle"); return; }
                if (!ru || !rpw) { setStatus("Enter the RDP username and password for the remote host.", "err"); setConnButtons("idle"); return; }
                creds = cockpit.resolve({ username: ru, password: rpw });
            } else if ($("authmode").value === "manual") {
                var u = $("user").value.trim(), pw = $("pass").value;
                if (!u || !pw) { setStatus("Enter the RDP username and password, or switch to automatic sign-in.", "err"); setConnButtons("idle"); return; }
                creds = cockpit.resolve({ username: u, password: pw });
            } else {
                setStatus("Fetching the session key from the server…");
                creds = fetchGateKey(t.port);
            }
            ensureMode(key).then(function () { return creds; })
                .then(function (cred) {
                    // Geometry from the Resolution selector (Window size vs a pinned
                    // resolution); the mirror's "Window size" is native-capped.
                    return chosenGeom(key)
                        .then(function (geom) { start(key, cred, reg.token, geom); });
                })
                .catch(function (e) {
                    var msg = (e && e.message) || String(e);
                    if (/not-authorized|access-denied|superuser|not permitted|permission denied/i.test(msg))
                        msg = "this key is held by the server and reading it needs administrative access. " +
                              "Turn on Administrative access, or sign in as a specific user.";
                    setStatus("Could not start: " + msg, "err"); setConnButtons("idle");
                });
        });
    }

    function ensureMode(key) {
        var want = TARGETS[key].mode;
        if (!want) return cockpit.resolve();
        return cockpit.spawn(["gsettings", "get", "org.gnome.desktop.remote-desktop.rdp", "screen-share-mode"],
                             { err: "message" })
            .then(function (out) {
                if (out.trim().replace(/^'|'$/g, "") === want) return null;
                setStatus("Switching port 3389 to '" + want + "'…");
                return cockpit.spawn(["gsettings", "set", "org.gnome.desktop.remote-desktop.rdp",
                                      "screen-share-mode", want], { err: "message" });
            });
    }

    function start(key, cred, sessiontoken, geomOverride) {
        activeKey = key;
        applyClipboardDefault(key);
        // Arm only for the sign-in door. Sound/resolution reconnects and the
        // Disconnect button clear this before they tear the tunnel down, so
        // those do not also schedule a follow.
        greeterFollowArmed = (key === "greeter");
        var t = TARGETS[key], box = $("display");
        var winW = Math.max(box.clientWidth, 640), winH = Math.max(box.clientHeight, 480);
        // Geometry sent to the backend; the browser always scales the result to the
        // window (display.onresize -> applyScale). geomOverride:
        //   .exact -> a PINNED resolution from the selector: send it verbatim, and
        //             let the browser up/downscale it to the window.
        //   else   -> a native cap (the mirror's "Window size"): send min(window,
        //             native), so the server downscales BELOW native to cut network
        //             traffic (aspect preserved) and never sends more than native.
        // No override -> size to the window.
        var w, h;
        if (geomOverride && geomOverride.w && geomOverride.h) {
            if (geomOverride.exact) {
                w = geomOverride.w; h = geomOverride.h;
            } else {
                var s = Math.min(1, winW / geomOverride.w, winH / geomOverride.h);
                w = Math.max(1, Math.round(geomOverride.w * s));
                h = Math.max(1, Math.round(geomOverride.h * s));
            }
        } else {
            w = winW; h = winH;
        }
        // The relay injects the VNC target (the per-connection FreeRDP3 bridge); the
        // browser sends no target values. For non-managed scenarios the fetched/entered
        // RDP gate credential travels as rdpcred (0x1f separates user/pass), which the
        // relay strips for the bridge — guacd only ever sees a loopback VNC target.
        var rdpcred = t.managed ? null
            : ((cred.username || "") + "" + (cred.password || ""));
        var remotehost = (key === "remote" || key === "vnc")
            ? ($("host").value.trim() + ":" +
               (($("port").value || "").toString().trim() || (key === "vnc" ? "5900" : "3389")))
            : null;
        tunnel = new CockpitRelayTunnel({
            width: w, height: h, dpi: 96, scenario: key,
            rdpcred: rdpcred,
            remotehost: remotehost,               // "ip:port" for the remote scenario (relay-validated)
            sessiontoken: sessiontoken || null,   // end-to-end correlation + gate token
            // guacd's own VNC parameters. The tunnel fills the connect args from
            // this map by name, so a toggle here reaches guacd directly and the
            // relay needs no say in it -- it only rewrites hostname/port/password.
            values: guacdValues(key)
        });
        client = new Guacamole.Client(tunnel);
        lastRemoteClip = null; bumpClipSession(); clipTypeUsed = {}; clipTypeBusy = false; sessionWasOpen = false; lastClipActivity = 0;
        var display = client.getDisplay();
        box.innerHTML = ""; box.appendChild(display.getElement());
        // Re-fit whenever the guest framebuffer size becomes known or changes. With
        // a native-resolution session this is what scales it into the window.
        display.onresize = function () { applyScale(); };

        // Clipboard passthrough (remote -> browser), gated live by the Clipboard
        // toggle. Best-effort: the browser Clipboard API can be restricted inside a
        // Cockpit iframe, so every access is guarded -- a denial degrades to "no
        // sync", never an error, and the OS clipboard is only written while ON.
        syncPassthroughFlags();
        client.onclipboard = function (stream, mimetype) {
            trace("clipboard", "remote->browser: stream opened, mimetype=" + mimetype);
            if (!/^text\//.test(mimetype || "text/plain")) {
                trace("clipboard", "remote->browser: non-text mimetype, discarding");
                discardTextStream(stream); return;
            }
            var reader = new Guacamole.StringReader(stream), text = "";
            reader.ontext = function (t) { text += t; };
            reader.onend = function () {
                lastClipActivity = Date.now();
                lastRemoteClip = text;   // always captured, so "Receive clipboard" can hand it over
                trace("clipboard", "remote->browser: captured " + text.length + " chars (clipboardOn=" + clipboardOn + " focused=" + document.hasFocus() + ")");
                // Auto-sync to the OS clipboard only while the toggle is on AND this
                // document is focused -- writeText() REJECTS (async) when the window is
                // not focused, so guard on hasFocus() and swallow the promise rejection
                // (a try/catch does not catch an async reject). When unfocused the text
                // still sits in lastRemoteClip for the "Receive clip" button.
                if (!clipboardOn || !document.hasFocus()) {
                    trace("clipboard", "remote->browser: not auto-writing to OS clipboard (toggle off or unfocused)");
                    return;
                }
                try {
                    if (navigator.clipboard && navigator.clipboard.writeText) {
                        navigator.clipboard.writeText(text).then(function () {
                            trace("clipboard", "remote->browser: auto-wrote " + text.length + " chars to the OS clipboard");
                        }, function (e) { trace("clipboard", "remote->browser: OS clipboard write blocked: " + e); });
                    } else {
                        trace("clipboard", "remote->browser: no navigator.clipboard.writeText in this context");
                    }
                } catch (e) { trace("clipboard", "remote->browser: threw " + e); }
            };
        };
        // Sound is negotiated (enable-audio); start it gated to the toggle's state.
        applySoundGate();

        var errored = false;
        var myClient = client;
        function explain(prefix, e) {
            errored = true;
            var lockedSeat = false;
            var msg = (e && e.message) || "unknown error";
            if (/auth|credential|logon/i.test(msg))
                msg += "  — this is the RDP gate key for port " + t.port + ", not your own login.";
            if (/not permitted|admin/i.test(msg) && key === "console")
                msg += "  Console (mirror) requires administrative access.";
            // Locked seat: retry on the greeter door instead of dead-ending. Only
            // console/virtual can hit this, and only once per user-initiated
            // connect. NOTE the relay applies its locked-screen label to ANY bridge
            // failure while the seat is locked, so a mistyped credential arrives
            // wearing this message too; the greeter attempt then reports the real
            // problem itself rather than silently retrying forever.
            if (LOCKED_SEAT_RE.test(msg) && (key === "console" || key === "virtual")) {
                lockedSeat = true;   // the button is added AFTER setStatus below,
                                     // which replaces the status text and would
                                     // otherwise remove it again immediately.
                // Deliberately NOT an automatic fallback to the greeter. The
                // greeter starts a NEW session; it cannot attach to the locked
                // one, so it does not get you back to the desktop you left --
                // you would be resetting your login rather than resuming it.
                // Say what actually works and let the operator choose.
                msg += "  The Login screen option opens a NEW session rather than "
                     + "unlocking this one. Unlock below to resume the session you "
                     + "left, or use Wayland VNC or Isolated session for a separate "
                     + "desktop the lock does not affect.";
            }
            msg += upstream515Hint(e && e.code, (Date.now() - lastClipActivity) < 60000, sessionWasOpen);
            setStatus(prefix + ": " + msg, "err");
            // Offer the one action that actually resumes THIS session.
            if (lockedSeat) offerUnlock(key);
            var wasUp = sessionWasOpen, mine = (client === myClient) && !disposing;
            teardown(true);
            if (mine) dcOnDrop(wasUp, prefix + ": " + msg);   // I88: pop-out modal (relay/RDP/guacd error after the session was up)
        }
        tunnel.onerror = function (e) { explain("Relay error", e); };
        client.onerror = function (e) { explain("RDP error", e); };
        tunnel.onstatechange = function (s) {
            if (s === Guacamole.Tunnel.State.OPEN) setStatus("Relay accepted the connection, negotiating RDP…");
        };
        client.onstatechange = function (s) {
            if (s === 3) { currentUuid = (tunnel && tunnel.uuid ? String(tunnel.uuid) : "").replace(/^\$/, ""); }
            if (s === 3) applyScale();
            if (s === 3) sessionWasOpen = true;
            if (s === 3 && client === myClient) dcOnConnected();
            if (s === 3) {
                if (key === "greeter") {
                    greeterFollowArmed = true;
                    if (greeterStableTimer) clearTimeout(greeterStableTimer);
                    // A connection that stays up is a real desktop session. A later
                    // drop may follow once more; a drop during the handover may not
                    // chain into a reconnect loop.
                    greeterStableTimer = setTimeout(function () { greeterFollows = 0; }, 15000);
                }
                setStatus(
                key === "isolated" ? "Connected to your isolated desktop."
                : key === "console" ? "Connected to the physical console."
                : key === "greeter" ? "Connected to the sign-in screen."
                : key === "vnc"     ? ("Connected to VNC at " + $("host").value.trim() + ".")
            : key === "remote"  ? ("Connected to " + $("host").value.trim() + ".")
                : "Connected to your virtual monitor.", "ok");
            }
            else if (s === 5) {
                var follow = shouldFollowGreeterDrop(key, errored, greeterFollowArmed, greeterFollows);
                if (follow) {
                    greeterFollows++;
                    greeterFollowArmed = false;
                    setStatus("Sign-in connection dropped. Reconnecting to the desktop…");
                    showToast("Reconnecting to the desktop you just signed into.");
                    teardown(true);
                    window.setTimeout(function () { connect("greeter"); }, 400);
                } else {
                    var dcDrop = !errored && !disposing && client === myClient;   // not a deliberate teardown
                    var dcWasUp = sessionWasOpen;
                    if (!errored) setStatus("Disconnected.");
                    teardown(true);
                    if (dcDrop) dcOnDrop(dcWasUp, "The remote session ended unexpectedly.");   // I88
                }
            }
        };

        setStatus("Opening a channel to the relay…");
        client.connect();

        var mouse = new Guacamole.Mouse(display.getElement());
        // Divide the mouse position by the live display scale (guestMouseState) so
        // clicks land on the right guest pixel at any zoom and after any resize.
        if (typeof mouse.onEach === "function")
            mouse.onEach(["mousedown", "mouseup", "mousemove"], function (e) { var st = plFix(e.state); xmNoteState(st); if (client) client.sendMouseState(guestMouseState(st)); });
        else
            mouse.onmousedown = mouse.onmouseup = mouse.onmousemove = function (st) { st = plFix(st); xmNoteState(st); if (client) client.sendMouseState(guestMouseState(st)); };
        installExtraMouse(box);   // I87: thumb wheel + back/forward (capture phase, before Guacamole.Mouse)
        // Keyboard capture needs FOCUS. This plugin runs inside a Cockpit iframe,
        // and Guacamole.Keyboard only sees keydown/keyup while its target element
        // holds focus. It previously listened on `document` with nothing ever
        // focusing the iframe, so keystrokes went to the Cockpit page and never
        // into the RDP tunnel -- the relay saw mouse events but ZERO `key` events,
        // so no password field (lock screen, sudo/polkit, greeter, remote host)
        // ever received input. Bind the keyboard to the FOCUSABLE display element
        // and (re)focus it on connect and on any pointer press so typing lands in
        // the session. Binding to the display rather than `document` also keeps
        // keystrokes out of the remote while the user edits the plugin's own form
        // fields (host/port/credentials).
        box.tabIndex = 0;
        box.style.outline = "none";
        var refocusDisplay = function () { try { box.focus(); } catch (e) {} };
        display.getElement().addEventListener("mousedown", refocusDisplay, true);
        display.getElement().addEventListener("touchstart", refocusDisplay, true);
        refocusDisplay();
        // Clipboard passthrough (browser -> remote), gated live by the Clipboard
        // toggle: when the display takes focus and the toggle is on, push the local
        // clipboard into the session. Best-effort (readText may be blocked in the
        // iframe); failure is silent so it never disrupts the connection.
        if (clipReadHandler) box.removeEventListener("focus", clipReadHandler, true);
        clipReadHandler = function () {
            // Only push the local clipboard once the session is fully OPEN
            // (currentUuid is set on tunnel OPEN). Writing to the RDP clipboard
            // channel during connect/teardown raised cliprdr VirtualChannelWrite
            // errors and could disturb the connection.
            if (!client || !clipboardOn || !currentUuid) {
                trace("clipboard", "browser->remote: focus event ignored (client=" + !!client
                    + " clipboardOn=" + clipboardOn + " currentUuid=" + !!currentUuid + ")");
                return;
            }
            try {
                if (navigator.clipboard && navigator.clipboard.readText) {
                    navigator.clipboard.readText().then(function (text) {
                        if (!client || !clipboardOn || !text) {
                            trace("clipboard", "browser->remote: readText resolved but nothing to send (empty or state changed)");
                            return;
                        }
                        try {
                            var w = new Guacamole.StringWriter(client.createClipboardStream("text/plain"));
                            w.sendText(text); w.sendEnd();
                            lastClipActivity = Date.now();
                            trace("clipboard", "browser->remote: pushed " + text.length + " chars on focus");
                        } catch (e) { trace("clipboard", "browser->remote: stream unavailable: " + e); }
                    }).catch(function (e) { trace("clipboard", "browser->remote: readText() blocked: " + e); });
                }
            } catch (e) { /* no Clipboard API */ }
        };
        box.addEventListener("focus", clipReadHandler, true);
        keyboard = new Guacamole.Keyboard(box);
        keyboard.onkeydown = function (k) { sendGuestKeyEvent(true, k); };
        keyboard.onkeyup = function (k) { sendGuestKeyEvent(false, k); };
        // A keydown with no matching keyup is a real, live-reported bug (a held
        // modifier -- classically Alt, via Alt+Tab -- "sticks" on the GUEST for
        // as long as the session is unfocused: any mouse click/drag/scroll
        // during that window arrives there as an Alt-combo, not just whatever
        // the operator types on returning). The browser only delivers keyup to
        // whatever element currently holds DOM focus, and losing focus never
        // synthesizes one -- so the moment this element (or the whole browser
        // window) loses focus while a key is physically down, neither
        // Guacamole.Keyboard's own bookkeeping nor this file's own shiftAdjust
        // tracking ever hears about the release. Guacamole.Keyboard DOES
        // self-correct stale modifier state by comparing its tracked state
        // against the browser's live event.altKey/etc flags, but only
        // reactively, on the NEXT keyboard event it sees (correctly releasing
        // the stale modifier BEFORE that new key, verified against the real
        // vendored library -- this is not a same-keystroke misread) -- so
        // nothing corrects the guest for the whole time the operator is away.
        // keyboard.reset() (a real Guacamole.Keyboard API) walks every keysym
        // it still believes is pressed and fires a genuine onkeyup for each --
        // routing through sendGuestKeyEvent exactly like a real keyup, so the
        // GUEST is actually told to release them the moment focus is lost,
        // rather than waiting on that reactive correction. Cheap even when
        // nothing is pressed (the overwhelmingly common case, since most
        // blur/visibilitychange events happen mid-typing, not mid-keypress) --
        // measured at roughly 1 microsecond per no-op call against the real
        // library. resetShiftAdjust() is defence in depth on top of that:
        // reset() already clears any shiftAdjust entry for a keysym still in
        // keyboard.pressed (via that same onkeyup path), but this also covers
        // a keysym whose entry exists only in shiftAdjust with no matching
        // keyboard.pressed entry (see teardown()'s own identical pairing, and
        // the "client going null mid-press" test in
        // tests/js/keyboard_remap.test.js for why that gap matters). Known,
        // accepted trade-off (see tests/js/keyboard_blur.test.js's own header
        // for the reasoning): a modifier held THROUGH a focus round-trip
        // without ever being physically released gets spuriously released
        // here too, since the browser never re-fires a keydown for a key that
        // was never actually released -- the next physical press of that same
        // key restores it, and releasing a still-held key is far safer than
        // the original bug (indefinitely stuck down). Bound to THIS element's
        // own blur (focus moved to another in-page element, e.g. clicking a
        // different tab) AND window blur (real X11/browser testing found BOTH
        // often fire together for Alt+Tab in practice, not just window's, so
        // this is deliberately not relying on any one browser's exact
        // behavior) AND visibilitychange (the tab was backgrounded/minimized,
        // which does not always fire either blur) -- reset() firing more than
        // once for the same focus-loss event is harmless (idempotent; a no-op
        // once nothing is left pressed).
        // TESTHOOK:KEYBLUR:BEGIN -- tests/js/keyboard_blur.test.js extracts this
        // block verbatim and runs it standalone via vm, so that test exercises
        // the actual shipped wiring, not a reimplementation.
        if (keyboardBlurHandler) {
            box.removeEventListener("blur", keyboardBlurHandler, true);
            window.removeEventListener("blur", keyboardBlurHandler);
            document.removeEventListener("visibilitychange", keyboardBlurHandler);
        }
        keyboardBlurHandler = function () {
            if (!keyboard) return;
            trace("keyboard", "focus lost -- releasing any keys still held (keyboard.reset())");
            keyboard.reset();
            resetShiftAdjust();
        };
        box.addEventListener("blur", keyboardBlurHandler, true);
        window.addEventListener("blur", keyboardBlurHandler);
        document.addEventListener("visibilitychange", keyboardBlurHandler);
        // TESTHOOK:KEYBLUR:END

        // NumLock/CapsLock/ScrollLock sync + on-screen toggle. Guacamole.Keyboard
        // forwards a lock KEY when it is pressed live, but never knew the browser's
        // CURRENT lock state -- so a session opened while the browser already holds
        // NumLock started inverted, and x11vnc then faked the missing modifier when
        // it XTEST-injected KP_* keysyms into the Xvfb and mis-typed the numpad
        // (End instead of 1, etc.). We ALIGN the session to the browser once (the
        // first keystroke), then MIRROR only later CHANGES to the browser's locks
        // -- edge-triggered, not level-forced -- so the on-screen "Num Lock" button
        // (toggleSessionLock, which moves the session but not browserLocks) is
        // never reverted by the next keystroke. Baseline is the fresh Xvfb's
        // all-off state, which xfreerdp3 syncs to grd on connect. The keysyms ride
        // the normal key path (guacd -> x11vnc XTEST -> Xvfb -> xfreerdp3 -> grd).
        remoteLocks  = { NumLock: false, CapsLock: false, ScrollLock: false };
        browserLocks = { NumLock: null,  CapsLock: null,  ScrollLock: null };
        if (lockSyncHandler) box.removeEventListener("keydown", lockSyncHandler, true);
        lockSyncHandler = function (e) {
            if (!client || !remoteLocks || typeof e.getModifierState !== "function") return;
            var lk = e.code || e.key;
            if (LOCK_KEYSYM.hasOwnProperty(lk)) {
                // Physical lock key: Guacamole.Keyboard forwards it (toggling the
                // session); track both models so we neither double-toggle nor
                // later mis-mirror it as a browser "change".
                remoteLocks[lk] = !remoteLocks[lk];
                if (browserLocks[lk] !== null) browserLocks[lk] = !browserLocks[lk];
                updateLockButtons();
                return;
            }
            // Any other key (CAPTURE phase, before Guacamole forwards it): align to
            // the browser on first sight, then mirror only subsequent changes.
            Object.keys(LOCK_KEYSYM).forEach(function (name) {
                var cur;
                try { cur = e.getModifierState(name); } catch (err) { return; }
                if (browserLocks[name] === null) {
                    if (cur !== remoteLocks[name]) { sendLockKeysym(name); remoteLocks[name] = cur; }
                    browserLocks[name] = cur;
                } else if (cur !== browserLocks[name]) {
                    sendLockKeysym(name); remoteLocks[name] = !remoteLocks[name];
                    browserLocks[name] = cur;
                }
            });
            updateLockButtons();
        };
        box.addEventListener("keydown", lockSyncHandler, true);
        setConnButtons("busy");
        if ($("numlock")) $("numlock").disabled = false;
        updateLockButtons();
    }

    // The Session form follows schema/session-types.json (edy-rdp:schema session-types): sessionform.js shows/hides
    // the fields, enables/disables options with the reason, picks a valid value and writes the hint; the Selkies
    // part supplies the runtime facts (probe) first.
    function refreshUi() {
        sessionForm.setFacts({ admin: isAdmin });
        if (window.GuacSelkiesUI) window.GuacSelkiesUI.refresh($("target").value);   // sets the Selkies facts, then syncs the form
        else sessionForm.sync();
        applyDefaultsToForm();
        if (seatSyncUi) seatSyncUi();   // pop-out: monitor picker follows the chosen target
    }

    function fmtAge(sec) {
        if (!sec && sec !== 0) return "";
        var s = Math.max(0, Math.floor(Date.now() / 1000 - sec));
        if (s < 60) return s + "s"; if (s < 3600) return Math.floor(s/60) + "m"; return Math.floor(s/3600) + "h";
    }

    // The table used to print the raw scenario key. Those keys are internal and
    // do not match anything the operator picked from the dropdown -- "wayland-vnc"
    // and "vnc" in particular read as near-duplicates while being very different
    // connections.
    var SCENARIO_LABELS = {
        isolated: "Isolated session",
        virtual: "Virtual monitor",
        console: "Console (mirror)",
        greeter: "Login screen (greeter)",
        remote: "Remote host (RDP)",
        vnc: "Remote host (VNC)",
        "wayland-vnc": "Wayland desktop (VNC)"
    };

    function scenarioLabel(key) {
        if (!key) return "";
        return SCENARIO_LABELS[key] || key;
    }

    // ---- Desktop UI control panel --------------------------------------------
    // Reads this host's desktop state (default target, display manager, sessions in
    // use) and, for an administrator on a host that has opted in, offers
    // enable/disable/start/stop. The relay is authoritative on every gate; this only
    // reflects it. Stop/Disable stay disabled until the operator types the host name
    // -- the client half of the "don't kill your own desktop" guard.
    var deskuiState = null;   // last status payload, for the button logic

    function deskuiRow(label, value, warn) {
        var tr = document.createElement("tr");
        var k = document.createElement("td"); k.textContent = label;
        var v = document.createElement("td"); v.textContent = value;
        if (warn) v.className = "warn";
        tr.appendChild(k); tr.appendChild(v);
        return tr;
    }

    // Enable the destructive buttons only while the typed host name matches, and
    // only when the host has opted in and the caller is an administrator.
    function deskuiSyncButtons() {
        var st = deskuiState || {};
        var canWrite = !!st.write_enabled && !!st.admin;
        var installed = st.desktop_installed !== false;
        var confirmEl = $("deskui-confirm");
        var confirmOk = canWrite && confirmEl && confirmEl.value === st.hostname && !!st.hostname;
        // constructive actions: available whenever the host opted in + caller is admin
        $("deskui-enable").disabled = !canWrite;
        $("deskui-start").disabled = !canWrite;
        // destructive actions: require the typed-host-name confirmation
        $("deskui-disable").disabled = !confirmOk;
        $("deskui-stop").disabled = !(confirmOk && installed);
        $("deskui-confirm-wrap").hidden = !canWrite;
    }

    function renderDeskUi() {
        var body = $("deskui-state-body");
        body.innerHTML = '<tr><td colspan="2" class="muted">Loading…</td></tr>';
        $("deskui-hostname").textContent = "";
        controlRequest({ op: "deskui-status" }).then(function (r) {
            deskuiState = r || {};
            if (!r || !r.ok) {
                body.innerHTML = '<tr><td colspan="2" class="muted">'
                    + ((r && r.error) || "Desktop UI control is not available on this host.")
                    + '</td></tr>';
                ["enable", "start", "disable", "stop"].forEach(function (a) { $("deskui-" + a).disabled = true; });
                $("deskui-confirm-wrap").hidden = true;
                return;
            }
            $("deskui-hostname").textContent = r.hostname || "";
            var liveKnown = typeof r.active_graphical_sessions === "number";
            var live = liveKnown ? r.active_graphical_sessions : 0;
            body.innerHTML = "";
            body.appendChild(deskuiRow("Boots to",
                r.boot_to_desktop ? "graphical desktop" : "console (" + (r.default_target || "multi-user.target") + ")"));
            body.appendChild(deskuiRow("Display manager", r.display_manager || "none detected",
                !r.display_manager));
            if (r.display_manager) {
                body.appendChild(deskuiRow("Running now", r.dm_active ? "yes" : "no"));
                body.appendChild(deskuiRow("Enabled at boot",
                    (r.dm_enabled === null || r.dm_enabled === undefined) ? "unknown" : String(r.dm_enabled)));
            }
            body.appendChild(deskuiRow("Desktop sessions in use", liveKnown ? String(live) : "unknown", live > 0 || !liveKnown));
            body.appendChild(deskuiRow("Control on this host",
                r.write_enabled ? (r.admin ? "enabled (you are an administrator)" : "enabled (needs administrative access)")
                                : "read-only (not opted in on this host)"));
            $("deskui-note").textContent = r.write_enabled
                ? "Stop and Disable ask you to type the host name to confirm."
                : "Set EDY_RDP_DESKUI_ENABLE=1 in this host's .env to allow changes.";
            var s = $("deskui-status");
            if (!liveKnown) {
                s.textContent = "Could not determine whether desktop sessions are in use. Stopping the desktop may end them.";
                s.className = "status err";
            } else if (live > 0) {
                s.textContent = live + " desktop session(s) are in use. Stopping the desktop now will end them.";
                s.className = "status err";
            } else {
                s.textContent = "Read-only view unless this host has opted in and you are an administrator.";
                s.className = "status";
            }
            deskuiSyncButtons();
        }).catch(function (e) {
            body.innerHTML = '<tr><td colspan="2" class="muted">Control API error: ' + e + '</td></tr>';
        });
    }

    // Run one write verb. For stop/disable, pass the typed confirmation; the relay
    // re-checks it (and the admin + opt-in gates) server-side regardless.
    function deskuiAction(action) {
        var st = deskuiState || {};
        var confirm = $("deskui-confirm") ? $("deskui-confirm").value : "";
        var destructive = (action === "stop" || action === "disable");
        var verb = { enable: "Enable at boot", disable: "Disable at boot",
                     start: "Start", stop: "Stop" }[action] || action;
        var s = $("deskui-status");
        s.textContent = verb + "…"; s.className = "status";
        ["enable", "start", "disable", "stop"].forEach(function (a) { $("deskui-" + a).disabled = true; });
        var req = { op: "deskui", action: action };
        if (destructive) req.confirm = confirm;
        controlRequest(req).then(function (r) {
            if (r && r.ok) {
                s.textContent = verb + " completed" + (r.forced ? " (forced — sessions were ended)" : "") + ".";
                s.className = "status ok";
                if ($("deskui-confirm")) $("deskui-confirm").value = "";
            } else {
                var why = (r && (r.detail || r.error)) || "refused";
                if (r && r.need_confirm) why = "type the host name (" + (r.hostname || st.hostname || "") + ") to confirm";
                s.textContent = verb + " failed: " + why; s.className = "status err";
            }
            renderDeskUi();
        }).catch(function (e) {
            s.textContent = verb + " error: " + e; s.className = "status err";
            renderDeskUi();
        });
    }

    // ---- Dependency tracking panel --------------------------------------------
    // Reads this host's tracked-package (requires.txt) compliance and full package
    // inventory, both captured only at deploy time (KNOWN_ISSUES I64 — no
    // background polling here either, matching deskui's "read once per tab-open,
    // explicit Refresh button" convention). Rollback is native (dnf/yum history
    // undo) where the host's package manager actually has one; everywhere else the
    // history diff shows the exact manual command instead, never executed here.
    var depsState = null;            // last deps-status payload
    var depsHistory = [];            // last deps-history payload (newest first)
    var depsListCache = {};          // timestamp -> deps-list result (this session only)
    var depsBlastCache = {};         // package name -> deps-blast-radius result
    var depsTrackedOnly = true;

    function depsRow(label, value, warn) {
        var tr = document.createElement("tr");
        var k = document.createElement("td"); k.textContent = label;
        var v = document.createElement("td"); v.textContent = value;
        if (warn) v.className = "warn";
        tr.appendChild(k); tr.appendChild(v);
        return tr;
    }

    function depsSyncButtons() {
        var st = depsState || {};
        var canRollback = !!st.admin && !!st.native_rollback_available;
        var confirmEl = $("deps-confirm");
        var confirmOk = canRollback && confirmEl && confirmEl.value === st.hostname && !!st.hostname;
        $("deps-rollback").disabled = !confirmOk;
        $("deps-confirm-wrap").hidden = !canRollback;
        $("deps-rollback").title = st.native_rollback_available
            ? "Undo the most recent dnf/yum transaction on this host"
            : "This host's package manager has no native rollback (only dnf/yum do) "
             + "— see the manual command for each changed tracked package in a history diff below.";
    }

    // Client-side port of relay/depcheck.py's rollback_command_hint() — display
    // only, so the browser can show a hint without a round trip per changed
    // package; NOTHING here is ever executed, by this plugin or the relay.
    function depsRollbackHint(pkgMgr, name, oldVersion) {
        if (pkgMgr === "apt-get") return "apt-get install " + name + "=" + oldVersion;
        if (pkgMgr === "zypper") return "zypper install " + name + "=" + oldVersion;
        if (pkgMgr === "pacman") return "pacman -U /var/cache/pacman/pkg/" + name + "-" + oldVersion + "-*.pkg.tar.zst";
        return null;   // dnf/yum: native rollback instead
    }

    function renderDepsStatus() {
        var body = $("deps-status-body");
        body.innerHTML = '<tr><td colspan="2" class="muted">Loading…</td></tr>';
        return controlRequest({ op: "deps-status" }).then(function (r) {
            depsState = r || {};
            if (!r || !r.ok) {
                body.innerHTML = '<tr><td colspan="2" class="muted">'
                    + ((r && r.error) || "Dependency tracking is not available on this host.") + '</td></tr>';
                depsSyncButtons();
                return;
            }
            body.innerHTML = "";
            body.appendChild(depsRow("Package manager", r.pkg_mgr || "not detected", !r.pkg_mgr));
            body.appendChild(depsRow("Total packages", r.total_packages != null ? String(r.total_packages) : "—"));
            body.appendChild(depsRow("Tracked (requires.txt)", r.tracked_count != null ? String(r.tracked_count) : "—"));
            var nc = r.noncompliant_count || 0;
            body.appendChild(depsRow("Out of compliance", r.noncompliant_count != null ? String(nc) : "—", nc > 0));
            body.appendChild(depsRow("Native rollback", r.native_rollback_available
                ? "available (dnf/yum)" : "not available on this host's package manager"));
            body.appendChild(depsRow("Snapshots recorded", String(r.snapshot_count || 0)));
            body.appendChild(depsRow("Last snapshot", r.latest_timestamp
                ? (r.latest_timestamp + " (deploy " + (r.deploy_version || "?") + ")") : "none yet — run deploy.sh"));
            $("deps-hostname").textContent = r.hostname || "";
            depsSyncButtons();
        }).catch(function (e) {
            body.innerHTML = '<tr><td colspan="2" class="muted">Control API error: ' + e + '</td></tr>';
        });
    }

    function renderDepsHistory() {
        var body = $("deps-history-body");
        body.innerHTML = '<tr><td colspan="6" class="muted">Loading…</td></tr>';
        return controlRequest({ op: "deps-history" }).then(function (r) {
            if (!r || !r.ok) {
                body.innerHTML = '<tr><td colspan="6" class="muted">Could not read history.</td></tr>';
                return;
            }
            depsHistory = r.snapshots || [];
            if (!depsHistory.length) {
                body.innerHTML = '<tr><td colspan="6" class="muted">No snapshots yet — one is taken at every deploy.sh run.</td></tr>';
                return;
            }
            body.innerHTML = "";
            depsHistory.forEach(function (s) {
                var tr = document.createElement("tr");
                function td(txt) { var e = document.createElement("td"); e.textContent = txt; return e; }
                tr.appendChild(td(s.timestamp || ""));
                tr.appendChild(td(s.deploy_version || ""));
                tr.appendChild(td(String(s.total_packages != null ? s.total_packages : "")));
                tr.appendChild(td(String(s.tracked_count != null ? s.tracked_count : "")));
                tr.appendChild(td(String(s.noncompliant_count || 0)));
                var chTd = document.createElement("td");
                chTd.textContent = s.changed_since_previous ? "yes" : "no";
                if (s.changed_since_previous) chTd.className = "warn";
                tr.appendChild(chTd);
                tr.style.cursor = "pointer";
                tr.title = "View this snapshot's diff against its predecessor";
                tr.addEventListener("click", function () { showDepsDiff(s.timestamp); });
                body.appendChild(tr);
            });
        }).catch(function (e) {
            body.innerHTML = '<tr><td colspan="6" class="muted">Control API error: ' + e + '</td></tr>';
        });
    }

    function depsListCached(snapshot) {
        if (Object.prototype.hasOwnProperty.call(depsListCache, snapshot)) {
            return Promise.resolve(depsListCache[snapshot]);
        }
        return controlRequest({ op: "deps-list", snapshot: snapshot, tracked_only: false }).then(function (r) {
            if (r && r.ok) depsListCache[snapshot] = r;
            return r;
        });
    }

    // Pure client-side diff (mirrors relay/depcheck.py's diff_snapshots()) over
    // two already-fetched full package lists — no extra control-API op for this;
    // deps-list already carries everything the browser needs for a two-snapshot
    // comparison.
    function depsDiffPackages(olderPkgs, newerPkgs) {
        var older = {}, newer = {};
        (olderPkgs || []).forEach(function (p) { older[p.name + "\u0000" + (p.arch || "")] = p; });
        (newerPkgs || []).forEach(function (p) { newer[p.name + "\u0000" + (p.arch || "")] = p; });
        var added = [], removed = [], changed = [], unchanged = 0;
        Object.keys(newer).forEach(function (key) {
            var np = newer[key], op = older[key];
            if (!op) { added.push(np); return; }
            if (op.version !== np.version) {
                changed.push({ name: np.name, arch: np.arch, old_version: op.version,
                              new_version: np.version, tracked: !!(np.tracked || op.tracked) });
            } else unchanged++;
        });
        Object.keys(older).forEach(function (key) { if (!newer[key]) removed.push(older[key]); });
        return { added: added, removed: removed, changed: changed, unchanged_count: unchanged };
    }

    function showDepsDiff(timestamp) {
        var idx = depsHistory.findIndex(function (s) { return s.timestamp === timestamp; });
        var prev = (idx >= 0 && idx + 1 < depsHistory.length) ? depsHistory[idx + 1].timestamp : null;
        $("deps-diff-wrap").hidden = false;
        $("deps-diff-title").textContent = prev ? (prev + " → " + timestamp) : (timestamp + " (first snapshot recorded)");
        var body = $("deps-diff-body");
        body.innerHTML = '<tr><td colspan="6" class="muted">Loading…</td></tr>';
        if (!prev) { body.innerHTML = '<tr><td colspan="6" class="muted">No earlier snapshot to compare against.</td></tr>'; return; }
        Promise.all([depsListCached(prev), depsListCached(timestamp)]).then(function (rs) {
            var older = rs[0], newer = rs[1];
            if (!older || !older.ok || !newer || !newer.ok) {
                body.innerHTML = '<tr><td colspan="6" class="muted">Could not load one of the two snapshots.</td></tr>';
                return;
            }
            var pkgMgr = newer.pkg_mgr;
            var d = depsDiffPackages(older.packages, newer.packages);
            var rows = []
                .concat(d.added.map(function (p) { return { kind: "added", name: p.name, oldv: "", newv: p.version, tracked: p.tracked }; }))
                .concat(d.removed.map(function (p) { return { kind: "removed", name: p.name, oldv: p.version, newv: "", tracked: p.tracked }; }))
                .concat(d.changed.map(function (c) { return { kind: "changed", name: c.name, oldv: c.old_version, newv: c.new_version, tracked: c.tracked }; }));
            if (!rows.length) { body.innerHTML = '<tr><td colspan="6" class="muted">No package changes between these two snapshots.</td></tr>'; return; }
            body.innerHTML = "";
            rows.forEach(function (row) {
                var tr = document.createElement("tr");
                function td(txt) { var e = document.createElement("td"); e.textContent = txt; return e; }
                tr.appendChild(td(row.kind));
                tr.appendChild(td(row.name));
                tr.appendChild(td(row.oldv));
                tr.appendChild(td(row.newv));
                tr.appendChild(td(row.tracked ? "yes" : ""));
                var hintTd = document.createElement("td");
                if (row.tracked && row.kind === "changed" && pkgMgr !== "dnf" && pkgMgr !== "yum") {
                    hintTd.textContent = depsRollbackHint(pkgMgr, row.name, row.oldv) || "";
                    hintTd.className = "mono";
                }
                tr.appendChild(hintTd);
                body.appendChild(tr);
            });
        }).catch(function (e) {
            body.innerHTML = '<tr><td colspan="6" class="muted">Control API error: ' + e + '</td></tr>';
        });
    }

    function depsBlastRadiusCached(name) {
        if (Object.prototype.hasOwnProperty.call(depsBlastCache, name)) {
            return Promise.resolve(depsBlastCache[name]);
        }
        return controlRequest({ op: "deps-blast-radius", package: name }).then(function (r) {
            if (r && r.ok) depsBlastCache[name] = r;
            return r;
        });
    }

    function depsToggleBlastRow(tr, name) {
        var next = tr.nextSibling;
        if (next && next.classList && next.classList.contains("deps-blast-row")) {
            next.parentNode.removeChild(next);
            return;
        }
        var detail = document.createElement("tr");
        detail.className = "deps-blast-row";
        var td = document.createElement("td");
        td.colSpan = 6;
        td.textContent = "Loading…";
        detail.appendChild(td);
        tr.parentNode.insertBefore(detail, tr.nextSibling);
        depsBlastRadiusCached(name).then(function (r) {
            if (!r || !r.ok || !r.found) {
                td.textContent = "No dependency graph captured for " + name + ".";
                return;
            }
            td.textContent = "";
            var req = document.createElement("div");
            req.textContent = "Requires: " + (r.requires.length ? r.requires.join(", ") : "(none recorded)");
            var reqBy = document.createElement("div");
            if (r.required_by_unavailable) {
                // Distinct from "(nothing else on this host)" below: the check
                // itself could not run (no pactree/rpm/apt-cache query tool, or
                // a broken one) -- showing "none" here would be false confidence.
                reqBy.appendChild(document.createTextNode("Required by: "));
                var unk = document.createElement("span");
                unk.className = "muted";
                unk.textContent = "unable to determine";
                reqBy.appendChild(unk);
            } else {
                reqBy.textContent = "Required by: " + (r.required_by.length ? r.required_by.join(", ") : "(nothing else on this host)");
            }
            td.appendChild(req); td.appendChild(reqBy);
        });
    }

    function renderDepsPackages() {
        var body = $("deps-packages-body");
        body.innerHTML = '<tr><td colspan="6" class="muted">Loading…</td></tr>';
        return controlRequest({ op: "deps-list", snapshot: "latest", tracked_only: depsTrackedOnly }).then(function (r) {
            if (!r || !r.ok) {
                body.innerHTML = '<tr><td colspan="6" class="muted">'
                    + ((r && r.error) || "No snapshot history on this host yet.") + '</td></tr>';
                return;
            }
            var tracked = r.tracked || {};
            var pkgs = r.packages || [];
            if (!pkgs.length) { body.innerHTML = '<tr><td colspan="6" class="muted">No packages to show.</td></tr>'; return; }
            body.innerHTML = "";
            pkgs.forEach(function (p) {
                var tr = document.createElement("tr");
                function td(txt, cls) { var e = document.createElement("td"); e.textContent = txt; if (cls) e.className = cls; return e; }
                var expandTd = document.createElement("td");
                var t = tracked[p.name];
                if (p.tracked && t) {
                    var btn = document.createElement("button");
                    btn.className = "sec"; btn.textContent = "▸";
                    btn.title = "Show what " + p.name + " requires, and what requires it";
                    btn.addEventListener("click", function () { depsToggleBlastRow(tr, p.name); });
                    expandTd.appendChild(btn);
                }
                tr.appendChild(expandTd);
                tr.appendChild(td(p.name));
                tr.appendChild(td(p.version || ""));
                tr.appendChild(td(p.arch || ""));
                tr.appendChild(td(p.tracked ? "yes" : "", p.tracked ? "live-yes" : "muted"));
                var compliantTxt = "", compliantCls = "";
                if (t) { compliantTxt = t.compliant ? "yes (≥ " + t.minimum_version + ")"
                                                   : "NO (have " + (t.installed_version || "missing") + ", need ≥ " + t.minimum_version + ")";
                         compliantCls = t.compliant ? "" : "warn"; }
                tr.appendChild(td(compliantTxt, compliantCls));
                body.appendChild(tr);
            });
        }).catch(function (e) {
            body.innerHTML = '<tr><td colspan="6" class="muted">Control API error: ' + e + '</td></tr>';
        });
    }

    function renderDeps() {
        depsListCache = {};
        renderDepsStatus();
        if (window.GuacSelkiesUI) window.GuacSelkiesUI.reprobe().then(function () { window.GuacSelkiesUI.renderDeps($("deps-selkies-body")); });
        renderDepsHistory();
        renderDepsPackages();
        $("deps-diff-wrap").hidden = true;
    }

    function depsRollbackAction() {
        var st = depsState || {};
        var confirm = $("deps-confirm") ? $("deps-confirm").value : "";
        var s = $("deps-status");
        s.textContent = "Rolling back…"; s.className = "status";
        $("deps-rollback").disabled = true;
        controlRequest({ op: "deps-rollback", confirm: confirm }).then(function (r) {
            if (r && r.ok) {
                s.textContent = "Rolled back: " + (r.detail || "done") + ".";
                s.className = "status ok";
                if ($("deps-confirm")) $("deps-confirm").value = "";
            } else {
                var why = (r && (r.detail || r.error)) || "refused";
                if (r && r.need_confirm) why = "type the host name (" + (r.hostname || st.hostname || "") + ") to confirm";
                s.textContent = "Rollback failed: " + why; s.className = "status err";
            }
            renderDeps();
        }).catch(function (e) {
            s.textContent = "Rollback error: " + e; s.className = "status err";
            renderDeps();
        });
    }

    // The user's Selkies desktops (selkies-ui.js listRows: state, countdowns, effective timers) with an edit action.
    function selkiesRows(rows) {
        var out = [];
        rows.forEach(function (x) {
            var tr = document.createElement("tr"), sel = window.GuacSelkiesUI;
            tr.setAttribute("data-selkies-idle", x.mode);
            if (x.app) tr.setAttribute("data-selkies-app", x.app);
            [["Selkies"], [(x.app ? (x.appName || x.app) + " (application, " : "Isolated (Selkies, ") + x.label + ")", null, x.app], [x.text + (x.keep ? " (Keep running)" : "")],
             [x.connected ? "yes" : "no", x.connected ? "live-yes" : "live-no"], [String(x.uid)], [fmtAge(x.since)]].forEach(function (c) {
                var e = document.createElement("td"); e.textContent = c[0]; if (c[1]) e.className = c[1];
                if (c[2] && window.GuacAppsUI && window.GuacAppsUI.iconNode) e.insertBefore(window.GuacAppsUI.iconNode(x.appName || x.app, x.appIcon), e.firstChild);
                tr.appendChild(e);
            });
            if (x.shims && x.shims.length) {                  // docs/SHIMS.md: the shims applied to this session
                var sh = document.createElement("div"); sh.className = "hint"; sh.setAttribute("data-session-shims", "1");
                sh.textContent = "Shims: " + x.shims.join(", "); tr.children[1].appendChild(sh);
            }
            var act = document.createElement("td"), eb = document.createElement("button");
            if (x.app) {                                      // an application: attach to it again, or stop it
                var cb = document.createElement("button"), sb = document.createElement("button");
                cb.type = sb.type = "button"; cb.className = "sec"; sb.className = "sec danger"; cb.textContent = "Connect"; sb.textContent = "Stop";
                cb.addEventListener("click", function () {
                    var oi = window.GuacAppsUI && window.GuacAppsUI.openInFor ? window.GuacAppsUI.openInFor(x.app) : "popout";
                    if (oi !== "popout") selectTab("tab-connect");     // a pop-out is opened (window.open) right here, in the click
                    sel.openApp({ resume: x.app, mode: x.mode, sid: x.public }, { id: x.app, name: x.appName || x.app, mode: x.mode, sid: x.public }, oi).catch(function () { /* reported in the status line */ });
                });
                sb.addEventListener("click", function () { sb.disabled = true; sel.stopSession(x.public).then(function () { renderSessions(); }, function () { sb.disabled = false; }); });
                act.appendChild(cb); act.appendChild(sb);
            }
            eb.type = "button"; eb.className = "sec"; eb.textContent = x.labels.edit;
            act.appendChild(eb); tr.appendChild(act); out.push(tr);
            var ed = document.createElement("tr"); ed.hidden = true; ed.className = "selkies-timers-edit";
            var cell = document.createElement("td"); cell.colSpan = 7; ed.appendChild(cell);
            var note = document.createElement("div"); note.className = "hint"; note.textContent = x.timersLine; cell.appendChild(note);
            var inputs = {};
            [["disconnected", "Disconnected (min)"], ["input", "No input (min)"], ["lifetime", "Maximum lifetime (min)"]].forEach(function (f) {
                var l = document.createElement("label"), i = document.createElement("input");
                i.type = "text"; i.size = 5; i.inputMode = "numeric"; i.placeholder = "default";
                i.value = x.overrides[f[0]] ? String(Math.round(x.overrides[f[0]] / 60)) : "";
                l.appendChild(document.createTextNode(f[1] + " ")); l.appendChild(i); l.style.marginRight = "1rem"; cell.appendChild(l); inputs[f[0]] = i;
            });
            var kl = document.createElement("label"), kc = document.createElement("input");
            kc.type = "checkbox"; kc.checked = !!x.overrides.keep; kl.appendChild(kc); kl.appendChild(document.createTextNode(" Keep Running")); cell.appendChild(kl);
            var save = document.createElement("button"), cancel = document.createElement("button"), msg = document.createElement("span");
            save.type = cancel.type = "button"; save.className = cancel.className = "sec"; save.textContent = x.labels.save; cancel.textContent = x.labels.cancel;
            msg.className = "hint"; msg.setAttribute("role", "status");
            [save, cancel, msg].forEach(function (e) { e.style.marginLeft = ".75rem"; cell.appendChild(e); });
            eb.addEventListener("click", function () { ed.hidden = !ed.hidden; });
            cancel.addEventListener("click", function () { ed.hidden = true; });
            save.addEventListener("click", function () {
                var r = sel.timersFromMinutes({ disconnected: inputs.disconnected.value, input: inputs.input.value, lifetime: inputs.lifetime.value, keep: kc.checked });
                if (r.error) { msg.textContent = r.error; return; }
                save.disabled = true;
                sel.setTimersOf(x.public, r.timers).then(function (res) { msg.textContent = res.text; renderSessions(); },
                    function (e) { save.disabled = false; msg.textContent = "Could not save: " + (e && e.message ? e.message : e); });
            });
            out.push(ed);
        });
        return out;
    }
    function renderSessions() {
        var body = $("sessions-body");
        body.innerHTML = '<tr><td colspan="7" class="muted">Loading…</td></tr>';
        var sk = window.GuacSelkiesUI && window.GuacSelkiesUI.listRows ? window.GuacSelkiesUI.listRows() : Promise.resolve([]);
        Promise.all([controlRequest({ op: "list" }), sk.catch(function () { return []; })]).then(function (both) {
            var r = both[0];
            if (!r || !r.ok) { body.innerHTML = '<tr><td colspan="7" class="muted">Could not list sessions.</td></tr>'; return; }
            $("sessions-note").textContent = r.admin ? "Administrator view: all users' sessions." : "Your sessions.";
            var rows = r.sessions || [], extra = selkiesRows(both[1]);
            if (!rows.length && !extra.length) { body.innerHTML = '<tr><td colspan="7" class="muted">No active sessions.</td></tr>'; return; }
            body.innerHTML = "";
            extra.forEach(function (tr) { body.appendChild(tr); });
            rows.forEach(function (sn) {
                var tr = document.createElement("tr");
                function td(txt, cls) { var e = document.createElement("td"); e.textContent = txt; if (cls) e.className = cls; return e; }
                tr.appendChild(td((sn.uuid || "").slice(0, 8)));
                tr.appendChild(td(scenarioLabel(sn.scenario)));
                tr.appendChild(td(sn.state || ""));
                tr.appendChild(td(sn.live ? "yes" : "no", sn.live ? "live-yes" : "live-no"));
                tr.appendChild(td(String(sn.uid) + (sn.mine ? " (you)" : "")));
                tr.appendChild(td(fmtAge(sn.created)));
                var act = document.createElement("td");
                var b = document.createElement("button"); b.className = "term"; b.textContent = "Terminate";
                b.addEventListener("click", function () {
                    b.disabled = true; b.textContent = "…";
                    controlRequest({ op: "terminate", uuid: sn.uuid }).then(function () { renderSessions(); })
                        .catch(function () { b.disabled = false; b.textContent = "Terminate"; });
                });
                act.appendChild(b); tr.appendChild(act);
                body.appendChild(tr);
            });
        }).catch(function (e) {
            body.innerHTML = '<tr><td colspan="7" class="muted">Control API error: ' + e + '</td></tr>';
        });
    }

    // ---- Self-update panel ---------------------------------------------------
    // Reads this host's cached update state (docs/SELFUPDATE.md's control-op
    // contract: update-status/-check/-apply/-rollback) and, for an
    // administrator, offers Update now (typed-hostname confirmation, exactly
    // like deskui's Stop/Disable) and Roll back (no confirmation -- the
    // recovery action stays low-friction, same asymmetry as deskui's plain
    // "start"). The relay is authoritative on every gate; this only reflects
    // and re-checks it.
    var updateState = null;      // last update-status/-check payload, for the button logic
    var updateHostname = null;   // this host's name, for the typed confirmation -- see below

    function updateRow(label, text, warn) {
        var tr = document.createElement("tr");
        var k = document.createElement("td"); k.textContent = label;
        var v = document.createElement("td"); v.textContent = text;
        if (warn) v.className = "warn";
        tr.appendChild(k); tr.appendChild(v);
        return tr;
    }
    function updateLinkRow(label, url) {
        var tr = document.createElement("tr");
        var k = document.createElement("td"); k.textContent = label;
        var v = document.createElement("td");
        var a = document.createElement("a");
        a.href = url; a.textContent = url; a.target = "_blank"; a.rel = "noopener noreferrer";
        v.appendChild(a);
        tr.appendChild(k); tr.appendChild(v);
        return tr;
    }
    // "not checked yet" (checked_at null, a host that has never run a check) is
    // distinct from a live check that came back with an error (e.g. this
    // repository has no GitHub Releases published yet) -- check_error already
    // reads as a full sentence ("no releases published yet for owner/repo"),
    // so it is shown verbatim rather than paraphrased. no_releases is its own
    // typed flag (not string-matched) precisely so THIS calm, expected, day-one
    // state can be told apart from a real outage -- found by review: both used
    // to share the untyped check_error field, so this project's own repo (which
    // has no Releases yet) rendered as a bold red error on a brand-new install.
    function latestVersionText(r) {
        if (!r.checked_at) return "not checked yet";
        if (r.no_releases) return "no releases published on this repository yet";
        if (r.check_error) return r.check_error;
        return r.latest_version || "unknown";
    }
    // last_apply is {from, to, result: "ok"|"rolled_back"|"rollback_failed",
    // detail, at} -- built fresh from from/to/result rather than echoing the
    // stored "detail" verbatim, since the two privileged scripts phrase detail
    // slightly differently for the same result (e.g. apply's "healthy" vs.
    // rollback's "manual rollback, healthy") and this is the one line an
    // operator reads to understand what just happened on this host.
    function describeLastApply(la) {
        if (!la) return null;
        var to = la.to || "an unknown version", from = la.from || "an earlier version";
        if (la.result === "ok") return "Update to " + to + " completed and is healthy.";
        if (la.result === "rolled_back")
            return "Update to " + to + " failed its health check and was automatically rolled back to " + from + ".";
        if (la.result === "rollback_failed")
            return "Update to " + to + " failed its health check AND the automatic rollback also failed — this host needs a human right now.";
        return la.detail || (from + " → " + to);
    }

    // Enable Update now / Roll back only for an administrator (the same
    // client-side reflection of the server's admin gate used throughout this
    // panel -- e.g. connectAs()'s console/remote checks; the relay re-checks
    // is_admin regardless of what this shows), and only once the typed host
    // name matches for Update now specifically (Roll back needs no typed
    // confirmation -- see the comment above the panel setup).
    function updateSyncButtons() {
        var st = updateState || {};
        var confirmEl = $("update-confirm");
        var confirmOk = isAdmin && !!updateHostname && confirmEl && confirmEl.value === updateHostname;
        $("update-apply").disabled = !(isAdmin && st.update_available && confirmOk);
        $("update-rollback").disabled = !(isAdmin && st.rollback_available);
        $("update-confirm-wrap").hidden = !(isAdmin && st.update_available);
    }

    function setUpdateBadge(on) {
        var dot = $("update-badge");
        if (dot) dot.hidden = !on;
    }

    function renderUpdate() {
        var body = $("update-state-body");
        body.innerHTML = '<tr><td colspan="2" class="muted">Loading…</td></tr>';
        // update-status/-check never carry this host's name (unlike
        // deskui-status, which does) -- SelfUpdate.hostname is only ever handed
        // back inside update-apply's need_confirm refusal. Both controllers
        // derive it the exact same way (socket.gethostname(), same relay
        // process -- see relay/selfupdate.py and relay/edy_rdp_relay.py), so
        // deskui-status's read-only, non-admin-gated hostname is a safe,
        // already-available stand-in for the confirmation label; the relay
        // re-derives and checks its OWN value regardless of what this shows.
        var hostReq = updateHostname ? cockpit.resolve(null)
            : controlRequest({ op: "deskui-status" }).catch(function () { return null; });
        Promise.all([controlRequest({ op: "update-status" }), hostReq]).then(function (results) {
            var r = results[0], hostR = results[1];
            if (hostR && hostR.ok && hostR.hostname) updateHostname = hostR.hostname;
            updateState = r || {};
            setUpdateBadge(!!(r && r.ok && r.update_available));
            if (!r || !r.ok) {
                body.innerHTML = '<tr><td colspan="2" class="muted">'
                    + ((r && r.error) || "Self-update is not available on this host.") + '</td></tr>';
                $("update-apply").disabled = true; $("update-rollback").disabled = true;
                $("update-confirm-wrap").hidden = true;
                $("update-note").textContent = "";
                return;
            }
            $("update-hostname").textContent = updateHostname || "";
            body.innerHTML = "";
            body.appendChild(updateRow("Current version", r.current_version || "unknown"));
            body.appendChild(updateRow("Latest known version", latestVersionText(r),
                !!r.check_error && !r.no_releases));
            if (r.release_name) body.appendChild(updateRow("Release", r.release_name));
            if (r.release_notes_url) body.appendChild(updateLinkRow("Release notes", r.release_notes_url));
            if (r.published_at) body.appendChild(updateRow("Published", r.published_at));
            body.appendChild(updateRow("Checked", fmtWhen(r.checked_at)));
            body.appendChild(updateRow("Roll back available", r.rollback_available
                ? ("yes, to " + (r.rollback_version || "an earlier version"))
                : "no earlier version on this host"));
            $("update-note").textContent = r.update_available
                ? "An update is available — type the host name below, then Update now."
                : "This host is on the latest known version.";
            var lastText = describeLastApply(r.last_apply);
            var la = $("update-last-apply");
            if (lastText) {
                la.hidden = false;
                la.textContent = lastText;
                la.className = "status" + (r.last_apply.result === "ok" ? " ok" : " err");
            } else {
                la.hidden = true;
            }
            updateSyncButtons();
        }).catch(function (e) {
            body.innerHTML = '<tr><td colspan="2" class="muted">Control API error: ' + e + '</td></tr>';
        });
    }

    function fmtWhen(ts) {
        if (!ts) return "never";
        return fmtAge(ts) + " ago";
    }

    // A read-only status poll, for the trigger points that just need the badge
    // (not the whole panel re-rendered): the initial page load. Opening the
    // Update tab itself goes through renderUpdate(), which sets the badge from
    // the SAME response it renders from rather than polling twice.
    function refreshUpdateBadge() {
        controlRequest({ op: "update-status" }).then(function (r) {
            setUpdateBadge(!!(r && r.ok && r.update_available));
        }).catch(function () { /* best effort -- leave the badge as it was */ });
    }

    function updateCheckAction() {
        var btn = $("update-check"), s = $("update-status");
        btn.disabled = true;
        s.textContent = "Checking GitHub…"; s.className = "status";
        controlRequest({ op: "update-check" }).then(function (r) {
            btn.disabled = false;
            if (r && r.ok) {
                s.textContent = r.rate_limited
                    ? "Checked less than a minute ago — showing the cached result."
                    : (r.update_available ? "An update is available." : "This host is on the latest known version.");
                s.className = "status ok";
            } else {
                s.textContent = "Check failed: " + ((r && r.error) || "unknown error");
                s.className = "status err";
            }
            renderUpdate();
        }).catch(function (e) {
            btn.disabled = false;
            s.textContent = "Check error: " + e; s.className = "status err";
            renderUpdate();
        });
    }

    function updateApplyAction() {
        var confirm = $("update-confirm") ? $("update-confirm").value : "";
        var s = $("update-status");
        s.textContent = "Updating…"; s.className = "status";
        $("update-apply").disabled = true; $("update-rollback").disabled = true;
        controlRequest({ op: "update-apply", confirm: confirm }).then(function (r) {
            if (r && r.ok) {
                s.textContent = r.detail || "Update completed.";
                s.className = "status ok";
                if ($("update-confirm")) $("update-confirm").value = "";
            } else {
                var why = (r && (r.detail || r.error)) || "refused";
                if (r && r.need_confirm) {
                    if (r.hostname) { updateHostname = r.hostname; $("update-hostname").textContent = updateHostname; }
                    why = "type the host name (" + (updateHostname || "") + ") to confirm";
                }
                s.textContent = "Update failed: " + why;
                s.className = "status err";
            }
            renderUpdate();
        }).catch(function (e) {
            s.textContent = "Update error: " + e; s.className = "status err";
            renderUpdate();
        });
    }

    function updateRollbackAction() {
        var s = $("update-status");
        s.textContent = "Rolling back…"; s.className = "status";
        $("update-apply").disabled = true; $("update-rollback").disabled = true;
        controlRequest({ op: "update-rollback" }).then(function (r) {
            if (r && r.ok) {
                s.textContent = r.detail || "Rolled back.";
                s.className = "status ok";
            } else {
                s.textContent = "Rollback failed: " + ((r && (r.detail || r.error)) || "refused");
                s.className = "status err";
            }
            renderUpdate();
        }).catch(function (e) {
            s.textContent = "Rollback error: " + e; s.className = "status err";
            renderUpdate();
        });
    }

    /* ---------------------------------------------------------------- *
     * Self tests
     *
     * Read-only checks an operator can run from the panel itself. Nothing
     * here starts, stops or reconfigures anything: every check either reads
     * a listening socket, asks systemd for a unit's state, resolves a binary
     * on PATH, or fetches a file this page already depends on.
     *
     * The first two exist because of a real outage: a redeploy left
     * guacamole-common-js unreachable, the library never loaded, and the
     * only symptom in the panel was a bare "Guacamole is not defined" in the
     * browser console. A page that can test itself reports that in a word.
     *
     * guacd is deliberately NOT probed with `command -v`: it is started by
     * edy-rdp-guacd.service and need not be on PATH, so a binary probe would
     * report a healthy host as broken. Its unit and its listening socket are
     * the honest signals.
     * ---------------------------------------------------------------- */

    var ST_UNITS = ["edy-rdp-control.socket", "edy-rdp-relay.socket",
                    "edy-rdp-guacd.service", "edy-rdp-firewall.service"];
    // The RDP scenarios go through the FreeRDP3 bridge; the Wayland one does not
    // share a single binary with them, so they are checked separately -- a host
    // missing sway says nothing about whether Console works, and vice versa.
    var ST_BINS = ["xfreerdp3", "Xvfb", "x11vnc"];
    var ST_WL_BINS = ["sway", "wayvnc"];
    var ST_ASSETS = ["guac-rdp.css", "guac-proto.js", "guac-rdp.js",
                     "guacamole-common-js/all.min.js"];

    function stSpawn(argv) { return cockpit.spawn(argv, { err: "message" }); }
    // Some checks read container state, which is root-owned -- specifically,
    // edy-rdp-guacd runs under ROOT's ROOTFUL podman, a separate scope from a
    // logged-in user's own rootless one (this project's own established
    // two-scope split). superuser:"try" does NOT reject for a non-admin
    // session; it silently runs the command AS THE PLAIN USER instead, so
    // "podman ps" for the guacd self-test queried the wrong scope entirely,
    // came back with empty (not missing) output, and was misread as "the
    // container is not running" -- a false FAIL, not the intended skip (found
    // live: passed in Administrative-access mode, failed in limited mode).
    // superuser:"require" actually rejects when the session is not already
    // elevated (same option this file's own admin-elevation challenge already
    // uses at cockpit.file(...) above), which is what lets the existing
    // catch handler below correctly degrade this to a skip.
    function stSpawn2(argv) { return cockpit.spawn(argv, { err: "message", superuser: "require" }); }

    // Resolve a name on PATH without a shell interpolation: the name is passed
    // as an argument, never spliced into the script text.
    function stWhich(name) {
        return stSpawn(["/bin/sh", "-c", 'command -v "$1"', "sh", name])
            .then(function (out) { return { name: name, path: out.trim() }; },
                  function () { return { name: name, path: "" }; });
    }

    function stUnit(unit) {
        return stSpawn(["systemctl", "is-active", unit])
            .then(function (out) { return { unit: unit, state: out.trim() }; },
                  // is-active exits non-zero for anything not active; the state
                  // is still what it printed, and a dead unit is a result, not
                  // an error to surface as a stack trace.
                  function (e) {
                      var s = (e && e.message ? String(e.message) : "").trim();
                      return { unit: unit, state: s || "inactive" };
                  });
    }

    var SELF_TESTS = [
        {
            name: "Guacamole client library loaded",
            run: function () {
                var ok = (typeof Guacamole !== "undefined") && !!Guacamole.Client;
                return cockpit.resolve(ok
                    ? { status: "pass", detail: "Guacamole.Client is available" }
                    : { status: "fail", detail: "guacamole-common-js/all.min.js did not load - this panel cannot connect" });
            }
        },
        {
            name: "Panel assets served by Cockpit",
            run: function () {
                return Promise.all(ST_ASSETS.map(function (f) {
                    return fetch(f, { cache: "no-store" }).then(
                        function (r) { return { f: f, ok: r.ok, code: r.status }; },
                        function () { return { f: f, ok: false, code: 0 }; });
                })).then(function (rs) {
                    var bad = rs.filter(function (r) { return !r.ok; });
                    if (!bad.length)
                        return { status: "pass", detail: rs.length + " files served" };
                    return { status: "fail", detail: bad.map(function (b) {
                        return b.f + " (" + (b.code || "no response") + ")";
                    }).join(", ") };
                });
            }
        },
        {
            name: "Control API reachable",
            run: function () {
                return controlRequest({ op: "list" }).then(function (r) {
                    if (!r || !r.ok) return { status: "fail", detail: "control API replied without ok" };
                    var n = (r.sessions || []).length;
                    return { status: "pass", detail: n + " session" + (n === 1 ? "" : "s") + " known" };
                }, function (e) {
                    return { status: "fail", detail: String(e) };
                });
            }
        },
        {
            name: "guacd listening on loopback only",
            run: function () {
                return stSpawn(["ss", "-tln"]).then(function (out) {
                    var lines = out.split("\n").filter(function (l) { return /:4822(\s|$)/.test(l); });
                    if (!lines.length)
                        return { status: "fail", detail: "nothing is listening on 4822" };
                    var bad = lines.filter(function (l) {
                        return !/(127\.0\.0\.1|\[::1\]):4822/.test(l);
                    });
                    if (bad.length)
                        return { status: "fail", detail: "non-loopback bind: " + bad[0].trim() };
                    return { status: "pass", detail: "127.0.0.1:4822 only" };
                }, function (e) {
                    return { status: "skip", detail: "ss unavailable: " + e };
                });
            }
        },
        {
            name: "Shipped units active",
            run: function () {
                return Promise.all(ST_UNITS.map(stUnit)).then(function (rs) {
                    var bad = rs.filter(function (r) { return r.state !== "active"; });
                    if (!bad.length)
                        return { status: "pass", detail: rs.length + " units active" };
                    return { status: "fail", detail: bad.map(function (b) {
                        return b.unit + " is " + b.state;
                    }).join(", ") };
                });
            }
        },
        {
            name: "guacd build (FreeRDP 3 needed for grd)",
            run: function () {
                // grd's 3389 NLA and 3390 RDSTLS both need FreeRDP 3; the stock
                // guacd ships FreeRDP 2, which is why the bridge exists.
                return stSpawn2(["podman", "ps", "--filter", "name=edy-rdp-guacd",
                                 "--format", "{{.Image}}"]).then(function (out) {
                    var img = (out || "").trim();
                    if (!img) return { status: "fail", detail: "guacd container is not running" };
                    var fr3 = /janua|fr3|freerdp3/i.test(img);
                    return { status: fr3 ? "pass" : "skip",
                             detail: img.slice(0, 90) + (fr3 ? "" : " \u2014 not recognisably a FreeRDP 3 build") };
                }, function (e) {
                    return { status: "skip", detail: "needs administrative access: " + e };
                });
            }
        },
        {
            name: "Wayland session tooling present",
            run: function () {
                return Promise.all(ST_WL_BINS.map(stWhich)).then(function (rs) {
                    var missing = rs.filter(function (r) { return !r.path; });
                    if (!missing.length)
                        return { status: "pass", detail: rs.map(function (r) { return r.name; }).join(", ") };
                    return { status: "fail", detail: "Wayland desktop (VNC) needs: " +
                             missing.map(function (m) { return m.name; }).join(", ") };
                });
            }
        },
        {
            name: "RDP bridge tooling present",
            run: function () {
                return Promise.all(ST_BINS.map(stWhich)).then(function (rs) {
                    var missing = rs.filter(function (r) { return !r.path; });
                    if (!missing.length)
                        return { status: "pass", detail: rs.map(function (r) { return r.name; }).join(", ") };
                    return { status: "fail", detail: "not on PATH: " + missing.map(function (m) {
                        return m.name;
                    }).join(", ") };
                });
            }
        },
        {
            name: "guacd image matches the pinned digest",
            // Live equivalent of install.sh --verify's own check 2 (same
            // INSTALL_PATH -> .env -> GUACD_IMAGE lookup, same `podman inspect
            // --format {{.ImageName}}`) -- exposed here so an operator can
            // check for drift anytime, not just at install/deploy time.
            // edy-rdp-guacd runs under ROOT's rootful podman (a separate scope
            // from a logged-in user's own rootless one -- see the guacd-build
            // check above), so this needs the same superuser:"require".
            run: function () {
                return stSpawn2(["/bin/sh", "-c",
                    'p=$(sed -n "s/^INSTALL_PATH=//p" /etc/cockpit-guac-rdp/install.conf | tr -d \'"\' | head -n1); ' +
                    'want=$(sed -n "s/^GUACD_IMAGE=//p" "$p/.env" 2>/dev/null | head -n1); ' +
                    'running=$(podman inspect edy-rdp-guacd --format "{{.ImageName}}" 2>/dev/null); ' +
                    'printf "WANT=%s\\nRUNNING=%s\\n" "$want" "$running"'
                ]).then(function (out) {
                    var want = (/^WANT=(.*)$/m.exec(out) || [])[1] || "";
                    var running = (/^RUNNING=(.*)$/m.exec(out) || [])[1] || "";
                    if (!running)
                        return { status: "skip", detail: "guacd container is not running" };
                    if (!want)
                        return { status: "fail", detail: "GUACD_IMAGE is not set in this host's .env" };
                    if (want !== running)
                        return { status: "fail", detail: "running '" + running + "', GUACD_IMAGE is '" + want +
                                 "' (systemctl restart edy-rdp-guacd.service)" };
                    return { status: "pass", detail: "running image matches GUACD_IMAGE (" + want + ")" };
                }, function (e) {
                    return { status: "skip", detail: "needs administrative access: " + e };
                });
            }
        },
        {
            name: "gnome-remote-desktop patch integrity",
            // Live equivalent of install.sh --verify's own check 3
            // (upstream/gnome-remote-desktop/README.md): the 3390 greeter handover needs a hand-
            // rebuilt daemon installed OVER the stock package path, protected
            // only by an apt hold -- an upgrade that gets through (a forced
            // reinstall, an OS version bump, the hold being lifted) silently
            // reverts it with nothing else noticing. Read-only (apt-mark
            // showhold, stat, cmp) -- no elevation needed on a normal host.
            run: function () {
                return stSpawn(["/bin/sh", "-c",
                    'if command -v apt-mark >/dev/null 2>&1; then aptmark=yes; ' +
                    'apt-mark showhold 2>/dev/null | grep -qx gnome-remote-desktop && held=yes || held=no; ' +
                    'else aptmark=no; held=n/a; fi; ' +
                    'daemon=/usr/libexec/gnome-remote-desktop-daemon; backup="$daemon.orig-edt1"; ' +
                    'if [ ! -e "$backup" ]; then state=no-backup; ' +
                    'elif cmp -s "$daemon" "$backup"; then state=stock; else state=patched; fi; ' +
                    'printf "APTMARK=%s\\nHELD=%s\\nSTATE=%s\\n" "$aptmark" "$held" "$state"'
                ]).then(function (out) {
                    var aptmark = (/^APTMARK=(.*)$/m.exec(out) || [])[1];
                    var held = (/^HELD=(.*)$/m.exec(out) || [])[1];
                    var state = (/^STATE=(.*)$/m.exec(out) || [])[1];
                    if (state === "no-backup")
                        return { status: "skip", detail: "no .orig-edt1 stock backup on this host -- " +
                                 "the handover patch was never applied here (upstream/gnome-remote-desktop/README.md)" };
                    if (state === "stock")
                        return { status: "fail", detail: "daemon is STOCK -- the 3390 greeter handover " +
                                 "will fail; re-apply upstream/gnome-remote-desktop/patches/0001-handover-method-call.patch (see upstream/gnome-remote-desktop/README.md)" };
                    if (aptmark === "yes" && held !== "yes")
                        return { status: "fail", detail: "daemon is patched but gnome-remote-desktop is " +
                                 "NOT apt-mark held -- the next upgrade will silently revert it" };
                    return { status: "pass", detail: "daemon is patched" +
                             (aptmark === "yes" ? " and apt-mark held" : "") };
                }, function (e) {
                    return { status: "skip", detail: String(e) };
                });
            }
        },
        {
            name: "No anonymous PulseAudio TCP (4713)",
            // KNOWN_ISSUES I44: a stale ~/.config/pipewire/pipewire-pulse.conf.d
            // drop-in can leave an anonymous-auth TCP listener up although the
            // TCP approach was removed (CHANGELOG 1.2.9). Same ss-based pattern
            // as the guacd-loopback check above, inverted: here the only
            // correct state is nothing listening at all.
            run: function () {
                return stSpawn(["ss", "-tln"]).then(function (out) {
                    var lines = out.split("\n").filter(function (l) { return /:4713(\s|$)/.test(l); });
                    if (!lines.length)
                        return { status: "pass", detail: "nothing listening on 4713" };
                    return { status: "fail", detail: "PulseAudio TCP is exposed on 4713 (KNOWN_ISSUES I44): " +
                             lines[0].trim() };
                }, function (e) {
                    return { status: "skip", detail: "ss unavailable: " + e };
                });
            }
        },
        {
            name: "Vendored client library ownership matches served tree",
            // KNOWN_ISSUES / DEFENSE-LAYER D-13: guacamole-common-js/all.min.js
            // has been found owned differently from the rest of this plugin's
            // served files -- a provenance anomaly (an ad hoc placement outside
            // the normal install pipeline), not a content check. Compares
            // against manifest.json, shipped by the same install.sh PAGE
            // manifest entry, as the reference.
            run: function () {
                var dir = "/usr/share/cockpit/guac-rdp";
                return stSpawn(["/bin/sh", "-c",
                    'printf "LIB=%s\\nREF=%s\\n" ' +
                    '"$(stat -c %U:%G \'' + dir + '/guacamole-common-js/all.min.js\' 2>/dev/null)" ' +
                    '"$(stat -c %U:%G \'' + dir + '/manifest.json\' 2>/dev/null)"'
                ]).then(function (out) {
                    var lib = (/^LIB=(.*)$/m.exec(out) || [])[1] || "";
                    var ref = (/^REF=(.*)$/m.exec(out) || [])[1] || "";
                    if (!lib || !ref)
                        return { status: "skip", detail: "could not stat the served plugin files" };
                    if (lib !== ref)
                        return { status: "fail", detail: "guacamole-common-js/all.min.js is owned " + lib +
                                 ", the rest of the served tree is " + ref };
                    return { status: "pass", detail: "owned " + lib + ", matching the served tree" };
                }, function (e) {
                    return { status: "skip", detail: String(e) };
                });
            }
        },
        {
            name: "Shim files load and validate",
            // docs/SHIMS.md: every shipped shim (shims/*.yaml) and administrator shim (/etc/edy-rdp/shims.d) is validated against
            // schema/shim.json by the broker. A shipped shim that does not load makes the session start fail closed; an invalid
            // administrator file is skipped and named here. Read-only: the broker evaluates nothing and starts nothing.
            run: function () {
                var s = window.GuacSelkiesUI;
                if (!s || !s.shimsReport) return Promise.resolve({ status: "skip", detail: "Selkies is not available on this host" });
                return s.shimsReport().then(function (r) {
                    if (!r || !r.ok) return { status: "skip", detail: "the broker did not answer the shim report" };
                    if (r.engine === false) return { status: "fail", detail: "the shim engine did not start" + (r.yaml === false ? " (python3-yaml is missing)" : "") };
                    var bad = (r.files || []).filter(function (f) { return !f.ok; });
                    var shipped = bad.filter(function (f) { return f.source === "shipped"; });
                    var detail = (r.shims || []).length + " shim(s) loaded from " + (r.files || []).length + " file(s)";
                    if (shipped.length) return { status: "fail", detail: "a SHIPPED shim does not load, sessions will not start: " + shipped.map(function (f) { return f.file + ": " + f.error; }).join("; ") };
                    if (bad.length) return { status: "fail", detail: detail + "; skipped: " + bad.map(function (f) { return f.file + ": " + f.error; }).join("; ") };
                    return { status: "pass", detail: detail };
                }, function (e) { return { status: "skip", detail: String(e && e.message || e) }; });
            }
        },
        {
            name: "cockpit-guac-rdp group exists with expected membership",
            run: function () {
                return stSpawn(["/bin/sh", "-c",
                    'getent group cockpit-guac-rdp >/dev/null 2>&1 && exists=yes || exists=no; ' +
                    'printf "EXISTS=%s\\nGROUPS=%s\\n" "$exists" "$(id -nG edy-relay 2>/dev/null)"'
                ]).then(function (out) {
                    var exists = (/^EXISTS=(.*)$/m.exec(out) || [])[1];
                    var groups = (/^GROUPS=(.*)$/m.exec(out) || [])[1] || "";
                    if (exists !== "yes")
                        return { status: "fail", detail: "the cockpit-guac-rdp group does not exist" };
                    if ((" " + groups + " ").indexOf(" cockpit-guac-rdp ") === -1)
                        return { status: "fail", detail: "edy-relay is not a member of cockpit-guac-rdp " +
                                 "(has: " + (groups || "no groups -- user missing?") + ")" };
                    return { status: "pass", detail: "group exists; edy-relay is a member" };
                }, function (e) {
                    return { status: "skip", detail: String(e) };
                });
            }
        }
    ];

    var stRunning = false;

    function runSelfTests() {
        if (stRunning) return;
        stRunning = true;
        var btn = $("run-tests"), body = $("selftests-body"), sum = $("selftests-summary");
        btn.disabled = true;
        sum.className = "status";
        sum.textContent = "Running " + SELF_TESTS.length + " checks...";
        body.innerHTML = "";

        var cells = SELF_TESTS.map(function (t) {
            var tr = document.createElement("tr");
            var name = document.createElement("td");
            name.textContent = t.name;
            var res = document.createElement("td");
            var pill = document.createElement("span");
            pill.className = "st-pill st-run";
            pill.textContent = "running";
            res.appendChild(pill);
            var detail = document.createElement("td");
            detail.className = "muted";
            detail.textContent = "";
            tr.appendChild(name); tr.appendChild(res); tr.appendChild(detail);
            body.appendChild(tr);
            return { pill: pill, detail: detail };
        });

        var tally = { pass: 0, fail: 0, skip: 0 };

        // Sequential, not parallel: these read shared host state, and a
        // predictable order makes a screenshot of this table diffable against
        // the last time someone ran it.
        var chain = cockpit.resolve();
        SELF_TESTS.forEach(function (t, i) {
            chain = chain.then(function () {
                return t.run().catch(function (e) {
                    return { status: "fail", detail: "check raised: " + e };
                }).then(function (r) {
                    var st = (r && r.status) || "fail";
                    tally[st] = (tally[st] || 0) + 1;
                    cells[i].pill.className = "st-pill st-" + st;
                    cells[i].pill.textContent = st;
                    cells[i].detail.textContent = (r && r.detail) || "";
                });
            });
        });

        chain.then(function () {
            var parts = [tally.pass + " passed"];
            if (tally.fail) parts.push(tally.fail + " failed");
            if (tally.skip) parts.push(tally.skip + " skipped");
            sum.textContent = parts.join(", ") + ".";
            sum.className = "status " + (tally.fail ? "err" : "ok");
            btn.disabled = false;
            stRunning = false;
        });
    }

    // ---- saved Selkies defaults (selkies-defaults.js, schema/selkies-defaults.json; docs/SELKIES.md "Saved defaults") ----------
    // Precedence on the Session form: URL hash value > a choice made in this page visit > saved default > last-used > built-in.
    var DEFAULT_CONTROLS = [        // the form fields a saved default can fill: hash/control key, schema name, element
        { key: "comp", name: "companion", id: "opt-companion", check: true }, { key: "clip", name: "clipboard", id: "opt-clipboard", check: true },
        { key: "openin", name: "open_in", id: "opt-openin" }, { key: "hp", name: "hide_pause_after", id: "opt-hidepause" },
        { key: "cn", name: "connection", id: "opt-connection" }, { key: "tr", name: "transport", id: "opt-transport" },
        { key: "keep", name: "keep", id: "opt-keep", check: true, timer: true }, { key: "tdisc", name: "tdisc", id: "t-disc", timer: true },
        { key: "tinput", name: "tinput", id: "t-input", timer: true }, { key: "tlife", name: "tlife", id: "t-life", timer: true }
    ];
    var defaults = null;            // {own, store, state} once loaded; null = no Selkies defaults on this page
    var defaultsLayer = null, defaultsUi = null, pendingTab = null;
    function defaultControl(key) { return DEFAULT_CONTROLS.filter(function (c) { return c.key === key; })[0] || null; }
    function savedControlValues() {
        var out = {}, v = defaults ? defaults.state.values.session : {};
        DEFAULT_CONTROLS.forEach(function (c) {
            if (Object.prototype.hasOwnProperty.call(v, c.name)) out[c.key] = c.check ? (v[c.name] ? "1" : "0") : String(v[c.name]);
        });
        return out;
    }
    // Put the saved defaults on the form while it describes a Selkies desktop (and take them back when it does not).
    // Nothing is touched while a session is live; `starting` is selkies-ui asking during its own connect.
    var applyingDefaults = false;
    function applyDefaultsToForm(starting) {
        if (!defaults || !defaultsLayer || applyingDefaults) return;
        var sk = window.GuacSelkiesUI;
        if (!sk || (!starting && (client || selkiesActive()))) return;
        var on = !!(sk.usable && sk.usable()) && $("target").value === "isolated" && !!$("streaming") && $("streaming").value === "selkies";
        var saved = savedControlValues();
        var form = DEFAULT_CONTROLS.filter(function (c) { return !c.timer; }).map(function (c) { return c.key; });
        var timers = DEFAULT_CONTROLS.filter(function (c) { return c.timer; }).map(function (c) { return c.key; });
        applyingDefaults = true;
        defaultsLayer.apply(saved, on, form);
        defaultsLayer.apply(saved, on && !(sk.desktopRunning && sk.desktopRunning()), timers);
        applyingDefaults = false;
        if ($("target").value) sk.refresh($("target").value);     // notes, the companion's set-up box and the timers follow the values
        syncPassthroughFlags();
    }
    function createDefaultsLayer() {
        return window.GuacSelkiesDefaults.createLayer({
            get: function (key) { var c = defaultControl(key), e = $(c.id); return c.check ? (e.checked ? "1" : "0") : e.value; },
            set: function (key, v) { var c = defaultControl(key), e = $(c.id); if (c.check) e.checked = v === "1"; else e.value = v; },
            can: function (key, v) {
                var c = defaultControl(key), e = $(c.id);
                if (!e) return false;
                if (!e.options) return true;
                return Array.prototype.some.call(e.options, function (o) { return o.value === v && !o.disabled; });
            }
        });
    }
    // The file and its schema. Never rejects and never holds the page up for long: no defaults is a normal answer.
    function loadDefaults() {
        var D = window.GuacSelkiesDefaults;
        if (!D || typeof cockpit === "undefined" || !cockpit.file || !cockpit.user) return Promise.resolve(null);
        var work = window.GuacSessionForm.loadAll(["schema/selkies-defaults.json", "schema/session-types.json"]).then(function (r) {
            var own = r["edy-rdp:schema:selkies-defaults"], session = r["edy-rdp:schema:session-types"];
            var store = D.createStore(cockpit, own, session);
            return store.load().then(function (state) { return { own: own, session: session, store: store, state: state }; });
        });
        var late = new Promise(function (ok) { setTimeout(function () { ok(null); }, 4000); });
        return Promise.race([work, late]).catch(function () { return null; });
    }
    function setupDefaults() {
        if (!defaults) return;
        defaultsLayer = createDefaultsLayer();
        DEFAULT_CONTROLS.forEach(function (c) {
            var el = $(c.id); if (!el) return;
            var v = hashParam(c.key);
            if (v !== null && !c.timer) defaultsLayer.fromUrl(c.key, v);
            ["change", "input"].forEach(function (t) { el.addEventListener(t, function (ev) { if (ev.isTrusted) defaultsLayer.choose(c.key); }); });
        });
    }
    function mountDefaults() {
        var root = $("selkies-defaults-root"), sk = window.GuacSelkiesUI;
        if (defaultsUi) { defaultsUi.shown(); return; }
        if (!defaults) { root.textContent = "The saved defaults could not be loaded. Reload the page to try again."; return; }
        defaultsUi = window.GuacSelkiesDefaults.mount({
            root: root, own: defaults.own, session: defaults.session, store: defaults.store, state: defaults.state,
            confirm: function (t) { return window.confirm(t); },
            modeInfo: function () { return sk && sk.modeInfo ? sk.modeInfo() : null; },
            copy: function () { return sk && sk.readStreamSettings ? sk.readStreamSettings() : null; },
            onSaved: function (values) { defaults.state = Object.assign({}, defaults.state, { values: values }); applyDefaultsToForm(); saveControls(); }
        });
    }
    function showSelkiesTab() {          // the tab exists only where Selkies is installed (the probe answers that)
        var sk = window.GuacSelkiesUI, t = $("tab-selkies");
        if (!t) return;
        t.hidden = !(sk && sk.installed && sk.installed());
        if (!t.hidden && pendingTab === "selkies") selectTab("tab-selkies");
        pendingTab = null;
    }

    // Tab names as they appear in the URL hash (?tab=connect etc.) -- the main
    // page only; pop-outs never show tabs at all (html.monitor .tabs is
    // display:none), so this never runs there.
    var TAB_NAMES = ["connect", "apps", "sessions", "selkies", "deskui", "deps", "update", "selftests", "architecture"];
    function selectTab(id) {
        var name = id.replace(/^tab-/, "");
        if (name === "selkies" && $("tab-selkies") && $("tab-selkies").hidden) { name = "connect"; id = "tab-connect"; }
        var sd = $("panel-selkies");
        if (name !== "selkies" && sd && !sd.hidden && defaultsUi && defaultsUi.dirty()) {          // unsaved changes: ask before leaving
            if (!window.confirm("The Selkies defaults have unsaved changes. Leave the tab and drop them?")) return;
            defaultsUi.discard();
        }
        if (name === "selkies") mountDefaults();
        TAB_NAMES.forEach(function (n) {
            var t = $("tab-" + n), pan = $("panel-" + n);
            if (!t || !pan) return;
            var on = n === name;
            t.classList.toggle("active", on); pan.hidden = !on;
        });
        if (id === "tab-sessions") renderSessions();
        if (id === "tab-apps" && window.GuacAppsUI) window.GuacAppsUI.show();
        if (id === "tab-deskui") renderDeskUi();
        if (id === "tab-deps") renderDeps();
        if (id === "tab-update") renderUpdate();
        // Reflect the active tab in the URL, the same way URL_CONTROLS persists
        // Session/Resolution/etc: rewritten via writeHash() (replaceState, so no
        // navigation/history spam) so the tab survives a refresh and is
        // bookmarkable/shareable, preserving any other hash segment (mode
        // tokens, controls).
        var keep = [];
        _hashSegments().forEach(function (seg) { if (_segKey(seg) !== "tab") keep.push(seg); });
        keep.push("tab=" + name);
        writeHash("#" + keep.join("&"));
    }

    // ---- toggle/selector persistence -----------------------------------------
    // The connect-bar controls (Session, Resolution, Scale, Clipboard, Sound) are
    // written into the location hash on change and re-applied on load, so a browser
    // refresh -- and a freshly opened pop-out/monitor window -- keeps the chosen
    // settings instead of snapping back to defaults. Credentials (username/password/
    // host) are DELIBERATELY never persisted. The control params sit AFTER any mode
    // token (#seat / #monitor=N), which is preserved on every write, so the existing
    // mode detection still matches. We also mirror to localStorage: the plugin runs
    // inside Cockpit's shell iframe, where the raw hash may not survive a full-page
    // refresh, so localStorage is the guaranteed restore; the hash is what makes the
    // choice visible, shareable, and inheritable by the pop-out windows.
    var URL_CONTROLS = [
        { key: "target", id: "target",        kind: "select" },
        { key: "stream", id: "streaming",     kind: "select" },
        { key: "comp",   id: "opt-companion", kind: "check"  },
        { key: "res",    id: "resolution",    kind: "select" },
        { key: "scale",  id: "scale",         kind: "select" },
        { key: "clip",   id: "opt-clipboard", kind: "check"  },
        { key: "audio",  id: "opt-audio",     kind: "check"  },
        { key: "xmouse", id: "opt-xmouse",    kind: "check"  },
        { key: "trace",  id: "opt-trace",     kind: "check"  },
        { key: "openin", id: "opt-openin",    kind: "select" },
        { key: "hp",     id: "opt-hidepause", kind: "select" },
        { key: "cn",     id: "opt-connection", kind: "select" },
        { key: "tr",     id: "opt-transport",  kind: "select" }
    ];
    var CONTROLS_LS_KEY = "edy-rdp-controls";
    // history.replaceState() changes location.hash but does NOT fire a
    // "hashchange" event -- only a real hash-navigation does (a bare
    // `location.hash = x` assignment, a same-page anchor click, back/forward).
    // Cockpit's OWN shell-sync depends entirely on that event: decompiling the
    // installed /usr/share/cockpit/base1/cockpit.js shows its `location`
    // getter/setter and a `window.addEventListener("hashchange", ...)` handler
    // that calls `cockpit.hint("location", {hash})` to tell the shell (over
    // the iframe<->parent "cockpit1" transport) what the embedded page's
    // current location is, which is what makes the shell mirror it into the
    // VISIBLE browser address bar. Without firing that event ourselves,
    // replaceState silently updates this document's own location.hash while
    // the address bar the user actually sees never moves -- exactly what was
    // reported ("the url stays on tab=connect"). replaceState is kept (a bare
    // assignment would push a new history entry per change, the "history
    // spam" the comment below used to warn against); we just also dispatch
    // the event by hand so Cockpit's listener notices.
    function writeHash(newHash) {
        try { history.replaceState(history.state, "", newHash); } catch (e) { /* ignore */ }
        try { window.dispatchEvent(new Event("hashchange")); } catch (e) { /* ignore */ }
    }
    function _hashSegments() {
        var h = location.hash.replace(/^#/, "");
        return h ? h.split("&") : [];
    }
    function _segKey(seg) { var i = seg.indexOf("="); return i < 0 ? seg : seg.slice(0, i); }
    function hashParam(key) {
        var segs = _hashSegments();
        for (var i = 0; i < segs.length; i++) {
            if (_segKey(segs[i]) === key) {
                var eq = segs[i].indexOf("=");
                return eq < 0 ? "" : decodeURIComponent(segs[i].slice(eq + 1));
            }
        }
        return null;
    }
    function _controlValue(c) {
        var el = $(c.id); if (!el) return null;
        return c.kind === "check" ? (el.checked ? "1" : "0") : el.value;
    }
    // "key=val&key=val" for the current controls -- used to seed a pop-out URL.
    function controlHashSuffix() {
        return URL_CONTROLS.map(function (c) {
            var v = _controlValue(c);
            return v === null ? null : c.key + "=" + encodeURIComponent(v);
        }).filter(Boolean).join("&");
    }
    function _applyControl(c, v) {
        if (v === null || v === undefined) return;
        var el = $(c.id); if (!el) return;
        if (c.kind === "check") { el.checked = (v === "1"); return; }
        for (var i = 0; i < el.options.length; i++) {   // only adopt an offered value
            if (el.options[i].value === v) { el.value = v; return; }
        }
    }
    // Restore controls: an explicit hash param (a shared link or a pop-out URL) wins;
    // otherwise fall back to the last localStorage snapshot.
    function loadControls() {
        var stored = {};
        try { stored = JSON.parse(localStorage.getItem(CONTROLS_LS_KEY) || "{}") || {}; }
        catch (e) { stored = {}; }
        URL_CONTROLS.forEach(function (c) {
            var v = hashParam(c.key);
            if (v === null && Object.prototype.hasOwnProperty.call(stored, c.key)) v = stored[c.key];
            _applyControl(c, v);
        });
        if ($("scale")) scaleMode = $("scale").value || "fit";
        syncPassthroughFlags();
    }
    // Persist controls on change: rewrite the hash (preserving any mode token)
    // via writeHash() -- no reload, no history spam, but the Cockpit shell
    // DOES see it (see writeHash's comment) -- and snapshot to localStorage.
    function saveControls() {
        if (applyingDefaults) return;
        var keep = [], controlKeys = URL_CONTROLS.map(function (c) { return c.key; }), vals = {};
        _hashSegments().forEach(function (seg) {
            if (controlKeys.indexOf(_segKey(seg)) < 0) keep.push(seg);   // keep mode token(s)
        });
        URL_CONTROLS.forEach(function (c) {
            var v = _controlValue(c); if (v === null) return;
            v = hashControlValue(c.key, v, controlHold, !!POPOUT_APP);
            vals[c.key] = defaultsLayer && defaultControl(c.key) ? defaultsLayer.lastUsed(c.key, v) : v;
            // a field a saved default can fill goes into the hash only when a link set it or the user chose it, so a reload shows the default
            if (defaultsLayer && c.key in savedControlValues() && !defaultsLayer.explicit(c.key)) return;
            keep.push(c.key + "=" + encodeURIComponent(v));
        });
        writeHash("#" + keep.join("&"));
        if (POPOUT_APP) return;   // an application window does not rewrite the main page's remembered choices
        try { localStorage.setItem(CONTROLS_LS_KEY, JSON.stringify(vals)); } catch (e) { /* ignore */ }
    }
    // The source/streaming the page was loaded with, kept in the hash until the Selkies probe has answered (see hashControlValue).
    var controlHold = null;
    function probeReady() {
        return window.GuacSelkiesUI && window.GuacSelkiesUI.whenProbed ? window.GuacSelkiesUI.whenProbed() : Promise.resolve();
    }
    function releaseControlHold() {
        var h = controlHold; controlHold = null;
        var sk = window.GuacSelkiesUI, ok = !!(sk && sk.usable && sk.usable());
        if (ok && $("streaming") && (POPOUT_APP || (h && h.stream === "selkies" && (h.target || $("target").value) === "isolated"))) {
            $("target").value = "isolated";
            $("streaming").value = "selkies";
            $("streaming").dispatchEvent(new Event("change"));   // selkies-ui remembers the engine per target; saveControls writes it
            refreshUi();
        }
        applyDefaultsToForm();
        saveControls();
        showSelkiesTab();
    }

    var sessionForm = null;   // the Session form engine (sessionform.js + schema/session-types.json), created before the page starts
    function startPage() {
        $("tab-connect").addEventListener("click", function () { selectTab("tab-connect"); });
        $("tab-apps").addEventListener("click", function () { selectTab("tab-apps"); });
        $("tab-selkies").addEventListener("click", function () { pendingTab = null; selectTab("tab-selkies"); });
        window.addEventListener("beforeunload", function (ev) { if (defaultsUi && defaultsUi.dirty()) { ev.preventDefault(); ev.returnValue = ""; } });
        $("tab-sessions").addEventListener("click", function () { selectTab("tab-sessions"); });
        $("tab-deskui").addEventListener("click", function () { selectTab("tab-deskui"); });
        $("tab-deps").addEventListener("click", function () { selectTab("tab-deps"); });
        $("tab-update").addEventListener("click", function () { selectTab("tab-update"); });
        $("tab-selftests").addEventListener("click", function () { selectTab("tab-selftests"); });
        $("tab-architecture").addEventListener("click", function () { selectTab("tab-architecture"); });
        $("run-tests").addEventListener("click", runSelfTests);
        $("refresh").addEventListener("click", renderSessions);
        // Desktop UI panel
        $("deskui-refresh").addEventListener("click", renderDeskUi);
        $("deskui-confirm").addEventListener("input", deskuiSyncButtons);
        $("deskui-enable").addEventListener("click", function () { deskuiAction("enable"); });
        $("deskui-start").addEventListener("click", function () { deskuiAction("start"); });
        $("deskui-disable").addEventListener("click", function () { deskuiAction("disable"); });
        $("deskui-stop").addEventListener("click", function () { deskuiAction("stop"); });
        // Dependencies panel
        $("deps-refresh").addEventListener("click", renderDeps);
        $("deps-confirm").addEventListener("input", depsSyncButtons);
        $("deps-rollback").addEventListener("click", depsRollbackAction);
        $("deps-diff-close").addEventListener("click", function () { $("deps-diff-wrap").hidden = true; });
        $("deps-tracked-only").addEventListener("change", function () {
            depsTrackedOnly = $("deps-tracked-only").checked;
            renderDepsPackages();
        });
        // Update panel
        $("update-check").addEventListener("click", updateCheckAction);
        $("update-confirm").addEventListener("input", updateSyncButtons);
        $("update-apply").addEventListener("click", updateApplyAction);
        $("update-rollback").addEventListener("click", updateRollbackAction);
        var perm = cockpit.permission({ admin: true });
        perm.addEventListener("changed", function () { isAdmin = !!perm.allowed; refreshUi(); updateSyncButtons(); });
        isAdmin = !!perm.allowed;
        controlHold = {};
        ["target", "stream"].forEach(function (k) { var v = hashParam(k); if (v !== null) controlHold[k] = v; });
        loadControls();   // restore persisted toggles/selectors BEFORE any auto-connect
        setupDefaults();  // saved Selkies defaults: listeners first, so a user's change is known before the form reacts to it
        applyClipboardDefault($("target").value);   // per-scenario Clipboard default beats the generic restored value (I76)
        // Session, Streaming, Sign in and the companion toggle drive the other fields: the form reports each change
        sessionForm.bind(function () { refreshUi(); });
        $("target").addEventListener("change", function () { if (!client) applyClipboardDefault($("target").value); });
        // the Connect click is the user gesture: start the audio context and ask for clipboard-read now
        trackClipboardPermission();
        $("go").addEventListener("click", function () {
            unlockMediaFromGesture();
            applyDefaultsToForm();
            // Session field "Open in: Pop-out window" for a Selkies desktop: Connect opens the desktop pop-out (the existing one: it
            // asks for the session first) instead of connecting in this page. window.open runs here, inside the click.
            if (desktopPopoutClick()) return;
            if (SEAT_MODE) {
                var dlg = $("sessioncard");
                seatFresh = false;
                if (!seatMediaStarted) { seatMediaStarted = true; startPopoutMedia(); }
                if (!POPOUT_APP) document.title = "Physical Monitor \u2014 " + location.hostname;
                if (seatSwitchPending()) { switchSeatSource(currentSeatSource()); if (dlg && dlg.open) dlg.close(); return; }
                rememberSeatChoice();
                if (dlg && dlg.open) dlg.close();
            }
            connect();
        });
        $("numlock").addEventListener("click", function () { toggleSessionLock("NumLock"); });
        // Sound / Clipboard passthrough toggles gate LIVE, during a session.
        $("opt-clipboard").addEventListener("change", function () {
            clipboardOn = $("opt-clipboard").checked;
            saveClipPref(client && activeKey ? activeKey : $("target").value, clipboardOn);
            trace("clipboard", "toggle -> " + (clipboardOn ? "on" : "off"));
            if (client) setStatus(clipboardOn ? "Clipboard passthrough on." : "Clipboard passthrough off.");
        });
        $("opt-xmouse").addEventListener("change", function () {
            xmouseOn = $("opt-xmouse").checked; xmWheelAccum = 0;
            if (client) setStatus(xmouseOn ? "Extra mouse buttons on." : "Extra mouse buttons off.");
        });
        $("opt-audio").addEventListener("change", function () {
            soundOn = $("opt-audio").checked;
            trace("sound", "toggle -> " + (soundOn ? "on" : "off"));
            applySoundGate();
            // enable-audio is negotiated at connect, so toggling Sound live
            // reconnects the same scenario to add/drop the audio channel.
            if (client && activeKey) {
                setStatus(soundOn ? "Enabling sound…" : "Muting sound…");
                trace("sound", "toggle reconnect: dropping and re-establishing " + activeKey + " to renegotiate enable-audio");
                greeterFollowArmed = false;
                teardown(true);
                window.setTimeout(function () { connect(activeKey); }, 80);
            }
        });
        if ($("opt-trace")) {
            $("opt-trace").addEventListener("change", function () {
                traceOn = $("opt-trace").checked;
                // The one line that always prints regardless of the flag it is
                // about to flip, so turning tracing ON confirms it took effect and
                // turning it OFF leaves a clear "logging stops here" marker.
                (console.debug || console.log).call(console, "[guac-rdp:trace] " + (traceOn ? "enabled" : "disabled"));
            });
        }
        syncPassthroughFlags();
        $("scale").addEventListener("change", function () {
            scaleMode = $("scale").value; applyScale();
        });
        // Resolution is fixed at connect, so changing it live reconnects the session
        // (same scenario) at the new geometry. Idle -> applies on the next connect.
        $("resolution").addEventListener("change", function () {
            if (client && activeKey) {
                setStatus("Applying resolution…");
                greeterFollowArmed = false;
                teardown(true);
                window.setTimeout(function () { connect(activeKey); }, 80);
            }
        });
        // Persist every toggle/selector to the URL hash + localStorage on change, so
        // a refresh (and any pop-out window) keeps the chosen settings.
        URL_CONTROLS.forEach(function (c) {
            var el = $(c.id); if (el) el.addEventListener("change", saveControls);
        });
        ["target", "streaming"].forEach(function (id) {   // the user picked: what the page was loaded with no longer applies
            var el = $(id); if (el) el.addEventListener("change", function (ev) { if (ev.isTrusted) controlHold = null; });
        });
        // On resize, re-fit and re-sync the pointer mapping. applyScale() recomputes
        // curScale (fit follows the window; a pinned factor stays put) and the mouse
        // handler divides by it, so the pointer stays aligned. Debounced so a drag-
        // resize does not thrash display.scale(). A trailing rAF settles the final
        // layout before the last recompute.
        var resizeTimer = null;
        window.addEventListener("resize", function () {
            if (resizeTimer) clearTimeout(resizeTimer);
            resizeTimer = setTimeout(function () {
                resizeTimer = null;
                applyScale();
                if (typeof requestAnimationFrame === "function") requestAnimationFrame(applyScale);
            }, 60);
        });
        $("stop").addEventListener("click", function () {
            // Disconnect ONLY. Do NOT send control "terminate": that deletes the
            // session's registry entry, so the reaper sees no isolated sessions and
            // tears the persistent desktop down within its next tick — which broke
            // the "reissue the same desktop on reconnect" contract. The graceful
            // guac disconnect (teardown) closes the CONNECTION; the desktop stays
            // reconnectable until the session TTL. Explicit desktop kill remains
            // available via the Sessions tab's Terminate button.
            if (window.GuacSelkiesUI && window.GuacSelkiesUI.active()) { window.GuacSelkiesUI.disconnect(); return; }
            setStatus("Disconnecting…");
            greeterFollowArmed = false;
            teardown(false);
        });
        $("addmon").addEventListener("click", openMonitorWindow);
        $("popout").addEventListener("click", openSeatWindow);
        window.GuacPopoutClose.install({ popout: !!(SEAT_MODE || MONITOR_MODE || POPOUT_APP) });   // the opener side of "close this pop-out" (popout-close.js)
        if (window.GuacSelkiesUI) window.GuacSelkiesUI.init({
            $: $, setStatus: setStatus, form: sessionForm,
            capture: { toast: showToast, locked: captureLocked, captured: function () { showToast(CAPTURE_TEXT); }, keyLock: kbLockEscape, keyUnlock: kbUnlock, esc: escValues, CLICK_TEXT: CAPTURE_CLICK_TEXT },
            setBusy: function (b) { setConnButtons(b ? "busy" : "idle"); if (!b) applyDefaultsToForm(); },
            streamDefaults: function () { return defaults ? window.GuacSelkiesDefaults.seeds(defaults.own, defaults.state.values.stream) : []; },
            timerDefaults: function () {
                var v = defaults ? defaults.state.values.session : {};
                return ["keep", "tdisc", "tinput", "tlife"].some(function (k) { return Object.prototype.hasOwnProperty.call(v, k); });
            },
            applyDefaults: applyDefaultsToForm,
            onProbe: function () { showSelkiesTab(); applyDefaultsToForm(); },     // releaseControlHold rewrites the hash
            idleToast: showActionToast,
            popoutApp: function () { return POPOUT_APP; },
            clipboardOn: function () { var e = $("opt-clipboard"); return !e || e.checked; },                                                  // the session's Clipboard setting (#opt-clipboard / URL clip=): off = no clipboard bridge either way
            isPopout: function () { return !!(SEAT_MODE || POPOUT_APP); },                                  // a window of its own (desktop or application): the stream-delay adapters apply
            transport: function () { var e = $("opt-transport"); return e ? e.value : null; },              // session field transport (websocket | webrtc), sent with the start request
            connection: function () { var e = $("opt-connection"); return e ? e.value : null; },          // session field connection (adaptive | lan), sent with the start request
            hidePauseAfter: function () { var e = $("opt-hidepause"); return e ? e.value : null; },        // session field hide_pause_after (seconds; -1 never, 0 at once)
            appBarHost: function () { return POPOUT_APP ? $("appbar-host") : null; },          // the application bar lives in the pop-out's menu panel, nowhere else
            showApps: function () { selectTab("tab-apps"); },
            appToast: function (text) { showToast(text); },
            setSid: function (sid) {                            // the window now shows exactly this session: a refresh keeps it
                if (!POPOUT_APP) return;
                POPOUT_APP.sid = sid || null;
                var keep = _hashSegments().filter(function (seg) { return _segKey(seg) !== "sid"; });
                if (sid) keep.push("sid=" + encodeURIComponent(sid));
                writeHash("#" + keep.join("&"));
            },
            appEnded: function (text, relaunch, closeIt) {       // the session this window showed has ended and the browser kept the window: say so, offer Close window / a fresh start
                setStatus(text, "err");
                var t = showActionToast("app-ended", text, "Launch again", function () { t.close(); relaunch(); });
                if (closeIt) {
                    var cb = document.createElement("button"); cb.type = "button"; cb.className = "sec"; cb.textContent = "Close window";
                    cb.addEventListener("click", function () { closeIt(); });
                    var host = document.querySelector('#idle-toasts [data-key="app-ended"]'); if (host) host.appendChild(cb);
                }
            },
            applySession: applyAppSession,
            appOpenIn: function (id) { return window.GuacAppsUI && window.GuacAppsUI.openInFor ? window.GuacAppsUI.openInFor(id) : "popout"; },
            appBlocked: function (text, retry) {                // the pop-up blocker refused the window: say so, with a button that is a fresh gesture
                setStatus(text, "err");
                var t = showActionToast("app-blocked", text, "Open window", function () { t.close(); retry(); });
            }
        });
        probeReady().then(releaseControlHold);   // registered before the pop-out auto-connect below, so it runs first
        if (window.GuacAppsUI) window.GuacAppsUI.init({
            showConnect: function () { selectTab("tab-connect"); },
            applySession: applyAppSession
        });
        installCaptureListeners();
        refreshUi();
        setStatus("Idle. Choose a session and connect.");
        // Pop-up modes: #monitor = a fresh virtual monitor (closes with the window);
        // #seat = the physical-seat mirror with a monitor picker (disconnect only).
        if (MONITOR_MODE) enterMonitorMode();
        else if (SEAT_MODE) enterSeatMode();
        else enterConnectMode();
    }

    // The Session form is data: fetch schema/session-types.json (same origin, like the Selkies client files) before
    // the page starts. Without it the form keeps index.html's defaults and says so; nothing is connected for it.
    document.addEventListener("DOMContentLoaded", function () {
        var saved = loadDefaults();
        window.GuacSessionForm.load("schema/session-types.json").then(function (form) {
            sessionForm = form;
            return saved.then(function (d) { defaults = d; startPage(); });
        }, function (e) {
            sessionForm = { setFacts: function () {}, sync: function () { return null; }, bind: function () {}, last: function () { return null; },
                            defaultFor: function () { return false; }, fieldState: function () { return { applies: false }; } };
            startPage();
            setStatus("The Session form definition (schema/session-types.json) could not be loaded: " + (e && e.message ? e.message : e), "err");
        });
    });
})();
