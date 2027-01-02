## 1.27.2.20270102 - 2027-01-02

### Fixed
- **After the nightly door-key rotation a Remote Login could stick at the greeter** (password accepted, desktop never shown) for a user whose remote session was already running. The rotation restarts the system gnome-remote-desktop daemon and the session's handover helper does not re-register by itself; the rotation now waits for each remote session's handover object and restarts that user's `gnome-remote-desktop-handover.service`. KNOWN_ISSUES I130.
- **The door key was written to the journal.** It was passed to `grdctl --system rdp set-credentials` in argv, and grdctl's pkexec logs the command line. It now goes in on stdin (also the isolated session's gate credential). The rotation needs gnome-remote-desktop 47 or newer and refuses to rotate otherwise. Keys of earlier rotations remain in the journal; each is replaced by the next rotation.

## 1.27.1.20261229 - 2026-12-29

### Fixed
- **Selkies in Firefox tore its stream down and reloaded 22 seconds after every connection, for as long as the window stayed open** (in the page and in pop-outs, with every encoder but JPEG). The browser's decoder was working: the client's watchdog never heard of its output, because Firefox decodes in the client's video worker while our sandboxed frame reads the stream on the page (`socket_worker=false`), a combination in which the worker sends no decode report. The frame shell now has the worker report its output (upstream adapter `selkies/0030`). docs/SELKIES.md, "Decoder watchdog and fallback".
- **A browser that really cannot decode an encoder no longer loops.** The client's crash count and fallback encoder were lost with the frame's reload, so the saved encoder came back every time. The page now keeps them in memory for the life of the window (`selkies/0031`), the next frame starts on the encoder that works (H.264, after a third crash JPEG), and the status line says once which encoder is used and why.

## 1.27.0.20261229 - 2026-12-29

### Added
- **A "Selkies" tab for saved default settings** (docs/SELKIES.md, "Saved defaults"), shown where Selkies is installed. "When a desktop starts" (open in, pause when hidden, clipboard, connection, transport, companion account, Keep Running and the three timers) fills the Session window; "Picture and stream" (encoder, frame rate, rate control, bitrate, quality, colour, CPU encoding, JPEG, sound bitrate, resolution, scaling, HiDPI) is written to the Selkies client's storage before it starts, in the page and in pop-outs. "Copy from the open desktop" fills the second group from the running client.
- Stored per Linux user in `~/.config/edy-rdp/selkies-defaults.json` (folder 0700, file 0600, written as the user, never as root), schema `schema/selkies-defaults.json`; read as untrusted input; a second browser's save is detected.
- Precedence: a value in the URL, then a choice made during this page visit, then the saved default, then the last-used value, then the built-in.
- Upstream adapter record `selkies/0029`. With no defaults saved nothing changes.

## 1.26.2.20261229 - 2026-12-29

