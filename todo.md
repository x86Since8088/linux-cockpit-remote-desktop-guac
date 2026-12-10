# cockpit-guac-rdp: open work

The single list of open work for this repo. Verified 2026-10-15 against `origin/main` (1.10.10.20261015, the architecture-diagram change
included), the live payload on edt1 and GitHub, then re-checked by an independent validator. Tick or delete an item in the SAME PR that closes it,
and add a line when new open work appears. `docs/KNOWN_ISSUES.md` holds the per-issue detail; this file holds what is still to
do. Memory only points here.

## Deploy state
- **edt1 runs 1.12.0.20261205 (1.12.1.20261205 = b1/b2 fixes, not yet deployed)** (`origin/main` 5daa09c, #55), payload deployed 2026-12-05 with `deploy.sh --with-selkies`. The
  relay picked up the 1.12.0 code at the owner's host reboot (2026-12-05 10:12; PID-stable since). Selkies 2.3.0 was installed
  10:30 (SHA-256 verified) and `edy-rdp-selkies.socket` is enabled. Check with `cat /opt/cockpit-guac-rdp/payload/VERSION`.
  The kept rollback payload is `payload-1.11.10.20261129` (`ln -sfn payload-1.11.10.20261129 /opt/cockpit-guac-rdp/payload.new`
  and the rest of the printed rollback).
- Because the relay restarted on 1.12.0, every relay-side fix up to 1.12.0 is now LIVE (the clipboard I70-I78 and bridge
  I85/I86 items below were waiting on that restart); see "Live verification still owed" for what has been click-tested.

## Owner decisions

## Selkies companion account follow-ups (1.14.0.20261206, built, not deployed)
- **Live test owed (owner, cptest):** Set up separate account from the Session modal; connect with the toggle on; Log off from inside the desktop; disable and re-enable;
  check the host changes listed in docs/SELKIES.md ("Separate account") and that `useradd`/`chpasswd`/`sshd -t` really run inside the one-shot units `edy-rdp-selkies-companion-{enable,disable}@<uid>.service` (capability set and `ReadWritePaths`; `journalctl -u 'edy-rdp-selkies-companion-*'`).
- **Companion modes not built yet (the toggle shows them disabled):** Isolated + Guacamole (the relay would have to sign in to GNOME as the companion; needs a managed credential, the password is never presented);
  Wayland desktop (VNC): the relay's sway unit, gate and port are all keyed by the caller's uid, so running it as the companion is a relay change, not a small one.
- Admin gate for `companion-enable`: the relay's "Proving administrator mode" proof lives in the relay's memory; the broker cannot verify it. Revisit if the owner wants account creation limited to elevated sessions.
- Disable has a broker op but no button yet; deleting a companion is a manual administrator step (docs/SELKIES.md).

## Selkies desktop follow-ups (1.13.2.20261206, not yet deployed)
- **Verify what the panel's Lock and Suspend call** (`/opt/selkies/bin/selkies-desktop`; no `login1`/`loginctl` string, no documented key to hide them). The desktop shares the user's real session bus and logind, so they may lock the physical GNOME session or suspend the host. Test on a throwaway account before the owner uses them; if unsafe, shadow them (PATH shim) or hide via a panel config key if one exists.
- Live check owed after deploy: the "Log off remote desktop" panel entry in a real browser (the broker op was verified live as a test account), and an owner click-test of the selector.

## Live verification still owed
- **Firefox + panel Log off (1.13.8.20261206, built, not deployed).** Firefox `-P selkies` and the panel launcher were verified live (Firefox as the owner on the Selkies display; the launcher on a test account's panel with the same config line). Owed after deploy: the menu entry/xdg-open path with the installed wrapper path, and that the pinned button appears on a real restart.
- **Snap apps vs the physical screen (1.13.8.20261206, built, not deployed).** `DISABLE_WAYLAND=1` is exported by `run`; verify LibreOffice (snap) opens on the Selkies display after a session restart. Single-instance apps already running on the physical desktop still open there.
- **Pop-out uses the Session modal (1.13.7.20261206, built, not deployed).** Owed with a real browser: the Connect click in the modal really resumes audio and
  shows the clipboard-read prompt, a refresh/Reconnect of a chosen pop-out skips the modal, switching source in the modal while connected reconnects, and the
  hint with a real signed-in seat.
- **Fullscreen wrapper + pop-out Esc hold (1.13.5.20261206, built, branch-checked on cptest, not deployed).** Headless: Selkies Fullscreen fullscreens
  `#selkies-fswrap`, the frame fills the viewport, the strip slides in on the top hot zone, its Capture mouse locks the pointer and Exit fullscreen works;
  a pop-out is top-level and `keyboard.lock(["Escape"])` succeeds there (refused in the main page's iframe). Owed with a real browser: that a short Esc
  really goes to the remote and a hold releases under the lock (CDP keys skip the browser's Esc handling), the strip with a real mouse, a Selkies pop-out
  end to end (the probe's pop-out had not connected Selkies yet).
- **Fullscreen scroll lock + mouse capture (1.13.4.20261206, built, branch-checked on cptest by request interception, not deployed).** Verified in
  headless Chromium: sandbox `allow-scripts allow-pointer-lock`, the button locks the pointer in the Selkies frame without fullscreen (postMessage
  gesture accepted), the toast shows, `fs-noscroll` is set in fullscreen and removed on exit. Owed with a real browser and mouse: capture in
  fullscreen (overlay click), the auto-capture on a real hidden-cursor application (a game), Guacamole relative motion under lock, and the
  scroll lock on a page that really scrolls. Keyboard Lock is refused in the main page's iframes (plain Esc releases); pop-outs are top-level and
  get press-and-hold Esc, the wrapper keeps the bar reachable (1.13.5).
- **Selkies runs in the user's own login session (1.13.0.20261205, DEPLOYED on edt1 2026-12-06 00:09; broker restarted, relay
  untouched).** Verified live 2026-12-06 in the desktop's own environment (DISPLAY=:2, the real `/run/user/1000/bus`, unit in
  `user@1000.service/app.slice`, NoNewPrivs 0): `systemd-run --user --scope true` OK, a snap (`firefox --version`) runs (snap tracking
  works), `sudo` reaches its password prompt, Ptyxis runs a shell; End session left no linger change (eddie and cptest were lingering
  since September; no broker marker). Still owed, as the owner: launch **Steam** and a game from the Selkies desktop (CPU/memory now
  unlimited, TasksMax 16384), and check that `xdg-document-portal` no longer logs a failed `fusermount3`. Accepted catch: a
  single-instance app already open on the local GNOME desktop opens THERE. Optional follow-up: expose Selkies' `--session` desktop
  choice (xfce/plasma/startlxqt) beyond today's `EDY_RDP_SELKIES_SESSION=desktop|<program>`.
Live run 2026-12-05 (Playwright, `cockpit-e2e/tests/live-2026-12-05.spec.js`, user `cptest`, password in
`~/.config/cockpit-e2e/cptest.pass`; screenshots `cockpit-e2e/artifacts/live-2026-12-05/`): 8 passed, 1 failed. The RDP test
credential the old `guac-rdp.spec.js` read (`rdplocal`, from a /tmp scratchpad) was lost at the reboot, so every check that
needs a Guacamole/RDP session is BLOCKED until a test credential is re-provisioned to a durable 0600 file.
- **I60 "Logs…" viewer (#37)**: browser trace view PASSED live (opens, filters, "All sessions" disabled for non-admins). The
  server-journal view is still unverified (needs a connected session + superuser).
- **Clipboard (I70-I78, bridge I85/I86)**: I76 PASSED live (per-scenario defaults, ticks persist across reload). I70-I75, I77,
  I82, I85, I86 still need a live session.
- **Desktop audio (I42/I59)**: I59 records `PULSE_SOURCE=auto` resolving to the real USB speaker, and I42 is still marked
  "live verification pending". An audible end-to-end check by the owner has never been recorded. See the pop-out autoplay item.
  The live run could only confirm the Sound box defaults to off.

## Open code follow-ups
- **Selkies streaming (1.12.0.20261205, optional, `docs/SELKIES.md`) is LIVE on edt1 since 2026-12-05.** Verified live: the
  broker probe answers usable, a session starts under its real-host hardening (MemoryMax 2G, TasksMax, UNIX socket only, no
  seccomp/AppArmor denials from the unit; closes item (a)), the sandboxed frame (`allow-scripts` only) streams, resizes and
  survives 30 s idle, End session stops the desktop within 5 s, and no AUDIT line carries a secret. Open:
  (b0) clipboard through the sandboxed frame: the UI has no clipboard control, and in headless Chromium sync did nothing in
  either direction (click, Ctrl+V, focus, granted permissions). Harness limit or real defect is undecided; `selkies-core.js` gates
  sync on `document.hasFocus()` and a clipboard-read permission query. Needs a headed check in a real browser;
  **Selkies copy and paste (follow-up, owner 2026-12-10)**: clipboard between the browser and Selkies sessions (desktop, app pop-outs, companion) does not work end to end; the sandboxed frame has no clipboard control and headless sync did nothing; needs a design (sandbox MessagePort bridge to Selkies' clipboard channel, permission prompt, per-session toggle, both directions incl. app-mode pop-out bar) and a headed check in a real browser. If Selkies' clipboard needs a runtime adapter, it gets a patch record in the upstream patch queue (`upstream/selkies/patches/`, docs/UPSTREAM-PATCHES.md).
  (b1, b2: CLOSED in 1.12.1.20261205: the newest attach of the same uid now takes over with an explicit `superseded` frame and a "Take it back" notice; the frame logs no CSP refusal but the documented `api/status` probe and no AudioWorklet error. See CHANGELOG.)
  (c) the Selkies session is not listed in the Active Sessions tab and has no Terminate row (the broker has `list`/`stop` by public handle for it; no UI yet);
  (d) unproven: GPU/NVENC, audio: private sink, live check pending, mobile browsers, Firefox/Safari clipboard prompts, many concurrent sessions per host, long runs, a slow link; the desktop is ephemeral (lives in the unit);
  (e) file transfer, the Apps panel and sharing are off; turning any on needs the `/api/*` fetch shim over `http-stream2` channels (not built);
  (f) Xvfb also listens on an abstract X socket reachable by other local users; the per-session Xauthority cookie in the user's 0700 runtime dir is what protects it (Selkies' own `-nolisten tcp -auth`), not the network namespace;
  (g) refreshing `selkies-web/` when the pin moves is manual (`selkies/edy-rdp-selkies-client-refresh.py`), and the shipped 1.8 MB client is MPL-2.0 third-party content.
- **I5 handover D-Bus hardening has NEVER been in effect (found 2026-12-05).** `hardening/org.gnome.RemoteDesktop.handover.conf`
  has `--` inside its XML comment (line 13), so the system bus rejects the whole file at every boot (journal: "not well-formed
  (invalid token)" from dbus-daemon); it has been broken since 1.0.0, and the live handover has always run on the stock policy.
  Do NOT just fix the comment: that would activate its `<policy context="default">` send-denies to the Handover and Dispatcher
  names for every user, which were never exercised live and may block the legitimate per-user handover (3390 Remote Login).
  Owed: check the denies against the stock grd policy and the actual senders (greeter DynamicUser, user-session handover
  daemon), fix the XML, then deploy only together with a live 3390 login test.
- **First-run cleanup (1.11.11.20261205, this PR) left these author-specific items on purpose:** `docs/KNOWN_ISSUES.md`, `docs/AUDIO.md`, `docs/CVE.md`, `docs/COMPATIBILITY.md`, `upstream/` and code comments are the project's own dev log and still name `edt1`; the `.orig-edt1` stock-backup file name is functional (install.sh, the Self Tests panel and upstream/gnome-remote-desktop/README.md must change together if it is ever renamed). The LICENSE copyright line uses the owner's GitHub handle because no holder is named anywhere; confirm or replace it.
- **Clipboard page fixes (I70-I78, 1.11.6.20261127) are not deployed or live-verified in a real Cockpit session.** Owed: confirm
  `clipboard-encoding=UTF-8` reaches guacd for wayland-vnc through the relay allow-list (I82), tick/untick the Clipboard box per scenario and check it is
  remembered, and measure the live x11vnc keysym pool (17 assumed; 14 in the Alpine harness). Caps Lock compensation (I78) is
  deliberately not built.
- **Pop-out sound + permissions banner (1.13.3.20261206, built, live check owed).** `applySoundGate()` could not start the shared
  AudioContext in a pop-out (no click in its own document). Now the first pointerdown/keydown/touchstart in a pop-out resumes it,
  and a banner "Click to enable sound and clipboard" (also asks `clipboard-read` via a discarded `readText()`) shows while audio is
  blocked or the permission is "prompt"; the main page's Connect click does the same. Owed: confirm audibly in a real pop-out (Guacamole
  and Selkies) that one click starts sound and the clipboard prompt appears once.
- **Selkies sound (1.13.3.20261206, built, live check owed).** The client's blob: Opus worker `import()`ed
  `.../codecs/libopus-wasm/index.js`, which the frame CSP refused (and the codec files were not shipped at all). Now vendored under
  `selkies-web/codecs/libopus-wasm/` and loaded as blob: URLs by `selkies-shell.js`; CSP gained `'wasm-unsafe-eval'` only (the codec is
  WebAssembly). Owed: audible check on edt1 after deploy. The "Refused to cross-origin redirects of the top-level worker script" message
  is investigated in the CHANGELOG entry.
- **Pop-out Source picker (1.13.3.20261206, built, live check owed).** The seat pop-out has a Source select (Isolated, Isolated (Selkies),
  virtual, console, greeter, wayland-vnc) with a "who is signed in on the local screen" hint from `deskui-status`
  (`active_graphical_users` is new in the relay; a relay restart is needed for the user name, the hint works without it).
- **I44 (+ D-10)**: `~/.config/pipewire/pipewire-pulse.conf.d/20-edy-tcp.conf` (dated Sep 13) is still present and
  `127.0.0.1:4713` (anonymous) is listening, so the I54 self-test "No anonymous PulseAudio TCP (4713)" fails on edt1 today.
  Confirm nothing relies on the TCP listener (audio capture binds the sink-monitor over the unix socket, see I42/I59), then
  remove the file and restart pipewire-pulse.
- **I6**: edt1's RDP :3390 gate credential is stored recoverably. `gnome-remote-desktop` (uid 980) is in no group but its own, `tss`
  is gid 987, and `/dev/tpmrm0` is `tss`-only. Untried fix: add it to `tss`. (Group membership re-checked 2026-10-15; the
  credentials file is root-only and was not re-read.)
- **Why the FreeRDP 3 (Janua) guacd is pinned.** `requires.txt` justifies it by the 3390 RDSTLS greeter, yet on every path the
  Architecture tab draws the relay rewrites guacd's connect to VNC against x11vnc and never uses guacd's RDP client. Either the
  pin is unnecessary for those paths or another reason is unrecorded.
- **I5 status.** Its heading still reads OPEN, but I29 addendum 4 says the patch also carries the I5 fix and addendum 6 records
  that the patched daemon is live (verified 2026-10-15). Re-verify I5 live and update its status.
- **Root leftover**: `/usr/libexec/gnome-remote-desktop-daemon.bak-20260909-152628` is byte-identical to `.orig-edt1` (both the
  stock package file): redundant, a root/owner decision.
- **The diagram's amber label is static text** that names edt1 (the patch is hand-built and not shipped). If another host gets the
  patch, derive the label from the I54 "grd patch integrity" self-test instead.
- **Docs: KNOWN_ISSUES statuses.** I43 still reads OPEN (reclaim procedure) but the live state is clean (2026-10-15: payload ->
  payload-1.10.9.20261003, every page and libexec link resolves into it, no regular file directly under
  `/usr/share/cockpit/guac-rdp`); flip it to RESOLVED with the date. Still genuinely open and deferred: **I46** (numpad
  `KP_Decimal` resolves to the Brazilian/JIS comma keycode) and **I57** (a rapid control change during a graceful disconnect can
  null a new session's client).
- **Hygiene**: `fix/headless-rdp-nft-ephemeral-replies` (local and origin) is the head of merged PR #38 (squash-merged as 34faf1a, so
  `git cherry` still shows `+`); delete it. The worktree record `/tmp/cockpit-guac-wt-input` (head of merged #39) is prunable
  (`git worktree prune`). In the shared checkout the local `main` is at 1.10.5.20260930 (5 behind), and the local
  `feat/self-update` (6 behind) and `feat/trace-diagnostics` (24 behind) lag their origin branches: fast-forward or delete.
- **Tests**: the Playwright harness lives outside git (`~/Documents/ClaudeSystem/cockpit-e2e`, not a repo; its `guac-rdp.spec.js`,
  `isolated-headless.spec.js`, `sessions-tab.spec.js` and 13 other specs are in no git history), and `run_tests.sh` skips it
  unless `E2E_DIR` has `node_modules`.

## Unbuilt directives and upstream bugs
- **guacd/libvncclient aborts on a guest clipboard over 1 MiB (I84)**: patch or upgrade libvncclient in the guacd image (Janua pin in
  requires.txt) so an oversize cut text is dropped instead of ending the session; repro is 1,048,577 bytes on the guest clipboard.
- **Bridge X authority follow-ups (I81)**: wayvnc (I66) still has no auth of its own; add `xauth` to requires.txt if a distro's
  xvfb package does not pull it in.
- **Defence layer**: designed (`docs/DEFENSE-LAYER.md`, "DESIGN, not deployed", written against v1.3.2), not built. KNOWN_ISSUES
  I1/I2 read `OPEN→(design closes)`; I5, I6, I7 and I13 are plain OPEN (I3 and I4 are closed in their addenda; I26 was
  re-attributed and I29 resolved the isolated path). Its section 4 lists 13 defects D-1..D-13 present at v1.3.2, and only D-10
  (I44) is tracked in KNOWN_ISSUES: triage the rest.
- **Bridge clipboard fixes (I85, I86, 1.11.7.20261127) are not deployed or live-verified.** Owed after deploy + relay restart + a fresh
  console reconnect: copy "Hello World! Éé 日本" in the guest and Receive it (must not show `\u00c9`), then Send clip a UTF-8
  text and paste it in the guest. The relay trace shows `clip helper attached` and `clip browser->guest N bytes`. The last hop (xfreerdp3
  forwarding the helper-owned CLIPBOARD to the real RDP guest) is verified only up to the Xvfb selection. Follow-ups: INCR (chunked)
  selections from xfreerdp3 are skipped by the helper; PRIMARY is not set (xfreerdp3 forwards CLIPBOARD only).
  Superseded wording of the old I83 item:
  Originally: (root-caused 2026-09-28; I58 records it as upstream in
  guacd/x11vnc's VNC clipboard handling). The shipped workaround is "Type Clipboard" (I58). A 2026-09-30 session drop after a
  large copy from the remote logged `guacd[612]: ERROR: Error handling message from VNC server.`; that the large copy caused it
  is an untested hypothesis, and guac status 515 "Aborted" is also the routine client-teardown status (DEFENSE-LAYER.md), so it
  proves nothing alone. Proof needs the I60 trace plus a raised guacd log level on a repro.