### Fixed (WebRTC transport, robustness)
- **Forged packets no longer starve consent checks.** All flows of a session shared one 20/s STUN budget charged before the signature check. MESSAGE-INTEGRITY is now verified first; only failures are budgeted, verified STUN and media have separate limits.
- **Replay of a later consent check** from another source port opened a second flow (only a flow's first transaction id was remembered). Every verified check is now remembered in a 256 KiB Bloom filter per session.
- **`status` stays under the broker's 64 KiB limit:** unexpected STUN types are counted by name up to 8 per port, then as `other`.
- **A desktop that ends while it is being registered or renewed** is no longer (re)registered; the broker rechecks under the forwarder lock and releases.
- **Desktops adopted after a broker restart are renewed** (by port; no credential is stored on disk). If the forwarder lost the registration too, reconnecting the page restores it (docs/SELKIES.md).
- **Switching to WebSocket restarts the no-input clock**, so a sweep during the switch cannot end the desktop.
- **`deploy.sh --with-webrtc`** checks `EDY_RDP_WEBRTC_LISTEN_ADDRS` / `_CLIENT_NETS` in pre-flight, before anything changes. A failure while enabling no longer skips the firewall refresh and the later steps; the deploy finishes them and then reports `DEPLOY FAILED`.

## 1.26.1.20261229 - 2026-12-29

### Fixed
- **A real (root) `./deploy.sh` of 1.26.x died in `install.sh` with `unrendered placeholder in hardening/edy-rdp-webrtc.nft`.** `@FWD_UID@` in that file is filled at load time by `edy-rdp-webrtc-net`; the installer now places it as shipped. Staged (`DESTDIR`) runs missed it because they only reported leftover placeholders; they now excuse `@RELAY_UID@` alone.

## 1.26.1.20261228 - 2026-12-28

### Review fixes (before anything was enabled anywhere)
- **Registrations are renewed** at a third of their lifetime while the session lives, and **registered again** after a forwarder restart (checked every 10 s, credentials kept in memory only); media used to die at exactly 60 minutes. A stale registration of a port is replaced (not `conflict`), registrations of vanished desktops are released at broker start, a port is reusable only after the forwarder acknowledged its release, and a socket that outlives the switch to WebSocket quarantines its port.
- **Mux-port ownership:** before registering, the broker reads `/proc/net/udp`: the socket on the host-only address must be the desktop's own Selkies (a local user squatting the port is refused; ports a user holds are never handed out); a failed bind is visible (audit reason, page offers WebSocket).
- **No port leak:** a WebRTC start gives its port back on every path (refused, failed, exception); two WebRTC desktops per user at most.
- **The no-input timer no longer ends a WebRTC desktop in use** (input is invisible to the host); the Session window says so.
- **Addresses are re-read from the .env per plan** (no broker restart, which cut every stream).
- `sdp_ice` survives a nested document; mute reaches elements created after Mute.
- **Audio and clipboard over WebRTC now work** (measured; see docs/SELKIES.md): clipboard both ways via the data channel with the 0016 safeguards; the old "does not work" known gap is gone.

### Added (the opt-in WebRTC transport; default stays WebSocket; needs 1.26.0 and `deploy.sh --with-webrtc`)
- **Session field "Transport" (`websocket` | `webrtc`), Selkies desktop only, URL control `tr=`.** WebRTC sends picture, sound and input as UDP straight to the host for a client that opened Cockpit directly on one of the host's own addresses; only the signalling uses the WebSocket. Disabled, with the reason under it, behind a front door or any name, for a client the host does not serve, or where the forwarder is off. Applies at desktop start; a running desktop keeps its transport.
- **The broker decides, not the page** (`selkies/edy_rdp_webrtc_plan.py`): the client address is the `RemoteHost` of the caller's own Cockpit login (logind, via `SO_PEERCRED`), the listen address is what the kernel answers that client from (asked of the forwarder), the port is the broker's own; the page's host name is only a hint that can switch the transport off. The forwarder accepts a flow only from that one client IP. The ICE ufrag/password in Selkies' SDP are registered with the forwarder before the frame is passed on; a desktop's end releases the port.
- **Start helper:** `prepare <uid> <connection> <transport> <port> <ip>` (validated), `<uid>.env` and a server-less `<uid>.rtc.json`; `run` passes `--mode=webrtc --enable-dual-mode=true --webrtc-udp-mux-port --webrtc-ice-lite --webrtc-public-ip --webrtc-ignore-interfaces=<all but edywrtc0> --rtc-config-json --stun-host=10.251.79.1`. The 1.25.6 encoder list without `jpeg` (WebSocket-only), H.264 first.
- **Fallback:** if WebRTC does not connect (8 s, failed, lost, or two failed set-ups) the page says so plainly and offers "Use WebSocket instead", which switches the running desktop through Selkies dual mode (`POST /api/switch`) without ending it (the desktop's applications kept their PIDs); if that cannot be done it asks before ending the desktop. Nothing is closed silently.
- **Shell adapters (`selkies/0027`):** the client's `/api/status` and `/api/turn` are answered locally (no ICE server), the WebSocket becomes the signalling one, `RTCPeerConnection` is built with no ICE server and reports its state; in a WebSocket desktop the constructor throws. `webrtc 'block'` was tested and Chromium 151 does not honour it, so it is not used (docs/SELKIES.md).
- **Upstream records:** `0027` (runtime adapter), `0028` (server flags, signalling and switch endpoints).
- Forwarder: control op `route`. `.envdefault`: `EDY_RDP_WEBRTC_PROXY_IPS`.
- **Known gaps** (docs/SELKIES.md): hide-pause is a WebSocket feature; the Esc ladder, cursor shape and the Special keys menu were not exercised over WebRTC.
- Tests: `WebRtcBroker`, `WebRtcPlanner` in `selkies/test_selkies_broker.py`, `tests/js/selkies_webrtc.test.js`, golden `login/desktop+webrtc`; end to end in throwaway network namespaces (Chromium, real broker, start script, Selkies, forwarder in its production sandbox).

## 1.26.0.20261228 - 2026-12-28

### Relay metadata filter (owner requirement)
- The forwarder now checks every datagram in a fixed order, cheapest first, with a counter per reason in `status` and no reply to a drop: registered port, registered client IP, then on a known flow the RFC 7983 first-byte class and length, STUN well-formedness with this session's ufrag and MESSAGE-INTEGRITY (other STUN classes dropped and counted by type), and on an unknown flow only a valid signed Binding request. Rate limits come after the IP check and are per source. docs/SELKIES.md also records the accepted risk of other local accounts.

### Review fixes (same release, before anything was enabled anywhere)
- **nft: only the forwarder may send to the host-only address.** A new output-hook rule drops UDP 34900-34963 to `10.251.79.1` from any uid but the forwarder's static account `edy-rdp-webrtc` (`meta skuid`, rendered by the loader; a uid survives forwarder restarts, a cgroup does not). The unit now runs as that account (not `DynamicUser`); `deploy.sh --with-webrtc` creates it and the loader refuses to load without it. Before: any local user could bind `10.251.79.1` and write straight to another user's Selkies port.
- **Forwarder rate limit:** the source address is checked FIRST and spends nothing; the work budget is per source address:port (plus a large per-port ceiling), so a host flooding the port can no longer lock out the real client. A full flow table evicts its oldest quiet flow (reconnect churn). New control op `renew` (extends a registration without credentials). Remaining: a host on the same segment that spoofs the client's IP from many ports and knows a ufrag can make NEW checks wait (docs/SELKIES.md).

### Added (infrastructure for the opt-in WebRTC transport; nothing uses it yet, and nothing changes on a host that does not enable it)
- **`webrtc/edy_rdp_webrtc_fwd.py` (`edy-rdp-webrtc-fwd`), an unprivileged UDP forwarder.** Listens on UDP 34900-34963 on the host addresses a client opens Cockpit on (`EDY_RDP_WEBRTC_LISTEN_ADDRS`) and forwards, flow by flow, to the host-only address `10.251.79.1` where a Selkies desktop in WebRTC mode will listen. A datagram from a source with no flow is dropped without a reply unless it is a well-formed STUN Binding request for a registered ICE ufrag, with a MESSAGE-INTEGRITY that verifies with that session's ICE password (constant-time compare), from the one client IP registered for the port, whose transaction id was not already accepted from another source. Bounded: 6 flows per session, 96 in all, 16 sessions, 200 unverified datagrams/s per port, 60 s idle expiry, 24 h registration cap. Registrations come only from the root broker over a control socket (`SO_PEERCRED` uid 0, mode 0600 in a 0700 runtime directory); ICE passwords stay in memory and never reach a log, a counter or `status`.
- **`webrtc/edy_rdp_webrtc.py`**: the one place for the numbers (address, interface, ports), the strict STUN parser (length, cookie, attribute overrun, duplicates, attributes after MESSAGE-INTEGRITY, FINGERPRINT), the validators and the control-socket client.
- **`edy-rdp-webrtc-net.service` + `webrtc/edy-rdp-webrtc-net.sh`**: creates the dummy interface `edywrtc0` with `10.251.79.1/32` (IPv6 off) and loads `hardening/edy-rdp-webrtc.nft` (table `inet edy_rdp_webrtc`) with its `fwd_addrs` set filled from the .env, in one nft transaction, table first. The guard drops UDP 34900-34963 to anything but the forwarder (forwarder to Selkies over lo, listed forwarder addresses): fail closed, whatever Selkies binds.
- **`edy-rdp-webrtc-fwd.service`**: `DynamicUser`, no capability, `ProtectSystem=strict`, no home, private /tmp and /dev, `AF_INET AF_UNIX` only, a system-call filter, `MemoryDenyWriteExecute`, `IPAddressDeny=any` with the private networks allowed, `MemoryMax=256M`.
- **`./deploy.sh --with-webrtc`** (opt-in; not in `--all`, not in `--with-units`): refuses without `EDY_RDP_WEBRTC_LISTEN_ADDRS`, then enables both units. A plain deploy only reloads an already active guard. `.envdefault`: `EDY_RDP_WEBRTC_LISTEN_ADDRS=` (empty: off) and `EDY_RDP_WEBRTC_CLIENT_NETS`.
- The UDP range is inside the TCP-only Wayland VNC range that `/etc/sysctl.d/90-edy-rdp-headless.conf` already keeps away from the ephemeral allocator; no sysctl change.
- Tests: `tests/webrtc_test.py` (42: parser malformed/truncated/oversized/wrong-password/replay, forwarder on loopback, control protocol, nft/unit/installer/.env consistency, the net script with recorded `ip`/`nft`), `tests/webrtc_nft_test.sh` (staged install/upgrade/uninstall, and in a private network namespace the real script and table with real datagrams, including a mutation check).

## 1.25.6.20261228 - 2026-12-28

### Changed
- **Selkies Video Settings: the Encoder menu is unlocked.** The start script passed `--encoder=h264enc`, which makes the server send `encoder {allowed:["h264enc"], overridden:true}` and the client draws no Encoder menu. It now passes the list `--encoder=h264enc,h265enc,vp8enc,vp9enc,av1enc,jpeg`: H.264 on the CPU stays the default for every new desktop and single-application session (`--use-cpu=true` unchanged), and the user can switch live. Verified in headless Chromium against a throwaway desktop (menu present, enabled, default H.264; H.264, VP8, VP9, AV1 and JPEG decode a moving picture; H.265 is greyed out by the client in that Chromium and was only checked server-side; switching back recovers). A stored encoder the browser cannot decode or the server does not offer does not leave a black screen. Non-H.264 encoders cost more CPU: see "Encoder choice" in `docs/SELKIES.md`.
- Tests: `EncoderChoice` in `selkies/test_selkies_broker.py`; `tests/golden/modes.json` carries the list in all six modes.

## 1.25.5.20261228 - 2026-12-28

### Added
- **Session field "Connection" (`adaptive` | `lan`), Selkies desktop only.** `adaptive` (default) is today's behaviour. `lan` starts Selkies with `--congestion-control=false --video-bitrate=12000,1000-50000` (fixed 12 Mbit/s, sidebar range 1 to 50 Mbit/s) for wired or good Wi-Fi links where Selkies' congestion control cuts the rate to 200-1500 kbps and shows "Poor connection" although the round trip is at its floor. Flow: `schema/session-types.json` (`connection`), `index.html` (`opt-connection`), URL control `cn=`, `selkies-client.js` `setConnection` (sent with `start`), the broker's allow-list (`CONNECTIONS`, `invalid / bad-connection`), `edy-rdp-selkies-start prepare <uid> <connection>` and `run`'s fixed flag list. Applied at desktop start; applications stay adaptive.
- `docs/SELKIES.md`: why the banner and the cuts appear, that a cut rate is remembered per page for a day and that setting a bitrate in the sidebar resets it, and the Connection profile.
- Tests: `ConnectionProfile` in `selkies/test_selkies_broker.py` (allow-list, helper hand-over, script validation, fixed flag list), `tests/golden/modes.json` gains `login/desktop+connection_lan`, `tests/js/session_form.test.js` and `tests/js/selkies_client.test.js`.

### Measured (no transport change)
- The broker relay (`edy_rdp_selkies_broker.py` `_down`/`_up`) forwards each Selkies message on two blocking threads with no buffering, batching or dropping. Driven with a socketpair at 60 messages per second it adds 0.14 ms (2 kB) and 0.28 ms (60 kB) at p50, 0.4 and 1.3 ms at p99, 1.9 ms at most. The cause of the "Poor connection" cuts seen on edt1 is in the host-to-laptop Wi-Fi TCP path (retransmit bursts, cwnd 1-2), not in this relay; details in the PR.

## 1.25.4.20261228 - 2026-12-28

### Fixed
- **Selkies: the settings sidebar and its dock toggle are back.** The start script passed `--ui-show-sidebar=false`; until 1.25.3 the client never received the server's settings and showed its built-in defaults (sidebar visible), and 1.25.3 made the flag take effect and hid it. It is now `--ui-show-sidebar=true`. The core buttons, the logo and the Files/Apps/Sharing/Gamepads/Webcam/Audio sections stay hidden; Video Settings, Screen, Stats, Clipboard and Shortcuts show.
- Tests: `selkies/test_selkies_broker.py` and `tests/golden/modes.json` follow the flag; `docs/SELKIES.md` updated.

## 1.25.3.20261227 - 2026-12-27

### Fixed
- **Selkies: every Video Settings control except Rate Control was disabled (Encoder, FPS, Bitrate, FullColor, Turbo, Paint-over, CPU encoding).** The mirrored client talks to its own core with `window.postMessage(msg, window.location.origin)`; in the sandboxed opaque-origin frame the browser refuses these (`window.origin` is "null"), and the shell (patch 0015) silently dropped them, pop-out only. The client therefore never received `serverSettings` and disabled the controls. The shell adapter now delivers a self-post whose target is exactly `location.origin` locally, in pop-out and in-page modes: asynchronously (`setTimeout 0`), as a `MessageEvent` with `origin = location.origin`, `source = window`, `data = structuredClone(msg)`. Other targets and cross-window posts are unchanged, and messages from other windows keep their own origin so the client's origin checks still reject them. `selkies-web` stays an unmodified mirror apart from the rebuilt `index.html`/CSP hash.
- Self-post message types that were being lost: every `window.postMessage(..., location.origin)` in the bundles, e.g. core to UI: `serverSettings`, `pipelineStatusUpdate`, `clientRoleUpdate`, `clipboardContentUpdate`, `fileUpload`, `displayRefresh`, `transportAdvice`, `viewerGrants`, `apps`; UI to core: `settings`, `setUseCssScaling`, `setColorScheme`, `setScaleLocally`, `setManualResolution`, `setAntiAliasing`, `setGamepadRumble`, `clipboardUpdateFromUI`, `audioDeviceSelected`, `statsOpen`, `mode`, `toggleDashboard`, `trackpadModeUpdate`.
- Tests: `tests/js/selkies_popout.test.js` (`deliverSelfPost`: async, origin, source, cloned data, non-matching targets). The pop-out harness needs a live Selkies server and was not run.

## 1.25.2.20261227 - 2026-12-27

### Fixed
- **Self-update cache moved to `/run/edy-rdp/state/update-status.json`.** The relay (User=edy-relay) cannot create files in `/run/edy-rdp` (root:cockpit-guac-rdp 0750), so every update check died with a PermissionError traceback from the background thread. `state/` is the edy-relay-owned subdir from `edy-rdp-tmpfiles.conf`. Only the relay and the root apply/rollback scripts (via `selfupdate.CACHE_PATH`) read the file; the page goes through the control socket.
- A cache write failure is now one `warning` line (no traceback), the background thread never raises, and "no releases published yet" is logged at info and still cached as `no_releases`.

## 1.25.1.20261218 - 2026-12-18

- **Esc toast advises how to get a delayed release.** Wherever the toast reports an instant, browser-forced release ("Esc released the mouse (browser)", "Esc leaves fullscreen at once (browser)") it now adds one short line of advice, chosen by feature detection (`navigator.keyboard.lock`, not UA sniffing): no Keyboard Lock (Firefox, Safari) gives "— use Chrome (fullscreen pop-out) to hold Esc instead"; Chromium in a windowed pop-out or the in-page iframe gives "— go fullscreen in a pop-out to hold Esc instead". The Selkies frame cannot see the top window, so the page sends the advice (`tip`: `chrome` / `fullscreen` / none, validated enum) in the existing `esc-policy` message. The toast stays up 4.5 s instead of 2.5 s when it carries advice. Patch record `selkies/0011` symbols updated; `selkies-web/index.html` and its CSP hash rebuilt. Tests: `tests/js/fullscreen_capture.test.js`, `tests/selkies-popout/esc-toast.js`; table in docs/INPUT.md.

## 1.25.0.20261218 - 2026-12-18

Scope (owner 2026-12-18): pop-out windows, both stream types (Guacamole and Selkies). Audit, table and what is browser-controlled: docs/INPUT.md.

- **Esc ladder while the mouse is captured.** A short Esc goes to the remote application; holding **4 s** (`esc_release_mouse_ms`) releases the captured mouse and nothing else; holding **6 s** (`esc_exit_fullscreen_ms`) also leaves fullscreen (`document.exitFullscreen`; for Selkies the frame asks the page with `esc-exit-fs`). Constants in `guac-rdp.js` and `selkies/selkies-shell.js` (not session settings). Replaces the single 1.5 s hold. The Esc keyboard unlock now waits for the key up, so the 4 s release cannot turn into a fullscreen exit through the key repeat.
- **Floating Esc toast** on every Esc keydown while captured or fullscreen: centred just above the display (Guacamole `#esc-toast`) or at the top centre of the stream inside the frame (Selkies), a progress fill for the hold, hidden on key up, `pointer-events:none`, never focused. Text is built from the values in force: "Hold Esc 4 s to release the mouse · 6 s to leave fullscreen". Without the Esc keyboard lock the browser releases at once and no hold is promised ("Esc released the mouse (browser)").
- **Browser-forced hold, reported honestly.** Chromium's own press-and-hold with `keyboard.lock(["Escape"])` is 1.5 s (`kHoldEscapeTime`, exclusive_access_manager.cc / keyboard_lock_controller.cc, read 2026-12-18), leaves fullscreen and drops the pointer lock together, and no page can change or cancel it. So **4 s / 6 s are not reachable in Chrome/Edge**; the toast shows "Hold Esc ~1.5 s to release the mouse and leave fullscreen (browser-controlled)". The page also measures the browser's hold when it fires (`escLearnForced`, kept in `localStorage edyEscForcedMs`) and hands it to the Selkies frame (`esc-policy`). Keeping the lock off Esc gives an instant exit and no short Esc to the remote, so the lock stays.
- **Selkies:** patch record `selkies/0011` rewritten (ladder + toast, symbols `createEscLadder`, `createEscHold`, `escPlan`); `selkies-web/index.html` and its CSP hash rebuilt with `edy-rdp-selkies-client-refresh.py --rebuild`; `scripts/upstream-patches check` OK. New page to frame message `esc-policy` (booleans and bounded numbers only), new frame to page event `esc-exit-fs` (fixed word). The client's own gaming-mode triple-Esc hatch is unchanged (documented).
- **Tests:** `tests/js/fullscreen_capture.test.js` (ladder, toast text per context, page/frame parity, wiring); `tests/selkies-popout/esc-toast.js` (real frame shell in headless Chromium, simulated pointer lock). Not proved: Chromium's own Esc handling (CDP keys bypass it), headed Firefox/Safari.

## 1.24.0.20261215 - 2026-12-15

Scope (owner 2026-12-14: "we are only working from pop-out windows for now"): **Selkies pop-out windows only**; the in-page view is unchanged. Details and the test: docs/SELKIES.md "Pop-out clipboard".

- **Copy and paste, text, both ways, in a pop-out.** The Selkies client runs in a sandboxed opaque-origin frame with no clipboard; the pop-out's top document (the Cockpit origin) does the `navigator.clipboard` I/O and the frame's shell moves the text over the existing MessagePort. *Remote -> local:* a text clipboard change in the session (`clipboard,<b64>`, the chunked `clipboard_start/_data/_finish`, also inside the gzip frame the session uses for texts of 512+ characters) is written with `writeText` when the pop-out is focused, otherwise kept and written on the next focus or click. *Local -> remote:* on paste intent (Ctrl/Cmd+V, Shift+Insert; the Ctrl key and the window focus prefetch) the page reads `readText`, the shell sends `cw,<b64>` (chunks `cws/cwd/cwe` from 192 KiB) then `cr`, and the paste keystroke (and the keys behind it) is held until `clipboard_reply,cr` or 150 ms (never more than 450 ms, so a permission prompt cannot freeze the keyboard) and then replayed. Nothing is sent when the text equals what was last synced.
- **Follows the session's Clipboard setting** (`#opt-clipboard`, URL `clip=`): off = nothing moves either way, ticking it again works live (`{t:"clip-state"}` to the frame). The hamburger panel shows `Clipboard: on / off / permission denied / not available`; a refused `readText` (or a refused write inside a gesture) shows "permission denied" with what to do, plus one toast. Text only (images stay unforwarded), 1 MiB cap per direction (bytes), clipboard contents are never logged, traced or put in a message (a test greps the three sources for log calls).
- **Server side unchanged:** `edy-rdp-selkies-start.sh` already starts Selkies with `--enable-clipboard=true`; the session's `clip` setting is enforced on the page and in the shell, not by a server flag.
- **Quiet frame:** in a pop-out `navigator.clipboard` is hidden from the frame, so the client's own clipboard engine takes its "no clipboard" branch instead of failing on every focus, copy and paste. The frame's `allow="clipboard-read; clipboard-write"` is kept (it changes nothing: the frame never calls the clipboard now).
- **Patch record `selkies/0016`** (`upstream/selkies/patches/0016-popout-clipboard-bridge.yaml`, ten anchors on the client's clipboard message names, the `cw/cws/cr` sends, the `__selkiesClipReplay` flag and the gzip frame byte). `selkies-web/index.html` and its CSP hash rebuilt with `edy-rdp-selkies-client-refresh.py --rebuild`. New page-side code: `createClipboardSync` and the port bridge's `clip-out`/`clip-need`/`clip-gesture` messages in `selkies-client.js`, `clipboardOn` env + status in `selkies-ui.js`/`guac-rdp.js`.
- **Proved** (`tests/selkies-popout/harness.js`, scenarios `clip-roundtrip`, `clip-off`, `clip-denied`, `clip-pending`; a REAL Selkies 2.3.0 server on a unix socket, headless Chromium, the frame's `allow=` WITHOUT clipboard so only the page can touch the clipboard, clipboard permissions granted to the page): session -> browser text arrives (UTF-8, CJK, emoji); browser -> session by Ctrl+V and by Shift+Insert arrives in the session's X clipboard, and `cw,` is sent before the `V` / `Insert` key event (4-6 ms before it); the same text again is not sent twice; 600 KB goes both ways (chunked); 1.1 MB is dropped both ways; Clipboard off = no transfer either way and live re-enable works; without the browser's permission the state is `denied`, no `cw` is sent and the keystroke still arrives; a write while the page is unfocused waits for focus. No clipboard text in any console line; no permission-policy errors. Unit tests `tests/js/selkies_clipboard.test.js` (13).
- **Not proved:** a headed browser on the real Cockpit origin (the actual clipboard-read prompt, Firefox/Safari, Wayland/macOS key combos other than Cmd+V); the Playwright harness uses synthesized key events.
## 1.23.2.20261215 - 2026-12-15

- **Fix: the reaper no longer kills the greeter you are connected to (I13).** `edy-rdp-reaper` terminated every seatless `gdm-greeter*` session older than 60 s of SESSION age, connected or not; grd then saw `ERRINFO_RPC_INITIATED_DISCONNECT` and the owner's live "Physical Monitor"/greeter connection dropped about 90 s after connecting (journal 12-14, 12-15). `reap_greeters()` now asks the relay (`op: list`) and reaps only a greeter no client is connected to that has been disconnected (or never connected) for more than the TTL. The registry holds no logind session id, so the mapping is by time: a greeter session that started at or after the start of any still-connected (or inside-grace) `scenario=greeter` connection, minus 15 s slack, is kept. Conservative: it can keep a newer stale greeter until that connection ends, never the reverse. FAIL-SAFE: relay control socket unavailable -> only greeters older than 30 min are reaped. Seat-owning greeters and manager sessions are still never touched.
- Review fix: the relay's `live` flag is authoritative for "connected" (state is used only if a relay reports no `live` key). Stale `state=active, live=False` entries left from before a relay restart no longer protect greeters. `prune` (control op) now also reaps ACTIVE entries with no live connection idle > session_ttl (nothing refreshes an active entry's last_seen, and `live` is the only way to tell; `SessionRegistry.prune(is_live=...)`, passed by control.py; without it behaviour is unchanged).
- Tests: `relay/test_edy_rdp_reaper.py` (connected kept, disconnected > TTL and never-connected reaped, grace kept, control socket down = hard cap only, seat owner kept); added to `run_tests.sh`.

## 1.23.1.20261214 - 2026-12-14

- **The Windows list is expanded by default.** In an application pop-out the hamburger menu now shows the window list as soon as it opens (no click on "Windows…" first); the list is refreshed at once on open. The button became a collapse/expand toggle ("Hide windows" / "Windows…", `aria-expanded`); a collapse is remembered for that pop-out's page only (page state, nothing stored, other windows start expanded). Schema-driven: `windowlist` items in `schema/apps-page.json` `x-appbar` take `expanded` (bool) and `button` (id of the toggle button), and the text `hide`.
- **Polling only while it is visible.** The list is polled (`refreshMs`, 3 s) only while the hamburger panel is open AND the list is expanded; closing the panel or collapsing stops it. `appbar.js` `setMenuOpen(on)`; `hamburger.js` `onToggle` is forwarded by `guac-rdp.js` to `GuacSelkiesUI.menuToggled`. Opening another submenu (Logs, Timers, ...) no longer collapses the list.
- Tests: `tests/js/app_bar.test.js` (default expanded, toggle, polling start/stop on open/close/collapse, collapse memory).

## 1.23.0.20261214 - 2026-12-14

Scope (owner 2026-12-14): **Selkies pop-out windows only**; the in-page view is unchanged. Details and the measuring harness: docs/SELKIES.md "Pop-out stream delays".

- **One encoder restart fewer at connect.** The client found nothing stored for the booleans the server marks `locked`/`overridden` (`audio_enabled`, `command_enabled`, `enable_basic_auth`, `enable_collab`, `enable_dual_mode` here), logged "Client settings were sanitized by server rules" and sent its whole settings object back about a second after connecting; the server restarted the encoder (`PIPELINE_RESETTING`, a blank until a keyframe). Adapter `selkies/0006` now stores the announced values in the frame's stand-in storage before the client reads them (derived from the server's own `server_settings` message, key format = the client's `origin+pathname` prefix).
- **Hide/show no longer restarts the stream (`hide_pause_after`).** New session field (schema `session-types.json`, Session window `opt-hidepause`, Applications editor `session.hide_pause_after`, URL control `hp`): seconds a pop-out may stay hidden before the video is paused. Default 10; `0` = at once (Selkies' own behaviour); `-1` = never. Adapter `selkies/0013` wraps the client's `visibilitychange` listener: the hide reaches the client only after the delay; the show always does. A quick hide/show sends no `STOP_VIDEO`/`START_VIDEO` and causes no reset.
- **Permissions.** The pop-out frame's `allow=` gains `screen-wake-lock` (the sandboxed frame was refused: default allowlist is `self`). Cockpit itself sends no `Permissions-Policy` header, so nothing at the top document blocks it. `focus-without-user-activation` is an origin-trial feature that Chrome refuses as an `allow=` token ("Origin trial controlled feature not enabled"), so instead (`selkies/0015`) a `focus()` made before the first click is parked and done on the first click/key in the frame.
- **`/api/status` answered locally** (`selkies/0008`): `{"current_mode":"websockets","enable_dual_mode":false}` as a Response; no CSP-blocked request, no "Error detecting initial mode".
- **Clipboard worker starts** (`selkies/0014`): the client's inline worker source is a MODULE blob worker with an `import.meta.url` prelude; in the sandboxed frame it raises an `error` event and the client falls back to the page. The module text is rewritten to a classic blob worker (the source has no import/export). Only the worker is fixed; clipboard synchronisation is a separate follow-up.
- **Console noise**: the client's refused self-`postMessage`s (target origin = the URL's origin, the window's is opaque) are dropped quietly (`selkies/0015`).
- Measured with `tests/selkies-popout/harness.js` against a real Selkies 2.3.0 server (flags of `edy-rdp-selkies-start.sh`), headless Chromium 151, 5 connects each, "before" = 1.22.1 behaviour: `SETTINGS,` messages sent 2 -> 1 (the initial one), `PIPELINE_RESETTING` 2 -> 1, "sanitized" log 1 -> 0 per connect; a 1.5 s hide/show: STOP/START 1/1 and +2 resets -> 0/0 and +0; a 5 s hide with `hide_pause_after`=3: one STOP/START as intended; `/api/status` 200 with the JSON above; `postMessage` errors 9-13 -> 0; wake-lock policy violation -> none; clipboard worker `error` event 1 -> 0 and its reply arrives.
- Not verified: the real Cockpit page (no login available here): its response headers were read unauthenticated; real (not simulated) page hiding; a headed Chrome wake lock grant. The `Refused to cross-origin redirects` message was NOT reproduced as such (the worker's `error` event was); the classic worker removes the module fetch it concerns.
- Tests: `tests/js/selkies_popout.test.js` (new), `tests/js/session_form.test.js`, `scripts/upstream-patches check` (records 0013-0015, 0006/0008 extended); `tests/selkies-popout/` is the manual end-to-end.
## 1.22.2.20261214 - 2026-12-14

- **Fix: the pop-out closed several seconds after the application was closed.** The close path waited for the unit teardown (Selkies, Xvfb and shims stopping, 5-10 s) and then for the broker's 2 s sweep. Now the launcher PUSHES the end: the moment the program exits (or its lifecycle ends it, before the SIGTERM) and BEFORE `stop_unit`, `edy-rdp-selkies-app-exec` sends the broker `app-ended` {app, reason} over `/run/edy-rdp/selkies.sock` (override `EDY_RDP_BROKER_SOCK`) and the broker ends the session at once (`target-closed` to the pop-out); the unit teardown and file cleanup continue in a background thread. Measured with a fake launcher and the real broker server: program exit to `target-closed` 5.7 s before (sweep, 5 s teardown) and 0.001 s after. The 2 s sweep stays as the fallback, and it is a no-op for a session already ended (one event only). A restart never sends it (the program does not exit in the launcher's view), a unit stop by the broker ended the session already.
- **`app-ended` is authenticated, not trusted:** SO_PEERCRED uid must equal the session's run uid (a companion account's launcher too), and the peer pid's `/proc/<pid>/cgroup` must be that user's manager unit `edy-rdp-selkies-app@<app>.service`; nothing in the body names who is asking. `reason` is one of `exited` / `last-window-closed` / `dbus-name-lost`, `keep` a boolean, `app` the application-id pattern; 30 calls per uid per minute (failures count); every call is audited (`event=app-ended`).
- `virt-manager-lifecycle` grace 3 s -> 1 s (the first-window guard and the reset when a window comes back are unchanged; reasoning in the shim header).
- Pop-out side: unchanged (it already calls `closeSelf` on `target-closed` at once; the 400 ms check is only the fallback ladder).
- Tests: broker `app-ended` (one event per reason, keep, wrong uid/unit/reason/app denied, rate limit, no-session no-op, no second event from the sweep), launcher `push_ended` against a fake broker and push-before-SIGTERM.

## 1.22.1.20261214 - 2026-12-14

- **Fix: every application session failed to start on 1.22.0.** `selkies/edy_rdp_wintrack.py` was not in install.sh's LIBS list, so the deployed launcher died at `import edy_rdp_wintrack` (ModuleNotFoundError) and no app window or control channel came up. Added it, plus `tests/install_libs_test.py`: every `selkies/edy_rdp_*.py` module the launcher/broker/shim tools import must be in LIBS (or be an installed program), so a new module can never be left out again.

## 1.22.0.20261214 - 2026-12-14

- **Window tracker + Windows menu (design 9.10, first slice).** The launcher (`edy-rdp-selkies-app-exec`) now runs a window tracker (`selkies/edy_rdp_wintrack.py`, python3-xlib, the session's own DISPLAY/XAUTHORITY) driven by X EVENTS, not polling: SubstructureNotify on the root (and on each frame a window manager put a client in) and PropertyNotify on each client trigger one diff of the viewable client windows. Per window: key (`w<xid hex>-<counter>`, a reused X id is a new key), title, class, pid, type (normal/dialog/menu/tooltip/other), transient-for parent, fullscreen state. Every open, close and title change goes to the app log ring (the bar's Logs view). New control-channel verbs `windows`, `win-focus` (`_NET_ACTIVE_WINDOW` + raise + input focus), `win-close` (polite WM_DELETE_WINDOW of that one window); broker ops `app-windows`, `app-win-focus`, `app-win-close` (owner only by sid, key validated; the launcher's list is re-validated as untrusted) and a broker audit line per window opened/closed between two lists (key, class, JSON-quoted title; never contents).
- **Hamburger: Windows submenu** (`schema/apps-page.json` `ab-windows` + `windowlist`, `appbar.js`): the session's top-level windows with dialogs nested under their parent; click = focus and raise in the session; per entry **Open in new window** (a browser window for that one window: URL `&win=<key>`, opened inside the click, named `edy-rdp-app-<sid>-<key>`, registered in the central pop-out registry) and **Close**. The list follows the session every 3 s while open. A `win=` pop-out raises its window once attached and closes itself when that window is gone (`target-closed` with `target.win`, why `window-closed`); the opener is not told the application ended.
- **Lifecycle `last-window-closed` now uses the tracker** (no more 1 s window-count poll): the watcher wakes on the tracker's change events and when the grace period is up. The first-window guard is kept: a program that shows only a tiny leader window for a long time, or no window yet, never ends the session.
- Not in this slice (say so, docs/APPS.md): per-window cropping/zoom, automatic pop-out-each, and event push of the window list to the page (the page asks `app-windows`).
- Tests: `tests/apps_test.py` `WindowTrackerOnXvfb` (real Xvfb: open/close/title/keys, focus, polite close of one window, tracker-fed last-window-closed with the first-window guard), broker `app-windows` tests, `tests/js/app_bar.test.js` (submenu, nesting, win= pop-out), `tests/js/popout_close.test.js`.

## 1.21.0.20261214 - 2026-12-14

- **Fix: an application pop-out that shows "This <name> session has ended." now closes itself.** (Owner bug: Virtual Machine Manager, window closed by the owner -> process exit -> target-closed; the pop-out stayed open with the ended view.) Closing is now ONE module, `popout-close.js` (`GuacPopoutClose`), used by every pop-out kind (application `edy-rdp-app-*`, desktop `edy-seat-*`, monitor `edy-monitor-*`), and no other file calls `window.close()` or `window.open()` for a pop-out (a test greps for it). The ladder, stopping at the first step that works: (1) close the TOP-LEVEL browsing context (`window.top` when same-origin, so a page that sits in an iframe is not a no-op; else this window); (2) ask the holder of the window handle to close it: `postMessage` `{edyRdp:"app-close-me",sid,name}` to the opener (own origin only), or a same-origin `BroadcastChannel` when the opener link was lost (the opener page was reloaded, `window.opener` is then null); the holder keeps a registry of every pop-out it opened by name, or re-acquires the handle with `window.open("", name)` (a blank window that call would create is closed again); only `edy-rdp-app-<sid>`, `edy-seat-*`, `edy-monitor-*` names are touched; (3) only if both fail, the ended view, now with **Close window** next to **Launch again** and the text "Your browser kept this window open". A network drop or Restart still never closes. What was proved (Playwright against the plugin on edt1, headless Chromium): the pop-out is a TOP-LEVEL document (`window.top === window`; the iframe theory is wrong), it has `history.length` 1 and an opener, and `window.close()` works there, also after a reload, a hash change or a navigation in the pop-out; so the refusal seen by the owner happens in a real (headed) browser only. The three steps cover each remaining cause (a refused self-close, a lost opener link) without needing to know which one it was.
- **Application lifecycle in the shim system (`lifecycle:` in `schema/shim.json`, docs/SHIMS.md).** A shim of an application may say how its session lives and ends: `launch.args_append` / `launch.env` (keep the program in the foreground), `end_when` (`process-group-exit` default, `last-window-closed`, `dbus-name-lost` + `dbus_name`), `on_end` (`close-popout` default, `keep-popout-with-message`), `grace` seconds. The launcher (`edy-rdp-selkies-app-exec`) honours it: the window count reuses the viewable-window enumeration of the polite close (`x_window_count`), the end is declared only after a first window was seen and then none for `grace` seconds, the program's group gets SIGTERM (SIGKILL after 5 s) and the unit is stopped. The launcher leaves `<runtime>/edy-rdp-selkies-app-<id>.end`; the broker reads it once (regular file of that uid, <= 64 bytes, fixed reasons only) and the `target-closed` event gets `why` `last-window-closed` / `dbus-name-lost` (and `keep:true` for `keep-popout-with-message`). New shipped shim `virt-manager-lifecycle` (match `exec: virt-manager`: `--no-fork`, `end_when: last-window-closed`, grace 3); candidates (gnome-text-editor, ptyxis via D-Bus activation, Steam) are noted in its header.
- Tests: `tests/js/popout_close.test.js` (iframe, refused close, opener, channel, registry, re-acquire, no duplicated close logic), `tests/js/app_bar.test.js`, `tests/shims_test.py` (Lifecycle), `tests/apps_test.py` (LifecycleWatcherTests), broker lifecycle `why`/`keep`.

## 1.20.1.20261210 - 2026-12-10

- **Fix: Ctrl+C / Ctrl+V (and every other key) did nothing after turning "Special keys" on in a Selkies pop-out.** Cause (proven): the toggle (and Fullscreen) ended with `$("display").focus()`, but `#display` is a plain `<div>` that cannot take focus, so the call did nothing and the keyboard stayed on the toggle button in the PARENT page; the Selkies client listens only inside its sandboxed frame. Both now call `focusStream()` (the `#selkies-frame` when present, else `#display` for Guacamole), and Special keys focuses again once fullscreen has settled. Measured with the real client in headless Chromium inside a sandboxed frame (`allow-scripts allow-pointer-lock`): focus on the frame sent `kd,65507 kd,99 ku,99 ku,65507` (Ctrl+C) and `kd,65507 kd,118 ku,118 ku,65507` (Ctrl+V), also with `navigator.clipboard.readText` never resolving; focus on the parent's button sent nothing and the parent received the keys. The client's Ctrl+V hold path (clipboard read before replaying the key) was NOT reproduced as a swallow, so no runtime adapter was added. Not verified: Keyboard Lock in real fullscreen with a cross-origin frame (headless cannot), browser-clipboard sync (separate follow-up). Test: `tests/js/special_keys_focus.test.js`.
## 1.20.0.20261210 - 2026-12-10

- **Upstream patch queue: our changes to Selkies and gnome-remote-desktop are stored apart from upstream, and a tool tells you what survives an upgrade.** New registry `upstream/<name>/` (`upstream.yaml`: pinned version, artifact SHA-256s, trees, where each pin is written; `patches/NNNN-slug.yaml`: one record per logical change), schema-validated (`schema/upstream.json`, `schema/upstream-patch.json`). Three record kinds: `source-diff` (a diff beside the record, targets hash-pinned), `runtime-adapter` (our code plus the exact upstream strings it needs: **anchors**) and `behaviour-dependency` (probes on the installed binary). Procedure: `docs/UPSTREAM-PATCHES.md`.
- **Selkies catalogued: 12 run-time adapters** in `selkies/selkies-shell.js` (import-specifier rewrite, codec URL rewrite, @font-face strip, AudioWorklet data: URL, AudioContext mute, storage stand-ins, WebSocket over the MessagePort, known-refused self fetches, Pointer Lock target ids, hidden-cursor auto-grab, Esc-hold release, deferred initialization) and **7 server dependencies** (`session --host`, application-session flags and `|locked`, the full flag set of `edy-rdp-selkies-start.sh`, the hardcoded `-auth $XDG_RUNTIME_DIR/Xauthority`, built-in WM without `_NET_CLIENT_LIST`, `--version` format, HTTP surface). Each is marked `upstream-patch: selkies/NNNN` in the code; the tool resolves marker <-> record both ways. The shell gained comments only (its hash in `selkies-web/index.html` and the CSP was rebuilt).
- **gnome-remote-desktop moved into the same scheme**: `patches/` is now `upstream/gnome-remote-desktop/` (`git mv`, history kept): `0001-handover-method-call` (active), `0002-takeclientready-directed` (superseded), README beside them; references in `install.sh`, `guac-rdp.js`, `index.html`, `hardening/`, `docs/KNOWN_ISSUES.md`, `todo.md` updated. The pristine-file hashes of its targets are `null` until a source tree is at hand (`rebase --write` records them).
- **Tool `scripts/upstream-patches`** (python3 + PyYAML): `check` (pins, mirror integrity, target hashes, anchors, diffs, markers, probes; exit 1 on drift; part of `./run_tests.sh`), `rebase --new DIR [--binary NEW] [--write]` (classifies every file unchanged / changed+patched / changed+unpatched / added / removed and every patch carries / applies / review / needs-new-patch; markdown + JSON report; `--write` re-pins what still applies), `status`, `selfcheck`. It is a borrowed copy of the ai-orchestrator `upstream-patch-queue` pattern (provenance header + hash, drift test).
- **`selkies/edy-rdp-selkies-client-refresh.py` gate**: the crawl goes to `<out>.stage`, `rebase` runs against it and the new binary, and `selkies-web/` is only replaced when no patch is broken (`--accept-broken` overrides; the report is written either way).
- Tests: `tests/upstream_patches_test.py` (fixture upstreams: every drift class, every rebase class, the refresh gate, provenance, this repo's real registry). Not verified here: a real `edy-rdp-selkies-client-refresh.py` crawl with the gate in the loop (the gate is tested against a fixture; the crawl itself is unchanged apart from its output directory), the gnome-remote-desktop diffs against a real source tree (none at hand).

## 1.19.2.20261207 - 2026-12-07

- **Fix: one X cookie file per session.** Selkies starts every Xvfb with `-auth $XDG_RUNTIME_DIR/Xauthority` (hardcoded in `--host` mode, no option or variable changes it): one file shared by the desktop and every application session of the uid, rewritten by each new session, holding a single FamilyWild entry (empty address and display number) that python-xlib 0.33 never matches. As soon as a session's display is up it now derives its OWN file, `<runtime>/edy-rdp-selkies/<desktop|app-ID>.xauth` (folder 0700, file 0600, the run-as user's), with the cookie as FamilyLocal(hostname, display number) (python-xlib and libXau) and as FamilyWild; the application launcher points the program, the window manager, Close app and the snap-readable `xauth_*` copy at it, the desktop's display stage uses it for the activation environment and the xhost grant, and it is removed when the session ends (launcher cleanup and the shim `reap` stage); the shared file is never modified. Limits: the file is derived from the shared one when the session starts (two sessions starting in the same second can still read each other's cookie, which is why it is read as the first step of the launcher), and the desktop's own processes started by Selkies keep Selkies' `XAUTHORITY`. Tests: `SessionCookieFile` in `tests/apps_test.py` (python-xlib matches the new file and not the shared one; a real Xvfb with a wild cookie closes politely).

## 1.19.1.20261207 - 2026-12-07

- **Fix: Close app always fell back to SIGTERM.** The polite close opened the X display with the launcher's own environment, whose `XAUTHORITY` (the shared per-user file) did not always hold the session's cookie ("Authorization required"). It now opens the display with the same `DISPLAY` and `XAUTHORITY` the application gets (`AppRun(env=...)`; the process environment is restored afterwards). The real exception class and message go to the launcher's stderr (no secrets), and the reply tells "python3-xlib is not installed" apart from "the display refused the connection (...)". Also: the control client reads a refusal even when the server closed before the request was written (a flaky test). Tests: `XCloseUsesTheAppEnv` in `tests/apps_test.py`.

## 1.19.0.20261207 - 2026-12-07

- **The application pop-out bar (design 9.11).** An application pop-out has a bar declared in `schema/apps-page.json` (`x-appbar`) and rendered by `appbar.js`: identity (icon, name, account, Keep running badge), session (live countdown to idle cleanup, Keep Running, Edit timers by sid), **Close app**, **Force quit**, **Restart app**, New copy (disabled: "Multiple copies arrive in phase A1.5b"), Windows (disabled: "Window list arrives in phase A1.5c"), **Upload** to and **Download** from the application's working folder, Fullscreen, Capture mouse, **Mute**, **Fit to window**, **Edit app settings**, **Recent log**. A disabled item says why; Force quit and Restart ask first.
- **Broker ops** `app-close`, `app-kill`, `app-restart`, `app-log`, `app-ls`, `app-get`, `app-put`: owner-only by sid (another uid, an administrator and a companion caller are refused like a session that does not exist). They reach the launcher over a **per-session control socket** in the run-as user's runtime directory (`edy-rdp-selkies-app-<id>.ctl`, 0600, root only by `SO_PEERCRED`; the broker checks the server's uid before sending). Close app sends `WM_DELETE_WINDOW` with python3-xlib (no new host package) and falls back to SIGTERM of the process group; Force quit is SIGKILL of the group; Restart runs the command again **inside the same session** (a normal exit still ends it). Files are read and written by the launcher as the run-as user, confined to the working folder (`openat` + `O_NOFOLLOW`, no `..`, no symlinks, no absolute names), chunked, capped by the new `EDY_RDP_SELKIES_MAX_UPLOAD` (default 512 MiB), no overwrite without confirm. Selkies' own file transfer was not used (off in the session, HTTP routes the broker does not proxy). The launcher keeps the program's output in a 0600 ring (2000 lines / 256 KiB); no session key or token is in the program's environment.
- **A pop-out closes with its target.** When the session it shows ends (app exited, force quit, idle or lifetime timer, stopped elsewhere, logoff) the broker sends an explicit `{"event":"target-closed","sid":...,"target":{"sid":...},"why":"app-exited|stopped|idle|lifetime|logoff"}` on the attach stream and the pop-out notifies its opener (same origin only) and closes itself; a browser that refuses gets the ended view with Launch again. Never inferred from a dropped connection (a network drop still reconnects); Restart sends nothing. The shape (`target: {sid, win?}`) is generic for the per-window pop-outs of phase A1.5c.
- **Floating, movable pop-out menu.** The pop-out's top strip (`#seatbar`) is now the panel of a small round semi-transparent button `#seathb` (`hamburger.js`) in every pop-out (desktop, virtual monitor, application): the stream gets the whole window; click opens, Esc / click outside closes, drag with pointer events, clamped, remembered per window kind, re-clamped on resize; a drag is not a click; nothing reaches the remote session; no keyboard focus is taken from the stream while it is closed.
- Mute needs a change in the sandbox shell (`selkies/selkies-shell.js`; `selkies-web/index.html` and its CSP hash rebuilt with `edy-rdp-selkies-client-refresh.py --rebuild`).
- New files: `appbar.js`, `hamburger.js`, `selkies/edy_rdp_appctl.py` (installed beside the other broker modules). Tests: `tests/js/app_bar.test.js`, `tests/js/hamburger.test.js`, `AppBar` / `AppTransport` in `selkies/test_selkies_broker.py`, `LauncherControl` and a real-Xvfb close test in `tests/apps_test.py`. Not verified here: a live Selkies pop-out (headless Chromium cannot stream in pop-outs), Selkies' own window manager's handling of `WM_DELETE_WINDOW`, `window.close()` in real browsers.

## 1.18.3.20261207 - 2026-12-07

- **Fix: the "one Steam per profile" lock now works in both directions and during the Steam bootstrap.** Found live on edt1 (1.18.2): with the Separate account's Steam up, a second Steam launched as the owner (login, `/snap/bin/steam`) started, two Steams on one profile. The lock only existed on the companion shim, and it looked for `ubuntu12_32/steam`, which is not running while Steam bootstraps.
  - New shipped lock-only shim `steam-owner-lock` (`runs_in: [login]`, not user-toggleable): a Steam app launch in the owner's login is refused with "Steam is running in your Separate account; close it there first." while the Separate account's Steam holds the profile.
  - Reliable signal: `steam-companion-profile` and `steam-companion-profile-sync` HOLD lock `steam` while their root apply is active (a root-only record `shim-holds/steam.<uid>.<tag>.hold` next to the shim result, written before the first step, removed after the unmount), whether or not any process exists. The broker trusts a record only if root owns it and no one else can write or read it.
  - The process check also matches the Steam snap's bootstrap: `lock.process` takes `exe_glob`, `cmdline_globs` and `cgroup_globs` (world-readable `cmdline` and `cgroup`; no CAP_SYS_PTRACE needed). A companion launch is refused while the owner's Steam is still bootstrapping.
  - The hold is released only after `/proc/self/mountinfo` shows the Steam mount is really gone: a failed or ineffective unmount keeps the hold and the state, logs an error naming the path and fails the unit's stop; the next stop or the next start of that tag retries it.
  - Schema `shim.json`: `lock.hold`, `lock.held_by`, `process.cmdline_globs/cgroup_globs`; `steps` is optional for a shim with a lock. Not coverable, documented: the owner starting Steam on the physical desktop (docs/SHIMS.md).

## 1.18.2.20261207 - 2026-12-07

- **Fix: Steam in the Separate account failed with `shim-failed` although the root shim unit had succeeded.** The broker started the unit with `systemctl start --wait`; the unit is a oneshot with `RemainAfterExit=yes`, so it stays active and `--wait` blocks until the timeout (systemctl(1)), which the broker treated as a failure (and, finding no result it understood, reported an empty shim name). It now runs a plain `systemctl start` (a oneshot start returns when ExecStart is done) and decides by BOTH the exit status and the unit's `<tag>.shims.result` (`ok: true`). A missing or unreadable result is a failure named `result-missing` / `result-unreadable`, a status/result disagreement `unit-status`, and a refusal names the shim, so the audit line's `shim=` is never empty. A new test runs the broker's `_shim_apply` against the real `cmd_root` of `edy-rdp-selkies-shim`. The unit now logs when it cannot write its result file.
- **Fix: a plain `deploy.sh --with-selkies` never created new tmpfiles.d entries** (`/run/edy-rdp/headless`, `/run/edy-rdp/waylandvnc` were missing after 1.18.1 until `systemd-tmpfiles --create` was run by hand). It now runs after install.sh on every deploy (still `|| true`); an installer test pins the position.
- **Snap namespace answer (docs/SHIMS.md):** snap-confine makes the host tree recursively shared at namespace creation and rbinds `/home` as a slave, so a host mount made AFTER the Steam namespace exists propagates into it; checked on edt1 with a tmpfs mount and the new-API (plain and idmapped) mounts against the live `/run/snapd/ns/steam.mnt`. No recovery step is needed.

## 1.18.1.20261207 - 2026-12-07

- **An application's pop-out always connects through the Selkies application path.** Launching an application from the Applications page (Open in: Pop-out window) opened `#seat&app=...` and could end in the Guacamole Isolated path ("Relay error: could not start isolated session: Job for edy-rdp-headless@1000.service failed", refused because the user is logged in at the seat). Cause: the page auto-connected before the Selkies probe had answered. Until then the Streaming field cannot offer Selkies, so the Session form snapped it to Guacamole, the controls were serialised into the hash as `stream=guac`, and `connect()` took the Guacamole route. Now the pop-out waits for the probe (a promise chain, `GuacSelkiesUI.whenProbed()`, no timers) and then calls `GuacSelkiesUI.connectPopoutApp()`, which re-attaches or starts the application by id and mode whatever the Streaming/Source fields say. The Connect button in that window takes the same route. If Selkies is not usable the reason is shown in the pop-out and nothing else is tried (no Guacamole, no Isolated headless). Its hash always keeps `app`, `appmode`, `target=isolated`, `stream=selkies`, so a refresh reconnects to the application; an application window no longer writes the main page's remembered controls (localStorage).
- **A page loaded with `stream=selkies` is no longer rewritten to Guacamole before the probe answers** (main page and desktop pop-out): the loaded `target`/`stream` are held in the hash until the probe has settled, then applied if Selkies is usable. A desktop pop-out that connects at once (reload, Reconnect) now also waits for the probe, then connects the same source as before.
- **Isolated refusal reason reaches the browser.** `edy-rdp-headless-start` and `edy-rdp-waylandvnc-start` still named the group `edy-rdp`, which was renamed `cockpit-guac-rdp`, so `install -d -g edy-rdp` failed silently: `/run/edy-rdp/headless` was never created and the reason in `<uid>.err` ("you are logged into the physical desktop on this machine as ...") was lost; the relay fell back to systemd's job error. The scripts now use `EDY_RDP_GROUP` (default `cockpit-guac-rdp`), report a failure to create the directory, and `edy-rdp-tmpfiles.conf` creates `/run/edy-rdp/headless` and `/run/edy-rdp/waylandvnc` (`0750 root:cockpit-guac-rdp`) at boot / `systemd-tmpfiles --create`. The relay already reads `<uid>.err` first; now tested.
- Tests: `tests/js/app_popout_route.test.js`, `tests/headless_state_dir_test.sh`, `HeadlessRefusalReason` in `relay/test_edy_rdp_relay.py`. Headless Chromium cannot stream in a pop-out, so the live streaming path is checked only in a real browser.
- **Instance-exact application windows.** A pop-out is anchored to ONE session, not to an application name (so a later multi-instance change only has to change the broker's session key). The broker's public session id is now stored in `/run/edy-rdp/selkies-sessions.json` and restored with the session, so it survives a broker restart or deploy. Every application pop-out URL carries `sid=<public id>` (`app`/`appmode` stay for the title and Launch again); the window re-attaches to exactly that session (broker `resume` with `public`, owner-checked by uid; another user's or an ended id is `not-running`). If it is gone the window says "This <App> session has ended." with a Launch again button and starts nothing. A refresh keeps the sid; the window name is `edy-rdp-app-<sid>` (a launch opens `edy-rdp-app-launch-<id>` and the window renames itself once the session exists), and the app card, Active Sessions and the idle toast connect by sid.

## 1.18.0.20261206 - 2026-12-06

- **Shims: a YAML + schema system for the session adjustments (`docs/SHIMS.md`).** `schema/shim.json` (JSON Schema 2020-12), `shims/*.yaml` (shipped) and `/etc/edy-rdp/shims.d/*.yaml` (administrator, root-owned, replaces a shipped shim by id). Thirteen fixed verbs, no shell verb; placeholders only `{owner_home} {run_home} {uid} {run_uid} {owner} {runtime_dir} {app_id} {display}`; every path inside its allowed roots, no `..`, no symlink (directories opened component by component with `O_NOFOLLOW`); `yaml.safe_load` only. An invalid file is skipped and reported (Dependencies tab, Self Tests, `edy-rdp-selkies-shim list`); a SHIPPED shim that fails to load makes the session start fail closed (exit 3). New files: `selkies/edy_rdp_shims.py` (decide), `edy_rdp_shim_run.py` (do), `edy_rdp_mounts.py`, `edy_rdp_vdf.py`, `edy-rdp-selkies-shim.py` (CLI incl. `check`, a dry run), `systemd/edy-rdp-selkies-shim@.service.in`.
- **The one-offs are shims, with identical behaviour:** `x11-env`, `no-portals-login`, `snap-xauth`, `companion-activation-env` (still completed BEFORE the application or window manager starts, the 1.17.2 timing), `firefox-selkies-profile`, `hide-gnome-settings`, `logoff-launcher`. `tests/golden/modes.json`, captured from the 1.17.2 start script, pins the environment, Selkies arguments, files and X11 helper calls of This login / Separate account x desktop / application. Removed: `edy-rdp-selkies-firefox` (now `edy-rdp-selkies-shim wrap firefox-selkies-profile`), the three static `.desktop` shadows (now written per session into `{runtime_dir}/edy-rdp-selkies-overrides*/applications`, first on `XDG_DATA_DIRS`; the old installed copies are removed on install), `x-single-instance` and `single_instance_wrapper`.
- **Privilege split.** User verbs run in the session account (start script, application launcher); root verbs only in the one-shot `edy-rdp-selkies-shim@<tag>.service` (no mount-namespacing directives, so its mounts reach the host), which re-derives accounts from the tag and `/etc/edy-rdp/companions` and re-validates a root-only plan file. The broker only validates and decides; its sandbox is unchanged.
- **Steam, as the owner asked ("steam profile needs companion user link to the related steam user profile").** `steam-companion-profile` idmap-mounts the owner's Steam folder onto the Separate account's (kernel >= 5.12, ext4, `steam:home` connected; one Steam per profile at a time, enforced by a lock); `steam-companion-profile-sync` is the fallback copy under the same lock; `steam-shared-library` (opt-in) is a shared library folder registered in both `libraryfolders.vdf` files (backup kept, game data never moved). Whether a Steam snap's own mount namespace sees the mount is UNVERIFIED on a real Steam: `docs/SHIMS.md` has the check commands.
- **Interface.** Application editor: a Shims section with a switch per toggleable shim and the reason when one cannot apply (stored as `shims` in the profile, validated by the broker: `bad-shim`). Dependencies lists every shim file and its validation result; a Self Test checks them; Active Sessions shows the shims applied to each session.
- **New requirement: `python3-yaml` (>= 5.1)** in `requires.txt` (with the dnf, pacman and zypper names in `lib/edy-rdp-requires.sh`). Without it no shim loads and a Selkies session does not start.

## 1.17.2.20261206 - 2026-12-06

- **This login: libadwaita no longer waits for the Settings portal.** `run` / `run-app` also export `ADW_DISABLE_PORTAL=1` (companions keep working portals). gnome-calculator still took 29 s with 1.17.1 because libadwaita (`AdwSettingsImplPortal`) reads `org.freedesktop.portal.Desktop` itself, which GDK's `no-portals` does not cover; portal-gtk failed with "cannot open display:" and the call waited for its D-Bus timeout. Source: libadwaita `src/adw-settings-impl.c` `adw_get_disable_portal()` (true when `ADW_DISABLE_PORTAL` starts with `1`), checked first in `adw_settings_impl_portal_new()`.
- **Companion: the activation environment is imported BEFORE the program starts.** The 1.17.1 background import raced the application (Ptyxis asked for the portal 0.3 s after launch, before DISPLAY was imported, and waited 105 s). Application sessions: the launcher (`edy-rdp-selkies-app-exec`) now runs `edy-rdp-selkies-start x11-activate-app` right after the cookie copy and before the window manager and the program; it returns only when both import commands returned (each bounded to 5 s, then a warning). Desktop sessions: the background helper imports first (right after Xvfb is found, poll every 0.2 s), before the xhost grant. A portal stuck from an earlier attempt (`xdg-desktop-portal-gtk` / `xdg-desktop-portal` failed or activating) is `reset-failed` and stopped first, so the next call re-activates it with the right environment. Only ever in the companion's user manager; This login is never touched. One display at a time and cleanup on reap are unchanged.
- **No more `/proc/<pid>/environ: Permission denied` in the companion's journal.** The error was printed by the shell's own failed `<` redirection (before `2>/dev/null` applied). One helper `proc_environ` checks ownership (same uid) and readability and reads inside a silenced group; unreadable processes are skipped quietly in the display search and in `reap`.

## 1.17.1.20261206 - 2026-12-06

- **Selkies sessions no longer stall on desktop portals.** `edy-rdp-selkies-start` (`run` and `run-app`) now exports `GDK_DEBUG=no-portals` (appended to an existing `GDK_DEBUG`), `GTK_USE_PORTAL=0` and `GIO_USE_PORTALS=0`. A GTK4 app (gnome-calculator) took over 25 s to show its window because D-Bus activated `xdg-desktop-portal-gtk` without a `DISPLAY` and then timed out on the Registry and Inhibit portal calls. `DISPLAY` is deliberately not imported into the user manager (it would redirect the user's real session). Source references in docs/SELKIES.md.
- **Companion and snap fixes.** (1) Snap apps (LibreOffice, Audacity, ...) could not open the display: their AppArmor profiles deny Selkies' `Xauthority` and allow `xauth_*` in the runtime dir. Every session now makes a 0600 copy `xauth_edy-rdp-selkies[-app-<id>]` (the application launcher uses it for the app and window manager) and adds `xhost +SI:localuser:<user>` on its private display, so the desktop panel's apps connect too; both are removed with the session. (2) The COMPANION's user manager now receives `DISPLAY`, `XAUTHORITY`, `XDG_SESSION_TYPE`, `GDK_BACKEND`, `QT_QPA_PLATFORM` (import-environment + dbus-update-activation-environment) once Xvfb is up, and keeps its portals (no `no-portals` variables there), so xdg-desktop-portal and the gnome-terminal server no longer time out; one display at a time (the desktop's, else the newest application's). THIS LOGIN never gets an import. docs/SELKIES.md.
- **Session field "Open in" (`open_in`: This page | Pop-out window).** New field in `schema/session-types.json` (the Session window shows it for a Selkies desktop; default This page, so desktops are unchanged; Pop-out window makes Connect open the existing desktop pop-out) and, by `$ref`, in `schema/app-profile.json` / `schema/apps-page.json` (the Applications editor), where the default is **Pop-out window**; a profile saved before the field existed also means pop-out. For a pop-out application every way of opening it (Launch, "Running - Connect", Active Sessions Connect, the idle toast's Reconnect) calls `window.open` synchronously in the click, with the window name `edy-rdp-app-<id>` (a second click focuses the open window), then the new window itself starts or re-attaches (the profile of a launch reaches it through a one-minute, read-once localStorage entry, never the URL). The window skips the Session modal (also after a refresh), is titled "<App> - Remote Desktop", and closing it only disconnects. A blocked pop-up shows "Your browser blocked the window for <App>. Allow pop-ups for this site, or click Open window." with an Open window button. Headless Chromium cannot stream in a pop-out, so the live streaming path is checked only in a real browser.
- **Application sessions say the application's name.** The Connect status ("Text Editor connected."), take-back, superseded, disconnected, ended, closed, click-to-capture, fullscreen-bar and frame texts, and the 1.16.0 cleanup toasts ("Text Editor will be removed in N min. Reconnect to keep it.", `appToast`, `appInputToast`, `appLifeToast` in `schema/session-types.json`) no longer say "desktop". Desktop sessions keep their wording.

## 1.17.0.20261206 - 2026-12-06

- **Applications tab (phase A1, docs/APPS.md).** A catalog of applications streamed on their own through Selkies, with no desktop around them: cards with Launch (or "Running - Connect"), Edit, Duplicate, Delete; an editor generated from `schema/apps-page.json`; "Add from installed apps" (desktop entries read as you, `Exec=` field codes removed, snap apps marked). Profiles: yours in `~/.config/edy-rdp/apps/<id>.json` (written by the page as you), the administrator's in `/etc/edy-rdp/apps.d/*.json` (read-only, "admin" badge). `schema/app-profile.json` (id, name, icon, argument-list command, cwd, runs_in login|companion|container, wm, the Session window's fields by `$ref`, validated environment with a deny list) and `schema/apps-page.json` are the single definitions the page, the broker and the launcher share. Containers are phase A2 (disabled with the reason; the broker refuses them).
- **Launch.** The page sends the full profile (an administrator's by catalog id); the broker validates it again, never reads the user's home, and keys the session `(uid, mode, app)` next to the desktop's `(uid, mode)`. `EDY_RDP_SELKIES_MAX_APPS` (default 4 per user). New wire ops: `start` with `app`/`catalog`, `resume` (re-attach to a running application only). The profile reaches a root-owned 0600 per-instance file (ACL for that one uid) over the helper's stdin, never a command line; the templated user unit `edy-rdp-selkies-app@<id>.service` runs `selkies session --session "edy-rdp-selkies-app-exec <id>"`; the launcher re-validates and runs the argument list with the desktop's X11-only environment plus the validated variables. The application exiting ends the session and cleans up. Firefox keeps the Selkies Firefox profile wrapper, now chosen from `x-single-instance` in the schema. The broker's systemd sandbox is unchanged.
- **Window manager.** Default: Selkies' own with the application alone. `EDY_RDP_SELKIES_APP_WM=selkies|openbox|matchbox` (alias `selkies-desktop`), overridable per profile; openbox and matchbox are optional host packages shown on the Dependencies tab and disabled in the editor when missing. Comparison table in docs/APPS.md.
- **Active Sessions, timers, pop-out.** Application sessions are listed with name and icon, Connect, Stop and Edit timers; the timers, Keep Running and the cleanup warnings are the 1.16.0 ones, per application session; Pop-out re-attaches to the application.
- **`sessionform.js` generalised** (type field, `$ref` between schemas, sections, lines/env widgets, profile round trip and the profile validator); the Session window is pinned by a 1344-case snapshot taken before the change.
- **Desktop path changes.** `stop` releases the user's lingering manager only when no other session of that user runs; the per-user stream cap is 8 (was 4) so a desktop plus applications can stream; `probe` gains `apps`, `max_apps`, `app_wm`, `app_wms`; `list` rows of applications gain `app`, `app_name`, `app_icon`; `edy-rdp-selkies-start` handles the `*-app` phases (desktop phases unchanged).
- **Tests.** `tests/apps_test.py` (schemas, the validator corpus against `jsonschema`, catalog loader, launcher), `tests/app_profile_cases.json`, broker `Applications` and `StartScriptApp` classes, `tests/js/apps_ui.test.js` (entries, field codes, snap, drift, engine answers, watcher), client request shapes.

## 1.16.0.20261206 - 2026-12-06

- **Three timers per Selkies desktop, per-session overrides and Keep Running (docs/SELKIES-MODES.md section 10).**
  - Disconnected (no stream): `EDY_RDP_SELKIES_IDLE_TTL_LOGIN` (default 900 s) and `_COMPANION` (default 3600 s), each falling back to `EDY_RDP_SELKIES_IDLE_TTL` when unset (min 60 s). Behaviour change: a Separate account desktop is now kept 60 min (not 15) unless a setting says otherwise.
  - No input while connected: `EDY_RDP_SELKIES_INPUT_IDLE_TTL_<MODE>` (default off). The broker counts only real input on the attach stream (mouse, keys, gamepad), never keepalives or stats.
  - Maximum lifetime: `EDY_RDP_SELKIES_MAX_LIFETIME_<MODE>` (default off).
  - `_PRIVATE` / `_PERSONAL` variants are parsed for the container phase and have no effect yet. The effective values are logged next to "broker up".
- **Per-session overrides and Keep Running.** The Session window (Isolated + Selkies) has Keep Running and three minute fields (empty = default); the Active Sessions tab lists each Selkies desktop with state, effective timers, countdowns and an Edit timers action. `start` takes `timers`; the new broker op `set-timers` changes a running desktop (owner, or administrator by public handle; companion callers are refused). Values are validated by the broker and clamped by the caps `EDY_RDP_SELKIES_MAX_DISCONNECTED`, `_MAX_INPUT_IDLE`, `_MAX_LIFETIME`; `EDY_RDP_SELKIES_ALLOW_KEEP_RUNNING` (default on) allows the toggle. `Broker.limits_for(uid, mode)` is the one place a later per-user policy replaces.
- **Survives a broker restart.** Running sessions' timer settings (no keys, no handles) are saved to `/run/edy-rdp/selkies-sessions.json` (0600) and re-adopted at start for desktops whose unit is still running; Connect then reattaches with the settings intact.
- **Warnings.** `EDY_RDP_SELKIES_IDLE_WARN` (default 300 s, min 30, at most half a timer). `list` rows and `probe`'s `modes.<mode>` gain `idle_ttl`, `idle_left`, `warn`, `keep`, `input_*`, `life_*`, `overrides`; existing fields are unchanged. The page polls `probe` (30 s; 10 s in warning) and shows one toast per desktop per warning period (disconnected: Reconnect button; no input: "Move the mouse to keep it"; lifetime), a "Keep running" badge instead of warnings under Keep Running, and "Reconnected; the desktop had N min left." Texts and the timer fields are in `schema/session-types.json` (`x-idle`, `keep`, `tdisc`, `tinput`, `tlife`).
- **Tests.** Broker: parsing/caps, reaper per timer, Keep Running, input classification, `set-timers` authorization, restart survival. JS: `tests/js/idle_watcher.test.js`; schema and drift tests cover `x-idle` and the new fields.

## 1.15.0.20261206 - 2026-12-06

- **The Session window is declared as data.** `schema/session-types.json` (JSON Schema 2020-12, `$id` `edy-rdp:schema:session-types`, `x-` extensions for the UI rules, `x-refs` naming its consumers) lists every session type with its label, description, shown fields, per-option "disabled + reason", defaults and the field-to-field rules (e.g. streaming=Selkies makes the companion toggle apply). One small engine, `sessionform.js`, interprets it at page time and applies it whenever a field changes; runtime facts (the Selkies probe, the companion account, administrative access) overlay the static answer. Adding a session type is one edit to the schema: docs/SESSION-FORM.md.
- **Scattered logic replaced.** `refreshUi`'s show/hide chain, selkies-ui.js's `GUAC_LABEL` and streaming relabeling, `companionApplies`/`COMPANION_RULES` (selkies-client.js), `CLIP_AUTO_SCENARIOS` and the `note` strings in `TARGETS` are gone; they are fields of the schema. Behaviour is unchanged except: a Remote host (VNC) now fills Port with 5900 (and Remote RDP 3389) until you type a port yourself (it used to keep whatever was there); Selkies options now carry the reason as a tooltip; the dead `headless` entry of the clipboard defaults is dropped.
- **Tests.** The definition validates against its own meta-schema (`tests/session-types.meta.json`, `tests/session_schema_test.py`); drift tests tie it to index.html and `TARGETS`; engine tests cover every target x streaming x Selkies state x companion state; every `x-refs` entry resolves and every file with the `edy-rdp:schema session-types` marker is listed. install.sh ships `sessionform.js` and the `schema/` directory.

## 1.14.2.20261206 - 2026-12-06

- **Shared folder's setgid bit works.** `RestrictSUIDSGID=yes` in the companion one-shot units made `fchmod(~/Remote-Shared, 02770)` fail with EPERM; both units now use `RestrictSUIDSGID=no` (a template test asserts it).
- **The `<user>-home` link and its bookmark no longer depend on the shared folder.** They are created first and on their own; only the `Remote-Shared` link and bookmark need the folder. If the folder was created by this call but fchown/fchmod/ACL failed, it is removed again (`rmdir`, only when still the empty directory just made), so a half-configured 0700 folder is not left behind to be skipped as "exists".

## 1.14.1.20261206 - 2026-12-06

- **Companion provisioning units can create the home.** `ProtectHome=read-only` in `edy-rdp-selkies-companion-{enable,disable}@.service.in` overrode `ReadWritePaths=/home`, so `useradd --create-home` exited 12. Both units now use `ProtectHome=no` (`ProtectSystem=strict` and `ReadWritePaths=/home` stay); a template test forbids read-only/yes/tmpfs.
- **A failed `useradd` no longer leaves a half-made account.** If `useradd` fails and the account (not there before the call) now exists, it is removed with `userdel --remove` (and `groupdel` if its user group remains) and `useradd-failed` is returned; a pre-existing account is never touched, so the next enable does not hit `name-collision`.

## 1.14.0.20261206 - 2026-12-06

- **"Use companion account" for the Selkies desktop (phase 1 of docs/SELKIES-MODES.md).** A Session-modal toggle (Isolated + Selkies) runs the Selkies
  desktop as a separate account `<user>-selkies` instead of inside your own login: its own bus, sound, runtime directory and user systemd, so
  single-instance apps, notifications, portal dialogs and GNOME Log Out no longer reach your physical session. The toggle is decided by one pure
  function `companionApplies(target, streaming)` (selkies-client.js); it is shown for every Session target and disabled, with the reason in the hint, where it
  cannot apply (Isolated + Guacamole and Wayland VNC: "Coming later"; console, virtual monitor, login screen, remote hosts: "Not applicable"). It is remembered
  like Clipboard and Sound (`comp=` in the hash and localStorage) and works in the pop-out Session modal. With the toggle on and no account yet, the modal shows
  "Set up separate account" with a plain explanation instead of connecting. The Dependencies tab shows the companion's status.
- **New broker ops** `companion-status`, `companion-enable`, `companion-disable`, all keyed by SO_PEERCRED (a user can only act on their own companion).
  `start` takes `mode` = `login` (default, unchanged) | `companion`; `issue`/`attach` accept it and refuse a mismatch; sessions are one per (user, mode) and
  carry `mode` and `run_uid` (the account the desktop runs as). `list` rows add both.
- **Provisioning (`companion-enable`)**: `useradd` of `<user>-selkies` (uid >= 1000, /bin/bash, home under /home) in the user's MAIN group plus `render` and
  `video` (never sudo/adm/admin/cockpit-guac-rdp; a user whose main group is one of those or a shared system group is refused), a random password from
  `secrets` set through `chpasswd` on stdin (never logged, stored, returned or in an argument list), AccountsService `SystemAccount=true`, an sshd
  `DenyUsers` drop-in only if `sshd_config.d` exists and is included (`sshd -t` or rollback), `~/Remote-Shared` (group = main group, 2770, default ACL
  `g::rwx`, created only if missing), and in the companion's home links `Remote-Shared` and `<user>-home` (never overwritten) plus GTK bookmarks for both.
  The mapping is `/etc/edy-rdp/companions` (`<uid> <companion-uid> <name>`, root 0644, written atomically; only trusted when root-owned and not group/other
  writable). An existing account of that name that is not in the mapping is refused (never adopted). `companion-disable` unmaps, stops the desktop and locks the
  password; the account and home are kept (`/etc/edy-rdp/companions.disabled` remembers it so enabling again does not look like a collision).
- **Log off from inside the companion desktop**: the companion is not in the cockpit-guac-rdp group, so the broker gives that ONE uid an ACL on its socket
  at desktop start; a caller that is a mapped companion may only `list` and `stop` the companion desktop it runs. `edy-rdp-selkies-logoff` matches `run_uid`.
- Provisioning runs in ONE-SHOT units `edy-rdp-selkies-companion-enable@<uid>.service` / `-disable@` (helper `edy-rdp-selkies-companion`, shared module `edy_rdp_companion.py`), started by the broker for the caller's own uid only; the extra rights live there and the long-running broker's sandbox is unchanged.
- Admin gate: none beyond the broker's uid policy (see docs/SELKIES.md "Separate account").

## 1.13.8.20261206 - 2026-12-06

- **Snap apps no longer open on the physical GNOME screen from the Selkies desktop.** `selkies session` does not pass the `WAYLAND_DISPLAY` sentinel
  through to `selkies-desktop`, and the snap gnome `desktop-launch` then defaulted to `wayland-0` and overrode our X11 toolkit variables. The `run`
  phase of `selkies/edy-rdp-selkies-start.sh` now exports `DISABLE_WAYLAND=1` (the launcher skips its wayland detection when it is non-empty); the
  comments are corrected, the sentinel stays. The start-script test asserts the export. The KDE snap launcher (`desktop-launch6`) uses the same variable.
- **Firefox opens INSIDE the Selkies desktop with its own profile.** New libexec wrapper `edy-rdp-selkies-firefox` (finds `/snap/bin/firefox`, else
  `firefox`; creates the profile `selkies` once, guarded by a `Name=selkies` check of profiles.ini; runs `firefox -P selkies "$@"`). It gives the snap a copy
  of the Selkies X cookie in its own data dir (the snap cannot read `$XDG_RUNTIME_DIR/Xauthority`). Not `--new-instance`: that made a second launch fail
  with "Firefox is already running"; plain `-P selkies` starts the selkies instance and later launches open a window in it, and never reach the physical
  Firefox. A same-id `firefox_firefox.desktop` in the Selkies-only data dir shadows the snap entry only inside Selkies (menu, favorites, xdg-open).
- **"Log off remote desktop" is pinned to the panel.** `run` adds `edy-rdp-selkies-logoff` to `launchers = ...` in `~/.config/selkies-desktop/config`
  (appended to the user's own value, added if absent, untouched if present; an unparseable value becomes just the Log off launcher). The
  `SELKIES_DESKTOP_LAUNCHERS` variable is not used: `selkies session` does not hand it to the panel.
- **GNOME Settings and Shell Extensions are hidden inside the Selkies desktop** (same-id `NoDisplay=true` entries in the Selkies-only data dir).

## 1.13.7.20261206 - 2026-12-06

- **Pop-out uses the existing Session modal instead of its own chooser.** The separate centered chooser (`#seatchooser`, with its code, CSS and
  tests) is gone. A brand-new Pop-out window opens the Session… modal (`#sessioncard`) automatically and connects nothing until its Connect. `#target`
  is preselected: the recommendation if the who-is-signed-in probe gives one, else the hash's target, else Console; a late answer never overrides a
  session the user already picked. The Connect click resumes audio and asks for clipboard-read, like the main page, and closes the modal in a pop-out.
- **Refresh does not ask again.** Connecting from a pop-out records the choice in that window's `sessionStorage` (`edy-seat-chosen` =
  `{target, stream, monitor}`, written only in seat mode, updated when the source or monitor is switched). A window with the key connects at once on
  load and shows no modal, also after an explicit Disconnect. The I88 Reconnect `go=1` flag still works the same way.
- **One place to choose the source.** The "Source" select is removed from the slim `#seatbar`; Session… opens the modal. Changing `#target` in the modal
  while connected enables Connect, which then reconnects in-page to the new source (the hash is rewritten, so a reload keeps it).
- **Hint in the Session modal.** The "who is signed in on this computer's screen - Console (mirror) recommended" line (with the settled "Couldn't tell..." text,
  and the deskui-status probe with timeout) sits under `#target` on the main page and in pop-outs, refreshed when the modal opens. The recommended
  `#target` option reads "(recommended)". The Physical monitor picker moved into the modal and shows only for Console in a seat pop-out.
- Architecture tab prose: the pop-out note says the Session window opens first. Tests: `popout_chooser.test.js` (modal vs auto-connect decision, preselection,
  hint), `popout_source.test.js`.

## 1.13.6.20261206 - 2026-12-06

- **Pop-out asks which source to show before it connects.** A freshly opened Pop-out window no longer connects on its own. It shows a centered
  chooser (`#seatchooser`): the Source list (including "Isolated session (Selkies stream)" where Selkies is usable), the existing local-login hint
  (who is signed in on the computer's screen, and whether Console (mirror) or the Login screen / Isolated is recommended), and the Physical monitor
  picker when Console is selected. The recommended source is preselected; if the main page had a different source selected it is marked
  "(selected in the main window)". With no advice yet (probe pending or failed) the main page's choice is preselected, and a late answer never
  overrides a source the user already changed. Connect (button, or Enter anywhere in the panel) starts the session; that click resumes audio and asks
  for clipboard-read, like the main page's Connect. The chooser is a labelled dialog and focuses the Source list. Once connected, the slim
  `#seatbar` with its Source picker works as before. Fullscreen, mouse capture and the Esc hold are untouched.
- **Reconnect skips the chooser.** The I88 "Disconnected" modal's Reconnect adds `go=1` to the pop-out's hash before reloading; the page reads it,
  connects at once and removes it with `history.replaceState`, so a manual reload shows the chooser again. Source and monitor changes after
  connecting reconnect in-page and never reloaded. Add Monitor (`#monitor=N`) windows are unchanged.
- **Architecture tab shows Selkies.** New "Selkies" radio (`arch-selkies`) and a lane (`arch-lane-selkies`): sandboxed frame, Cockpit channel,
  Selkies broker (root, `/run/edy-rdp/selkies.sock`), user unit `edy-rdp-selkies.service`, Selkies 2.3.0, Xvfb and x264, the X11 desktop, the
  `edy_rdp_selkies_<uid>` sink and log-off. Ours solid, stock dashed. The view dims the relay, firewall rule, guacd and both other lanes. The prose
  says Selkies uses the same Cockpit connection to a UNIX socket and never opens a TCP port, and a Pop-outs section explains the chooser. The SVG
  viewBox grew to 860 x 768; the header comment lists the new grid.
- The chooser's hint settles: if the who-is-signed-in probe fails or times out it says "Couldn't tell who is signed in on this computer's screen — pick the source you want." instead of "Checking…" forever; the main window's source stays preselected.
- Tests: `tests/js/popout_chooser.test.js` (auto-connect vs chooser, `go` flag handling, preselection); `popout_reconnect_modal.test.js` covers the
  Reconnect URL.

## 1.13.5.20261206 - 2026-12-06

- **Selkies fullscreen no longer covers the controls.** "Fullscreen" now fullscreens a wrapper (`#selkies-fswrap`) holding the Selkies iframe and a
  slim control strip (`#selkies-fsbar`: Capture mouse, Exit fullscreen, Disconnect, End session). The strip is an auto-hiding overlay at the top
  edge: 6 px of it stay visible as a hot zone (the frame swallows mouse events, so the page cannot see "pointer near the top" otherwise);
  hovering or focusing it slides it down. It only shows while the wrapper itself is fullscreen. The iframe fills the wrapper. Scroll lock and
  the auto-capture are unchanged (they read "something containing the frame is fullscreen"). Disconnect and End session remove the wrapper, which
  also leaves fullscreen. Guacamole needed no wrapper: its Fullscreen button (pop-outs only) fullscreens the whole page, so the pop-out's own top
  strip stays inside it.
- **Press-and-hold Esc in top-level pop-outs.** Pop-outs (`#seat`, `#monitor`) open `.../cockpit/@localhost/guac-rdp/index.html#...` directly, so
  they are primary top-level browsing contexts (`window.top === window`) and Keyboard Lock is granted there, for Guacamole and for a Selkies
  pop-out (the lock taken by the top document applies to the tab; keys still reach the nested frame and its pointer lock). In fullscreen +
  pointer lock the page calls `keyboard.lock(["Escape"])`: a short Esc goes to the remote, press-and-hold leaves fullscreen / releases the mouse
  (the 1.5 s hold timer stays as backup). Context detection `isTopLevelContext`.
- **The capture toast says what will happen:** "press and hold Esc to release the mouse" only when the Escape lock was actually granted;
  otherwise (main page in Cockpit's iframe, Selkies frame, lock refused) "press Esc to release the mouse".
- Tests: context detection and toast selection in `tests/js/fullscreen_capture.test.js`.

## 1.13.4.20261206 - 2026-12-06

- **Fullscreen scroll lock.** While any plugin element is fullscreen (Guacamole display or Selkies frame, main page or pop-out, `fullscreenchange`
  and the webkit event, also when already fullscreen at load) `html` and `body` carry the class `fs-noscroll` (`overflow: hidden`) and wheel and
  page keys no longer scroll the outer page; leaving fullscreen removes the class (nothing inline is overwritten).
- **Capture mouse button** next to every Fullscreen button (main bar, pop-outs, Selkies bar): Pointer Lock with `unadjustedMovement` where
  supported. Selkies: the page posts to the sandboxed frame, whose shell locks the client's input element (sandbox gains `allow-pointer-lock`;
  `allow="pointer-lock"` is not a Chromium feature and is not set); a page click forwarded by postMessage satisfies Chromium's activation rule,
  and an in-frame "Click to capture the mouse" overlay covers refusals. Guacamole: relative motion (`movementX/Y`) is fed to the display while locked.
  Toast: "Mouse captured for fullscreen app support — press and hold Esc to release the mouse".
- **Auto capture in Selkies fullscreen** when the remote cursor is hidden (the only grab signal Selkies sends: a `cursor,` message without an
  image), debounced and edge-triggered. Heuristic; Guacamole has no such signal.
- **Esc.** Keyboard Lock (`keyboard.lock(["Escape"])`) is refused inside Cockpit's iframe and the Selkies iframe, so press-and-hold Esc is not
  available there: a plain Esc releases the lock (browser rule). A 1.5 s Esc-hold timer is in place for when the key does reach us.
- Tests: `tests/js/fullscreen_capture.test.js` (scroll-lock save/restore, Esc-hold timing, relative motion, cursor-hidden auto-grab); the shell and
  sandbox-token tests updated.

## 1.13.3.20261206 - 2026-12-06

- **Selkies sound: the Opus decoder worker can load.** The client's Audio Decoder Worker (a blob: worker) `import()`s the libopus codec by
  an absolute URL built from `document.baseURI`; the frame CSP (`script-src 'sha256-...' blob:`) refused it, and the codec was not in the
  package at all (the refresh crawl never followed it). Fixed without a URL being allowed: `selkies-web/codecs/libopus-wasm/` ships the
  four files (hash-listed in `selkies-files.json`; the refresh script seeds them), and `selkies-shell.js` creates blob: URLs for them and
  rewrites the client's `new URL(`codecs/...`, document.baseURI).href` expression to the blob: URL (the codec's own relative import is
  rewritten like any module's). The decoder and the microphone encoder both use that expression.
- **CSP: `'wasm-unsafe-eval'` added to `script-src` of the Selkies package, nothing else.** The codec is WebAssembly (the .wasm is inline
  in `libopus.generated.js`, so no fetch and no `connect-src` change), and compiling any WebAssembly needs it. It does not allow `eval()`.
- **Guacamole sound in pop-outs.** The first pointerdown/keydown/touchstart in a pop-out document (one-shot, capture phase) resumes the shared
  AudioContext. A non-modal banner "Click to enable sound and clipboard" shows in a pop-out while audio is blocked (Guacamole context not
  running, or no gesture yet for Selkies) or clipboard-read is still "prompt"; its click resumes audio and calls `readText()` (result
  discarded) to raise the browser prompt, and it names the Chrome site setting Sound -> Allow. The main page's Connect click does the same.
  The Selkies client already resumes its own context on a press/key inside the frame (`Po`), so nothing was added there.
- **Pop-out Source picker.** The seat pop-out bar has a Source select (Isolated, Isolated (Selkies stream) where usable, virtual, console,
  login screen, Wayland VNC). Changing it reconnects the window and rewrites the URL hash. The hint line says who is signed in on the local
  screen and recommends Console (mirror), or the login screen / Isolated when nobody is. The relay's `deskui-status` gains
  `active_graphical_users` (validated login names). The "Physical monitor" picker shows for the console only. The main Pop-out button passes
  the current target (remote/vnc open the console); a URL with no `target=` still opens the console.
- Tests: `tests/js/media_unlock.test.js`, `tests/js/popout_source.test.js`, shell codec tests, relay user-name test.

## 1.13.2.20261206 - 2026-12-06

- **Selkies desktop apps stay on the Selkies display.** `run` exports the X11 toolkit variables and points `WAYLAND_DISPLAY` at an unconnectable file, so GTK4 apps (Ptyxis, Resources) no longer open on the physical GNOME monitor through its `wayland-0` socket. Verified live (cptest). Single-instance apps already running on the physical desktop still open there (shared session bus).
- **"Log off remote desktop"** inside the Selkies desktop: `edy-rdp-selkies-logoff` + a launcher in a Selkies-only data dir (prepended to `XDG_DATA_DIRS`, never in `/usr/share/applications`). Stops only the caller's own session via the broker. The page then says "Your Selkies desktop was logged off" and stops reconnecting (a reconnect would have restarted the desktop).
- **Session modal Streaming selector** stays selectable for every target, with per-target Guacamole labels; Selkies is enabled for Isolated only (disabled with the reason elsewhere); changing it while connected applies on the next Connect.
- **Connect/Disconnect never both disabled** (`setConnButtons`): connecting and reconnecting keep Disconnect enabled; a gone Selkies desktop re-enables Connect.
- Open: the panel's Lock/Suspend entries are unverified (see docs/SELKIES.md).

## 1.13.1.20261206 - 2026-12-06

Desktop audio for the Selkies desktop, through a **private per-session sink**. Start script, settings validation, docs; relay and broker unchanged.

- **New setting `EDY_RDP_SELKIES_AUDIO=on|off`** (default `on`; validated strictly in `lib/edy-rdp-env.sh` and in `prepare`, carried to the user unit through `/run/edy-rdp-selkies-secret/<uid>.env`).
- **`run`** unloads any stale `module-null-sink` named `edy_rdp_selkies_<uid>`, loads a new one, exports `PULSE_SINK` so everything the desktop launches plays into it, and starts Selkies with `--audio-enabled=true --audio-on-start=true --audio-device-name=edy_rdp_selkies_<uid>.monitor`. The microphone stays off.
- **Fail safe:** no `pactl`, no answering sound server or a failed module load logs one line and starts with `--audio-enabled=false`. The default sink's monitor or a physical device is never captured; the host default sink is never changed. All `pactl` calls run under `timeout`.
- **`reap`** (ExecStopPost) unloads the private sink by name.
- The Selkies iframe gains `allow="autoplay"`.
- **Caveat:** an app already running on the user's local GNOME desktop (single-instance, e.g. Steam) plays on the host's speakers, not into Selkies.

## 1.13.0.20261205 - 2026-12-05

The Selkies desktop now runs **inside the user's own login session**, like an SSH or RDP login (owner decision 2026-12-05, "Yes, like a login"). Broker, units, start script, installer and docs; **the relay (`edy-rdp-relay.service`) and all page code are unchanged**. A deploy restarts `edy-rdp-selkies-broker.service` only (and `deploy.sh --with-selkies` stops leftover `edy-rdp-selkies@*` desktops of 1.12.x).

- **Why.** The 1.12.x system unit gave the desktop `XDG_RUNTIME_DIR=/run/edy-rdp-selkies/<uid>` and a private D-Bus session bus with no `org.freedesktop.systemd1`: snap apps (Steam) failed with "cannot track application process", Ptyxis shells failed to start, `xdg-document-portal`'s `fusermount3` failed (NoNewPrivileges/RestrictSUIDSGID), `sudo` could not work, and 150% CPU / 2 G / 1024 tasks was too small for games.
- **New: a USER unit** `/usr/lib/systemd/user/edy-rdp-selkies.service` (`systemd/edy-rdp-selkies.user.service`) replaces the system template `edy-rdp-selkies@.service`. The root broker starts and stops it with `systemctl --user -M <user>@.host`; Selkies runs with `session --host` on `XDG_RUNTIME_DIR=/run/user/<uid>` and the real session bus. If the user has no manager the broker enables linger for the life of the desktop only and undoes it (marker in `/var/lib/edy-rdp-selkies`, reconciled at broker start).
- **Socket** moved to `/run/user/<uid>/edy-rdp-selkies.sock`; upstream path, readiness probe and the `SO_PEERCRED` + pid-ownership check follow it. Liveness is now "the listener answers" (`pid:starttime` identity), because `systemctl -M` opens a login session per call. The b1 supersede logic is untouched.
- **Hardening removed from the desktop:** NoNewPrivileges, RestrictSUIDSGID, ProtectSystem, PrivateTmp, ProtectControlGroups, RestrictAddressFamilies, LockPersonality, UMask 0077, private runtime dir/bus. **Kept:** runs as the user (uid policy), no TCP/UDP port, socket in the user's 0700 runtime dir, per-start root-owned password with a one-uid ACL, every broker key/binding rule, the broker unit stays hardened (`ProtectHome=read-only` so `/run/user` is reachable). See docs/SELKIES.md.
- **Root-only steps moved to the broker:** `prepare`/`cleanup` of the password file (and a non-secret `<uid>.env` for the user unit) are run by the broker; new `reap` phase kills what escaped the unit's cgroup (snap scopes) at stop. The broker unit gained `RuntimeDirectory=edy-rdp-selkies-secret` (preserved), `StateDirectory=edy-rdp-selkies`.
- **Settings:** `EDY_RDP_SELKIES_CPU_QUOTA` (default empty = no quota), `EDY_RDP_SELKIES_MEMORY_MAX` (default empty = none), new `EDY_RDP_SELKIES_TASKS_MAX` (default 16384); validated in `lib/edy-rdp-env.sh` and in the broker (garbage -> `bad-limit-settings`, no desktop starts).
- **Accepted catch:** single-instance apps already running on the user's local GNOME desktop (Steam, Ptyxis) hand off to that instance.
- **install.sh/deploy.sh:** the user unit is a `SYSFILES` entry; the obsolete system template is removed on install/uninstall; uninstall stops each user's desktop and undoes broker-enabled linger.
- **Tests:** broker suite 62 -> 78 (limits, user-manager command sequence, linger enable/undo/reconcile, state tolerance, symlinked socket, start-script `run`/`reap`); the container e2e runs the session under the user manager and checks `systemctl --user is-system-running` and `systemd-run --user --scope true` inside the desktop.

## 1.12.1.20261205 - 2026-12-05

Selkies fixes found by the live Playwright run (todo b1, b2). Page and broker only: **the relay (`edy-rdp-relay.service`) is unchanged**, so a deploy needs `edy-rdp-selkies-broker.service` restarted, not the relay.

- **b1, two logins of the same user fought over one Selkies desktop** (attach/detach ping-pong, "KILL: a new primary client connected"). Now the newest attach takes over cleanly. Each page sends a random, non-secret `client` id on `attach`. The broker (`check_attach`) marks every other live stream of the same uid and session that belongs to a different page as superseded, writes a `supersede` audit line (uid, public handle, both bridge pids; never a key, handle or page id), sends that stream an explicit control frame `{"superseded":true}` and closes it, before the new upstream connects. The page turns the frame into a close with reason `superseded`, tears the Selkies frame down and shows "This Selkies desktop was opened in another window or tab" with a **Take it back** button. While superseded the controller refuses every attach locally (the Selkies client's own reconnect included), so there is no ping-pong; key renewal and re-issue carry on and are not attaches. Take it back re-attaches once, on the click, and supersedes the other page the same way. A page's own reconnects (same id), legacy pages (no id) and malformed ids never supersede anything. Closing a bridge from the page is no longer reported as a frame violation.
- **b2, CSP refusals on every frame load.** Fixed in the shell (`selkies/selkies-shell.js`), not in the third-party bundle, and without widening the CSP: the Inter `@font-face` rules (files that are not shipped) are dropped when the shell injects the stylesheets; the client's `manifest.json`, self-`index.html` and `/api/websockets` probes are failed locally by a `fetch` stand-in, exactly as the browser did, but without a CSP refusal; the `data:text/javascript` audio worklets are loaded from a `blob:` URL instead, which removes "Error initializing Playback AudioWorklet". Only the documented `api/status` probe refusal remains. `selkies-web/manifest.json` carries the new shell hash; the client files, `selkies-files.json` and NOTICE.txt are unchanged (still unmodified).
- **Tests:** broker suite 55 -> 62 (new: `Supersede` class, two real-socket supersede tests), `tests/js/selkies_client.test.js` +6, `tests/js/selkies_shell.test.js` +3; `tests/selkies-e2e/selkies_e2e.js` gained the no-CSP-refusal / no-AudioWorklet-error check and the same-uid supersede, no-ping-pong and Take-it-back checks.

## 1.12.0.20261205 - 2026-12-05

Optional **Selkies streaming** for the Isolated desktop: Session modal > Streaming: Guacamole (default) / Selkies. Nothing changes unless `deploy.sh --with-selkies` is used. Design and flags: `docs/SELKIES.md`.

- **New, root broker** `selkies/edy_rdp_selkies_broker.py` (`edy-rdp-selkies-broker.service`, socket `/run/edy-rdp/selkies.sock`, group `cockpit-guac-rdp`): `SO_PEERCRED` identity, per-session random key stored only as HMAC-SHA256 bound to uid + session-handle HMAC + bridge (pid, starttime) + expiry, constant-time compares, one uniform `denied`, per-uid failure rate limit, secret-free audit lines, renew at half the TTL (default 10 min, `EDY_RDP_SELKIES_AUTH_TTL`), key checked only at attach, revocation on session end / unit restart / idle / bridge exit, Selkies basic auth injected upstream from a root-written per-start password file.
- **New, per-session unit** `edy-rdp-selkies@<uid>.service`: Selkies in WebSocket mode on a UNIX socket in a 0700 runtime directory, `UMask=0077`, Xvfb + CPU encoding, `CPUQuota`/`MemoryMax` from `.env`; audio, microphone, webcam, gamepad, printing, file transfer, commands, sharing, second screen, the AI agent API, metrics and the Selkies UI panels are turned off.
- **New, page side:** `selkies-client.js` (key and handle in page memory only, never a cookie/storage/URL/log; renew timer; re-issue; best-effort revoke on pagehide; the MessagePort bridge), `selkies-ui.js` (the Streaming field, toolbar with Fullscreen / Disconnect / End session and key-renewal status, reconnect with backoff, Dependencies-tab rows), and the Selkies 2.3.0 web client as a second Cockpit package `guac-rdp-selkies` with a client/server version-match check. The client runs in `<iframe sandbox="allow-scripts">` (no `allow-same-origin`): an opaque origin that cannot reach `parent.cockpit`, with a hash-pinned inline shell and a CSP without `unsafe-eval`, with no `ws:`/`http:` connect; it gets stream bytes only, over one MessagePort. The guac-rdp page keeps Cockpit's default CSP.
- **Review round (same release):** uid policy on `start`/`probe` and in the start script (not root, `UID_MIN`..`UID_MAX`, not `edy-relay`, real shell); fragment state kept across interleaved control frames and masked/oversize/nested frames rejected; per-uid and global connection caps, absolute per-frame deadline, capped frame sizes into one preallocated buffer, probe cache, start throttle, rate limit on successful issue/renew; upstream `SO_PEERCRED` check before the password is sent (also in the readiness probe); stream slot reserved under the lock and re-validated; idle reaping stops the unit under the uid's start lock; `stop` hardening (non-str handle, honours lockout, never counts toward it); per-uid POSIX ACL instead of the user's primary group on the password file; `revoke` op; honest docs on what the key binding does and does not cover.
- **Install:** `deploy.sh --with-selkies [--selkies-pkg FILE]` installs the pinned 2.3.0 `.deb`/`.rpm` from the official release after verifying a hard-coded SHA-256 (mismatch refuses); `install.sh` gained `PAGE_PKGS` (a second package linked as a real directory tree) and the new units; `.envdefault` gained six `EDY_RDP_SELKIES_*` keys, validated by `lib/edy-rdp-env.sh`.
- **Tests:** `selkies/test_selkies_broker.py` (25 tests), `tests/js/selkies_client.test.js` (10), both in `run_tests.sh`; `tests/selkies-e2e/` runs a throwaway rootless-podman container end to end with Playwright (Session modal, desktop, typing, TTL renewal, second user denied, leak scan).
- Found while building it: the Selkies client tests `data instanceof ArrayBuffer`, which is false for a buffer made in the parent page's realm, so the shim copies each binary message into its own realm.

## 1.11.11.20261205 - 2026-12-05

First-run fixes so the plugin installs and reads correctly for someone other than its author. No behaviour change.

- Added a `LICENSE` file (BSD-3-Clause, as the README already claimed). The copyright line names the repository owner's GitHub handle because no copyright holder is stated anywhere in this or the sibling plugin repos; change it if a different holder is intended.
- README: the stale "Version 1.9.0.20260929" header now matches `VERSION`; added a copy-paste quick install (clone and `deploy.sh --all`) and linked the LICENSE.
- Architecture tab (legend, diagram labels, captions) and the Connect dialog (placeholder and the two validation messages) no longer name `edt1` or the author's LAN: the diagram says "patched build", examples use documentation addresses (`192.0.2.20`, `192.0.2.0/24`). README and `.envdefault` examples likewise.
- `requires.txt` header no longer names the author's host.

## 1.11.10.20261129 - 2026-11-29

Pop-out "disconnected" modal: Reconnect now reloads (KNOWN_ISSUES I88).

- **Change:** clicking Reconnect immediately reloads the page (button shows "Reconnecting…" and is disabled; double clicks reload once). Removed the
  in-place reconnect attempt and its 15 s timeout.
- When it shows, non-dismissability, focus trap and input blocking are unchanged.
- Static page change only (`guac-rdp.js`); tests in `tests/js/popout_reconnect_modal.test.js`.

## 1.11.9.20261129 - 2026-11-29

Pop-out "disconnected" modal (KNOWN_ISSUES I88).

- **New:** in pop-out windows (`#monitor`, `#seat`), when a session that was up ends unexpectedly (relay channel closed, tunnel/RDP/guacd error,
  unexpected disconnect) a full-screen, undismissable alert dialog with a Reconnect button is shown until a reconnect succeeds. A reconnect that
  fails or takes over 15 s force-reloads the page. Input to the remote is blocked while it is shown.
- Deliberate Disconnect, window close, initial-connect failures and the main Cockpit window behave as before.
- Static page change only (`guac-rdp.js`, `guac-rdp.css`); tests in `tests/js/popout_reconnect_modal.test.js`.

## 1.11.8.20261128 - 2026-11-28

Extra mouse controls (KNOWN_ISSUES I87): Logitech MX Master 3 thumb wheel and back/forward buttons on the Remote Desktop page.

- **New:** horizontal wheel is sent to the session as Shift + vertical scroll (scroll right = wheel down); back/forward buttons as Alt+Left / Alt+Right.
- **Fix:** over the display, back/forward clicks and horizontal swipes no longer navigate the Cockpit page away.
- **Option:** "Extra mouse buttons" (default on, remembered; when off nothing is sent but navigation is still blocked over the display).
- Static page change only (`guac-rdp.js`, `index.html`); tests in `tests/js/extra_mouse.test.js`.

## 1.11.7.20261127 - 2026-11-27

Bridge clipboard, both directions (KNOWN_ISSUES I85, I86; I83's open cause is found). Owner-reported live on 1.11.6 (console):
copying "Hello World! Éé" in the session arrived in the browser as literal `\u00c9\u00e9`, and "Send clip" never reached the guest.

- **Fix (I85):** guest -> browser text is no longer `\uXXXX`-escaped. Root cause: x11vnc polls the selection with a hard-coded STRING
  request and xfreerdp3 (FreeRDP 3.32, winpr) answers STRING with an ASCII `\uXXXX` form; its UTF8_STRING answer is correct. A new
  per-session helper (`bridge/edy-rdp-clip-helper.py`, python-xlib) reads the CLIPBOARD as UTF8_STRING and the relay hands it to the
  browser as a Guacamole clipboard stream; guacd's x11vnc-sourced copy is dropped while the helper is attached.
- **Fix (I86):** "Send clip" works on the bridge scenarios (console, greeter, isolated, virtual, headless, remote): the same helper owns the
  session's X CLIPBOARD with the browser's text (UTF-8, capped at guacd's 256 KiB, CJK/emoji intact) and xfreerdp3 forwards it to the guest.
- **Fix (I83 cause):** x11vnc creates its selection window only 45 s after a client connects when no window manager runs, and cannot own or
  poll a selection before; the bridge now starts x11vnc with `X11VNC_AVOID_WINDOWS=never`. This alone fixes Latin-1 text on the old path.
- **New dependency:** `python3-xlib` (requires.txt). If absent the bridge runs as before (x11vnc path) and says so in its log.
- Tests: `BridgeClipboardChannel` (relay unit suite, 14) and `tests/bridge_clip_test.py` (real bridge script + Xvfb + helper, 5).
- Deploying: `deploy.sh` (adds `edy-rdp-clip-helper.py` to libexec) then restart `edy-rdp-relay`; open sessions keep the old path until reconnect.

## 1.11.6.20261127 - 2026-11-27

Clipboard page-code fixes (KNOWN_ISSUES I70-I78). Unit tests in `tests/js/clipboard_typing.test.js` and
`clipboard_policy.test.js`; I70-I73 also reproduced in a rootless sandbox (guacd 1.6.0, Xvfb/x11vnc, sway/wayvnc).

- **Fix (I70):** Type Clipboard drops every control character except Tab and Return (DEL was Num_Lock, 0x13/0x14 Pause/Scroll_Lock,
  0x1B Escape, C1 keypad keys) and counts them.
- **Fix (I71):** a pre-scan warns (count + first offenders, OK/Cancel) before typing characters the session cannot type
  (wayvnc: all non-ASCII; x11vnc: beyond its keysym pool); the final status reports typed vs skipped.
- **Fix (I72):** a typing run is bound to the session that started it, and pauses while the tab is hidden.
- **Fix (I73):** wayland-vnc negotiates `clipboard-encoding=UTF-8` (CJK/emoji no longer mojibake). Other scenarios unchanged.
- **Fix (I74):** "Send clip" no longer claims success; warns over 256 KiB or non-Latin-1 on Latin-1 scenarios.
- **Fix (I75):** error 515 explains the likely cause (very large remote clipboard).
- **Change (I76):** Clipboard auto-sync defaults on only for managed scenarios, off for remote and vnc; remembered per scenario.
- **Fix (I77):** `lastRemoteClip` is cleared on teardown/reconnect.
- **Not done (I78):** Caps Lock compensation (the lock model is unreliable).

## 1.11.5.20261127 - 2026-11-27

Relay and bridge hardening from a clipboard review (KNOWN_ISSUES I80-I84).

- **Fix (I80):** the relay decodes each direction with an incremental UTF-8 decoder, so a multibyte character split across
  socket reads is no longer corrupted and cannot misframe the Guacamole stream.
- **Fix (I81):** the bridge's Xvfb runs with `-nolisten local` and a per-session `-auth` cookie file (0600, passed to
  xfreerdp3 and x11vnc via `XAUTHORITY`); another local uid can no longer read the clipboard or inject keys.
- **Fix (I82):** the relay allow-lists the guacd parameters the browser may set, per scenario; the rest are forced to
  guacd's defaults, and rejected names are logged once per connection (names only).
- **Docs (I83, I84):** the "send clip" failure is inside x11vnc (it never becomes selection owner), not before the relay; a
  guest clipboard over 1 MiB aborts the guacd session (open).
- Deploying: install the new relay and bridge script (`deploy.sh`); no unit changes. Restart `edy-rdp-relay` to pick up the
  relay change; new bridge sessions use the new script immediately.

## 1.11.3.20261127 - 2026-11-27

Four code-derived security/correctness fixes (KNOWN_ISSUES I66-I69). Each was verified against the code
first; none was reproduced live (no Wayland session or loginctl failure was available).

- **Fix (I66): the per-user wayvnc listener is no longer open to every local uid.** wayvnc runs with
  `enable_auth=false` on `127.0.0.1:34000+(uid-1000)` and no firewall rule covered it. `hardening/edy-rdp-guacd.nft`
  now has a set `wayvnc_ports`: loopback connections to a port IN THE SET are accepted only from `skuid 0` (guacd's
  rootful container; the relay never dials wayvnc) and dropped otherwise. Only ports where a session exists are gated,
  so existing listeners elsewhere (including inside 34000-34999) are unaffected. New helper
  `edy-rdp-wlvnc-gate` (the one copy of the uid -> port formula): the start script adds the port BEFORE wayvnc listens
  (and refuses to start wayvnc if it cannot), the stop script removes it, and `edy-rdp-firewall.service` (now
  rendered from a `.in`) loads the guacd table through `edy-rdp-wlvnc-gate load` on start and reload, which re-adds
  every existing session's port in the SAME nft transaction (no window). IPv4 only: wayvnc is bound to 127.0.0.1.
  The sysctl drop-in also reserves 34000-34999 from the ephemeral allocator. wayvnc's own auth was not enabled.
- **Fix (I67): guacd can no longer run without the firewall unit.** `edy-rdp-guacd.service` now has
  `Requires=` + `After=edy-rdp-firewall.service` (and `edy-rdp-waylandvnc@.service` likewise). A stopped or failed
  firewall unit stops/refuses guacd; a firewall restart stops guacd first, deletes and re-adds the tables, then
  restarts guacd; a reload (what deploy.sh does) is not propagated. Exercised in a systemd container.
- **Fix (I68): the relay no longer reports "nobody signed in" when loginctl fails.**
  `DesktopUI._active_graphical_sessions()` returns `None` (unknown) on a failed `list-sessions`, a timeout/exception
  or a failed `show-session`; the page redirects a console connect to the greeter only on a count of exactly 0, and
  the Desktop-UI panel shows "unknown" and warns. It also counts a graphical (wayland/x11), active, non-greeter
  session without a `Seat=` (a door-handed-off session has none, 1.10.5), which removes the false greeter redirect.
- **Fix (I69): Remote VNC now asks for administrator proof** when the Cockpit session is elevated, like Remote RDP,
  so it works under `EDY_RDP_REMOTE_ADMIN_ONLY=1`.
- Deploying: a plain `deploy.sh` is enough (it re-renders the units, daemon-reloads and reloads the firewall unit).

## 1.11.2.20261127 - 2026-11-27

- **Fix (I65): "Type Clipboard" sent only lower-case letters.** "Hello World" arrived as
  "hello world". The bridge's `x11vnc -nomodtweak` presses the lowest-shift-level keycode
  for a keysym with whatever modifiers the client holds, and an injected keystroke holds
  none, so the keysym `A` became the unshifted `a` key. The I45 Shift table exempts
  letters because a physical Shift normally supplies the case. Injected text now passes
  the wanted Shift state to `sendGuestKeyEvent` (new optional third argument): upper-case
  ASCII/Latin-1 letters get Shift, lower-case ones get Shift released even if the user is
  physically holding it, and the user's real Shift is restored afterwards. Punctuation and
  digits keep the I45 behaviour. Real keystrokes are unchanged. Tests extended; verified
  against Xvfb + `x11vnc -nomodtweak`. Static files only; no bridge or relay change.

## 1.11.1.20261016 - 2026-10-16

Patch release for the deploy script only; nothing a session uses changes.

- **Fix (#43): `deploy.sh` keeps the newest previous payload by version, not by spelling.**
  Retention picked the payload to keep with a plain `sort -r`, which orders names lexically,
  so `payload-1.9.3…` outranked `payload-1.10.10…`. Deploying 1.11.0.20261016 on edt1
  therefore deleted `payload-1.10.10.20261015`, the real rollback target, and kept
  `payload-1.9.3.20260929`. It now uses `sort -rV`, and `deploy_keeps_newest_previous_payload`
  in the installer tests fails on the old script with exactly that symptom.
- Deploying this release is what repairs the live rollback posture: the fixed retention keeps
  1.11.0.20261016 as the rollback target and prunes 1.9.3.20260929.

## 1.11.0.20261016 - 2026-10-16

Adds a new "Dependencies" tab: tracking of this project's own OS prerequisites against a
full package inventory, an append-only snapshot history across deploys, and native
rollback where the host's package manager genuinely supports one.

- **New (I64): dependency tracking + native-rollback-where-available.** Every
  `deploy.sh` run now captures ONE snapshot (before the payload swap, and again at the
  end) covering BOTH the 9-package `requires.txt` set (flagged `tracked: true`) and a
  full installed-package inventory (name/version/arch, every package) — appended,
  never overwritten, to `<install-root>/dep-history/`, so drift is visible across many
  deploys. For the tracked set, each snapshot also records a bounded dependency graph
  (what it requires, and what else on the host requires it — a "blast radius", scoped
  to the tracked set for cost reasons) and a compliance flag against `requires.txt`'s
  own stated minimum, reusing `lib/edy-rdp-requires.sh`'s existing version-comparison
  logic rather than a second copy of it.
- **Rollback is real only on dnf/yum** (`dnf history undo`, the one package manager
  family with a safe built-in transaction-undo), and only after re-verifying at
  rollback time that no OTHER transaction has happened on the host since the snapshot
  was taken — refusing rather than guessing if one has (an unrelated `dnf update` in
  between must never be blindly undone). `apt-get`/`pacman`/`zypper` get an
  informational manual command per changed tracked package instead — never executed
  by any part of this project. Rollback is always manual: admin-gated, with the same
  typed-hostname confirmation the Desktop UI tab's Stop/Disable already use, never
  automatic.
- **New backend:** `relay/depcheck.py` (stdlib, read-only — no package-manager query
  ever runs in the unprivileged relay) and the root-run
  `depcheck/edy-rdp-depsnapshot.py` (`snapshot`/`rollback`), five new `relay/control.py`
  ops (`deps-status`/`deps-history`/`deps-list`/`deps-blast-radius`, and the
  admin-gated `deps-rollback`), and a new parameterless
  `edy-rdp-depcheck-rollback.service` unit (the same parameterless-privileged-unit
  shape `edy-rdp-rotate-rdplogin.service` already uses elsewhere in this project:
  zero caller-influenced data crosses that privilege boundary).
- **Explicitly out of scope, named in KNOWN_ISSUES I64:** a full all-packages
  dependency graph (bounded to the tracked set only), and a periodic background
  drift scan that would also catch package changes between deploys from outside this
  project's control — snapshots are taken only when `deploy.sh` itself runs.
- **Verification:** `run_tests.sh` green (`relay/test_depcheck.py`, new); snapshot
  capture smoke-tested end to end against this dev host's own live `apt-get`/`dpkg`
  inventory (2656 packages, all 9 tracked prerequisites correctly mapped and
  compliant); `dnf`/`yum`/`pacman`/`zypper` paths were code-reviewed and
  unit-tested with mocks, not exercised against a live host of those distros.
- **Follow-up fixes from three rounds of adversarial review**, before this
  reaches `main`. Round one: the rollback unit's timeout chain (unit/script/relay
  each disagreed on how long a `dnf history undo` may run); the recorded
  transaction id was "whatever is newest on the host" rather than verified to
  have been caused by this run's own `install_deps()`; the "before" snapshot ran
  after `install_deps()` had already changed packages; `list_snapshots()` read
  full package arrays just for a summary; a failed reverse-dependency check
  rendered identically to a real "nothing depends on this"; and stale comments
  pointing at files that don't exist on this branch. Round two, found because
  round one's own `<timestamp>.summary.json` companion file broke
  `load_snapshot()`'s "latest" lookup: attribution was silently defeated in real
  execution even though every test passed, because "latest" resolved to the
  small summary object instead of the full snapshot (fixed by excluding
  summary files from that lookup, with a regression test that writes both
  files together). Round three, found by a cross-model check of round two's own
  fix: **rollback could still undo an unrelated transaction whenever the latest
  snapshot on disk was a "before" baseline rather than a completed "after"** —
  reachable through an aborted deploy, a failed "after" write, or rollback
  triggered mid-deploy, not an exotic race. `cmd_rollback()` now refuses unless
  the latest snapshot is labeled `after`. Attribution itself was also redesigned
  to be precise rather than inferred: `install_deps()` now brackets its own
  package-manager invocation tightly (a new `current-tx` subcommand, called
  immediately before and after `eval "$cmd"`) and threads the exact transaction
  id it observed through `--install-tx`, rather than comparing against any
  snapshot's own "current" reading — a coarser comparison could misattribute
  unrelated dnf/yum activity happening anywhere in the wider window between
  `install_deps()` finishing and the "after" snapshot actually running, at the
  very end of `deploy.sh`. Also hardened in this round: `deps-list`'s snapshot
  timestamp parameter (an authenticated caller's own request field) is now
  validated against the exact shape `now_timestamp()` produces before it can
  reach a filesystem path, closing a path-traversal read of any `.json` file
  the relay user can see; the same validation tightens "latest" against a stray
  non-snapshot `.json` file in the history directory. `run_tests.sh` green
  throughout (188 relay unit tests, up from 185; mutation-tested by reverting
  each of the round-three fixes individually and confirming the new tests
  fail).
  Round four, found by an independent cross-model check of round three's own
  fix: **the `install_deps()` bracket could still misattribute a pre-existing
  transaction.** `depsnapshot_current_tx()` returned empty stdout for both
  "no dnf/yum history yet" and "the query itself failed" alike; if the
  `tx_before` reading failed while `tx_after` happened to succeed, an
  already-existing transaction looked newly created — reproduced live via the
  reviewer's own harness. Fixed by making `get_latest_transaction_id()` return
  `(ok, tx_id)` instead of conflating the two states, with a new `current-tx`
  exit code `install_deps()`'s bracket now checks before comparing readings at
  all. Also closed: `cmd_rollback()` refusing only a `"before"`-labeled
  snapshot rather than anything that isn't `"after"`; the stale-transaction
  check (exit 4) and the round-three path-traversal fix both had zero test
  coverage of their own (confirmed by mutating away each check and finding the
  suite stayed green); `TIMESTAMP_RE` tightened against non-ASCII digits and a
  trailing newline; and a stale canned UI message for rollback's exit code 3
  that predated the new label check and masked the real refusal reason.
  **Explicitly deferred, named rather than silently left:** an unrelated dnf/yum
  transaction landing while `install_deps()`'s own install waits on dnf's lock,
  with that install then having nothing left to do, is still indistinguishable
  from a normal install — closing it needs inspecting the transaction's own
  command line or a dnf-only tagging scheme, not attempted this pass.
  `run_tests.sh` green throughout (198 relay unit tests, up from 188); the
  exact reviewer-reproduced scenario was reproduced standalone in bash and
  confirmed fixed; every fix mutation-tested individually.

## 1.10.10.20261015 - 2026-10-15

The Architecture tab shows the path from this page to the desktop as an interactive
picture instead of a text block (I63). Pick one of the seven session types and the
path, the ports and the programs involved light up. The legend separates code in this
plugin, programs it does not change, and the gnome-remote-desktop that was rebuilt by
hand on edt1.

The diagram ran on edt1 from 2026-10-03 as 1.10.9 without ever being committed. It was
validated on 2026-10-15 against the current code, the docs and the live host before it
landed, and the validation corrected what it said:

- guacd is a third-party build (Janua, pinned by digest), not an unmodified program. The
  firewall rule lets the relay's user and root open it, and it covers only guacd's port
  and the isolated ports 33000-33999, not 3389/3390 (I7) or the Wayland ports.
- The relay requires administrator mode only for Console, and for remote hosts when
  `EDY_RDP_REMOTE_ADMIN_ONLY=1`. It does not require it for the login screen.
- The patched gnome-remote-desktop label names edt1 and the login-screen path: the patch
  is hand-built, is not shipped, and is not used by the 3389 and headless daemons.
- The login-screen desktop has no seat. Isolated is refused while you are signed in at
  the machine, and only for uids 1000 to 1999. The Wayland desktop has no password. The
  allow-list matches host and port. The remote certificate is pinned only until reboot.
  Idle desktops are reaped after about 15 minutes, an unused greeter after about one.
- Layout: one shared slot for wayvnc and their VNC server, the x11vnc/Xvfb/xfreerdp3 order,
  wires that end at the boxes they point at, animations that stop on dimmed nodes, a
  readable accent in dark mode, and a keyboard-reachable scroll area.

Documentation corrected in the same change: KNOWN_ISSUES I29 addendum 6 (the grd patch
was re-deployed on 2026-09-09 and is live), ARCHITECTURE.md (why the bridge exists, which
leg speaks RDP and which VNC, the client-side administrator prompt) and SCENARIOS.md
(seven scenarios). `manifest.json`'s version is brought back in line with `VERSION`.
Presentation only: no relay, bridge or unit change.

## 1.10.8.20261003 - 2026-10-03

When the sign-in connection drops on its own after a GDM login, the page reconnects
to that same door once instead of leaving the last desktop frame with no input (I62).
Disconnect, an explained error, and a second drop before the new connection has been
up for 15 seconds do not start another attempt. Sound and resolution changes still
reconnect on their own.

The Remote Desktop page has an Architecture tab. It shows the browser-to-desktop
path, which door each Session choice uses, and what stays up when the connection
drops. Opening the tab does not start or stop a session.

## 1.10.7.20261001 - 2026-10-01

Fixes a host-wide networking defect (I61, Sev H) found by edy-proxy-go's R52 investigation on edt1: the
headless session-port rule (`/etc/nftables.d/edy-rdp-headless.nft`) was stateless, and because
33000-33999 lies inside the ephemeral port range it dropped the replies to every outbound TCP connection
of the host whose local port landed there — ~3.5 % of all of them, in multi-second bursts per
destination. On edt1 that flapped edy-proxy-go's public front-door VIP ~30 times a day.

- `hardening/edy-rdp-headless.nft`: `ct state established,related accept` first; loopback accepted; the
  drop is now `ct state new` only, so new off-box connections to a session port are still refused.
- New `/etc/sysctl.d/90-edy-rdp-headless.conf` (`net.ipv4.ip_local_reserved_ports = 33000-33999`) takes
  the session ports out of the ephemeral allocator. Installed/replaced by install.sh, removed by
  `--uninstall` (which also releases the live reservation when it is exactly ours).
- `edy-rdp-firewall.service` applies the sysctl and has an atomic `ExecReload=`; `deploy.sh` reloads an
  already-active firewall unit on every deploy (self-update included) and `--with-units` no longer
  relies on `enable --now`, which never re-read the rules on an upgraded host. Self-update's rollback
  paths, which run install.sh directly, do the same reload (`relay/selfupdate.py`).
- `install.sh --verify`: live reservation covers the range; warns on a competing sysctl.d writer of the
  key; as root, the LOADED headless table is the stateful one.
- New `tests/headless_nft_test.sh`, including a kernel test in a throwaway unprivileged user+net
  namespace that reproduces the incident with the old rule and proves the new one fixes it.

## 1.10.6.20260930 - 2026-09-30

New capability (I60): a "Logs…" button on the main Connect panel and both pop-out windows, opening a
fullscreen viewer over the browser's own clipboard/sound/keyboard trace log or the server-side relay/guacd
journal (scoped to the current session, or all sessions for an admin), with a text filter and selectable
columns persisted per source.

- The trace log is now also kept in a capped, in-memory array (2000 entries) as well as printed to the
  console, so it can be shown as a table.
- The server journal reads use the same `superuser:"require"` PolicyKit elevation the Self Tests panel's
  guacd checks already require; "all sessions" is additionally UI-disabled for a non-admin, and is capped
  to the last 6 hours (labeled as such in the dropdown) since it has no grep filter to narrow it.
- "This session" scoping works because the relay mints the session uuid and hands it to guacd as the
  connection id verbatim, so grepping either the relay's or guacd's journal by that uuid finds the same
  session's lines in both.
- A PolicyKit/auth failure reading the journal is now surfaced in the modal instead of silently rendering
  as "0 entries".
- New `tests/js/view_logs.test.js` (TESTHOOK-verbatim-extraction) covers the journal-line parser, including
  multi-line journal entries and CRLF output. `run_tests.sh` green.

## 1.10.5.20260930 - 2026-09-30

Fixes a bug in I59 found by the user actually using the feature on edt1 (not the adversarial review, not
this project's own testing): `Seat=seat0` is the wrong signal entirely for "the logged-in user's own
session". This project's RDP door hands off into an EXISTING desktop rather than a fresh physical login,
and that handed-off session never carries a `Seat=` — `loginctl show-seat seat0` was confirmed live to
report `ActiveSession=<the greeter>` permanently, regardless of who is actually logged in. Symptom: the
user saw "Dummy Output" as the only audio device on the real desktop they were using, while auto-resolution
kept picking the GDM greeter's own uid (which happens to have real hardware, but isn't the session anyone
is listening through). Fixed by preferring any `Class=user`, graphical (`wayland`/`x11`), `Active=yes`
session — regardless of `Seat=`/`Remote=` — over the seat0 greeter, which is now only the fallback when
nobody is logged into anything. A locked session is still preferred (mirroring one is this project's own
supported use case). New hermetic test
`pulse_bind_auto_prefers_active_user_session_over_seat0_greeter` reproduces the exact live topology,
mutation-tested against the original logic.

## 1.10.4.20260930 - 2026-09-30

Fixes a bug in I59 found by live testing on edt1 immediately after merge (not the adversarial review):
`edy-rdp-guacd.service` loads the generated `pulse-source.env` as a second `EnvironmentFile=` so podman
sees the resolved value, but systemd re-reads `EnvironmentFile=`s fresh per `Exec*` step of one activation
— so `resolve_and_persist_source()`'s own next invocation (guacd's `ExecStartPre`, moments later, same
restart) could inherit its own just-written value as `$PULSE_SOURCE`, mistake it for an operator pin, and
delete the file before podman's own fresh read — leaving the running container with the literal string
`"auto"` as `PULSE_SOURCE` (confirmed via `podman inspect edy-rdp-guacd` on edt1, worse than the original
bug this feature fixes). Fixed by only cleaning up the generated file when its content doesn't already
match the current value. New hermetic test `pulse_bind_reentrant_read_does_not_delete_its_own_resolution`,
mutation-tested; reproduced the exact restart cycle for real on `rockytest` before and after the fix.

## 1.10.3.20260930 - 2026-09-30

Fixes a live-reported bug (I59): edt1's `PULSE_SOURCE` named a sink that no longer existed on the host at
all, and the fixed seat uid it was bound to (1000) turned out not to be the actually-active session anyway
— the GDM greeter's own session was, and it had a real, working USB speaker device.

- `EDY_RDP_PULSE_SEAT_UID=auto` and `PULSE_SOURCE=auto` are now the defaults. Both re-resolve dynamically:
  the uid via `loginctl` (whichever session is active on `seat0` right now — the GDM greeter before a
  login, a human's own session after, as ONE mechanism rather than two separate code paths), the sink via
  `pactl get-default-sink` over that uid's own socket. Re-resolves on every login/logout (a new
  `edy-rdp-pulse-seat-auto.path` → `edy-rdp-pulse-rebind-auto.service` pair) and on every guacd start.
- The resolved `PULSE_SOURCE` lands in a new generated file guacd's unit loads as a second
  `EnvironmentFile=`, since (unlike the socket bind) it is a container start-time env var — a changed
  value can only reach guacd by restarting it, which the new rebind service does, only when it changed.
- An explicit pin (a numeric seat uid, or a literal sink name) is completely unaffected — same behavior as
  before. Leaving `PULSE_SOURCE` unset still means no audio channel at all.
- `deploy.sh` migrates an already-deployed `.env` to `auto` for either key, but ONLY when it still carries
  the exact old shipped default verbatim — any deliberately customized value is left alone.
- **Adversarial review before merge found and fixed 6 real defects** in the first draft: an oscillating
  resolved value could restart the shared guacd for every viewer with no cooldown (now debounced 30s);
  migrating to `auto` never disabled the superseded per-uid unit pair (now does); `install.sh --verify`'s
  audio-bind check silently stopped checking anything under the new `auto` default (now delegates to
  `edy-rdp-pulse-bind --check`); `EDY_RDP_PULSE_SEAT_SOCKET` broke under the new uid default (now trusts
  the override's own owner); a fixed temp filename raced under concurrent invocations (now `mktemp` +
  checked `mv`); unrelated-account login churn could wedge the new rebind unit into a failed state (now has
  a generous `StartLimit*=`); and the new `loginctl`/`pactl` calls had no timeout (now 3s, matching this
  project's own I40 precedent). See I59 for the full detail.
- New `pulse_bind_auto_resolves_seat_uid`, `pulse_bind_auto_uid_never_overrides_a_pinned_seat_socket`,
  `pulse_bind_auto_resolves_source_preview`, and `deploy_migrate_pulse_auto_defaults` in
  `tests/installer_tests.sh`, mutation-tested. Live-tested end to end on `rockytest` via the real
  `deploy.sh --with-units` flow. Live-verified (read-only) against edt1's actual current state: correctly
  resolved to the GDM greeter's uid and its real USB speaker device.

## 1.10.2.20260930 - 2026-09-30

New capability (I58): a "Type Clipboard" button next to Send/Receive clip, working around the confirmed
upstream guacd/x11vnc bug where a browser→remote clipboard push is silently dropped (accepted on the wire,
never applied on the guest — re-confirmed live today by cross-referencing a real browser trace against the
relay's own per-session opcode tally, which showed zero `clipboard` instructions ever reaching it).

- Reads the local clipboard exactly like "Send clip" does, then **types** the text into the session one
  keysym at a time via `sendGuestKeyEvent` directly (the same one-shot injection `sendKeysymTap()` already
  uses for the Win key), so it inherits the existing keycode/Shift corrections (I45) for any punctuation it
  contains.
- Character → keysym mirrors the vendored `Guacamole.Keyboard`'s own X11/Unicode convention exactly
  (diffed against it over code points 0–0x400), with one deliberate fix: `"\n"`/`"\r"` are forced to the
  real Return keysym (`0xFF0D`) instead of the vendored library's Linefeed (`0xFF0A`, a keysym with no key
  on the Xvfb "us" keymap — verified with a standalone `vm` probe). CRLF pairs produce one Return.
- Non-ASCII text needs no server-side change: x11vnc's `-add_keysyms` (already this build's default)
  dynamically maps any keysym Xvfb doesn't have a key for.
- **Adversarial review before merge found and fixed 4 real defects** in the first draft: injected typing
  shared state with real physical keystrokes via `keyboard.press()`/`release()` (dropped/duplicated
  keystrokes, now sends via `sendGuestKeyEvent` directly instead); code points 0x7F–0x9F mapped to the
  wrong keysym; no reentrancy guard against double-clicking the button; an unbounded synchronous loop that
  could hang the tab on a large clipboard (now chunked with a yield + progress status every 200 chars).
  See I58 for the full detail.
- New `tests/js/type_clipboard.test.js` (15 tests, TESTHOOK-verbatim-extracted like I45/I56's own tests),
  mutation-tested, including regression tests for all 4 fixed defects. `run_tests.sh` green (35 JS tests,
  up from 20).

## 1.10.1.20260929 - 2026-09-29

Fixes a live-reported bug (I56): a held modifier (classically Alt, via Alt+Tab) "sticks" on the
guest for as long as the session is unfocused — not just for one keystroke on returning.

- **Root cause: a lost keyup, not a delivery-ordering problem.** The tunnel is a single ordered
  channel over TCP — nothing in it can reorder or drop a sent instruction. The browser itself
  only ever delivers `keyup` to whatever element holds DOM focus, and losing focus never
  synthesizes one — so a key held down when focus leaves the session leaves `Guacamole.Keyboard`
  believing it is still pressed for the entire time the session is unfocused (any mouse click,
  drag or scroll on the guest during that window arrives as an Alt-combo too), with nothing
  telling it otherwise until the library's own reactive self-correction runs on the next keyboard
  event — correctly releasing the stale modifier *before* that new key, not misreading it as a
  combo (corrected from this fix's own first draft after adversarial review checked it against
  the real vendored library and real Chromium/X11 behavior — see I56 for the full correction,
  including what to check next if the exact originally-reported symptom persists).
- **Fix:** `guac-rdp.js` now calls `Guacamole.Keyboard`'s own `reset()` (a real, existing API —
  releases every keysym it still tracks as pressed, routed through the normal keyup path so the
  **guest** actually gets told) the moment focus is lost, bound to the display element's own
  `blur`, `window`'s `blur`, and `visibilitychange` (backgrounded/minimized tabs) — no single one
  of the three reliably covers every way a session can stop receiving key events, and firing more
  than one for the same event is harmless (measured ~1µs per no-op call). `resetShiftAdjust()`
  runs alongside it as defence in depth for the narrower shiftAdjust/pressed desync case
  `teardown()` already guards against elsewhere. **Known, accepted trade-off:** a modifier held
  THROUGH a focus round-trip without ever being physically released gets spuriously released too
  (the next physical press restores it) — reviewed and preferred over the alternative of a
  modifier that can stay stuck down indefinitely.
- **Bonus fix, pre-existing:** `teardown()` never released a held key on disconnect either, and
  dropping the session mid-autorepeat left the library's own repeat timer running against a
  nulled keyboard, throwing indefinitely. `teardown()` now calls `keyboard.reset()` too.
- **New trace category:** the "Trace clipboard/sound" toggle (I53) is now "Trace
  clipboard/sound/keyboard" — logs when a focus-loss reset fires, never which keys were involved.
- **Investigated separately, not implemented:** a custom ACK/retransmit protocol was considered
  and rejected — there was never a lost or reordered wire message to retry, only a browser-native
  event the OS does not raise on focus loss, so that would have added latency to fix nothing. A
  "Send text" batch-entry button is feasible on top of the vendored library's own existing
  `Guacamole.Keyboard.prototype.type(string)` but addresses a different concern; not built here.
- **Also found, deferred: I57**, an unrelated pre-existing race where a rapid reconnect during
  graceful disconnect's 800ms grace window can null a brand-new session's client.
- **Verification:** new `tests/js/keyboard_blur.test.js`, extracting the actual shipped wiring
  verbatim (same `TESTHOOK` pattern as I45's `keyboard_remap.test.js`) — one block for connect-time
  setup, one for `teardown()`'s own cleanup — against a minimal, hand-written, spec-correct
  `EventTarget` stand-in. Node's own built-in `EventTarget` was found, while writing this test, to
  deviate from the DOM spec on bare-boolean `capture` matching between `addEventListener`/
  `removeEventListener` (confirmed against jsdom and the DOM spec), which would have hidden real
  listener-leak bugs. An independent adversarial review then found 3 more leak paths this test
  didn't yet cover (a leaked `window`/`document` listener in either block, and a capture-flag
  mismatch) — all three now have dedicated, mutation-tested coverage. That same review separately
  verified the fix against real headless/CDP Chromium in Xvfb with genuine X11 focus changes:
  clean listener counts across reconnects, correct single-release behavior, ~106ms for 100,000
  no-op resets, and no misfire in either the pop-out windows or the Keyboard-Lock fullscreen path.
  `run_tests.sh` green throughout (20 JS tests, up from 10).

## 1.10.0.20260929 - 2026-09-29

Renames the console shadow-gate's group to match this project's own naming convention, and
reverses part of I50's original 1.8.0 decision: `deploy.sh --with-users` now guarantees the
group exists instead of leaving it entirely to an operator.

- **Renamed:** `EDY_RDP_SHADOW_GROUP`'s default is now `cockpit-guac-rdp-shadow` (was
  `rdp-shadow`, chosen before I51's `cockpit-guac-rdp` rename). Updated everywhere the old
  default was a literal: `.envdefault`, `relay/edy_rdp_relay.py`'s three parameter/argparse
  defaults, `relay/test_edy_rdp_relay.py`'s `_conn()` fixture, `README.md`,
  `docs/SCENARIOS.md`, and (found by adversarial review — missed in the first pass)
  `systemd/edy-rdp-relay.service.in`'s own `Environment=` fallback line, which `.env` normally
  shadows but which would otherwise gate console-shadow access on the old group name on any
  host where `EDY_RDP_SHADOW_GROUP` were ever absent from the effective `.env`.
- **New migration (I55):** `deploy.sh` gained `migrate_shadow_group_rename()`, run
  unconditionally right after the existing `migrate_group_rename()` on every deploy —
  renames a real `rdp-shadow` group in place (GID and members preserved) unless
  `cockpit-guac-rdp-shadow` already exists, and separately rewrites an `.env` that carries
  the exact old default line to the new one, never touching a deliberately customized value.
  Both halves are idempotent and, like `migrate_group_rename()`, never run against a
  staged/DESTDIR test roundtrip's host.
- **New capability (I55): `--with-users` now guarantees the shadow group exists.** A new
  `ensure_shadow_group()`, gated behind the same `--with-users` flag `RELAY_GROUP`/
  `RELAY_USER` already use, creates the resolved `EDY_RDP_SHADOW_GROUP` with `groupadd
  --system` if it is non-empty and missing. Runs *after* the installed `install.sh`
  completes (not beside `create_users()`), so it reads the final, reconciled `.env` rather
  than guessing at a pre-reconciliation value.
- **Docs:** `docs/KNOWN_ISSUES.md` I55 records the rename, the migration, and why the
  `ensure_shadow_group()` call has to run after `install.sh` rather than beside
  `create_users()`. `README.md` and `docs/SCENARIOS.md` updated to the new default and the
  new `--with-users` behavior; `lib/edy-rdp-env.sh`'s `EDY_RDP_SHADOW_GROUP` validation
  comment now notes `--with-users` as the other way the group comes to exist (the
  no-existence-check validation logic itself is unchanged).
- **Verification:** `run_tests.sh` green throughout (199 relay unit tests, unchanged —
  only a test fixture default moved). `tests/installer_tests.sh` gained two tests:
  `deploy_migrate_shadow_group_rename` and `deploy_ensure_shadow_group`, both driving the
  real functions (extracted by a `sed` range, the same technique this suite's own
  `load_manifest()` already uses) against fake `getent`/`groupmod`/`groupadd`/`say` shell
  functions — real system commands are never invoked, so this suite's own "non-root,
  nothing on the host touched" invariant holds.

## 1.9.3.20260929 - 2026-09-29

Adds five new read-only checks to the Self Tests panel (I54), each turning something this
project had already identified as a real risk — but only checked at install/deploy time, or
only noted in a design document — into a live, on-demand check.

- **"guacd image matches the pinned digest"** — the live equivalent of `install.sh --verify`'s
  own check 2, so drift from the pinned `GUACD_IMAGE` is visible anytime, not just at deploy.
- **"gnome-remote-desktop patch integrity"** — the live equivalent of `install.sh --verify`'s
  check 3 (`patches/README.md`): flags a reverted-to-stock daemon (the 3390 greeter handover
  will fail) and, separately, a still-patched daemon whose `apt-mark hold` was lifted (the next
  unattended upgrade will remove it).
- **"No anonymous PulseAudio TCP (4713)"** — turns the still-open KNOWN_ISSUES I44 finding into
  a live check instead of something only documented.
- **"Vendored client library ownership matches served tree"** — turns the DEFENSE-LAYER design
  review's D-13 finding (`guacamole-common-js/all.min.js` owned differently from the rest of
  this plugin's served files) into a live check against `manifest.json` as the reference.
- **"cockpit-guac-rdp group exists with expected membership"** — confirms the I51 rename's
  group still exists with `edy-relay` as a member, live and on demand.
- **Deliberately not added:** a "Dependency tracking status" check for the still-unmerged,
  separate dependency-tracking feature — it will ship with that branch instead of referencing a
  control op that doesn't exist on `main` yet.
- **Verification:** `run_tests.sh` green throughout. A jsdom smoke test (scratch project, not a
  repo dependency, deleted after use) drove six scenarios through the real "Run self tests"
  button (fully healthy, fully broken, patch-never-applied skip, patched-but-unheld vs. stock as
  distinct failures, group-exists-but-wrong-membership, guacd-not-running skip) — every check
  produced the exact expected status and detail text. Also live-tested: a full `deploy.sh
  --with-users` onto the `rockytest` Rocky 9 container confirmed every check's real shell command
  parses genuine dnf-host output correctly and passes once deployed (guacd correctly SKIPs there,
  since Rocky 9 lacks a stock FreeRDP 3 package — pre-existing, unrelated to this change); edt1
  confirmed the patch-integrity check's PASS path against the actually-patched daemon; and a
  read-only check of edt1's own current state incidentally reconfirmed two already-known gaps this
  feature exists to catch (I44's PulseAudio TCP listener is still live; edt1 has not been updated
  past the pre-group-rename `edy-rdp` name).

## 1.9.2.20260929 - 2026-09-29

Fixes a live-reported false-fail in the "guacd build" self-test, and adds opt-in tracing for
clipboard and sound. Written against an earlier point in this project's history (before
self-update/shadow-gate/group-rename existed) and merged in after them — renumbered from its
original I49/I50 to I52/I53 to avoid colliding with the I49/I50 those features claimed in the
meantime.

- **Fixed (I52): "guacd build (FreeRDP 3 needed for grd)" always failed for a non-admin,
  passed only with Administrative access.** The check's own `stSpawn2` helper ran
  `podman ps --filter name=edy-rdp-guacd` with `superuser: "try"`, which does NOT reject for a
  non-elevated Cockpit session — it silently runs the command as the plain logged-in user
  instead. `edy-rdp-guacd` runs under ROOT's rootful podman, a separate scope from a regular
  user's own rootless one, so the unprivileged query returned empty output (not an error) and
  the check's own `if (!img)` branch read that as "container is not running" — a false FAIL,
  not the intended skip. Fixed by switching to `superuser: "require"` (the same option this
  file's own admin-elevation-challenge code already uses), which actually rejects when not
  elevated, correctly routing into the existing skip-on-rejection handler. No new prompt is
  introduced anywhere.
- **New (I53): an opt-in "Trace clipboard/sound" toggle.** Off by default, persisted the same
  way the Clipboard/Sound toggles already are. Logs every decision point either feature makes
  (audio negotiated at connect? `AudioContext` suspend/resume and why; both clipboard
  auto-sync directions with byte counts and every skip/block reason; the manual Send/Receive
  clipboard buttons) to the browser console under a `[guac-rdp:clipboard]`/`[guac-rdp:sound]`
  prefix — byte counts only, never clipboard contents, so it is safe to leave on during a live
  support session. Zero console output, and effectively zero cost, when the toggle is off.
- **Verification:** `run_tests.sh` green; a jsdom smoke test (scratch project, not a repo
  dependency) confirmed the toggle's own on/off markers and that the Clipboard/Sound toggles'
  trace lines appear only while tracing is enabled.

## 1.9.1.20260929 - 2026-09-29

Fixes a real, high-severity defect in 1.9.0's group-rename migration, found by a
multi-agent adversarial review (three dimensions in parallel — rename completeness,
migration safety, whether the new non-admin-access test/docs actually prove what they
claim — each candidate finding independently re-checked by a skeptic on a different
model) before this ever reached edt1 or was pushed. 5 of 6 candidate findings confirmed;
1 refuted.

- **HIGH: gating the `groupmod` migration behind `--with-users` broke the very redeploy
  pattern this project uses every day.** `install.sh`'s preflight has always required
  `$RELAY_GROUP` to exist unconditionally, assuming a fresh host ran `--with-users` once
  and every plain redeploy since could rely on the group already being there. 1.9.0 gated
  the *rename* behind that same flag — so a plain `deploy.sh` (the pattern used for every
  routine update this project makes, and the only one self-update's own `deploy.sh`
  invocation ever uses) would warn correctly and then immediately hit install.sh's fatal
  group-missing check anyway, on every host deployed before this rename. Verified against
  edt1's actual state (`edy-rdp:x:970:cptest,eddie,cpadmin,eddie2` exists;
  `cockpit-guac-rdp` does not) and reproduced end to end: self-update to 1.9.0 would have
  failed deterministically on the one real deployment until an operator intervened by
  hand. Fixed: the rename is now its own `migrate_group_rename()`, run unconditionally in
  `do_deploy()` — same reasoning as the pre-existing `migrate_legacy_env()` — while
  `create_users()` (still `--with-users`-gated) goes back to a plain check-and-create for
  a genuinely fresh host.
- **A bug the fix itself introduced, caught by this project's own test suite before it
  shipped:** making the migration unconditional meant it also ran during the staged/
  DESTDIR roundtrip test, which executes on a real host that may itself have a genuine
  `edy-rdp` group (this one does) — and attempted `groupmod` against this session's actual
  system group table during a test that must never touch real host state.
  `run_tests.sh` caught it immediately; confirmed no mutation actually occurred before
  fixing it with the same `-z "$D"` guard `preflight()`'s noexec check already uses.
- Two low-severity doc fixes: the CHANGELOG's own verification paragraph mis-stated the
  post-rename test count (203 instead of 199), and two stale `relay/selfupdate.py`
  comments still named the pre-rename group.
- Refuted: a claim that the new `NonAdminAccess` tests prove nothing (they'd also pass
  for an admin uid) — true but beside the point; a mutation test confirmed they correctly
  fail if an admin gate is later added to any of the four scenarios they cover.
- **Verification:** `run_tests.sh` green throughout, including the previously-failing
  staged installer/deploy roundtrip test.

## 1.9.0.20260929 - 2026-09-29

Renames the relay's unix group from `edy-rdp` to `cockpit-guac-rdp` (matching the
project's own name), with a real migration so an already-deployed host — edt1,
today, with real members in the old group — does not silently lose access; adds an
automated test that locks in an existing property (non-admin group members already
have full access to most scenarios); and writes that access model down in one place
for the first time, along with an honest hardening analysis.

- **Rename.** Every place the group name is a literal — `install.sh`'s manifest
  (`RELAY_GROUP`), `relay/selfupdate.py`'s hand-kept-in-sync duplicate,
  `relay/edy_rdp_relay.py`'s `--group` fallback default, the three systemd unit
  files' `Group=`/`SocketGroup=` lines, `systemd/edy-rdp-tmpfiles.conf`'s GID
  column, and the legacy `pod/edy-rdp-pod.yaml` — now says `cockpit-guac-rdp`.
  Unit names, `/run/edy-rdp` paths, `/usr/libexec/edy-rdp`, every `EDY_RDP_*`
  env-var name (including `EDY_RDP_ADMIN_GROUP`/`EDY_RDP_SHADOW_GROUP`, whose
  *names* contain `EDY_RDP` but whose *values* are unrelated unix groups), and
  the nftables table names are all project identifiers, not the group, and are
  untouched. Prose in README.md and docs/ updated to match.
- **The migration that makes this safe.** A naive check-and-create
  (`getent group cockpit-guac-rdp || groupadd`) would have left an existing
  host's real `edy-rdp` group — GID and members intact — sitting unused while a
  brand-new, EMPTY `cockpit-guac-rdp` group got created, and every existing
  member would have silently lost access the moment the relay/sockets picked up
  the new group name on their next restart. `deploy.sh`'s `create_users()`
  (still gated behind `--with-users`, like every other host-mutating action in
  this script) now tries `groupmod -n cockpit-guac-rdp edy-rdp` — same GID, same
  members, nothing dropped — before ever falling back to a fresh `groupadd`,
  which now only happens when *neither* name exists (a genuinely new host). A
  plain `deploy.sh` run (no `--with-users`) cannot perform that rename itself —
  matching how this script never mutates the host without the flag — so it now
  warns loudly instead, if the old group exists and the new one does not yet,
  naming the exact `groupmod` command an operator needs before the next relay
  restart or unit reload.
- **New test:** `relay/test_edy_rdp_relay.py`'s `NonAdminAccess` proves, for the
  first time as an explicit assertion, that isolated / virtual monitor /
  wayland-vnc / greeter never raise `Refuse` for a non-admin, non-elevated uid —
  `ADMIN_ONLY_SCENARIOS` is exactly `{"console"}`, so reaching the relay (i.e.
  group membership) has always been the whole gate for these four. Nothing in
  the relay's behavior changed; this closes the gap that nothing in the test
  suite asserted it.
- **New doc:** `docs/GROUP-ACCESS-MODEL.md` states plainly what the group gate
  is necessary AND sufficient for, what needs more (console: always admin, plus
  `EDY_RDP_SHADOW_GROUP` when mirroring a different seated user; remote/vnc:
  an admin-populated `EDY_RDP_REMOTE_ALLOW`), the greeter scenario's specific
  risk (a member can attempt to sign in as any account the host knows, not just
  their own), and concrete operator hardening recommendations. README.md gets a
  short "Who the group actually admits" section pointing at it; the
  `usermod -aG $RELAY_GROUP <user>` banner in `deploy.sh`/`install.sh` now
  points there too, since on its own it reads as a complete instruction when it
  never was one.
- **Verification:** `run_tests.sh` green throughout (199 relay unit tests, up
  from 195 -- 67 of them in `relay/test_edy_rdp_relay.py` alone, up from 63;
  `install.sh --verify`'s manifest-completeness gate and the staged
  installer/deploy roundtrip tests unaffected).

## 1.8.1.20260929 - 2026-09-29

Fixes two real bugs in 1.8.0's shadow-group gate, both found by a multi-agent adversarial
review (four dimensions in parallel — seat-identity detection correctness, whether the
fail-closed design is actually fail-closed everywhere, config/deploy safety, test/doc
accuracy — each candidate finding independently re-checked by a skeptic on a different
model) before this ever reached edt1 or was pushed. 3 of 7 candidate findings confirmed; the
other 4 — including a claim that uid 0 unconditionally bypasses the gate — refuted (root
already has every capability this gate could restrict, and cannot log into this project's
Cockpit at all under its own shipped `disallowed-users` default).

- **`seated_uids()`'s per-session failure handling was exactly backwards for an
  authorization function.** It treated a `loginctl show-session` call that raised or
  returned non-zero the same as "that session doesn't exist" (skip and continue), copying
  `_active_graphical_sessions()`'s existing precedent for a narrow session-ended-mid-query
  race — but that precedent's function is cosmetic (a miscounted desktop-in-use tally),
  while this one decides who may watch whom. Reproduced: `list-sessions` reporting two real
  seated uids while every `show-session` call failed made the function return an EMPTY set
  instead of `None`, silently skipping the shadow-group check for an admin who was never
  actually verified against it — in precisely the situation the fail-closed `None` path
  exists to catch. Fixed: any `show-session` failure now fails the WHOLE call closed
  (`None`), not just that one session.
- **Two integration tests used uid 0 (root) to prove the gate correctly does not apply**
  when nobody else is seated or the requester is the one seated — but `is_admin()` exempts
  uid 0 unconditionally regardless of group, so those tests could not tell "the exemption
  logic worked" apart from "the gate ran and trivially passed because the caller is root." A
  mutation test proved it: hard-coding the gate to apply unconditionally still left the whole
  suite green. Fixed by switching both to a non-root admin uid with `is_admin()` mocked
  explicitly.
- **Verification:** `run_tests.sh` green throughout. A new `SeatedUidsSubprocessHandling`
  test class drives the real `seated_uids()` against a fake `subprocess.run` (every prior
  test monkey-patched `seated_uids()` itself away entirely, so this exact regression had zero
  coverage) — clean success, a greeter correctly excluded, and every categorical-failure mode
  asserted to return `None`. `relay/test_edy_rdp_relay.py` now has 63 tests (up from 55).

## 1.8.0.20260929 - 2026-09-29

New capability: a shadow-group gate for the console (mirror) scenario, on top of the
existing admin gate (I4), which is completely unchanged. Being a Cockpit administrator
already decides whether you may use the console mirror at all; it says nothing about
whether you may point it at a **different signed-in user's** active desktop rather than
an empty seat or your own. That is a genuinely separate privacy question, and this
release gives it its own, separately-provisioned answer.

- **The gate.** When a console connect targets a seat where a DIFFERENT uid than the
  requester is currently signed in, the requester must also be a member of a
  configurable unix group (`EDY_RDP_SHADOW_GROUP`, default `rdp-shadow`) — checked with
  the exact same `is_admin(uid, group)` primitive the admin gate already uses (it was
  already a generic group-membership check despite its name), reused as-is against a
  different group. Nobody seated, or the same user seated as the requester, needs
  nothing beyond the admin gate, exactly as before. Evaluated fresh on every console
  connect attempt, never cached, since who is seated can change between connects.
- **`seated_uids()` (new, `relay/edy_rdp_relay.py`)** answers "who, if anyone, is
  physically at the seat right now" via `loginctl list-sessions` + `show-session -p
  User`, built on a new pure classifier `_is_seated_graphical_session()` (active,
  graphical, seated, non-greeter). It is FAIL-CLOSED by design — returns `None`, not an
  empty set, when it cannot determine this at all — the deliberate opposite of the
  existing `physical_session_locked()`, which fails OPEN because it only relabels an
  opaque bridge error and must never block a connection. A new pure
  `shadow_gate_required(seated, requester_uid)` turns that into the actual yes/no
  decision, treating `None` as "cannot rule out someone else."
- **Fail-closed by default, and deliberately not host-validated for existence.**
  `rdp-shadow` is a brand-new, project-specific group name that will not exist on any
  host until an operator creates it. Unlike `EDY_RDP_ADMIN_GROUP` (which `lib/edy-rdp-
  env.sh` requires to already exist — `sudo` does, on essentially every real Linux
  host), `EDY_RDP_SHADOW_GROUP` is validated only for shape (empty, or a syntactically
  valid group name), never existence, and is deliberately left out of `install.sh`'s
  `REQUIRED_ENV` — the same precedent `EDY_RDP_REMOTE_ALLOW` already set. Refusing every
  install and routine redeploy (this project's own edt1 included) until an operator
  pre-creates a custom group would be a needless, deploy-breaking foot-gun; `is_admin()`
  already turns a missing group into "nobody is a member" with no crash risk, which is
  exactly the safe, fail-closed default this feature ships with. `.envdefault` ships it
  non-empty (`rdp-shadow`) so the gate is live on every fresh install; an operator may
  explicitly blank it in their own `.env` to turn this extra check off entirely and
  revert to admin-only console gating. The group itself is **not** auto-created by any
  tooling here — `groupadd rdp-shadow` + `usermod -aG rdp-shadow <user>` (or pointing
  the variable at an existing group) is an operator's own, deliberate step.
- **Threaded exactly like `EDY_RDP_ADMIN_GROUP`:** `.envdefault` → `Environment=` +
  `--shadow-group` in `systemd/edy-rdp-relay.service.in` → `--shadow-group` (argparse,
  default `rdp-shadow`) in `edy_rdp_relay.py`'s `main()` → `handle()`'s args tuple →
  `Connection.__init__`'s `self.shadow_group`, consumed by `is_admin(self.uid,
  self.shadow_group)`.
- Documented in `README.md` (Configuration) and `docs/SCENARIOS.md` (extends the
  existing Console section); `docs/KNOWN_ISSUES.md` I50 records the design reasoning in
  full, including why `seated_uids()`'s fail-closed posture must not be "fixed" to match
  `physical_session_locked()`'s deliberately different fail-open one.
- **Verification.** `relay/test_edy_rdp_relay.py`: `SeatedSessionPredicate` and
  `ShadowGateDecision` exercise the two new pure functions directly with literal
  fixtures (no subprocess, same style as the existing `LockedScreenHint`);
  `ConsoleShadowGate` drives the real `_peek_scenario_from_connect` end to end with
  `seated_uids()` monkey-patched (same style already used for `R.bridge.start_bridge`),
  covering nobody-seated, same-user-seated, a-different-uid-seated with and without
  shadow-group membership, the `None` fail-closed path with and without membership, and
  `EDY_RDP_SHADOW_GROUP=` empty disabling the gate. `run_tests.sh` green throughout (187
  relay unit tests across all four suites, up from 175 (12 new); the existing admin gate
  and every other suite are unaffected — same wording, same code path, no regression).

## 1.7.1.20260929 - 2026-09-29

Fixes five real defects in 1.7.0's self-update feature, all found by a multi-agent
adversarial review of that feature (four dimensions in parallel — supply-chain/code-
execution safety, rollback/health-check correctness, admin-gate/API conformance,
deploy-manifest completeness + UX — each candidate finding then independently
re-checked by a skeptic on a different model) before any of it reached edt1 or was
pushed. 5 of 10 candidate findings were confirmed real; the other 5 — including a
"critical"-labelled tar-extraction symlink bypass — were checked against the actual
code, reproduced or disproved concretely, and refuted (the symlink-bypass claim was
real as a code-level flaw in the pre-3.12 fallback, but not reachable via a genuine
GitHub-generated tarball: a git tree cannot hold both a symlink entry and a file entry
nested under the same name; hardened anyway as defence in depth, see below).

- **No mutual exclusion between apply and rollback (high severity).** An admin
  clicking "Roll back" while "Update now" still looked slow enough to be stuck (a
  realistic scenario — apply can take up to 300s) started a SECOND privileged oneshot
  unit racing the first one's swap of the SAME `payload` symlink and its restart of the
  SAME relay unit. Reproduced: two processes racing the real `swap_payload_and_install
  ()` lost the payload symlink update on roughly half of 20,000 stress-test iterations.
  Fixed with `relay/selfupdate.exclusive_run()` — a non-blocking `flock()` on
  `<install-root>/.selfupdate.lock`, held for the ENTIRE apply/rollback run by both
  privileged scripts; the second script to try exits immediately with a new exit code
  6 ("already in progress") rather than queuing behind the first, since queuing would
  mean the recovery action silently waits minutes behind whatever it was trying to
  recover from. `swap_payload_and_install()` also now uses a per-process-unique temp
  symlink name (`payload.new.<pid>`, not one fixed name) as defence in depth on top of
  the lock, matching `deploy.sh`'s own versioned `$NEW.tmp` convention.
- **Self-contradictory diagnostic on the worst-case exit path (medium).** When the
  automatic rollback's OWN payload swap succeeded but the relay still failed its health
  check afterward (e.g. crash-looping for an unrelated reason), the recorded message
  called that successful swap "also failed", gluing the SUCCESS string returned by
  `swap_payload_and_install()` into a sentence claiming failure — and separately
  captured `restart_err` (if the rollback's own restart command failed) but never
  actually included it anywhere an operator could see it. This is exactly the "a human
  is needed right now" triage path, so the misleading text mattered most exactly when
  it was read. Fixed: `edy-rdp-selfupdate-apply.py` now distinguishes three genuinely
  different failure modes (swap itself failed / swap ok but restart failed / swap and
  restart ok but health check still failed) and reports each with its own accurate text.
- **Rollback's refusal message collapsed "none" and "ambiguous" (low).** A host with
  more than one older `payload-<version>` directory on disk (raised `KEEP`, or a host
  where `install.sh`/the image pull failed mid-deploy before `deploy.sh`'s own pruning
  ran) got told "no earlier version is available" — factually wrong, and it hid the
  actually actionable fix (remove the extra directory). Fixed: `SelfUpdate.rollback()`
  now returns a distinct, accurate message for `none` vs. `ambiguous` vs. a missing/
  broken `payload` symlink, instead of one generic string for all three.
- **"No releases published yet" rendered as a bold red error (medium).** This
  repository genuinely has no GitHub Releases yet (see `docs/SELFUPDATE.md`), so this
  is the exact state every install sees on day one — but it shared the same untyped
  `check_error` field as a real GitHub outage, and the frontend styled ANY `check_error`
  in bold `--err` red. An administrator opening the brand-new Update tab on this very
  repo saw a scary-looking error for a state that is completely expected. Fixed: a new,
  typed `no_releases` boolean (not a string match) lets the frontend render it as a
  calm informational line instead.
- **Zero test coverage for the actual extraction path (low, but the fix it enabled was
  not low).** `relay/test_selfupdate.py` had no test touching `_safe_extract()` or
  `fetch_and_extract_release()` at all — the single function that runs, as root,
  against internet-fetched content. Writing that coverage immediately surfaced a real
  bug this pass had not otherwise caught: on this host's actual Python (3.14, which
  DOES have `filter="data"`), a path-traversal tarball raises `tarfile
  .OutsideDestinationError` — a plain `tarfile.TarError`, not `SelfUpdateError` — which
  `_safe_extract()` only caught as `TypeError` (its signal for "no `filter=` support")
  and so let propagate uncaught, meaning the privileged script would have crashed with
  a raw traceback (exit 1, unclassified) instead of the intended, accurate "fetch/
  extract failed, nothing on this host was touched" (exit 3). Fixed by catching
  `tarfile.TarError` explicitly and wrapping it as `SelfUpdateError`. Also hardened the
  pre-3.12 manual fallback to reject any symlink/hardlink member outright (the
  refuted-but-real flaw noted above: its realpath containment check cannot see a
  not-yet-extracted symlink, so a symlink member followed by a file nested under it
  could pass the check and get written through the symlink on an unpatched
  interpreter) — unreachable via a real GitHub tarball per the refutation above, but
  cheap, correct, and removes the "looks exploitable until you check git's tree model"
  ambiguity for any future reader.
- **Verification:** `run_tests.sh` green (`node --check` clean; 160 relay unit tests,
  82 of them in `test_selfupdate.py` alone, now including `SafeExtract` — happy path,
  `../` traversal on both the real `filter="data"` path and a forced pre-3.12 fallback,
  and the symlink-through-fallback case as a reproduction of the refuted "critical"
  finding — `ExclusiveRunTest`, exit-code-6 mapping for both apply and rollback, the
  ambiguous-vs-none message distinction, and the `no_releases` flag's cache round trip).

## 1.7.0.20260929 - 2026-09-29

New capability (I49): the plugin can now check this project's own GitHub repository
for a newer tagged Release than what is installed, and apply it — with AUTOMATIC
rollback if the newly-installed version fails a post-restart health check. This entry
covers the **backend control-API half** only (relay + privileged units + polkit +
deploy manifest + docs + tests); the Update tab itself (the Cockpit-facing UI) is a
separate piece built against the contract documented below and in `docs/SELFUPDATE.md`.

- **Why GitHub, never local git:** a deployed host has no git repository at all —
  `deploy.sh`'s own `copy_declared_payload_into()` explicitly excludes `.git/`, `docs/`,
  `deploy.sh` itself, `CHANGELOG.md` and `README.md` from what ships into
  `/opt/cockpit-guac-rdp/payload-<version>/`. So "check for updates" goes through the
  GitHub API, and "apply" means fetching a fresh copy of the repo tree at a tag (which
  DOES include `deploy.sh` — that exclusion is `deploy.sh`'s own packaging step, not
  something present in a tagged tree) and re-running **that** `deploy.sh` against the
  existing install root, reusing its payload-swap/`.env`-reconcile/preflight logic by
  invoking it rather than reimplementing it. Python stdlib only for all of it
  (`urllib.request`, `json`, `tarfile`, `hashlib`, `socket`, `subprocess`) — this
  project's own stated philosophy ("relay/reaper are stdlib Python 3, no PyPI
  dependencies") and `requires.txt` pin no `curl`/`jq`/`git`, so none were added.
- **New module `relay/selfupdate.py`** (imported by `edy_rdp_relay.py` exactly like
  `session_registry.py`/`control.py`/`bridge.py` already are): version parse/compare for
  this project's `maj.min.patch.YYYYMMDD` scheme; the GitHub `releases/latest` call;
  atomic cache read/write to `/run/edy-rdp/update-status.json` (write-to-temp-then-
  `os.rename`, chowned back to `edy-relay:edy-rdp` since both the unprivileged relay and
  the ROOT-run apply/rollback scripts write it); tarball fetch+extract guarded against
  path traversal (`extractall(..., filter="data")` on Python 3.12+, a manual per-member
  containment check on the 3.9–3.11 this project's `requires.txt` also supports); the
  health check (`systemctl is-active` + a real `{"op":"ping"}` round-trip on the control
  socket, retried ~20s); and the `SelfUpdate` class (mirroring `DesktopUI`'s shape) that
  `relay/control.py` calls through injection.
- **Four new control-socket ops** — `update-status`, `update-check`, `update-apply`,
  `update-rollback` — wired into `handle_control()` via a new injected `selfupdate=`
  parameter, following the exact contract in `docs/SELFUPDATE.md`. Status/check are
  read-only for any authenticated caller (status never blocks on GitHub's latency; check
  forces a live call, server-side rate-limited to 60s). Apply is admin-gated PLUS a
  typed-hostname confirmation (same pattern as the Desktop UI tab's `stop`/`disable`);
  rollback is admin-gated with NO confirmation (this project's convention: the recovery
  action stays low-friction, the disruptive one carries the confirmation). Neither op
  ever trusts a caller-supplied version — apply re-validates against the relay's own
  cache, and the privileged script re-validates AGAIN against a fresh GitHub call before
  touching anything.
- **Two new privileged units, deliberately NOT templated:** `edy-rdp-selfupdate-apply
  .service` and `edy-rdp-selfupdate-rollback.service` take no `%i`, no instance argument
  at all — one step past this project's existing `%i`-templated pattern
  (`edy-rdp-deskui@`, `edy-rdp-unlock@`), because it means **zero** caller-influenced
  data crosses the `systemctl start` privilege boundary: "apply" always means "whatever
  the script's own fresh GitHub call says is latest", "rollback" always means "the one
  non-current `payload-<version>` directory on disk, refuse cleanly if that isn't
  exactly one". Both added to the SAME polkit rule (`hardening/edy-rdp-headless.rules`)
  that already whitelists `edy-relay`, matched by exact unit name (not a prefix, since
  they are not templated).
- **A real, easy-to-miss `deploy.sh` gotcha, handled explicitly:** `deploy.sh` run with
  no `--with-units` flag still has `install.sh` render unit files whenever the layout is
  a deployed one (unconditional there, not gated by `--with-units` — verified against
  `do_install()`'s actual skip condition), and `install.sh` itself already calls
  `systemctl daemon-reload` in that same branch. `edy-rdp-selfupdate-apply.py` calls
  `systemctl daemon-reload` again anyway, immediately after `deploy.sh` returns and
  before restarting the relay, as explicit defense in depth — documented in
  `docs/SELFUPDATE.md` as normally a harmless repeat rather than the only thing standing
  between a changed `edy-rdp-relay.service` unit and it taking effect.
- **`edy-rdp-guacd.service` is never restarted by this feature** — only
  `edy-rdp-relay.service` is. Restarting `guacd` drops every live RDP screencast, and a
  `guacd`/container restart has always been a deliberate, separate, explicitly-requested
  action in this project. A version bump that also needs a new `guacd` image is
  documented as out of scope for the automatic path, not silently mishandled.
- **New `.envdefault` key `EDY_RDP_UPDATE_REPO`** (default: this project's own GitHub
  `owner/repo`), validated by a new case in `lib/edy-rdp-env.sh`'s `env_check_values()`.
  Deliberately no enable/disable flag for this feature (by product decision, checking
  and applying are available to any Cockpit admin by default) — only the repo location
  is configurable.
- **install.sh's manifest** gained `relay/selfupdate.py`, the two new privileged scripts
  (`selfupdate/edy-rdp-selfupdate-{apply,rollback}.py`, installed as
  `edy-rdp-selfupdate-{apply,rollback}` in `/usr/libexec/edy-rdp`) and the two new unit
  names — a file left out of this manifest is a file that silently never ships, so this
  was checked against `install.sh --verify`'s own completeness gate, not just eyeballed.
- **Docs:** new `docs/SELFUPDATE.md` (architecture, the exact control-op contract, the
  exit-code enums, and an explicit TRUST MODEL section — this verifies TLS to
  `api.github.com`/`codeload.github.com` and nothing more; there is no code-signing or
  GPG verification of the fetched tarball in this pass, named as a known limitation in
  the same spirit as this file's other "OPEN (deferred)" entries, not hidden behind a
  fake verification step). `docs/KNOWN_ISSUES.md` I49 (a new-capability entry, following
  the precedent set by I47). `README.md` gained `EDY_RDP_UPDATE_REPO` in the settings
  section. Also noted plainly, in both new docs: **this repository has no GitHub
  Releases or tags yet** as of this writing (`gh release list` and `git tag --list` both
  empty, verified this session) — so `update-status` will show `update_available: false`
  / `latest_version: null` on every host until the maintainer cuts the first tagged
  Release. Expected, not a bug.
- **Tests:** new `relay/test_selfupdate.py` — version parse/compare across
  equal/older/newer/malformed input (malformed never crashes and never reports an update
  available), the cache read/write round trip and its TTL staleness decision, the
  rollback-candidate selection logic (none / exactly one / more-than-one-is-ambiguous-
  refuse), and `relay/control.py`'s exit-code-to-response mapping for all four ops
  including every refusal path (not admin, bad confirm, nothing to apply, rate-limited).
  Added to `run_tests.sh`'s existing relay-unit-test line. No test in this pass hits the
  real network — `urllib`/`subprocess`/socket are mocked throughout, matching this
  project's existing test philosophy.
- **Verification (backend/control-API half):** `run_tests.sh` green, including
  `install.sh --verify`'s pre-flight (both new units render with no leftover
  placeholder, and every `LIBEXECDIR` reference they carry resolves to something the
  manifest installs) and the staged `DESTDIR` install-to-completion roundtrip in
  `tests/installer_tests.sh`. Not live-tested against a real tagged Release on edt1 in
  this pass — none exists yet on this repository, per the note above — nor is there a
  Cockpit "Update" tab to click yet; that UI half lands as a follow-up to this same
  entry, against the contract documented in `docs/SELFUPDATE.md`.
- **Frontend follow-up (same entry): the "Update" tab.** A new tab, alongside Connect/
  Active Sessions/Desktop UI/Self Tests, reads exactly against the control-op contract
  above (`update-status` on tab-open, `update-check`/`update-apply`/`update-rollback` on
  their buttons — no new polling timer in the browser). Shows current/latest version,
  the release name and a release-notes link when present, when the host was last
  checked, and — read verbatim from `check_error` rather than paraphrased — the exact
  "no releases published yet for `<repo>`" wording `docs/SELFUPDATE.md` documents for
  this repository's own current bootstrap state (no Releases cut yet). "Update now" is
  admin-gated and disabled until `update_available` is true, then needs the operator to
  type this host's name to confirm — built as a direct sibling of the Desktop UI tab's
  existing Stop/Disable confirmation UX (`#deskui-confirm-wrap`/`deskuiSyncButtons()`),
  down to the copy style. "Roll back" is admin-gated but needs no typed confirmation, per
  the contract's own stated asymmetry (recovery stays low-friction; the disruptive verb
  carries the confirmation). One wire-contract wrinkle worth flagging: unlike
  `deskui-status`, `update-status`/`update-check` never carry this host's name (only
  `update-apply`'s `need_confirm` refusal does) — `renderUpdate()` borrows the read-only,
  non-admin-gated `deskui-status` op's `hostname` field as the confirmation label instead
  of guessing or adding a new op, since both controllers derive it identically
  (`socket.gethostname()`, same relay process); the relay re-derives and checks its own
  value regardless of what the label shows. `last_apply`'s outcome (e.g. "Update to
  1.7.0.20260929 failed its health check and was automatically rolled back to
  1.6.1.20260929") is surfaced as its own persistent status line, not the auto-dismissing
  `showToast()` introduced in I48 — that component is for one-off events the panel did on
  its own, and both an available update and a recorded apply/rollback outcome are ongoing
  host STATE that should stay visible until the operator deals with it, so the "Update"
  tab also carries a small persistent badge dot (`#update-badge`, styled in
  `guac-rdp.css` from this project's existing `--panel`/`--ink`/`--line`/`--err` tokens,
  no new colors), refreshed from the same `update-status` reads rather than a
  browser-side timer of its own. **Verification:** a scratch jsdom smoke test (same
  ad hoc, throwaway approach as I47/I48 — not a repo dependency) loads the real
  `index.html` + `guac-rdp.js` with `cockpit`'s channel/permission plumbing stubbed and
  exercises the actual DOM: current/latest version and the release-notes link render;
  the bootstrap "no releases published yet" wording renders verbatim; the badge tracks
  `update_available`; "Update now" stays disabled with no confirmation typed (even with
  an update available), enables only once the typed value matches the host name, and
  never fires `update-apply` before `update_available` is true; "Roll back" fires with
  no `confirm` field at all; a non-admin never sees either button become clickable; and
  `last_apply`'s outcome text is shown/hidden correctly. `node --check guac-rdp.js` and
  `./run_tests.sh` both green (the latter re-runs the untouched Python/relay half too).

## 1.6.1.20260929 - 2026-09-29

Fixes three accessibility bugs in 1.6.0's new toast, all found by a multi-agent adversarial
review of that commit before it ever reached edt1 (four independent dimension reviews --
control-flow, admin-gate security, toast UX/accessibility, test coverage -- each candidate
finding then independently re-checked by a skeptic on a different model). 3 of 11 candidate
findings were confirmed real; the other 8, including a claimed relay-side admin-gate gap on
the `greeter` scenario, were checked against the actual code and refuted (see the review
transcript referenced in this commit for the reasoning on each).

- **Toast was inert -- not just dimmed -- while the Session… card is open.** 1.6.0's own
  comment said a toast firing while that `<dialog>` is open would render "dimmed behind the
  `::backdrop`", same as `#status`. That undersold it: `showModal()` makes everything OUTSIDE
  the dialog *inert* per the HTML spec -- removed from the accessibility tree entirely, not
  merely dimmed -- and Connect lives inside that dialog, so the ordinary path (open Session…,
  pick Console, click Connect) left the fail-over toast silently unannounced to assistive
  tech, for the one message this whole feature exists to convey. Confirmed with a real
  headless-Chromium accessibility-tree dump (`Accessibility.getFullAXTree` with/without the
  dialog open). Fixed: `showToast()` now reparents `#toast` into whichever `<dialog>` is
  currently open (back to `<body>` once none is) -- `position:fixed` keeps it viewport-
  anchored regardless of DOM parent, so this also fixes the visual dimming as a side effect.
- **Auto-hide left stale text in the accessibility tree indefinitely.** The 5s timer only did
  `classList.remove("show")`, which drives `opacity:0` -- and an `opacity:0` element stays in
  the accessibility tree and gets re-encountered by anyone browsing the page linearly (screen
  reader browse mode, "read from here"), with nothing marking it as dismissed. Fixed: toggle
  `aria-hidden` on hide/show, which actually removes/restores the node from the tree.
- **The first toast of a page load never faded in.** `showToast()` created the element,
  appended it, and set the `.show` class in one synchronous run with no forced reflow in
  between -- the browser had no earlier committed style to transition FROM, so it collapsed
  both changes into one and the toast just appeared at full opacity. Every later reuse of the
  same (already-painted) element faded correctly; only the very first one in a session did
  not. Fixed with a single `el.offsetWidth` read right after the element's first creation.
- **Verification:** `run_tests.sh` green, `node --check` clean. A small ad hoc jsdom check
  (scratch project, not a repo dependency, deleted after use) that extracts the real
  `showToast()` block verbatim -- same technique `tests/js/keyboard_remap.test.js` already
  uses for its own TESTHOOK block -- confirmed: reparenting into an open `<dialog>` and back
  to `<body>` on close, `aria-hidden` clearing on show and being set on hide, and the forced-
  reflow line running without error. Not re-tested live on edt1 beyond what 1.6.0 already
  covers -- these are additive fixes to the same code path.

## 1.6.0.20260929 - 2026-09-29

Connecting to the Console (mirror) while nobody is signed in on the physical
seat now switches itself to the Login screen (greeter) instead of dialling a
mirror that has nothing to show, and says so with a small transient toast.
Locked-seat handling is unchanged.

- **The problem (I48):** the console scenario is a live `mirror-primary`
  screencast of the seat's per-user desktop. Before anyone has logged in
  locally there IS no desktop for grd to mirror -- the only thing that can
  render pre-login is the GDM greeter, in a session of its own (the existing
  comment in `enterSeatMode()` already spelled this out). So a console connect
  on a freshly booted host could only ever fail, and it failed opaquely (a
  bridge transport error, or nothing listening on :3389 at all). 1.5.0 gave
  the pop-out a "Session…" card precisely so a user could recover from this
  by hand -- pick `greeter`, sign in, switch back -- but the first hop was
  still a dead end the user had to diagnose themselves. This is a DIFFERENT
  case from the existing `LOCKED_SEAT_RE` path (I38/I39): there, a session
  exists and is worth resuming, which is exactly why that path deliberately
  does NOT redirect to the greeter (a greeter login starts a NEW session, it
  cannot attach to the locked one). With zero local logins there is no
  session to preserve, so switching loses nothing.
- **The fix (`guac-rdp.js`, `resolveConsoleFallback()`):** `connect()` now
  resolves the effective scenario BEFORE dialling out. For `console` only, it
  asks the relay's existing read-only `deskui-status` control op (the same one
  the Desktop UI tab uses; not admin-gated) for `active_graphical_sessions` --
  server-side that is "active, graphical, seated, non-greeter sessions right
  now", so `0` means nobody is locally logged in. On an explicit `0` it flips
  the Session selector to `greeter`, runs `refreshUi()` so the dropdown and
  hint visibly reflect it, shows the toast, and connects to the greeter --
  a seamless fail-over, not a message-and-stop. Anything else (a count > 0,
  a control error, a channel that will not open, a missing field, or no
  answer within 4s) proceeds with `console` exactly as before: the probe
  FAILS OPEN, mirroring the relay's own `physical_session_locked()`, and can
  never block a normal console connect. Because every caller funnels through
  `connect()` -- the Connect button, `enterSeatMode()`'s auto-connect and the
  seat pop-out's monitor-picker reconnect -- all three get it without being
  special-cased, and it is scoped strictly to `console` (`virtual` and every
  other scenario never probe). No re-entry is possible: the resolved
  `greeter` key goes to the split-out `connectAs()`, which never calls
  `connect()`; a later Sound/Resolution reconnect uses `activeKey`, which is
  now `greeter`. No relay/control code changed -- the op already existed.
- **The toast (`showToast()`, `#toast` in `guac-rdp.css`):** this codebase had
  no transient notification at all -- only the persistent `#status` line,
  which is the wrong vehicle for "I did something on your behalf" (it reads
  as the current connection state and is overwritten by the next status a
  moment later). `showToast(msg, kind)` lazily creates one `#toast` div
  (`role="status"`, `aria-live="polite"`, `pointer-events:none`), bottom-
  centre, styled with the same `--panel`/`--ink`/`--line` surface as the
  Session… card, faded in/out via an opacity+transform transition and
  self-dismissed after 5s (a second toast resets the clock rather than
  fighting the first). Deliberately just that one function -- no queue, no
  positions, no options. Known and accepted: like `#status`, it lives outside
  the Session… `<dialog>`, so if it fires while that modal is open it renders
  dimmed behind the `::backdrop` (the browser's top layer beats any z-index);
  consistent with how `#status` already behaves there, and not worth a second
  modal to fight.
- **Copy:** the "Connected…" status had no case for `greeter` and fell through
  to "Connected to your virtual monitor." -- now more likely to be seen, since
  the fail-over lands people there without them having picked it. It now
  reads "Connected to the sign-in screen." Also dropped a stale comment at the
  top of `connect()` describing a one-shot locked-seat re-arm that no longer
  exists in the code.
- **Verification:** `run_tests.sh` green (Python untouched; `node --check`
  clean). A DOM-level smoke test (ad hoc jsdom, same approach as 1.5.0 -- a
  scratch npm project, not a repo dependency; the real `index.html` +
  `guac-proto.js` + `guac-rdp.js` with `cockpit` and `Guacamole` stubbed just
  far enough to drive `connect()` through registration, the admin challenge,
  gate-key fetch and `start()`) asserted on the `scenario=` marker in the
  wire-level `connect` instruction the tunnel actually sends, not on an
  intermediate variable: 0 sessions -> selector `greeter`, hint refreshed,
  toast present with the expected text/role/aria-live and hidden again after
  ~5s, `scenario=greeter` on the wire, exactly one probe; 1 session ->
  `scenario=console`, no toast; control channel closing with a problem, OR
  `cockpit.channel()` throwing synchronously, OR never answering (timeout)
  -> all `scenario=console`; `virtual`/`greeter` never issue the probe; the
  `#seat` pop-out's auto-connect takes the same fail-over; and the greeter
  "Connected…" copy. Not live-tested against a real Cockpit/relay session in
  this pass -- deploy to edt1 and confirm on a freshly booted seat.

## 1.5.0.20260929 - 2026-09-29

The full connect controls (Session, Sign-in, Resolution, Scale, Clipboard,
Sound, Connect/Disconnect) now live in a single "Session…" modal, used
consistently on the main Connect panel AND both pop-out types (Pop-out / Add
Monitor) -- decluttering the always-visible bar and, for the pop-outs, making
each one able to pick its own session and reconnect entirely independent of
the tab it was opened from. Main-panel tabs also now reflect in the URL.

- **The pop-out problem:** a pop-out is a genuinely separate page load
  (`window.open` to the same URL with a different hash, not a shared JS
  context with the opener), so it was never actually TIED to the opener tab in
  the code -- but it had no UI to use that independence. `enterSeatMode()`/
  `enterMonitorMode()` only exposed a small fixed subset of controls (a
  monitor picker, Sound) and hardcoded the scenario (`console` / `virtual`) at
  open time, with no way to change it short of closing the window. Concretely,
  reported against a fresh boot with nobody logged into the physical seat:
  Pop-out (hardcoded to the `console` mirror, which needs an active per-user
  desktop session on :3389) can't connect until someone logs in via the GDM
  greeter -- and once logged in, if the connection carrying that greeter/login
  is later disconnected from the main tab, the pop-out's mirror session drops
  too. The exact mechanism wasn't nailed down live (worth confirming against
  this project's own documented grd/lock-screen interaction: a disconnected
  RDSTLS/greeter-handover connection plausibly locks the physical seat, and a
  locked seat is already known to make grd kill any active screencast -- see
  I39a), but the practical problem is the same either way: the pop-out had no
  way to recover or switch to a different scenario without the opener tab.
- **The fix** (`guac-rdp.js`, `buildSessionCard()` + `addSessionButton()`): a
  "Session…" button opens a modal (a native `<dialog>` -- this project has no
  modal component of its own, and `<dialog>`/`showModal()` IS the universal
  one, giving backdrop dimming, Escape-to-close and focus handling for free)
  holding the FULL connect controls -- Session target (+ host/port for
  Remote/VNC), Sign-in mode + credentials, Resolution, Scale, Clipboard,
  Sound, and Connect/Disconnect. Every field keeps its existing id and event
  listener (`target`/`authmode` change -> `refreshUi()`; Connect/Disconnect ->
  `connect()`/`teardown()`; the generic `URL_CONTROLS` hash/localStorage
  persistence) -- this only REPARENTS the existing DOM nodes into the modal,
  it does not duplicate or rewire any connect logic. A pop-out can now,
  entirely on its own: try `console`, fail because nobody's logged in yet,
  switch to `greeter` to reach the GDM login screen, and once logged in switch
  back to `console` -- all without the tab it was opened from. The SAME modal
  is now also used on the main Connect panel (`enterConnectMode()`), leaving
  its bar with just the "Session…" button plus quick-access action buttons
  (Num Lock, Add Monitor, Pop-out, Send/Receive clip).
- **Tabs reflect in the URL** (`selectTab()`): the active Connect-panel tab
  (Connect / Active Sessions / Desktop UI / Self Tests) is now written to the
  URL hash as `tab=<name>` via the same `replaceState` pattern `URL_CONTROLS`
  already uses (no navigation, no history spam), and restored on load --
  bookmarkable/shareable, and a refresh no longer snaps back to the Connect
  tab.
- **The tab/URL sync didn't actually move the visible address bar** in a real
  Cockpit session, caught by the user live: `history.replaceState()` changes
  this document's own `location.hash`, but it does NOT fire a `hashchange`
  event (only a real hash-navigation does). Decompiling the installed
  `/usr/share/cockpit/base1/cockpit.js` confirmed Cockpit's shell-sync --
  mirroring the embedded page's location into the browser's actual address
  bar over the iframe<->parent "cockpit1" transport -- runs entirely off a
  `window.addEventListener("hashchange", ...)` listener. Without firing that
  event ourselves, `replaceState` silently updates the iframe's own internal
  hash while the visible URL never moves. New shared `writeHash()` keeps
  `replaceState` (still no history-spam) and additionally dispatches a
  `hashchange` event by hand; both `selectTab()` and the pre-existing
  `saveControls()` (Session/Resolution/Scale/Clipboard/Sound persistence) now
  go through it -- the latter had the exact same silent gap since before this
  release, just never reported.
- **Verification:** `run_tests.sh` green (no Python/shell logic touched). A
  DOM-level smoke test (ad hoc, via jsdom against the real `index.html` +
  `guac-rdp.js` -- not part of the repo's own test suite, which uses
  Playwright against a live Cockpit instead; jsdom does not implement
  `HTMLDialogElement.showModal`/`close` at all, so those two were stubbed to
  just toggle the `open` attribute, enough to verify this code's own wiring,
  not the browser's native rendering) confirmed, for `#seat`, `#monitor` AND
  the plain page: the dialog and button are created and correctly parented,
  all ten fields plus Connect/Disconnect end up inside it, clicking the
  button/close-button/backdrop (a click landing on the `<dialog>` element
  itself rather than its content, the standard idiom) opens/closes it
  correctly, a click on a field inside does not close it, `refreshUi()`'s
  existing show/hide logic still works on the reparented elements, and the
  tab/URL sync round-trips (a `#tab=sessions` URL restores to that tab on
  load; clicking a different tab updates the hash AND fires a `hashchange`
  event, simulating the listener Cockpit's shell registers, confirming it
  would actually notice). Not live-tested against a real Cockpit/relay
  session in this pass -- deployed to edt1 for the user to verify live before
  merging; this specific gap (URL updates internally but the browser's visible
  address bar doesn't move) is exactly what a jsdom-only pass can't catch on
  its own, since jsdom has no Cockpit shell to fail to notify -- it took the
  user's live report to surface it.

## 1.4.2.20260928 - 2026-09-28

Fix (I45): typing "<" sent ">" to the guest. The fix generalizes to every
digit/punctuation key and is international-keyboard-safe -- an independent
adversarial review caught that a first pass at this fix (Shift-only, five
hardcoded keys) was itself not layout-safe, and a live check exposed a
follow-on state-desync bug in that pass's synthetic-Shift bookkeeping; this
entry describes the corrected version that shipped.

- **Root cause**, reproduced live against a throwaway Xvfb with
  `x11vnc -debug_keyboard`: the bridge runs `x11vnc -nomodtweak`, which never
  adds or removes an X11 modifier itself -- it resolves a keysym to a keycode
  the same way Xlib's `XKeysymToKeycode` does (lowest shift-level column, tied
  broken by lowest keycode) and presses that keycode as-is, trusting whatever
  modifier the browser already holds. The Xvfb "us" keymap defines an ISO-only
  compat key (keycode 94, no physical existence on a real US keyboard) as
  `[less, greater, bar, brokenbar]`; `less`'s lowest-column location is that
  key's UNSHIFTED level. A US client always holds real Shift to type "<", and
  Shift + that same keycode's level 1 is "greater" -- so "<" silently arrived
  at the guest as ">".
- **Why the first fix attempt wasn't enough (caught before merge):** an
  independent review agent pointed out that forcing Shift ON for
  parenleft/parenright/less/greater/bar (mirroring the existing
  parenleft/parenright fix) only handles clients that hold Shift for FEWER
  keys than the Xvfb "us" keymap expects. It doesn't handle the mirror image:
  a client that holds Shift for a key the Xvfb keymap needs UNSHIFTED --
  French AZERTY holds Shift for every digit, German holds Shift for ".". That
  is the exact same bug, reversed, and hits far more characters. The reviewer
  also found a real desync in the original bookkeeping (an overlapping real
  Shift press could be incorrectly released on a remapped key's keyup) and a
  separately-ambiguous numpad-decimal keycode (I46, deferred).
- **Fix** (`guac-rdp.js`, `KEYCODE_FIX` + `SHIFT_LEVEL` + `sendGuestKeyEvent`):
  two independent corrections, computed once from the Xvfb "us" keymap
  (verified against a live dump, not guessed):
  - `parenleft`/`parenright`/`less` are genuinely ambiguous keysyms (Xlib's
    rule picks a keycode xfreerdp3 can't scancode, or one that collides with a
    held Shift) and get substituted to their one other, unambiguous, always-
    scancode-able location: digit 9/0, comma.
  - Every digit and ASCII punctuation keysym (not letters -- unshifted-lower /
    shifted-upper is universal across every layout) gets its Shift state
    forced to match what the Xvfb keymap needs for THAT keysym, regardless of
    what modifier the client's layout used to produce it: added when missing,
    or SUPPRESSED when the client's real Shift doesn't belong there. Only
    digits/punctuation are managed, so Ctrl+Shift/Alt+Shift combos on letters,
    Tab, arrows, etc. -- the reason `-nomodtweak` was chosen in the first place
    -- are completely untouched.
  - The add/remove is undone on keyup checked against the CURRENT real Shift
    state, not the state recorded at keydown, so a real Shift press/release
    that happens to overlap a managed key's hold is never fought or clobbered
    (this is the desync the reviewer found and it is now closed). State is
    also reset on `teardown()` so a mid-press disconnect can't leak into the
    next session on the same page.
- **Verification:** live end-to-end against a real throwaway Xvfb +
  `x11vnc -nomodtweak -debug_keyboard` for both directions (Shift added for a
  no-Shift client input, and Shift suppressed+restored for a Shift-holding
  client input landing on an unshifted target) -- confirmed the actual
  `XTestFakeKeyEvent` ordering at the X11 level, not just the JS call
  sequence.
- **Tests:** `tests/js/keyboard_remap.test.js` (new, run via `run_tests.sh`)
  loads the actual shipped remap block (via the `TESTHOOK:KEYREMAP` sentinels
  in `guac-rdp.js`) into a sandbox and covers both Shift directions, the
  overlapping-real-Shift desync scenario, key-repeat, mid-press client loss
  and its `teardown()` reset, and the pre-existing Meta/Mac-Option remaps.

## 1.4.1.20260927 - 2026-09-27

Docs: the relay defence-layer design, and the CVE register corrected where the
review proved it wrong. No code change.

- `docs/DEFENSE-LAYER.md` (new): output filtering, sanitisation of RDP/guac
  secrets that never need to leave the host, and decoy identifiers that trigger
  security events - three layers on the relay's re-encode choke point, 22
  controls each stated after an adversarial critic's repair, a zero-false-
  positive decoy scheme, the event trust contract, an observe-first rollout with
  a runtime kill-switch, and 16 completeness gaps. Section 4 lists thirteen
  defects present today independent of guacd's version (connect-parameter
  passthrough, no `select` pin, `--allow-target` never invoked, `any:*` reaching
  the password-less qemu VNC consoles, gate/door credentials round-tripping
  through the browser, group-readable bridge/headless credential files).
- `docs/CVE.md`: guacd is a VNC client here, so CVE-2023-43826's class is in
  path (was "not applicable / RDP-only"); the reverse-RDP surface is `xfreerdp3`
  on the host, not guacd; the live image is Janua 1.0.1 = guacd 1.6.0 +
  FreeRDP 3.10.3, which closes all five named CVEs by version.

## 1.4.0.20260927 - 2026-09-27

Installer contract: .env is placed and validated by install.sh, prerequisites have one
source, the relay bootstraps its interpreter at start, and the audio bind survives boot.

- **The silent abort (I41).** Since 1.3.0 no install, deploy or `--verify` completed:
  pre-flight check 5 built `leftover="$(... | grep -o ...)"` under `set -Eeuo pipefail`,
  and a unit that renders CLEAN is the no-match case, so the assignment returned 1 and
  `set -e` exited after "ok 3b." with no message. A second, comment-blind placeholder
  grep would then have died on the `@DEFAULT_MONITOR@` note in the guacd unit. One
  helper (`leftover_placeholders`, comment lines skipped, `|| true` load-bearing) now
  serves check 5, unit placement and `--verify`; `run_tests.sh` runs a staged
  `DESTDIR=... ./install.sh` to completion and requires "ok 9." (`install.sh`,
  `run_tests.sh`, `tests/installer_tests.sh`).
- **`.env` is placed, reconciled and validated by `install.sh`** — no longer byte-copied
  by `deploy.sh`. Missing: derived from `.envdefault`. Present: every key a new version
  ships and the file lacks is appended with the `.envdefault` value under a dated
  `# added by install.sh <version>` comment; an existing value is never changed (this is
  what blocked the Sep-18 deploy: `EDY_RDP_DESKUI_ENABLE`/`EDY_RDP_DOOR_USER` missing).
  Then it is validated, fail closed, naming the key and reason: grammar, required keys,
  secret-shaped values, and per-key rules (`EDY_RDP_GUACD` host:port, log level enum,
  absolute paths, `EDY_RDP_ADMIN_GROUP` must exist, 0/1 flags, a stale 1.3.x
  `PULSE_SERVER`). `--verify` validates and writes nothing. The grammar and the
  secret check live once, in `lib/edy-rdp-env.sh`, shared by `install.sh`, `deploy.sh`
  and the bootstrap. The `/etc/default/edy-rdp` migration stays in `deploy.sh`.
- **`requires.txt` is the one prerequisite list.** It now ships in the payload and
  `lib/edy-rdp-requires.sh` parses it (name, `>=` minimum, the `guacd-image` line) and
  checks presence AND version; `deploy.sh --with-deps`, `install.sh` (check 8b) and the
  bootstrap all read it. `deploy.sh`'s hardcoded `PREREQS` list is gone; the distro
  package-name mapping moved into the lib so the bootstrap can print the exact fix.
- **Start-time bootstrap + venv.** `edy-rdp-bootstrap` runs as `ExecStartPre=+` of the
  relay (root, exempt from `NoNewPrivileges`/`ProtectSystem`): validates `.env`, verifies
  prerequisites (never installs at service start), and — only when `requirements.txt`
  names something — builds `[install path]/venv` OFFLINE from wheels `deploy.sh` vendors
  into `payload/wheels/` (`--wheels <dir>` for hosts without index access), rebuilds it
  when the file's sha256 changes, and writes `venv.env`. Units run
  `/usr/bin/env ${EDY_RDP_PYTHON} ...` (systemd will not take a variable as the program)
  with `/usr/bin/python3` as the documented fallback. `requirements.txt` is empty today:
  the relay is stdlib-only.
- **Audio bind that survives boot (I42).** guacd's one-shot `ExecStartPre=-` bind of the
  seat pulse socket left a 0-byte file when guacd started before login and never
  retried; the rprivate `-v` meant a later bind could not reach the container. Now
  `edy-rdp-pulse-bind` makes `/run/edy-rdp-pulse` a SHARED mount, binds the socket in as
  `native`, the container mounts it `:ro,rslave` (host → container only; guacd cannot
  write into the host directory), and `edy-rdp-pulse-seat@<uid>.path` — `PathChanged=`
  on `/run/user/<uid>/pulse`, because `PathExists=` on the socket busy-loops a oneshot
  into `StartLimitBurst` and fails the path unit itself — rebinds at every login;
  `deploy.sh --with-units` enables it from the new `EDY_RDP_PULSE_SEAT_UID` and starts
  the rebind once for a seat already logged in. Audio for the next session with no
  restart. The script vets what root mounts: `lstat` only, no symlink on any
  user-owned component or on the target, a socket owned by the seat uid, the mount
  re-read and undone if it is not the vetted socket. `PULSE_SERVER` becomes
  `unix:/run/pulse/native`. Live verification on edt1 pending.
- **`deploy.sh` refuses a stale `.env` BEFORE it changes the host.** Its pre-flight runs
  the same present-keys validation as `install.sh` check 7 on the live `.env` (or the
  legacy `/etc/default/edy-rdp` about to be migrated) and dies `DEPLOY FAILED
  (pre-flight)` with the key and the fix — instead of copying, swapping the alias and
  then dying from the installed `install.sh`, which is the half-deployed state I43.
  `tests/installer_tests.sh` now runs `deploy.sh` itself staged end to end (`DEPLOY OK`,
  then `DEPLOY VERIFY OK`) and proves the pre-swap refusal leaves no payload behind.
- **Janua is the default guacd.** `GUACD_IMAGE` pins
  `ghcr.io/skylark-software/janua@sha256:2279eac0…` with `GUACD_ENTRYPOINT=/usr/local/sbin/guacd`;
  the official image is FreeRDP 2 (no RDSTLS: 3390 greeter and remote RDP break).
- **`--verify` now also checks:** `.env` validity; running container image ==
  `GUACD_IMAGE`; `gnome-remote-desktop` apt hold and patched daemon (vs `.orig-edt1`);
  the pulse socket mountpoint; `venv.env` vs `requirements.txt`; every `requires.txt`
  prerequisite with its detected version (one line each, no root needed; "skipped
  (staged)" under DESTDIR); and reports "NOT a symlink (hand-copied?)" instead of
  claiming a dev checkout. `deploy.sh` ends with an
  unmistakable `DEPLOY OK <version>` / `DEPLOY FAILED (<step>)`.
- Docs: KNOWN_ISSUES I41–I44 (silent abort; audio bind; edt1 half-deployed reclaim;
  stale pipewire TCP listener), README, COMPATIBILITY, TROUBLESHOOTING, AUDIO.

## 1.3.2.20260918 - 2026-09-18

Fix: clipboard auto-sync threw an uncaught promise rejection when unfocused.

- `client.onclipboard` auto-synced the session's clipboard to the OS with
  `navigator.clipboard.writeText()`, which **rejects asynchronously when the
  document is not focused** -- and the surrounding `try/catch` cannot catch an async
  reject, so it surfaced as `Uncaught (in promise) NotAllowedError` in the console.
  Now it only auto-writes while `document.hasFocus()` and `.catch()`es the reject;
  when unfocused the text still sits in `lastRemoteClip` for the "Receive clip"
  button (`guac-rdp.js`).

## 1.3.1.20260918 - 2026-09-18

Pop-out gets Add Monitor and a standalone Fullscreen button.

- **Add Monitor in the pop-out.** The existing "Add Monitor" button (opens a fresh
  virtual monitor in its own window) is now in the pop-out/monitor control strip,
  not just the main window.
- **Fullscreen split into its own button.** A plain "Fullscreen" toggle fills the
  screen WITHOUT grabbing the keyboard, for when you just want the bigger picture
  and keep your local shortcuts. "Special keys" still goes fullscreen on its own,
  because capturing OS-reserved system keys (Alt+Tab, Super, Esc, F11) genuinely
  requires fullscreen -- a Keyboard Lock API rule, not our choice; without
  fullscreen those keys still go to the local OS. Both buttons track fullscreen
  state via `fullscreenchange` (`guac-rdp.js`).

## 1.3.0.20260918 - 2026-09-18

Desktop UI control: enable / disable / start / stop the host's graphical desktop
from a new **Desktop UI** tab.

- **The four verbs, mapped to the graphical stack.** Enable = `set-default
  graphical.target` + enable the display manager; Disable = `set-default
  multi-user.target` + disable it; Start/Stop = start/stop the display manager
  (falling back to `isolate graphical.target` / `multi-user.target` on a host with
  no DM). The **display manager is detected** from systemd's
  `display-manager.service` alias (then a probe of gdm/gdm3/lightdm/sddm/…), never
  assumed. The tab also shows a read-only state on any host: boot target, DM
  running/enabled, and how many desktop sessions are in use right now. See
  [docs/DESKTOP-UI-CONTROL.md](docs/DESKTOP-UI-CONTROL.md).
- **Off by default, fail closed.** Writes refuse unless the host sets
  `EDY_RDP_DESKUI_ENABLE=1` (`.envdefault`); status stays readable. **Never set
  this on a workstation whose console you use** — a Stop there ends the local
  session. Enforced at the relay *and* re-checked in the privileged helper.
- **Guarded, admin-only, confirmed.** Every write needs a Cockpit administrator
  (`SO_PEERCRED` + admin group). Stop and Disable refuse unless the operator types
  the host's name; Stop additionally refuses while a graphical seat session is in
  use unless that confirmation is given (`stop-force`). All gates are server-side.
- **Same read/write pattern as the rest of the plugin.** Reads run unprivileged in
  the relay; writes go through a new `edy-rdp-deskui@<action>` oneshot unit that a
  polkit rule lets `edy-relay` start (that unit family only), backed by
  `deskui/edy-rdp-deskui.sh` which validates the action against a **fixed enum** —
  no arbitrary systemctl. New control ops `deskui-status` / `deskui`
  (`relay/control.py`, `relay/edy_rdp_relay.py`), 14 new unit tests
  (`relay/test_control.py`), UI in `index.html` / `guac-rdp.js` / `guac-rdp.css`.
- **Packaging fix (found by this feature).** `edy-rdp-unlock@.service` and
  `edy-rdp-waylandvnc@.service` — template units the relay starts on demand — were
  never in the installer's `UNITS` list, so a **clean install never placed them**
  (they only ever worked on the dev host, where they had been hand-placed). Added
  them alongside the new `edy-rdp-deskui@.service`. Standing checks in
  `run_tests.sh` now assert all three are placed, that the helper keeps its enum +
  opt-in gates, and that polkit grants the unit family.
- Corrected a pre-existing false positive in the deploy-contract audit: a `@WORD@`
  token inside a `#` comment (the `@DEFAULT_MONITOR@` pulse note in the guacd unit)
  was flagged as an unrendered placeholder by `run_tests.sh` and `install.sh
  --verify`; the scan now skips comment lines.

## 1.2.16.20260917 - 2026-09-17

Clipboard Send/Receive buttons, and NumLock reachable from the pop-out.

- **Explicit clipboard buttons.** New "Send clip" (browser → session) and "Receive
  clip" (session → browser) buttons in the main bar and in every pop-out/monitor
  window. They are the reliable clipboard path: running on a click gives them the
  browser's transient user activation, so `navigator.clipboard` read/write is
  permitted where the checkbox's gesture-less auto-sync gets blocked. The session's
  latest clipboard is now always captured (`lastRemoteClip`) so "Receive" has
  something to hand over; the Clipboard checkbox still drives best-effort auto-sync
  (`guac-rdp.js`). This restores clipboard in the pop-out, which had no clipboard
  control at all.
- **NumLock in the pop-out.** The `#numlock` button (which flips the *remote*
  NumLock — for when the guest and your local NumLock drift out of sync) is now
  surfaced in the pop-out/monitor control strip, not just the main window.
- Seatbar now scrolls horizontally instead of clipping, with compact buttons, so
  the extra controls all stay reachable (`guac-rdp.css`).

## 1.2.15.20260917 - 2026-09-17

Follow-ups from an opus self-audit of the v1.2.13–v1.2.14 keyboard work.

- **The ⊞ Win soft button now actually renders.** v1.2.14 defined it but never
  called it, so the button the changelog advertised didn't appear;
  `addWinKeyButton(bar)` is now wired into both pop-out modes (`guac-rdp.js`).
- **Mac Option/Alt fixed (same class as the Win key).** On a Mac the browser
  reports Option/Alt as `ISO_Level3_Shift`, which reaches the guest as AltGr — a Mac
  client could never send a plain Left Alt, breaking Alt-combos. `remapKeysym` now
  maps `ISO_Level3_Shift → Alt_L` **on Mac only** (genuine AltGr from non-Mac
  international keyboards is left alone).
- Known/accepted, unchanged: under `-nomodtweak` the numpad **digit** keys (KP_0–9)
  depend on the guest's NumLock being latched (fine when it is / lock-sync is on) —
  spot-check the numpad; numpad Enter is delivered as Return; the paren remap
  assumes a US client layout.

## 1.2.14.20260917 - 2026-09-17

Keyboard fidelity: the Windows key, 3-key modifier combos, and a soft ⊞ Win button.

- **Windows/Super key now works.** Guacamole maps the physical Win key (keyCode
  91/92) to `Meta_L`/`Meta_R`, which the guest sees as an Alt-ish key — so neither
  GNOME's Activities overview nor a Windows host's Start menu fired. The plugin now
  remaps `Meta_L/R → Super_L/R` (`remapKeysym` in `guac-rdp.js`), so it arrives as
  the real Super/LWin key.
- **Ctrl+Shift+[key] / Alt+Shift+[key] and other 3-key combos work.** x11vnc's
  default modtweak was *releasing a held Shift* before injecting a key that
  "doesn't need" it (turning Ctrl+Shift+Tab into Ctrl+Tab, Shift+Arrow into Arrow,
  etc.). The bridge now runs x11vnc with **`-nomodtweak`**, trusting the modifier
  keysyms Guacamole already sends (`bridge/edy-rdp-bridge-start.sh`).
- **Parentheses moved browser-side.** `-nomodtweak` disables `-skip_keycodes`
  (xkb-only), so the v1.2.12 paren fix moves into the plugin: `remapKeysym` sends
  the plain `9`/`0` keysym for `(`/`)`, and the held Shift that `-nomodtweak`
  preserves makes keycode 18/19 produce the parens. Same result, mode-compatible.
- **New "⊞ Win" soft button** in the pop-out/monitor windows sends the Super key
  explicitly (for combos, or where the local OS won't release the physical key).
- All verified with `x11vnc -debug_keyboard`. Takes effect on the next connection
  (the bridge is per-connection); no service restart. NOTE: `-nomodtweak` changes
  how the numpad/lock keys inject — worth a numpad spot-check.

## 1.2.13.20260917 - 2026-09-17

Pop-out windows: a "Special keys" toggle to redirect system shortcuts to the session.

- The pop-out (#seat) and virtual-monitor (#monitor) windows now carry a **Special
  keys** toggle in their top strip. When on, it puts the window into fullscreen and
  calls the **Keyboard Lock API** (`navigator.keyboard.lock()`), so system/browser
  shortcuts — Alt+Tab, Super/Win, Ctrl+W, Ctrl+T, Esc, F11, etc. — are delivered to
  the remote session instead of being eaten by the local browser/OS.
- Off by default (it grabs the whole keyboard, and enabling needs the fullscreen
  user gesture, so it is not auto-restored on load). Leaving fullscreen by any route
  (Esc/F11/WM) auto-releases the lock and the toggle reflects that. Requires a
  Chromium browser + secure context; where unsupported it falls back to fullscreen
  only. **Ctrl+Alt+Del is OS-reserved and can never be captured** (`guac-rdp.js`).
- Scoped to the pop-out/monitor windows: they are standalone windows where
  fullscreen + keyboard-lock work cleanly, unlike the Cockpit shell iframe.

## 1.2.12.20260917 - 2026-09-17

Fix: parentheses could not be typed in the mirror/RDP session.

- **`( ` and `)` silently produced nothing** while every other key worked. Root
  cause: Xvfb's us/pc105 keymap maps parenleft/parenright onto BOTH Shift+9/0
  (keycodes 18/19) AND phantom *unshifted* keycodes 187/188. x11vnc (in its
  auto-enabled `-xkb` mode) preferred the phantom 187/188, but xfreerdp3's
  scancode path has no RDP scancode for those extended keycodes, so the parens
  never reached grd.
- **Fix:** the bridge now runs x11vnc with `-skip_keycodes 187,188`, so it falls
  back to Shift+9 / Shift+0 (keycode 18/19), which xfreerdp3 maps to real RDP
  scancodes (`bridge/edy-rdp-bridge-start.sh`). Verified with `x11vnc
  -debug_keyboard`: parenleft now injects `Shift_L` + keycode `0x12 "9"`. Only
  187/188 are affected — the numpad and all other keys are untouched, and the
  option applies only in `-xkb` mode (already active). Takes effect on the next
  connection; no service restart.

## 1.2.11.20260917 - 2026-09-17

Pop-out layout fit + connect-bar settings persist across refresh.

- **Pop-out / virtual-monitor windows now fit the viewport with no scrollbars**:
  `#display` is `calc(100vw - 10px)` wide and `calc(100vh - 10px - seatbar)` tall,
  so the browser's scrollbar gutter (width:100vw) and an exact-100vh total no
  longer force a bottom/side scrollbar. The fixed seatbar keeps reserving the top
  strip via margin-top (`guac-rdp.css`).
- **The connect-bar toggles/selectors persist** (Session, Resolution, Scale,
  Clipboard, Sound). On change they are written to the URL hash — after any
  `#seat`/`#monitor` mode token, which is preserved — and mirrored to
  localStorage; on load they are restored (hash wins; localStorage is the
  refresh-safe fallback inside Cockpit's shell iframe). Pop-out and Add-Monitor
  windows inherit the current settings through their URL. Credentials
  (username/password/host) are never persisted (`guac-rdp.js`).

## 1.2.10.20260914 - 2026-09-14

Auto-close non-live mirror sessions (stop the "Active Sessions" pile-up).

- **Disconnected sessions in non-resumable scenarios (console/mirror, remote, vnc)
  are now reaped ~15s after the client leaves**, instead of being held for the
  15-minute `session_ttl` (`relay/session_registry.py`). They have no backend to
  resume — the xfreerdp3/Xvfb/x11vnc bridge is already torn down on disconnect —
  so a non-live entry was pure clutter. Reconnect-on-change (resolution/sound/
  resize each reconnect) had been leaving a stack of non-live mirror entries per
  user until the 15-minute TTL. Reconnectable scenarios (isolated/virtual) are
  unchanged — still kept for `session_ttl` so a reconnect resumes the same desktop.
- New `EPHEMERAL_SCENARIOS` / `EPHEMERAL_DISCONNECT_TTL` registry policy; the
  `ephemeral_ttl` is plumbed through the control `prune` op and the reaper
  (`--ephemeral-ttl`, default 15s; the reaper runs every 30s). Greeter
  (loginctl-reaped) and wayland-vnc (reaper treats it as resumable) are excluded.
- Tests extended (mirror reaped promptly; remote/vnc ephemeral; reconnectable
  untouched; TTL tunable; control pass-through). Full relay suite green (79 tests).
- **Live apply requires an `edy-rdp-relay` restart** (the prune runs in the relay
  daemon); the grd backend and guacd :4822 are untouched.

## 1.2.9.20260914 - 2026-09-14

Desktop audio actually works now (the Sound toggle).

- **Root cause of the silence: `PULSE_SOURCE=@DEFAULT_MONITOR@`.** That alias does
  not resolve on this host's pipewire-pulse — a record stream on it returns zero
  bytes even with the default sink active. An **explicit** sink-monitor name
  (`<sink>.monitor`) records fine (verified: ~196 KB in 3 s of tone). The install
  `.env` now sets `PULSE_SOURCE` to the explicit monitor of the desktop's sink.
- **The guacd unit template now carries the audio wiring** that had only ever been
  applied live (`systemd/edy-rdp-guacd.service.in`): an `ExecStartPre` that
  bind-mounts the seat's pulse **socket** to a stable host path, and the matching
  `-v /run/edy-rdp-pulse.sock:/run/pulse.sock`. The seat socket path is overridable
  with `EDY_RDP_PULSE_SEAT_SOCKET` (default uid 1000). A fresh deploy now ships a
  working audio path instead of needing hand-editing.
- **Docs/config corrected** (`.envdefault`, `docs/AUDIO.md`): the earlier TCP
  approach (`tcp:127.0.0.1:4713`) is removed — pipewire-pulse delivers no recording
  audio over `module-native-protocol-tcp`; only the local UNIX socket works. Both
  now describe the socket + explicit-monitor setup, with the `@DEFAULT_MONITOR@`
  and TCP dead ends documented so they are not re-attempted.
- **Note on mute:** the Sound toggle mutes **per-viewer at the browser**, by design.
  It does not mute the seat's OS sink, because muting the sink also silences the
  `.monitor` guacd records — which would kill the stream rather than quiet the view.

## 1.2.8.20260914 - 2026-09-14

Controls in the pop-out / virtual-monitor windows.

- **The chromeless pop-out (#seat) and virtual-monitor (#monitor) windows now show
  a slim top control strip** (`guac-rdp.js`, `guac-rdp.css`). Previously they hid
  the whole toolbar, so Sound/Resolution were unreachable there (which is why audio
  could never be enabled in a pop-out). The relevant controls are moved out of the
  hidden bar into the strip: the virtual-monitor window gets **Resolution + Sound**;
  the mirror pop-out gets its **monitor picker + Sound** (resolution N/A — the
  mirror is always native). The display sits below the strip.
- **The Sound toggle now (re)negotiates audio live**: because `enable-audio` is a
  connect-time parameter, toggling Sound reconnects the same scenario to add or
  drop the audio channel (mic was dropped — the VNC leg has no audio input).

## 1.2.7.20260914 - 2026-09-14

Fix the console mirror being clipped (right/bottom cut off).

- **The console mirror now always requests the NATIVE resolution** (`guac-rdp.js`).
  1.2.3 downscaled the mirror's requested size below native to save bandwidth, but
  grd's `mirror-primary` **ignores a smaller request and always streams the primary
  at native**, so xfreerdp rendered a native frame into a smaller Xvfb and the
  right/bottom were clipped. `chosenGeom` now returns native (exact) for `console`
  and lets the browser scale it; the Resolution selector still applies to the
  virtual monitor (grd honours it there) and remote hosts. Net: no server-side
  bandwidth saving for the mirror (grd streams native regardless), but the whole
  screen is visible again.

## 1.2.6.20260914 - 2026-09-14

Resolution selector.

- **NEW: a "Resolution" dropdown** in the toolbar (`index.html`, `guac-rdp.js`).
  It sets the resolution requested from the session (the guest framebuffer); the
  browser then scales it to the window with the existing machinery (fit-scaling +
  the 1.2.1 pointer alignment). Default **"Window size"** keeps today's behaviour
  (the mirror stays native-capped/​bandwidth-saving; other scenarios track the
  window). A fixed value (1280x720 ... 3840x2160) **pins** the guest resolution
  verbatim. Because resolution is fixed at connect, changing it live reconnects the
  same scenario at the new geometry; idle, it applies on the next connect. Distinct
  from **Scale**, which only zooms whatever is streaming.

## 1.2.5.20260913 - 2026-09-13

Desktop audio streaming for the mirror (opt-in).

- **The Sound toggle can now stream real desktop audio.** guacd (which runs on the
  host network) captures the seat's PulseAudio/PipeWire and streams it to the
  browser. The `edy-rdp-guacd` unit now passes `-e PULSE_SERVER -e PULSE_SOURCE`
  into the container; set them in `.env` (`PULSE_SERVER=tcp:127.0.0.1:4713`,
  `PULSE_SOURCE=@DEFAULT_MONITOR@`) after exposing pipewire-pulse over loopback TCP
  — see the new `docs/AUDIO.md`. `@DEFAULT_MONITOR@` records the default sink's
  monitor (what is PLAYING on the desktop), never a microphone. Unset = no audio
  channel (unchanged default). There is no mic/audio-input path (the browser leg
  is VNC). Verified on edt1: guacd reaches the seat's Pulse over TCP and records
  the HDMI sink monitor.

## 1.2.4.20260913 - 2026-09-13

Pop-out: keep the mirror below the monitor picker.

- The `#seat` monitor picker is a fixed bar at the top, but the mirror filled the
  whole window from `top:0`, so the bar sat OVER the guest's top rows and the
  pointer could not reach them. The seatbar now has a fixed height and the display
  starts below it (`margin-top`/`height: calc(100vh - bar)`), so the guest's full
  height — top row included — is live.

## 1.2.3.20260913 - 2026-09-13

Mirror resolution policy: downscale on the server, upscale in the browser.

- **The mirror now caps the requested resolution at native and downscales
  server-side when the window is smaller** (`guac-rdp.js`). 1.2.2 always sent the
  full native resolution, which wasted bandwidth when the window was smaller than
  the monitor. Now the geometry is the native resolution scaled by
  `min(1, winW/nativeW, winH/nativeH)`: below native, grd/guacd downscale to the
  window size (fewer pixels on the wire — a half-size window sends ~¼ the pixels),
  preserving the native aspect; at or above native the browser upscales (never
  send more pixels than the monitor has). Non-mirror scenarios are unchanged.

## 1.2.2.20260913 - 2026-09-13

Mirror runs at native resolution; the browser does all the scaling.

- **The console mirror now requests the monitor's NATIVE resolution** as the RDP
  geometry (`guac-rdp.js`), instead of the browser window size. Previously the
  bridge was sized to the window, so grd scaled the native primary framebuffer to
  that size SERVER-side and the browser scaled again — double-scaling, and the
  pop-out and main window (different sizes) never aligned. Now `queryNativeGeom()`
  reads the primary monitor's current mode from Mutter `DisplayConfig` (1920×1080
  here) and the whole internal path (grd → xfreerdp → Xvfb → x11vnc → guacd) runs
  1:1 at native resolution with no server-side scaling. Falls back to the window
  size if the resolution can't be read, so a parse miss never blocks a connect.
- **The browser does all the scaling.** `display.onresize` now re-fits whenever the
  guest framebuffer size becomes known, so the native frame is scaled into the
  window client-side; with the 1.2.1 pointer-scale fix the mouse stays aligned.
  Every window that mirrors the same seat now shows identical native pixels, each
  scaled to its own size — so the pop-out and the main view align.

## 1.2.1.20260913 - 2026-09-13

Fix mouse alignment at non-100% scale and on window resize.

- **Mouse coordinates are now divided by the live display scale** (`guac-rdp.js`).
  The bundled `Guacamole.Mouse.fromClientPosition` maps pointer events through the
  display element's LAYOUT box (offsetLeft/offsetParent) and does NOT divide by the
  scale, while `display.scale(f)` sets that element's layout size to `guest*f` — so
  the reported state was in RENDERED pixels (0..guest*f) but `sendMouseState` needs
  guest pixels. Clicks therefore drifted at any zoom other than 100%, which is
  exactly what a resized "Fit to window" produces. A new `guestMouseState()`
  divides x/y by the tracked `curScale` before sending, keeping the pointer aligned
  at every zoom, on letterboxed aspect ratios, and while scrolled.
- **Resize now re-fits and re-syncs the pointer** (debounced, with a trailing
  `requestAnimationFrame`): `applyScale()` recomputes `curScale` (Fit follows the
  window; a pinned factor stays put) and the mouse handler reads it live, so the
  surface stays aligned after a resize. (The guest resolution itself is fixed at
  connect — the bridge's Xvfb is a fixed size — so this scales+aligns rather than
  re-resolutioning.)

## 1.2.0.20260913 - 2026-09-13

**Pop-out** — the mirrored seat in its own chromeless window, with a monitor picker.

- **NEW: "Pop-out" button** (`index.html`, `guac-rdp.js`, `guac-rdp.css`). It
  re-opens this page in a minimal pop-up (no tabs/toolbar/address bar) marked
  `#seat`: chromeless, titled `Physical Monitor — <host>`, auto-connecting the
  console mirror at the window's size. Unlike Add Monitor, closing the window only
  **disconnects this view** — it never terminates the physical desktop.
- A slim **physical-monitor picker** overlays the top of the pop-out, populated
  from the seat's real outputs via Mutter `DisplayConfig` (grd's own "Virtual
  remote monitor" entries are filtered out). NOTE: grd mirrors the *primary*
  monitor, so with several physical monitors the picker currently reflects the
  layout and shows the primary; mirroring a chosen non-primary output needs a grd
  capability that does not exist yet. On a single-monitor seat it simply shows that
  monitor.

## 1.1.9.20260913 - 2026-09-13

Fix a connection regression from 1.1.7's always-on audio / eager clipboard.

- **`enable-audio` is opt-in again** (`guac-rdp.js`). 1.1.7 negotiated audio on
  every connect, so guacd tried and failed a PulseAudio connection each time
  (`Connecting to PulseAudio... PulseAudio connection failed`) — noise at best,
  and implicated in a login-screen connect regression. Audio is once more
  negotiated only when Sound is on at connect; live mute/unmute still works while
  connected.
- **Outbound clipboard only fires on a fully-open session.** The focus reader that
  pushes the local clipboard now checks `currentUuid` (set on tunnel OPEN), so it
  no longer writes to the RDP clipboard channel during connect/teardown (which
  surfaced `cliprdr VirtualChannelWrite failed`).

## 1.1.8.20260913 - 2026-09-13

**Add Monitor** — a virtual monitor in its own chromeless window.

- **NEW: "Add Monitor" button** in the connect bar (`index.html`, `guac-rdp.js`,
  `guac-rdp.css`). It re-opens this Cockpit page in a minimal pop-up window (no
  tabs, toolbar or address bar; `window.open(..., "popup,…")`) marked with
  `#monitor` in the hash. That pop-up goes chromeless (a `html.monitor` CSS class
  hides the tabs/bar/footer and makes the display fill the window), sets a
  descriptive title (`Virtual Monitor N — <host>`), and auto-connects a fresh
  **virtual** monitor (grd `extend` mode) at the window's size. The pop-up carries
  its own Cockpit transport (shared session cookie).
- **Closing the window closes the monitor.** On `pagehide`/`beforeunload` the
  pop-up disconnects and sends `terminate` for its session; even absent that, the
  window's transport drop makes the relay reap the bridge and grd drop the virtual
  monitor, so the virtual desktop never lingers.
- The button is available in every mode (not just the mirror), so you can spin up
  extra virtual monitors alongside a console mirror or any other session.

## 1.1.7.20260913 - 2026-09-13

Sound and clipboard passthrough are now gated by **live** toggles.

- **Clipboard passthrough is now actually wired to the browser** and gated live by
  the Clipboard checkbox (`guac-rdp.js`). Previously the checkbox only set guacd's
  `disable-copy`/`disable-paste` at connect while the plugin implemented no
  client-side clipboard at all, so nothing reached the browser. Now
  `client.onclipboard` writes the remote clipboard into the browser (remote →
  local) and a display-focus reader pushes the local clipboard into the session
  (local → remote), each honouring a live `clipboardOn` flag — the browser's own
  clipboard is touched only while the toggle is on. Best-effort: the browser
  Clipboard API can be restricted inside a Cockpit iframe, so every access is
  guarded and a denial degrades to "no sync", never an error.
- **Sound gates live** (`guac-rdp.js`). Audio is now always negotiated with guacd
  and playback is muted/unmuted instantly by suspending/resuming Guacamole's
  shared `AudioContext` — so Sound toggles mid-session with no reconnect (resume
  runs from the toggle click, satisfying autoplay policy). guacd produces silence
  when the deployment has no audio source, so always offering the channel is
  harmless.
- Both toggles are wired to apply on `change` during a live session; `guacdValues`
  no longer sets `disable-copy`/`disable-paste` (a connect-time gate that would
  defeat a live toggle) — the gate now lives in the browser.

## 1.1.6.20260913 - 2026-09-13

On-screen **Num Lock** toggle, and lock sync is now edge-triggered.

- **NEW: a "Num Lock" toggle button** in the connect bar (`index.html`,
  `guac-rdp.js`, `guac-rdp.css`). It sends NumLock into the session on demand —
  for laptops/keyboards with no numpad key, or browsers that will not forward
  NumLock — shows its on/off state (accent fill), and refocuses the display so
  typing keeps landing in the session. Enabled only while connected.
- **Lock sync is now edge-triggered, not level-forced.** The reconcile added in
  1.1.5 aligned the session to the browser on the first keystroke; it now mirrors
  only *subsequent changes* to the browser's locks (tracked in `browserLocks`).
  That is what lets the manual toggle coexist: it moves the session but not
  `browserLocks`, so the next keystroke no longer reverts it. Physical lock-key
  presses still ride Guacamole's own path and are tracked, never double-toggled.

## 1.1.5.20260913 - 2026-09-13

Keyboard lock-state (NumLock / CapsLock / ScrollLock) sync.

- **NEW: lock-key sync in the plugin** (`guac-rdp.js`). The bundled
  `Guacamole.Keyboard` forwards a lock KEY when it is pressed live, but it does
  not know the browser's CURRENT lock state, so a session opened while the
  browser already holds NumLock started with the opposite state: x11vnc then had
  to fake the missing modifier when it XTEST-injected `KP_*` keysyms into the
  Xvfb and mis-typed the numpad (End instead of 1, and so on). The plugin now
  reconciles NumLock/CapsLock/ScrollLock to the browser's actual state (read via
  the DOM `getModifierState`) on the first keystroke, and self-heals on drift, by
  sending the lock keysym — which rides the normal key path
  (guacd → x11vnc XTEST → Xvfb → xfreerdp3 → grd), toggling every hop, including
  grd's own RDP lock sync. Live lock-key presses still ride Guacamole's own path
  (the handler only tracks them, so it never double-toggles). The session's
  baseline is all-off (a fresh Xvfb, synced to grd on connect); no bridge, relay
  or guacd change was needed.

## 1.1.4.20260909 - 2026-09-09

Greeter (3390 Remote Login) works again, and NLA no longer hangs on a dead DC.

- **NEW: Kerberos preflight for local-grd NLA** (`bridge/edy-rdp-krb-preflight.sh`,
  wired into the bridge for loopback targets). FreeRDP3 tries Kerberos first, so a
  down AD DC made xfreerdp3 hang ~2 min before falling back to NTLM. The preflight
  probes every configured KDC's port 88 **in parallel with a 500 ms timeout**, points
  krb5 at only the ones that answer, and — when none do — writes a krb5.conf with no
  KDC so Kerberos fails instantly and NLA drops straight to NTLM (the door/gate users
  are local grd credentials, never AD principals). Every attempt/result/decision is
  logged to `<key>.krblog`. This unblocked the greeter, which was failing NLA before
  the handover ever ran.
- **grd handover patch re-deployed on edt1** (KNOWN_ISSUES I29): the method-call
  handover daemon (`patches/grd-handover-method-call.patch`, sha `5c08514e`) is
  installed over stock (backed up to `.orig-edt1`) and the package is held. With the
  preflight in front of it, the GDM greeter renders and logs in over the browser path.

## 1.1.3.20260909 - 2026-09-09

Opt-in remote-unlock of a locked screen, and a keyboard-mode correction.

- **NEW (opt-in, off by default): "Allow Locked Remote Desktop".** Bundled the pinned
  third-party GNOME extension `allowlockedremotedesktop@kamens.us` (GPL) under
  `extensions/`, with an enabler `extensions/enable-locked-remote-desktop.sh` and a
  `deploy.sh --with-locked-remote-desktop` flag. It no-ops grd's teardown-on-lock so the
  console/virtual mirror stays connected through a lock and can be unlocked remotely —
  the resolution to KNOWN_ISSUES I38. Security tradeoff (it also unlocks the physical
  console): see `docs/LOCKED-REMOTE-DESKTOP.md`. Verified end-to-end on Ubuntu 26.04 /
  GNOME 50.
- **REVERTED `/kbd:unicode:on` in the bridge (I39a).** A VM test showed unicode mode
  mangles keys injected through the x11vnc→Xvfb path (`MultiByteToWideChar` buffer
  errors → wrong password); scancode is faithful. Back to scancode.
- Keyboard capture in the plugin now binds to the focusable display element (not the
  document) so keystrokes reach the session.

## 1.1.2.20260907 - 2026-09-07

Install classification is now decided by LAYOUT, not by a development-root path
prefix, and this plugin was deployed to its real install path on edt1.

- `install.sh` decides dev vs deployed by asking whether its own directory is
  what a sibling `payload` symlink resolves to. The old test compared `$SRC`
  against a hardcoded development root and got a checkout sitting ANYWHERE ELSE
  wrong: such a checkout classified itself `deployed`, so it skipped the
  group-writable warning, wrote INSTALL_KIND=deployed for a host that was not
  self-sustaining, and dropped "the checkout is not touched" from
  `--uninstall`. Reproduced before the change and confirmed fixed after.
- Because that literal is gone, pre-flight check 9 now scans `install.sh`
  itself. The carve-out that exempted it is removed. Both of the check's own
  patterns are split so the scanner cannot match itself; the string it searches
  for is unchanged, so nothing is weakened.
- `owned_by_us` recognises a dev link by `$SRC` rather than by "anywhere
  under the development root", which is tighter: it no longer adopts a link
  belonging to a different checkout of the same project.
- The uninstall notice and the dev warning ask the LINK TARGET's layout, so
  they stay correct when the deployed installer tears down links a dev install
  made.
- Deployed to /opt/cockpit-guac-rdp on edt1. Relay configuration migrated from
  /etc/default/edy-rdp into the install path's .env, every key value compared and
  identical; the old file is left in place for the operator to remove.
- All ten units were re-rendered and daemon-reloaded. Nothing was enabled,
  started, stopped or restarted, and cockpit.socket was not touched.
A recursive grep of the deployed tree for the development root or the retired
checkout path now returns nothing at all.

# Changelog

## 1.1.1.20260903 — 2026-09-03

### Fixed
- **Clear error when the physical screen is locked (I38).** grd refuses to mirror a locked
  desktop (`Session creation inhibited`), which reached the client as an opaque
  `Broken pipe` / `ERRCONNECT_CONNECT_TRANSPORT_FAILED`. The relay now detects a locked
  active graphical seat session on a console/virtual bridge failure and returns
  *"the physical screen is locked — unlock it … then reconnect."* The check fails open
  (never blocks a working connection) and does not affect the isolated scenario.

## 1.1.0.20260902 — 2026-09-02

### Added — Remote-host RDP scenario
- New **"Remote host"** scenario: RDP from the browser into another host on the network
  (Windows or Linux RDP server), rendered through the same FreeRDP 3 bridge. Enter an IPv4
  target + port + your RDP credentials for that host.
- **Fail-closed, admin-configurable allow-list** `EDY_RDP_REMOTE_ALLOW` in
  `/etc/default/edy-rdp` (empty = feature off / deny-all; `any` = allow-all; IPv4/CIDR[:port]).
  The relay validates the target to a strict IPv4 literal and checks the allow-list **before**
  any bridge/slot side-effect — the SSRF gate. Optional `EDY_RDP_REMOTE_ADMIN_ONLY`.
- Remote credentials are per-connection and never stored; markers are stripped server-side so
  guacd never sees the target or the credential. The remote leg **negotiates NLA+TLS with plain
  RDP-standard security disabled** (`/sec:rdp:off`) — Windows uses NLA, other RDP servers use
  TLS, never weak encryption — and pins the cert with `/cert:tofu` (MITM-on-change detected)
  vs `/cert:ignore` for the trusted local grd.
- Verified end-to-end: a container relay RDP'd into a live xrdp host and rendered an
  interactive remote desktop.
- 10 new relay unit tests (allow-list matching, deny-before-dial, malformed-target rejection,
  admin gate); adversarially security-reviewed (KNOWN_ISSUES I33–I35).

### Security hardening (found by the adversarial review)
- **Fixed a pre-existing SSRF (I36):** a newline in a client-supplied RDP credential could forge
  `HOST=`/`PORT=` lines in the bridge request file and redirect the dial — affecting the
  loopback-only `virtual`/`console` paths too, not just remote. Now rejected at three layers
  (relay credential check, `bridge.py` per-field check, launcher `.req` line-count + first-wins).
- **Added a per-uid concurrent-bridge cap (I37)** to prevent display-slot exhaustion (DoS).

## 1.0.0.20260901 — 2026-09-01

First tagged release. Browser-based RDP into a host's GNOME desktop from inside Cockpit,
with guacd never on a host port and no session hijacking.

### Features
- Three scenarios: **isolated** (your own persistent headless GNOME desktop), **virtual
  monitor**, and **console** (admin-only mirror of the physical screen).
- **FreeRDP 3 bridge** rendering path (xfreerdp3 → Xvfb → x11vnc → guacd VNC), because
  guacd's bundled FreeRDP 2 cannot negotiate NLA/RDSTLS to gnome-remote-desktop.
- **Security gates:** SO_PEERCRED peer auth; per-user UUID binding (anti-hijack); an
  elevation-proven server-side console admin gate; a uid-bound 256-bit session token;
  a per-connection VNC password; an RDP-target allow-list; guacd on host loopback behind
  an nftables owner-match.
- **Session lifecycle:** registry + control API (list/terminate/register/elevate); the
  connection is torn down on disconnect while a persistent desktop is kept for reconnect
  (same `DESKTOP_ID`), then reaped once idle. Daily rotation of the 3390 door credential.
- A redacting trace logger (`edy-rdp-trace`) that logs everything except secrets.

### Packaging
- `install.sh` **auto-installs OS prerequisites** on a vanilla system (apt/dnf/pacman/
  zypper) with `--deps-only` / `--skip-deps`; pinned prerequisites in `requires.txt`.
- Pinned guacd image `guacamole/guacd:1.6.0`.
- Config surface `/etc/default/edy-rdp` (installed from `etcdefaults/`, preserved on upgrade).
- Per-distro compatibility matrix (`docs/COMPATIBILITY.md`); FreeRDP ≥ 3 required, with an
  `xfreerdp3` alias auto-created where the client binary is `xfreerdp`.

### Verified
- Deployed and tested on a vanilla Ubuntu 26.04 **container** (rootless podman) and a
  **VM** (192.168.122.169, real systemd, native podman, nftables owner-gate active).
- Browser observation suite (`cockpit-e2e/`) green across all scenarios; 46 relay unit tests pass.

### Known limitations
- Full desktop rendering requires a real GNOME session on the host (the console/virtual
  scenarios); a container has no desktop backend and cannot load nftables (host-privilege).
- The isolated opt-in credential auto-login flow and the single-port 3389 mux are specced
  but not built (`docs/SPEC-3389-mux.md`).
