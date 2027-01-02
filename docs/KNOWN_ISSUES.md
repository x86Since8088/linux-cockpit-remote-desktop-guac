# Known issues register — cockpit-guac-rdp

Every issue discovered while investigating browser-based RDP into gnome-remote-desktop (grd) 50.2 on
edt1, each with severity, root cause, mitigation, and the phase/task that owns it. "Verified" means
observed directly this cycle, not inferred.

Legend — Sev: **C**ritical / **H**igh / **M**edium / **L**ow. Status: OPEN / MITIGATED / BY-DESIGN / WONTFIX.

## Security — the reason this project exists

### I1 · guacd has NO authentication on 4822 · Sev C · OPEN→(design closes)
Verified: guacd's entire access surface is `-l PORT -b ADDRESS -C cert -K key`. The protocol handshake
has no auth step (`select rdp` → `ready`); the RDP username/password in `connect` authenticate to grd,
not to guacd. TLS via `-C/-K` is server-side only (no `SSL_CTX_set_verify`), so it encrypts but
authenticates nobody. **Mitigation (shipped):** guacd binds 127.0.0.1:4822 only, and an nftables
owner-match drops every uid but the relay's; a relay in front authenticates the peer by SO_PEERCRED.
(A pod netns was evaluated but rejected — it breaks grd's 3390 RDSTLS handover, see I26.) Owner: Task 1–2.

### I2 · Session hijack by join-by-UUID · Sev C · VERIFIED · OPEN→(design closes)
Verified live: a second guacd client issuing `select $<existing-uuid>` joined the *same live session*
with NO credential of any kind ("JOIN SUCCEEDED"). This is Guacamole screen-sharing; guacd trusts any
caller. **Mitigation:** the relay owns UUIDs — records `ready $uuid` → SO_PEERCRED uid, and refuses any
`select $uuid` whose owner uid ≠ caller uid. Clients never get to pick a foreign UUID. Owner: Task 2.

### I3 · guacd protocol (with RDP creds) crossed host 127.0.0.1:4822 in cleartext · Sev H · OPEN→closed
The Guacamole protocol is plaintext; RDP credentials pass through it. Today it rides host loopback TCP,
readable by any local user who can connect. **Mitigation (shipped):** the nftables owner-match on
127.0.0.1:4822 admits only the relay uid, so no other local user can reach the guacd protocol; the
sole app ingress is the AF_UNIX socket reached over Cockpit's TLS session. Owner: Task 1–2.

### I4 · Console gate is cosmetic (client-side JS) · Sev H · VERIFIED · OPEN→(design closes)
The current `if (t.admin && !isAdmin)` check is browser-side and trivially bypassed by driving the
tunnel directly. **Mitigation:** relay enforces console/mirror scenarios require the caller to be an
admin (polkit/`cockpit.permission` proof relayed, or uid∈admin group checked server-side). Owner: Task 2,4.

### I5 · grd one-time credential broadcast on D-Bus to any local user · Sev H · VERIFIED · OPEN
`org.gnome.RemoteDesktop.conf` grants `context="default"` (any local user) send access to
`Rdp.Handover`/`Rdp.Dispatcher`, and an unprivileged user can `signal_subscribe` to `RedirectClient
(sss)` = (routing_token, username, password). **Mitigation:** tighten that D-Bus policy so only
`gnome-remote-desktop` and `gdm` may send/receive; ship the hardened policy drop-in. Owner: Task 5.

**UPDATE (2026-09-01, see I29 addendum 4):** the *broadcast* vector — the `TakeClientReady` signal grd
emits with no destination — is now closed at the source by the grd handover patch, which removes that
signal entirely (method call instead). The other credential-bearing signal, `RedirectClient`, is emitted
**directed** (unicast to the handover daemon's connection), so it is not deliverable to other local users'
subscriptions in the first place. Consequently the drop-in's *receive*-deny was both unnecessary and
harmful: it blocked the legitimate greeter daemon, which runs as the DynamicUser `gdm-greeter` (no stable
uid, so a `user=` allow can never match it). The shipped `handover.conf` now keeps only the send-side
denies. Residual note: this posture depends on the grd patch staying deployed (an apt upgrade to stock grd
re-introduces the `TakeClientReady` broadcast). Effective severity now Low with the patch in place.

### I6 · 3390/3389 gate key stored recoverable; TPM sealing broken · Sev M · VERIFIED · OPEN
`credentials.ini` holds the gate password as recoverable plaintext (grd recomputes the NT hash per
connection). TPM sealing fails (`tcti: IO failure`) because uid 980 (`gnome-remote-desktop`) is not in
group `tss` while `/dev/tpmrm0` is `crw-rw---- tss:tss`. **Mitigation:** add the daemon user to `tss`
and restart; document that file perms are the only protection until then. Owner: Task 5.

### I7 · 3389/3390 bind `*`, ufw inactive · Sev H · VERIFIED · OPEN
Both RDP daemons are LAN-reachable. NLA is mandatory so a key is needed, but the surface is wide.
**Mitigation:** firewall 3389/3390/3391 to loopback + the podman bridge only; the browser path does not
need them on the LAN. NOTE the firewall rule must allow the podman bridge address (guacd reaches the
host as src=dst=192.168.2.14 here) or it severs its own data path. Owner: Task 5.

## Correctness — fixed this cycle; encode as regression tests

### I8 · Missing tunnel keepalive → session aborts ~18s · Sev H · VERIFIED · FIXED
guacd drops a quiet client ("User is not responding" → error 776). A custom tunnel must send `nop`
periodically (Guacamole's own WebSocketTunnel does). **Test:** session survives >30s. Owner: Task 2,4.

### I9 · z-index:-1 layers hidden behind opaque panel bg → black screen · Sev H · VERIFIED · FIXED
Guacamole stacks layer canvases at `z-index:-1`; an opaque `#display` with no stacking context hides
them (only the cursor, on a separate layer, shows). **Fix:** `isolation:isolate` on `#display`.
**Test:** CSS invariant (opaque bg ⇒ stacking context), since canvas readback can't see compositing. Owner: Task 2,4.

### I10 · Cockpit stream `binary:"raw"` mangled the handshake · Sev H · VERIFIED · FIXED
The guac protocol is UTF-8 text; use text stream mode, not `binary:"raw"`. Owner: Task 2.

### I11 · base1/cockpit.css does not exist; inline <script> blocked by CSP · Sev M · VERIFIED · FIXED
Cockpit ships only `base1/cockpit.js`; a `<link>` to cockpit.css 404s and trips nosniff. Inline scripts
violate `default-src 'self'`. **Fix:** ship own CSS, external JS only. **Test:** no CSP refusals. Owner: Task 2,4.

### I12 · Stale plugin copy in a user's ~/.local shadows /usr/share · Sev M · VERIFIED · MITIGATED
A per-user cockpit package dir shadows the system one; a renamed dir still loads as a duplicate menu
entry. **Mitigation:** installer notes; uninstall guidance; don't leave superseded dirs in the package path. Owner: Task 6.

### I13 · Disconnect leaks GDM greeter sessions on 3390 · Sev M · VERIFIED · OPEN
Closing the channel does not reap the greeter behind a Remote-Login connection; 22 accumulated this
cycle. **Mitigation:** a reaper (systemd timer) that terminates idle `gdm-greeter` sessions with no
attached RDP client; or a session-idle policy. Owner: Task 5.
**Update 1.23.2 (2026-12-15):** the reaper itself was killing greeters under a CONNECTED client (it tested session age only). It now reaps only greeters with no connected client and disconnected/never connected > TTL, using the relay registry (time-mapped, 15 s slack); registry unavailable -> 30 min hard cap only.

## Platform facts that constrain the design (not bugs)

### I14 · grd is RDP-only; no VNC backend · BY-DESIGN
`grdctl` has no `vnc` subcommands; the vnc gsettings schemas are vestigial. Console access must be RDP
`mirror-primary`, not VNC. Recorded so no one wastes time wiring noVNC to the host desktop.

### I15 · No credential hot-reload on the 3390 system daemon · BY-DESIGN
The file backend loads credentials.ini once at process start; applying a change needs a restart, which
drops every live session. So "mint temp cred in credentials.ini per connect" is not viable on 3390.
3389 (libsecret) IS looked up live per connection. Per-session credentials already exist as grd's
handover one-time credential — use that, don't reinvent it.

### I16 · grd credentials.ini is single-valued · BY-DESIGN
One `[RDP]` group, one key. Writing a second name overwrites the first. Concurrency comes from separate
daemons/handover, not multiple entries.

### I17 · Kerberos NLA blocked in the system daemon · BY-DESIGN
grd errors "Kerberos not supported in the system daemon"; Kerberos NLA is available on 3389/headless
only, and needs an AD/KDC join. Relevant if per-user network auth is pursued later.

### I18 · grd is gfx-only; needs RDPGFX + 32bpp · BY-DESIGN
No legacy bitmap fallback. guacd 1.6 negotiates RDPGFX fine; color-depth<32 is ignored. Recorded so a
"reduce color depth" tuning attempt isn't mistaken for a fix.

### I19 · MSTSC /admin (console) flag ignored by grd · VERIFIED · BY-DESIGN
grd has zero console-session handling; `+admin` still yields the virtual monitor. The proxy (Task) must
implement /admin routing itself (3389 mirror vs 3390/3391), post-NLA.

## Operational

### I20 · Rootless podman port-forward / netns dies silently · Sev M · VERIFIED · MITIGATED
`podman ps` showed a mapping while nothing listened (rootlessport gone); `podman system migrate`
repaired it but stopped other rootless containers. **Mitigation:** run guacd as a pod under a systemd
(quadlet) unit with restart; health-check the socket; document `system migrate` side effects. Owner: Task 1,5.

### I21 · grdctl elevates only with --system (pkexec) · VERIFIED · BY-DESIGN (footgun)
`grdctl --system` re-execs via pkexec (auth_admin_keep → first call pops a desktop dialog, rest cached).
Plain `grdctl` does not elevate. The re-exec strips `--system`, so audit logs are misleading (tell by
TTY). Read config via `gsettings`; do root writes via the privileged helper, never a shell `grdctl --system`. Owner: all.

### I22 · openssl MD4 needs the legacy provider · Sev L · VERIFIED
Any NT-hash tooling: `iconv -f utf-8 -t utf-16le | openssl dgst -provider legacy -provider default -md4`.

### I23 · WinPR SAM line needs ≥4 colons · Sev L · VERIFIED
`user:::<32-hex-NT>:::` — a 3-colon line fails `SamOpen` (or lands the hash in the LM slot).

## Found during install testing (2026-08-30)

### I24 · Relay must ECHO guacd's sync, not send nop · Sev H · VERIFIED · FIXED
guacd measures client liveness by the client echoing its `sync <timestamp>`; a bare `nop` does not
count, so sessions died at guacd's 30s timeout ("User is not responding"). The relay now captures the
last guacd `sync` and echoes it on the keepalive interval. Owner: relay. Test: `SyncKeepalive`.

### I25 · Relay non-blocking sockets + sendall dropped data · Sev C · VERIFIED · FIXED
The relay set both sockets non-blocking but used `sendall`, which silently drops on EAGAIN when a
frame burst overflows the send buffer — losing frames and sync echoes. Fixed: sockets stay BLOCKING;
`select` is used only for read-readiness, so `sendall` always completes (natural backpressure).

### I26 · Isolated (3390) handover does not render inside the pod netns · Sev H · VERIFIED · OPEN
Through the deployed pod, 3389 (virtual/mirror, no redirect) renders fully (12 MB / ~1900 frames in
42s), but 3390 (Remote Login) delivers 0 frames: guacd reaches grd 3390 (CLIPRDR/rdpdr/rdpsnd SVCs
connect) and the client goes `ready`, but grd's **RDP server-redirection handover** reconnect does
not complete from inside the pod network namespace, so no framebuffer arrives. On the host (old
non-pod guacd) the same 3390 greeter rendered. Not a relay bug (a raw socket client sees the same 0
frames). Likely the redirect's target address does not resolve to grd from inside the pod netns.
**Mitigations to try:** `hostAliases` mapping grd's redirect target to the host in the pod; or a
dedicated pod network that can route to the redirect target; NOT hostNetwork (would put guacd's 4822
on the host, violating I1). **Meanwhile:** the mirror (console) and virtual-monitor scenarios (both
3389) work end-to-end through the deployed stack; isolated/3390 works with a native client
(xfreerdp3/mstsc) directly. Owner: a follow-up task.


## Architecture change (2026-08-30): pod -> host-loopback guacd + nftables uid-gate

The pod was replaced. guacd now runs in the HOST network namespace bound to 127.0.0.1:4822
(`edy-rdp-guacd.service`, `podman run --network host`), and access is restricted by an nftables
**owner-match**: only the `edy-relay` uid (and root) may connect to 127.0.0.1:4822; every other local
uid is DROPPED (`hardening/edy-rdp-guacd.nft`). This closes I1/I2/I3 *without* network isolation —
verified: eddie (uid 1000) is blocked from :4822, the relay (edy-relay) reaches it, and 3389 renders
14.6 MB / 5800 frames through the full chain. The relay, its SO_PEERCRED auth, UUID binding, console
gate, allow-list, keepalive and blocking-socket fix are unchanged.

### I26 — RE-ATTRIBUTED: isolated (3390) is a guacd/FreeRDP-2 limitation, NOT a pod/netns issue
My earlier claim that the pod netns broke the 3390 handover was WRONG. Tested directly: host-netns
guacd ALSO returns 0 frames for 3390. Root cause confirmed: **guacd 1.6.0 links FreeRDP 2.11.7, which
has NO RDSTLS support** (zero rdstls symbols in libfreerdp2.so.2.11.7), and grd's 3390 Remote-Login
handover requires the client to reconnect via **RDSTLS** after the server-redirection PDU. So guacd
connects, gets the redirect, cannot do RDSTLS, and no framebuffer arrives — pod or host-netns alike.
FreeRDP 3.30 (xfreerdp3/mstsc) has RDSTLS, so native clients render 3390 fine.
**Fix options:** (a) a guacd built against FreeRDP 3 (the durable fix); (b) route isolated/3390 to
native RDP clients, not the browser; (c) offer only mirror/virtual (3389, no redirect) in the browser.
Mirror + virtual-monitor render fully through guacd today.

## Management API + Disconnect cleanup (2026-08-30)

Added a control API on a second socket-activated AF_UNIX socket
`/run/edy-rdp/control.sock` (0660 group cockpit-guac-rdp, `edy-rdp-control.socket`):
- `control.py` — `handle_control()` (list/terminate/ping), `LiveConnections` (uuid->terminate).
- Auth by SO_PEERCRED: a user sees/terminates only their own sessions; an admin (or root) all.
- Relay registers each live connection so `terminate` actually closes it (verified: terminate ->
  terminated_live=true, data session closed, gone from list).
- Plugin "Active Sessions" tab lists sessions with a Terminate button; the Disconnect (#stop)
  button calls `terminate` (begin backend cleanup), then the graceful guac `disconnect`, then
  reloads the guac display element (#display cleared for a fresh connect).

### I27 · Browser-path sessions hit guacd "User is not responding" · Sev M · FIXED
Under the plugin (browser) path, guacd sometimes declares the client unresponsive and closes the
session (~30s, or faster under rapid connect/disconnect churn), even though the relay echoes guacd's
`sync`. Socket-level clients that echo `sync` every frame stay up 45s+ and render fully (5800 frames),
so the relay/guacd plumbing is sound; the gap is the browser (guacamole-common-js) sync-echo cadence,
especially in a backgrounded/headless tab. Console rendered fine interactively, so normal use works;
this mainly destabilises automated rapid-cycle tests. Follow-up: have the relay drive sync echoes more
aggressively (echo each guacd sync immediately rather than on a 4s keepalive), independent of the
browser tab state.

**FIXED:** the relay now echoes EACH guacd `sync` back to guacd the instant it
arrives (in addition to the 4s keepalive), so guacd's client stays responsive regardless of the
browser tab. Both browser-path Playwright tests (list+terminate, disconnect+cleanup) pass reliably.

### I28 · Session registry never persisted; reaper pruned a phantom file · Sev M · FIXED
The relay runs as `edy-relay` but the state dir `/run/edy-rdp` was created `0750 root:cockpit-guac-rdp`
(group has only `r-x`), so the relay could not create its atomic temp file and every persist
silently failed (`_persist_locked` swallows `OSError`). Session state therefore lived only in the
relay's memory: it did NOT survive a relay restart, contradicting the lifecycle requirement that
registry state persist.

Compounding it, the reaper was a SECOND process with its OWN `SessionRegistry` loaded from that same
file. Even after fixing perms, a reaper that prunes the file is futile: the relay is the live
authority and re-persists its in-memory registry over any change, so pruned entries reappear (a lost
update). The two registries could never converge on one file.

**FIXED (2026-08-30):**
* The relay is now the SOLE writer/authority of the registry. State moved to a relay-owned subdir
  `/run/edy-rdp/state` (`0750 edy-relay:cockpit-guac-rdp`, via tmpfiles) so `edy-relay` can write atomically;
  the socket dir stays `root:cockpit-guac-rdp` non-group-writable so a group member cannot unlink the sockets.
* A `prune` op was added to the control API (admin-only; the reaper is root). The reaper now prunes
  THROUGH the relay's control socket instead of editing the file behind its back, and still performs
  the OS-level `gdm-greeter` reap via loginctl. `--state-file` was removed from the reaper.
* Verified on the deployed host: `edy-relay` writes+reloads the registry at the new path; the live
  relay answers `prune` (`{"ok":true,"reaped":[...]}`); the reaper runs the control path cleanly.
  46 unit tests pass (4 new `prune` tests).

Residual (Sev L): the relay↔file is single-writer, but if a future change re-introduces a second
writer, atomic-replace lost-update semantics return; keep the relay the only writer.

### I29 · Isolated session delivered via per-user HEADLESS grd (greeter handover unfixable) · RESOLVED
The GDM greeter path (3390 Remote Login) cannot be made to work on this host: with grd debug
logging, the system daemon receives the RDSTLS reconnect (`Incoming connection with routing token`)
and emits `TakeClientReady`, but the greeter's handover daemon never receives that signal
(`StartHandover` works, the signal back does not) → 30s `MAX_HANDOVER_WAIT_TIME_S` → `abort_handover`
(`grd-daemon-system.c`). It fails for native xfreerdp3 too, so it is not a guacd/client issue; the gsd
network-status bug (65b257b6) is already fixed in gsd 50.0; and no fixed grd/gsd is packaged for
26.04 (checked -updates and -proposed). guacd's own FreeRDP2 also lacks RDSTLS, and a from-source
FreeRDP3 guacd regressed 3389 rendering.

**RESOLVED by a different mechanism — a per-user HEADLESS GNOME session over plain RDP (no handover):**
* `edy-rdp-headless@<uid>.service` (root, oneshot, RemainAfterExit) brings up, idempotently:
  a headless `gnome-shell --wayland --headless --no-x11` in a REAL logind session
  (`systemd-run --property=PAMName=login`; a bare shell runs "outside a user session" and only the
  background composites) with the user in `render`+`video` (headless users get no /dev/dri ACL); then
  the **headless** grd scope (file-based creds, no keyring) on a deterministic LOOPBACK port
  `33000 + uid-1000`. **Do NOT pre-create a `--virtual-monitor`** — grd makes the monitor on connect,
  and a pre-made one gets captured empty. An ephemeral gate credential is written to
  `/run/edy-rdp/headless/<uid>.env` (root:cockpit-guac-rdp 0640).
* The ports are reachable only via loopback (`hardening/edy-rdp-headless.nft`, verified with a netns
  test); guacd on the host dials 127.0.0.1:<port>. Since 1.10.7 that rule is STATEFUL and the range is
  reserved from the ephemeral allocator — see I61 for what the original stateless rule broke.
* The relay routes the **isolated** scenario to the CALLER'S OWN session: it starts the unit
  (polkit grant `edy-relay -> edy-rdp-headless@*`), reads port+cred, and REWRITES the guacd connect
  from the SO_PEERCRED identity. The browser supplies and sees no credential; a caller can only reach
  their own desktop. Cold start ~20-30s (guacd tolerates the wait); warm reconnects are instant.
* The plugin's "Isolated" is one click (no sign-in UI). The reaper keeps a disconnected desktop while
  its registry entry survives (reconnectable) and stops it once pruned (idle > SESSION_DISCONNECT_TTL).
* Verified: native xfreerdp3 full desktop (8873 colours); guacd render (no errors); browser e2e
  (`isolated-headless.spec.js`) green. Recipe in memory `edt1-headless-isolated-session`.

The 3390 greeter remains OPEN upstream; the plugin no longer uses it.

### I29 addendum (2026-08-31, post-reboot) — greeter failure is NOT policy-fixable
A reboot did NOT fix the 3390 handover (rules out stale grd/dbus state). Root-caused deeper with
dbus-monitor + Gio subscribers: the system daemon (:owner of org.gnome.RemoteDesktop) broadcasts
`TakeClientReady` (dbus-monitor sees it, destination=null, same sender as the ObjectManager
`InterfacesAdded` signals), BUT the bus does NOT deliver it to any normal subscriber — a plain Gio
client (even sender=None, interface=Handover) receives grd's ObjectManager signals yet never the
Handover-interface signals, so the greeter's handover daemon never calls TakeClient → 30s abort.
This is interface-scoped and survives a maximally-permissive D-Bus policy drop-in
(`receive_sender`/`receive_interface`/`send_interface`/`send_type=signal` all allowed) — so it is
NOT a dbus policy gap. dbus is 1.16.2; default policy already allows send+receive of signals. The
defect is in grd/GDBus signal emission (or a dbus-daemon quirk with these object-manager child
signals); a fix would require patching gnome-remote-desktop, which is uncertain. The isolated
scenario stays on the working headless path.

### I30 · nftables rules were not persistent across reboot (guacd owner-match lost) · FIXED
The security-critical rules (guacd :4822 owner-match, headless :33000-33999 loopback-only) were only
loaded live by install.sh into /etc/nftables.d/, but this host uses **ufw** and `nftables.service` is
disabled, so nothing loaded /etc/nftables.d on boot -> after a reboot 4822 was world-reachable again
(session-hijack exposure re-opened) and the headless loopback rule was entirely missing (never copied
to /etc/nftables.d in the earlier build-out). FIXED: added `edy-rdp-firewall.service` (oneshot,
RemainAfterExit, Before=edy-rdp-guacd/relay, WantedBy=multi-user.target) that delete-then-loads both
rule files on every boot; install.sh installs+enables it, uninstall removes it. Verified active +
enabled + ordered before guacd, and both tables reload idempotently.

### I29 addendum 2 (2026-08-31) — grd source patch attempted (directed signal), did NOT fix it
Built patched grd 50.2 that emits TakeClientReady DIRECTED to the handover daemon (mirroring how grd
already emits RedirectClient) instead of broadcasting it. Confirmed effective on the bus (dbus-monitor:
`TakeClientReady ... destination=:1.NNNN`, and for the same session that :1.NNNN is EXACTLY the
connection that called StartHandover, i.e. the real --handover daemon). Yet the handover daemon's
GDBus still never logs receiving it (G_DBUS_DEBUG=signal shows NameAcquired but never TakeClientReady)
and never calls TakeClient -> still aborts. So the failure is deeper than broadcast-vs-directed: even a
correctly-addressed directed signal to the live handover-daemon connection is not delivered/dispatched,
while that same connection successfully CALLS methods (StartHandover) on the bus and RECEIVES
NameAcquired + grd's ObjectManager broadcasts. This is a grd/GDBus/dbus-daemon signal-delivery anomaly
specific to the Handover interface that a from-source directed-emit patch does not resolve. The patched
binary was REVERTED (system back to the stock, dpkg-verified daemon). A working fix would need deeper
grd surgery (e.g. replace the signal handshake with a method call the system daemon makes to the
handover daemon, requiring changes on both sides) — uncertain. The isolated scenario stays on the
working headless path. Patch preserved at source/upstream/gnome-remote-desktop/patches/0002-takeclientready-directed.patch.

### I29 addendum 3 (2026-09-01) — ✅ GREETER FIXED with a both-sides method-call patch
The literal 3390 Remote-Login greeter now works end-to-end. The fix follows exactly the "method call on
both sides" direction addendum 2 flagged as the likely path. It ELIMINATES the undeliverable
`TakeClientReady` signal from the handshake and drives the client-FD hand-off with method calls only
(method calls ARE delivered on this bus; only Handover-interface *signals* are not):

* **Handover daemon** (`grd-daemon-handover.c`): after `StartHandover` returns cert/key, it calls
  `TakeClient` **proactively** — before the redirected client reconnects — guarded by a new
  `take_client_requested` flag (also guards the now-dead `on_take_client_ready` signal path).
* **System daemon** (`grd-daemon-system.c`): `on_handle_take_client` no longer requires
  `socket_connection`. If the client has not reconnected it stores the invocation in a new
  `pending_take_client_invocation` field and returns HANDLED; `on_incoming_redirected_connection` then
  completes the pending call with the client FD (via a new `complete_take_client` helper) instead of
  emitting `TakeClientReady`. Either ordering (TakeClient-first or reconnect-first) resolves through
  `socket_connection`. `abort_handover` and `grd_remote_client_free` return an error on any still-pending
  invocation so the handover daemon can never hang.

**Proof (native xfreerdp3 → 127.0.0.1:3390):** GDM greeter renders; mouse click selects a user; the
password field accepts typed input; a correct password lands the user's GNOME desktop. Server journal:
`received StartHandover call` → `Sending server redirection` → `received TakeClient call` (this arrives
**before** `Incoming connection with routing token` — proof the proactive method call ran) → **no**
`Aborting handover` (no 30 s timeout). Two non-grd gotchas surfaced while testing and are recorded so
they are not re-diagnosed as grd bugs:
  1. **Door credential required.** grd Remote Login needs an RDP "door" credential in the system SAM
     (`grdctl --system rdp set-credentials rdplogin`, key on stdin); with an empty credentials.ini the client
     dies at NLA with `ntlm_fetch_ntlm_v2_hash: Could not find user in SAM` / `SEC_E_NO_CREDENTIALS`,
     well before the handover. The real user login still happens at the GDM greeter (see I15/I16).
  2. **FreeRDP3 client defaults to Kerberos.** This host is AD-joined (realm AD.EDT1.LAB), so winpr
     tries Kerberos first; for a local door user it fails to get a TGT then falls back to NTLM, which
     succeeds against the door SAM. (`/auth-pkg-list` did not suppress the Kerberos attempt but the NTLM
     fallback works, so it is harmless noise.)

Patch: `source/upstream/gnome-remote-desktop/patches/0001-handover-method-call.patch` (README updated). Deployed over
`/usr/libexec/gnome-remote-desktop-daemon` (stock backed up to `.orig-edt1`); one binary serves both
`--system` and `--handover`. NOTE: an apt upgrade of gnome-remote-desktop overwrites the daemon —
re-apply after upgrades. **guacd (FreeRDP2) still cannot drive 3390** (no RDSTLS), so the browser plugin
keeps the headless per-user isolated path; the greeter fix serves native RDSTLS clients (xfreerdp3,
mstsc) directly. I13 (greeter session leak) reaping still applies to any 3390 sessions that are created.

### I29 addendum 4 (2026-09-01) — ✅ FULL login→DESKTOP; the SECOND handover + the real I5/gdm-greeter fix
Addendum 3 fixed the *greeter render*. Driving an actual login revealed a SECOND handover — the greeter
session hands the client over to the **user's** session after authentication — and a second, distinct
failure that had to be fixed for login to reach a desktop. The full chain now works end-to-end:
door NLA → greeter → GDM login → **greeter→user-session handover → full user desktop** (verified with a
screenshot of rdptest's Ubuntu 26.04 desktop over native xfreerdp3 → 127.0.0.1:3390).

**Root cause of the second-handover failure — and of the ORIGINAL "signal never delivered" symptom:**
the project's own I5 hardening drop-in `org.gnome.RemoteDesktop.handover.conf` denied `context="default"`
from *receiving* Handover-interface signals, allow-listing only users `gnome-remote-desktop` and `gdm`.
But the remote-login greeter runs as the **systemd DynamicUser `gdm-greeter`**, whose uid is allocated
per greeter session (observed 60595, 60597, 60598, …) and has **no stable passwd entry**, so a
`<policy user="gdm-greeter">` rule can never resolve to a uid and never matches. The system daemon's
`RedirectClient` signal (which carries the routing token to move the client into the user session) was
therefore rejected — `dbus-daemon: Rejected receive message … member="RedirectClient" … destination=(uid
60598, comm=…--handover)` — so the greeter never redirected the client, the user-session grd's TakeClient
timed out, and login dead-ended at a dark screen. This same receive-deny was almost certainly the true
cause of the original "TakeClientReady never delivered" symptom (mis-attributed to a deep GDBus anomaly).

**Fix (policy v2):** removed the receive-deny from `handover.conf`, keeping only the send-side denies as
defense-in-depth. This is safe because: (a) the grd patch (addendum 3) ELIMINATED the only *broadcast*
Handover signal, `TakeClientReady` — the real I5 exposure; and (b) the remaining Handover signal,
`RedirectClient`, is emitted **directed** (`destination=:1.NNNN`), which the bus delivers only to that one
connection — other local users cannot subscribe to it, and the base policy grants eavesdropping only to
root. So I5's practical exposure stays closed while the legitimate dynamic-uid greeter daemon can receive
its directed signal. Confirmed clean: `received StartHandover` → `Sending server redirection` →
`received TakeClient` → `Incoming connection with routing token` with **no** `Rejected receive` and **no**
`Aborting handover`. Updated `source/hardening/org.gnome.RemoteDesktop.handover.conf` (see its header for
the full rationale and the patch-dependency note). See also I5 below — its broadcast vector is now closed
by the grd patch rather than by a receive-deny.

**Net state of the 3390 greeter path:** fully working for native RDSTLS clients (xfreerdp3, mstsc). Two
pieces are required together — the grd method-call patch AND handover.conf policy v2 — plus a configured
door credential (`grdctl --system rdp set-credentials rdplogin`, key on stdin). guacd (FreeRDP2) still cannot do
RDSTLS, so the browser plugin's Isolated scenario keeps the per-user headless path; the greeter is the
native-client route.

### I31 · Greeter gnome-shell/mutter crashes on RDP DISCONNECT (upstream GNOME 50) · Sev M · VERIFIED · UPSTREAM
Now that the 3390 greeter actually works (I29), disconnecting an RDP client from a Remote-Login greeter
session can crash that greeter's gnome-shell — a **race, ~6/24 teardowns (~25%)**, in mutter's
remote-desktop/screencast teardown: segfault in `libmutter-18.so` (offset ~15c7b1, after
`meta_remote_desktop_session_request_transfer`) or GPF in `g_type_check_instance+0x11` (use-after-free);
a second signature is `gnome-shell … segfault … in libxkbcommon.so.0.13.1`. To the RDP client it surfaces
as `ERRINFO_LOGOFF_BY_USER` mid-handover and the greeter resets to an empty/list state. Confirmed on host
edt1: greeter dynamic uids (gdm-greeter, 605xx) leave 14–28 MB apport dumps in /var/crash on each crash;
eddie's console session never crashes — only RDP greeter teardowns. This is an **upstream GNOME 50 mutter
bug**, NOT caused by the grd handover patch (the patch is in grd's daemon, not mutter); the greeter fix
merely made the "connected greeter → disconnect" path reachable. Impact is limited because the crashing
session is a disposable greeter. Mitigations: minimize connect/disconnect churn; keep the edy-rdp-reaper
(I13) reaping idle greeters; file upstream with the /var/crash dumps. Root cause + the related "slow
reboot" (libvirt-guests 120 s + rootful container teardown) were independently RCA'd — see the session
memory `edt1-gui-crash-shutdown-rca`.

### I32 · Isolated teardown + reaper KILLED the seat0 desktop / physical greeter · Sev C · VERIFIED · FIXED (external cleanup)
The Isolated (headless) path repeatedly destabilized the REAL seat0 Ubuntu session (user report 2026-09-01;
diagnosed + fixed in an external Grok session — full RCA in ~/Documents/RDP-guacamole-desktop-stability-2026-09-01.md).
Two independent defects, both introduced by this project:
1. **`edy-rdp-headless-stop` ran `pkill -u <uid> -x gnome-shell`** — matches EVERY gnome-shell for the uid,
   including the seat0 `--mode=ubuntu` compositor → every Isolated teardown killed the physical desktop
   (journal: headless stop at 03:31:41 → "gnome-shell: Shutting down GNOME Shell" on seat0 → gsd-xsettings
   SIGSEGV loop). Worse, `edy-rdp-headless-start`'s `pgrep -x gnome-shell` treated the EXISTING seat0
   compositor as "already up" and HIJACKED it (Isolated and the local desktop share /run/user/<uid>:
   wayland-0 + session bus), so hijack + pkill-on-disconnect = dead physical desktop.
2. **The reaper terminated the PHYSICAL GDM greeter**: `reap_greeters()` reaped any `gdm-greeter*` logind
   session older than 60s — including the seat0/tty1 login screen (Class=greeter WITH a Seat) and the
   greeter uid's manager/manager-early session; stopping `user@<uid>.service` for it blanked the display.
**Fixes (in source AND installed, verified identical):** stop script kills only
`pkill -f '/usr/bin/gnome-shell --wayland --headless'`; start script REFUSES (exit 3) when the uid already
has a non-headless (seat) gnome-shell; reaper skips any session with a Seat and any session whose
Class != greeter (live-proven: terminated 0 with the physical greeter up). Operational state after cleanup:
user 3389 grd (live-share/extend) DISABLED and not listening → the console/virtual scenarios are OFF until
`systemctl --user enable --now gnome-remote-desktop.service` is run deliberately; Isolated REFUSES for a
user with a seat desktop. **Residual design gap:** a true Isolated desktop for a user who is ALSO logged in
locally needs its own XDG_RUNTIME_DIR/bus (separate compositor namespace) — not built; refusal is the
current safe behavior. LESSON: never signal by process NAME for a shared-uid resource; never reap logind
sessions without checking Seat + Class.

### I29 addendum 5 (2026-09-01) — patched daemon REVERTED to stock (user request) — SUPERSEDED by addendum 6 (2026-09-09)
The locally-built grd daemon (method-call handover patch + audit hardening, sha `5c08514e…`) was removed
and the STOCK package binary restored (sha `c117146f…`, dpkg-verified clean); the
`org.gnome.RemoteDesktop.handover.conf` drop-in was removed (bus policy reloaded) and the apt hold on
gnome-remote-desktop released. The `.orig-edt1` backup was deleted after verification — the patch remains
reproducible from `source/upstream/gnome-remote-desktop/patches/0001-handover-method-call.patch` (README has the build/deploy recipe).
Consequence: 3390 Remote Login is back on stock handover code. Note: addendum 4 established that the
ORIGINAL "TakeClientReady never delivered" symptom was almost certainly caused by the old receive-deny
drop-in (now gone), so stock grd with NO drop-in may in fact hand over correctly — UNTESTED; verify with a
single careful native-client connect if the greeter is wanted (mind I31 disconnect-crash churn). The
rdplogin door credential + rotation timer remain in place and are harmless either way.

### I29 addendum 6 (2026-09-09) — method-call patch RE-DEPLOYED on edt1; addendum 5 is superseded
The method-call handover daemon (`upstream/gnome-remote-desktop/patches/0001-handover-method-call.patch`, sha `5c08514e…`) was installed
again on 2026-09-09 (CHANGELOG 1.1.4.20260909, `upstream/gnome-remote-desktop/README.md`): stock backed up to `.orig-edt1` and
the package put on `apt-mark hold`. **Verified live 2026-10-15:** `dpkg -V gnome-remote-desktop` flags only
`/usr/libexec/gnome-remote-desktop-daemon` as modified, `apt-mark showhold` lists the package, and both
running daemons (`--system` on 3390 and the user daemon on 3389) execute that sha. The patch edits only
`src/grd-daemon-system.c` and `src/grd-daemon-handover.c`, so it is exercised on the login-screen path; the
same file also serves 3389 and `--headless`, where it is not used. Addendum 5's "REVERTED to stock" and the
line "The 3390 greeter remains OPEN upstream; the plugin no longer uses it" earlier in I29 are historical.
The patch is hand-built and not shipped (`deploy.sh` does not ship `patches/`), so another host runs the
stock package; the Architecture tab's amber label names edt1 for that reason.

## Security gates hardening (2026-09-01, FreeRDP3-bridge architecture)

### I4 · Console admin gate was cosmetic → CLOSED (server-proven elevation)
The old console gate was a client-side `if (isAdmin)` (bypassable) plus a server check of mere
sudo-GROUP membership. Now the plugin registers into the relay's **SessionTokens** table (`register` op)
and proves *live* administrator mode SERVER-SIDE: the relay writes a one-time challenge to a **root-only
file** (`/run/edy-rdp/reg/<rand>`, 0600 owned by the relay uid); the plugin can read it ONLY over a
`cockpit.file(..., {superuser:"require"})` channel (which only an elevated Cockpit session can open) and
echoes it back (`elevate` op) to flip the token `admin=True`. The console connect requires a token whose
`admin` is proven; a sudo-group user presenting a NON-elevated token is **refused** (token presence
disables the sudo fallback). Fallback to sudo-group is kept ONLY for a tokenless native/legacy client.
Verified: eddie (in sudo) with a non-elevated token → "needs administrative access"; after elevation →
gate passes. Trace logs `session token OK admin=True|False` + `admin gate PASSED/REFUSE` (no token value).

### I2 (extended) · Desktop-session token is uid-bound → anti-hijack, and end-to-end correlation
Every connection may carry a strong random `sessiontoken=` marker (256-bit, `secrets.token_urlsafe`).
`SessionTokens.check` requires the presenting connection's SO_PEERCRED uid == the token's registering uid,
so a leaked/stolen token is useless to any other user (verified: cptest presenting eddie's token →
"invalid or expired session token"). The token is the end-to-end correlation id linking
browser→relay→bridge in the trace so a user's multiple connections are never confused. Tokens are
in-memory + TTL'd (never survive a relay restart).

### I1/I3 (extended) · guacd's loopback VNC leg now authenticated → CLOSED "-nopw" local peek
The FreeRDP3 bridge's x11vnc previously served the loopback VNC port with `-nopw`, so ANY local user could
attach to a live bridge and watch the session. Now the bridge mints a per-connection strong VNC password
(`x11vnc -passwdfile`, 0600, never argv), publishes it in the 0640 `.env`, and the relay injects it into
guacd's VNC `password` param (trace-redacted). Verified: correct password → renders; empty/wrong → 0
frames. Defense-in-depth atop the loopback-only bind.

## Remote-host RDP scenario (2026-09-02)

The "Remote host" scenario lets the browser RDP into another host — the one path where the
target is not loopback. It is designed fail-closed and adversarially reviewed:

### I33 · SSRF via browser-chosen target · Sev C · CLOSED (fail-closed allow-list)
The relay/bridge dials whatever host it is told, so an unconstrained remote scenario would
be a classic SSRF pivot (internal admin UIs, metadata endpoints, port scans) and would send
the user's RDP credential to an attacker-chosen host. **Mitigation (shipped):** remote is
gated by `EDY_RDP_REMOTE_ALLOW` (`[install path]/.env`, normally
`/opt/cockpit-guac-rdp/.env`; formerly `/etc/default/edy-rdp`), an admin-configured allow-list of
IPv4/CIDR[:port]. Empty = deny-all (default; the unit ships an empty `Environment=` fallback
so an upgraded host without the line still fails closed). The check runs in `_grd_target`
**before** `DESKTOP_SLOTS.claim`/`bridge.start_bridge`, so a denied target never dials out
(unit-tested). Enforcement is on a validated **IPv4 literal** — hostnames are rejected, so a
name cannot pass the CIDR check and re-resolve to an internal IP (no DNS rebinding).

### I34 · Bridge `.req` injection / credential handling · Sev H · CLOSED
`remotehost` is written into the 0600 bridge request file as a `KEY=VALUE` line, so a newline
could forge `PASSWORD`/`SECURITY` keys. **Mitigation:** `_parse_remote_target` rejects any
character outside `[0-9.:]` and anything that is not a strict `IPv4:port`, and the marker is
carried through Guacamole `enc()` (length-prefixed) — never string-concatenated. Remote uses
**client-supplied credentials only** (`relay_cred=None`); no relay-managed/headless credential
is ever handed to a foreign host. Markers (`remotehost=`/`rdpcred=`) are stripped server-side
before the connect reaches guacd, and the password is trace-redacted, same as the gate key.

### I35 · MITM / weak security of the remote session · Sev M · MITIGATED
Two protections. **(a) Security negotiation:** the local grd uses an explicit protocol
(`nla`/`rdstls`); a remote host **negotiates with plain RDP-standard security disabled**
(`/sec:rdp:off`), so the client offers only NLA+TLS — Windows selects NLA, other servers
(e.g. xrdp) select TLS, and the credential is never sent under weak RDP encryption. **(b)
Certificate trust:** the remote leg uses **`/cert:tofu`** with a persistent per-boot store
(`/run/edy-rdp/freerdp`): the first connect pins the cert and a later changed cert (MITM) is
refused. First-use trust is the TOFU tradeoff — for higher assurance, pin a CA / known cert.
Only reachable for allow-listed hosts. (Verified end-to-end: a container relay RDP'd into an
xrdp host over the negotiated TLS path and rendered an interactive desktop.)

### Residual notes
- `EDY_RDP_REMOTE_ALLOW=any` (esp. `any:*`) restores broad reach by operator choice — document
  it as an explicit decision, prefer specific CIDRs.
- Remote sessions are **not** reconnectable (not in `RECONNECTABLE_SCENARIOS`); a disconnected
  remote row is reaped normally rather than resurrected against a possibly-changed target.
- IPv4 only in this version (the `:` port separator makes IPv6 parsing ambiguous); IPv6 targets
  are rejected.

### I36 · Newline injection in a client RDP credential forged bridge `.req` keys · Sev H · CLOSED
Found by the adversarial security review of the remote scenario. The client-supplied RDP
username/password (the `rdpcred=` marker) were written **verbatim** into the newline-delimited
bridge `.req` file. Because Guacamole element values are length-prefixed (a newline is a legal
value byte a hand-built client can send), a password like `p\nHOST=8.8.8.8\nPORT=22` forged a
second `HOST=`/`PORT=` line that the launcher's last-value-wins parse used — coercing the bridge
into dialing an arbitrary host (SSRF). Critically this affected the **loopback-only
virtual/console** paths too (they also take a client credential, with no allow-list), so it was
a pre-existing hole the remote work surfaced, not remote-specific. **Fix (three layers):** the
relay rejects `\n`/`\r`/`\x00` in the client username/password right after the `\x1f` split
(covers all scenarios); `bridge.start_bridge` re-rejects control chars in every `.req` field
(defense-in-depth, also covers the relay-managed path); and the launcher refuses a `.req` with
more than its 6 expected lines and takes the **first** value of each key. Regression-tested
(`CredentialInjection`, `BridgeInjectionDefense`) and re-verified: the exact exploit is refused
with no bridge dialed, while clean credentials still connect.

### I37 · No per-uid cap on concurrent bridges → display-slot exhaustion · Sev L · CLOSED
Each bridge consumes one of ~100 Xvfb/VNC display slots; an authenticated user could open many
connections and exhaust the pool. **Fix:** a per-uid concurrent-bridge cap (`MAX_BRIDGES_PER_UID`,
default 6) checked before `bridge.start_bridge` and released on teardown (`BridgeCap` test).

### I38 · Console/virtual mirror fails on a LOCKED screen with an opaque error · Sev L · MITIGATED
grd 50.2 refuses to create a screencast session of a locked desktop (`Session creation
inhibited`); it accepts the TCP connection then drops it, so xfreerdp3 reports only a
`Broken pipe` / `ERRCONNECT_CONNECT_TRANSPORT_FAILED` transport error — which the relay used
to surface verbatim (very confusing). **Mitigation:** on a bridge failure for a local-seat
scenario (console/virtual), the relay checks `loginctl` for an active graphical seat session
with `LockedHint=yes` and, if found, returns "the physical screen is locked — unlock it …"
instead of the raw error. The check FAILS OPEN (never blocks a connection; only relabels a
failure). Fix the underlying condition by unlocking the session (`loginctl unlock-session`)
or disabling auto-lock. BY-DESIGN in grd — the mirror cannot display a locked screen.

**RESOLUTION available (opt-in, 2026-09-09):** the third-party GNOME extension **"Allow Locked Remote
Desktop"** no-ops grd's teardown-on-lock, so the console/virtual mirror STAYS connected through a lock and
the lock screen can be unlocked remotely. Bundled at `extensions/allowlockedremotedesktop@kamens.us/`,
enabled with `extensions/enable-locked-remote-desktop.sh` or `deploy.sh --with-locked-remote-desktop`.
**Off by default** — it also lets a remote unlock open the physical console. Verified on Ubuntu 26.04 /
GNOME 50. Full writeup + the security tradeoff: [docs/LOCKED-REMOTE-DESKTOP.md](LOCKED-REMOTE-DESKTOP.md).

### I39 · Cannot type a password at the mirrored lock screen — grd tears the mirror down on lock · Sev M · BY-DESIGN (upstream)
Reported as "the mirrored GNOME lock screen shows my user + a password box but the typed password never
logs in." Investigation (live relay logs + upstream sources) shows the mirror mode **cannot present an
interactive lock screen at all**, so this is not a plugin bug and not fixable in the plugin. When the
seat0 session locks, gnome-shell enters `unlock-dialog` session mode (`allowScreencast=false`); `js/ui/
main.js _sessionUpdated()` then calls `MetaRemoteAccessController.inhibit_remote_access()`, whose
documented contract is to **terminate any active remote-access session and refuse new ones**. So grd
drops the console/virtual mirror the instant the seat locks, and refuses a fresh connect while locked —
surfacing as the `Broken pipe` / `ERRCONNECT_CONNECT_TRANSPORT_FAILED` that the relay relabels "the
physical screen is locked" (see I38). A viewer holding the last frame may briefly show a frozen pre-lock
image, which *reads* as "the lock screen is shown," but no input is delivered. Stock GNOME behavior
(gnome-shell MR !1210, unchanged 46→50); there is **no supported grd/mutter/gsettings knob** to allow
streaming+input at the shield. **Live evidence (2026-09-08):** conn#17 connected while locked → bridge
FAILED (broken pipe) → relay REFUSED "screen is locked"; the user then hit the panel Unlock button and
conn#18 reconnected to the now-unlocked desktop. Confirmed with the user: they see the "screen is locked"
failure, never a typable shield.

**Recovery paths that DO work:** (a) the panel **Unlock** button — the admin-gated `control.py` `unlock`
op → `edy-rdp-unlock@<uid>` → `loginctl unlock-session` of the caller's OWN locked seat. Verified secure:
the helper unlocks only a session that is owned by the caller's uid AND on a seat AND Active AND
LockedHint=yes AND graphical; a **different user cannot unlock the logged-on user's console** (the unit
is instanced on the caller's SO_PEERCRED uid, and a non-admin is refused before that). (b) Prevent
auto-lock on the shared seat (`org.gnome.desktop.screensaver lock-enabled=false`, `org.gnome.desktop.
session idle-delay=0`). (c) For a *fresh* session (not the physical seat), use greeter/Remote-Login
(native RDSTLS clients only on stock grd — see I29) or the Isolated / Wayland-VNC scenarios. The
third-party "Allow Locked Remote Desktop" extension no-ops `inhibit_remote_access` (streams the shield
and accepts a remote unlock). It is now **adopted as an OPT-IN, off by default** — bundled under
`extensions/` and verified on GNOME 50.1 (see I38's RESOLUTION note and
[docs/LOCKED-REMOTE-DESKTOP.md](LOCKED-REMOTE-DESKTOP.md)). The caveat stands — it also unlocks the
physical console — which is exactly why it is never enabled by default.

### I39a · Bridge keyboard mode — scancode kept; `/kbd:unicode:on` was tried and REVERTED · resolved
The bridge launches xfreerdp3 in its **default SCANCODE mode** (no `/kbd:` option). A build in this cycle
set **`/kbd:unicode:on`** on the theory that sending literal codepoints would carry password characters
more faithfully through the browser-keysym → x11vnc XTEST → Xvfb → xfreerdp3 path. A controlled test on
an Ubuntu 26.04 / GNOME 50 VM (memory `allow-locked-remote-desktop-vm`) **disproved that**: with unicode
mode xfreerdp3 logged `int_MultiByteToWideChar: insufficient buffer supplied, got 1, required 2` for the
injected keys and the **wrong password landed** — the field filled with the right *number* of dots, but
authentication was rejected. Plain scancode transmitted the exact password and unlocked. **Resolution:
reverted to scancode** in `bridge/edy-rdp-bridge-start.sh` (and on the live
`/usr/libexec/edy-rdp/edy-rdp-bridge-start`). Lesson: for this X11-injection topology scancode is the
faithful path — unicode input is meant for a client reading a real keyboard, not synthetic XTEST events.
NOTE the original "typed password does nothing" report was **not** this: it was the *physical* seat's own
gnome-shell unlock dialog (a local issue, not the browser path — see the memory), and the browser-path
keyboard was already working.

### I40 · Door-credential NLA hangs ~2 min when the AD DC is down (FreeRDP3 Kerberos-first) · Sev M · FIXED (krb preflight)
FreeRDP3 attempts **Kerberos before NTLM**. The local-seat scenarios authenticate to grd with a LOCAL grd
"door"/"gate" credential (`rdplogin` on 3390, `rdplocal`/gate key on 3389) whose principal is **not in the
AD KDB**, so Kerberos can only ever fail for them — but when a domain controller is *unreachable*
(e.g. the samba-AD-lab DCs are down after a reboot), xfreerdp3 **hangs ~2 minutes** on the dead KDC before
NLA fails and it would fall back to NTLM. Observed live: `client authentication failure` logged ~2¼ min
after connect; the greeter never reached its handover (looked like the I29 handover failure but was NLA).
The realm's KDCs (`dc1..dc5.ad.edt1.lab`) come from `/etc/krb5.conf.d/`; `172.15.4.10:88` was closed.
**Fix:** `bridge/edy-rdp-krb-preflight.sh` (wired into the bridge for loopback targets) reads the realm +
its KDC list and probes **every KDC's port 88 in parallel with a 500 ms timeout**, then writes a
per-request `KRB5_CONFIG` listing only the KDCs that answered (`dns_lookup_kdc=false`) — or, if none answer,
one with **no KDC** so Kerberos fails instantly and NLA uses NTLM. Total added latency ~0.5–0.7 s. Every
probe result + the decision are logged to `<key>.krblog`. Scoped to loopback so a remote host's own realm
is untouched. This unblocked the greeter (I29) on a host whose AD DCs were down.

## Installer, .env, venv and audio bind (2026-09-27)

Found by a verified audit of edt1 on 2026-09-27 (fixed in 1.4.0.20260927 unless marked OPEN).

### I41 · install.sh aborted SILENTLY after check 3b — no install, deploy or --verify completed since 1.3.0 · Sev C · FIXED
Every `./install.sh`, every `deploy.sh` (which runs the installed `install.sh`) and every `--verify`
since 1.3.0 stopped after `ok 3b.` with exit 1 and **no message at all**. **Root cause:** pre-flight
check 5 rendered each unit and collected leftover placeholders with
`leftover="$(grep -v ... <<<"$out" | grep -o '@[A-Z_]\+@' | sort -u | tr '\n' ' ')"` under
`set -Eeuo pipefail`. A unit that renders CLEAN — the success case — is `grep -o`'s no-match case, so
the pipeline returned 1, the assignment failed, and `set -e` ended the script without a word (`die`
never ran; nothing was there to print). Proven twice: an isolated repro of that one line (rc=1, no
output; `|| true` → rc=0), and the deployed 1.3.0 payload's own `--verify` on edt1 (rc=1, last line
`ok 3b.`). Checks 3 and 3b already carried `|| true`; check 5 did not. With that line fixed the SAME
tree died a **second** time: `do_install` (and `do_verify`) scanned the rendered unit for `@[A-Z_]\+@`
without skipping comment lines, and `edy-rdp-guacd.service.in` carries `@DEFAULT_MONITOR@` inside a
`#` comment about pulse — `FATAL unrendered placeholder in edy-rdp-guacd.service`. (1.3.0's
CHANGELOG claims the comment-skip; it landed in `run_tests.sh` and check 5 only.) **Consequence on
edt1:** the Sep-18 deploy copied `payload-1.3.0`, swapped the `payload` alias, ran `install.sh` —
which died silently — and never linked anything: `/usr/libexec/edy-rdp/*` still resolved into
`payload-1.1.2` while `install.conf` said otherwise (see I43). The job wrapper masked deploy.sh's
non-zero exit, so nobody saw it. **Fix:** ONE helper, `leftover_placeholders()` (directive lines
only — a `@WORD@` in a `#` comment is documentation — and `|| true` on the pipeline, which is
load-bearing and commented as such), used by check 5, unit and sysfile placement in `do_install`,
and `do_verify`. Check 5 also understands the new `ExecStart=/usr/bin/env ${EDY_RDP_PYTHON} <path>`
shape and the `+` prefix, both guarded the same way. `deploy.sh` now ends with an unmistakable
`DEPLOY OK <version>` or `DEPLOY FAILED (<step>)` (EXIT trap), so a wrapper cannot hide it again.
**Regression test:** `tests/installer_tests.sh` → `installer_staged_install_completes` runs
`DESTDIR=<tmp> ./install.sh --with-units` from a temp copy of the tree and requires exit 0, `ok 5.`
through `ok 9.`, every PAGE/LIBEXEC/LIBS link, every rendered unit with no directive-line placeholder,
then `installer_staged_verify_passes` requires `--verify` to end `verify: PASS`. `run_tests.sh`'s
existing gate now demands `ok   9.` in the `--verify` output and names this issue when it is absent.

### I42 · Desktop audio dead after boot: one-shot pulse socket bind at guacd start · Sev M · FIXED (design) · live verification pending
Since the Sep-22 boot of edt1 the Sound toggle produced nothing: `podman logs edy-rdp-guacd` said
`PulseAudio connection failed` and `/run/edy-rdp-pulse.sock` on the host was a **0-byte regular
file**, not a mountpoint — even though the seat socket `/run/user/1000/pulse/native` existed before
guacd started. **Why:** `edy-rdp-guacd.service` did
`ExecStartPre=-/bin/sh -c '... mount --bind <seat socket> /run/edy-rdp-pulse.sock'` once, at service
start. The `-` prefix swallowed the mount error, nothing ever retried, the uid was effectively fixed at
1000, and because the container is rootful `--network host` with `-v /run/edy-rdp-pulse.sock:/run/pulse.sock`
(default **rprivate** propagation) a bind done later on the host could never reach the running
container anyway — only a guacd restart after login "fixed" it, until the next boot. **Fix (D3
design, 1.4.0):** bind a DIRECTORY, not a file. `pulse/edy-rdp-pulse-bind.sh` (installed
`edy-rdp-pulse-bind`, the guacd unit's `ExecStartPre` WITHOUT `-`) makes `/run/edy-rdp-pulse` a
self-bind with `mount --make-rshared`, and — when the seat socket exists — bind-mounts that socket FILE
onto `/run/edy-rdp-pulse/native` (touching the target first; idempotent by inode; a previous login's
stale bind is released). The container mounts `-v /run/edy-rdp-pulse:/run/pulse:ro,rslave` and speaks
to `PULSE_SERVER=unix:/run/pulse/native`. A per-seat path unit, `edy-rdp-pulse-seat@<uid>.path`
(`PathChanged=/run/user/%i/pulse` → `edy-rdp-pulse-rebind@%i.service` →
`edy-rdp-pulse-bind --seat-uid %i`), fires at every login; `deploy.sh --with-units` enables the
instance named by the new `.env` key `EDY_RDP_PULSE_SEAT_UID` (`EDY_RDP_PULSE_SEAT_SOCKET` still
overrides the path) and then starts `edy-rdp-pulse-rebind@<uid>.service` once, for a seat logged in
at deploy time. Because the source directory is a SHARED mount, a bind made into it later
propagates into the RUNNING container: audio for the next session, no restart. Outcomes are one
journal line each (`bound`, `seat socket absent - no audio until a seat login`, a refusal, or the
real mount error); an absent socket exits 0, a refusal or a genuine mount failure now STOPS the unit
(R4: if that proves too strict live, the operator can put the `-` back — but then read the log).
`install.sh --verify` checks that `/run/edy-rdp-pulse` is shared and that `native` is a mountpoint
whenever the seat socket exists. The old `/run/edy-rdp-pulse.sock` file is left alone (tmpfs; gone
at reboot). **Two review findings folded into the design before it shipped:** (1) the first draft
used `PathExists=/run/user/%i/pulse/native`, which systemd re-evaluates the instant the oneshot
exits — while the socket exists that is true again, five starts in ~100 ms hit `StartLimitBurst`
and the **path unit itself fails** (proven on edt1's systemd 259 with `systemd-run
--path-property=PathExists=<existing file> /bin/true`); enabling it while the seat was logged in
would have killed the watch within a second and left the unit looking enabled — hence
`PathChanged=` on the directory (fires once per inotify event, never for a state; it does not fire
for a socket that already exists, which is what the explicit `systemctl start` after enabling and
guacd's `ExecStartPre` cover). (2) The script runs as root on paths the seat user owns and `-S`,
`stat -L` and `mount --bind` all follow symlinks, so a seat user (or, through a read-write
`rshared` mount, a compromised guacd planting a symlink named `native`) could have had root bind
any host socket into the container or create a file at an arbitrary host path. Now the source is
vetted with `lstat` (no symlink on `/run/user/<uid>`, `/run/user/<uid>/pulse` or the socket; a
socket owned by the seat uid, override included), the target must be absent, a mountpoint or the
empty root-owned file the script made, the mount is re-read and undone if it is not the vetted
socket, and the container gets the directory `ro,rslave` (host → container only; no write access —
`connect()` on a unix socket needs none). `--check` applies the same vetting without root and
`tests/installer_tests.sh` proves each refusal. **Upgrading:** a 1.3.x `.env` with
`PULSE_SERVER=unix:/run/pulse.sock` is refused by validation as stale — change it to
`unix:/run/pulse/native` ([AUDIO.md](AUDIO.md)) BEFORE deploying: `deploy.sh`'s pre-flight validates
the live `.env`'s present keys and stops with `DEPLOY FAILED (pre-flight)` while the host is
untouched, instead of after the alias swap (I43). **Live verification is pending** — the propagation
claim is a design argument until the operator re-tests on edt1: log in → `mountpoint
/run/edy-rdp-pulse/native` → `podman exec edy-rdp-guacd ls -l /run/pulse/native` shows the socket →
the Sound toggle streams, all without `systemctl restart edy-rdp-guacd.service`.

### I43 · edt1 half-deployed: payload alias 1.3.0, libexec links 1.1.2, hand-copied files under /usr/share/cockpit/guac-rdp · Sev H · OPEN (reclaim procedure)
**State found 2026-09-27:** `/opt/cockpit-guac-rdp/payload` → `payload-1.3.0`, but every
`/usr/libexec/edy-rdp/*` link still resolves into `payload-1.1.2` (the Sep-18 deploy died in
`install.sh` before linking — I41). Under `/usr/share/cockpit/guac-rdp/` the page is a REGULAR
`index.html` plus ~45 `*.bak` files, all hand-copied during the repairs that followed the silent
failures. That directory is therefore not `owned_by_us` (the installer's test that every entry is a
link it would have made), so `install.sh` **correctly refuses** to take it over rather than delete
somebody's files — and `--verify` used to misreport the regular `index.html` as "resolves into a
checkout" (fixed: it now says `NOT a symlink (hand-copied?)`). Nothing here is deleted by any script:
the removal primitives never `rm -r` under `/usr/share/cockpit`, `/usr/libexec` or `/etc`, by contract.
**Reclaim procedure (operator, via the root job runner):** (1) **quarantine, never delete** —
`mv /usr/share/cockpit/guac-rdp /var/backups/guac-rdp.quarantine-$(date +%F)` (one `mv` of the whole
directory; no `rm -r`); (2) fix the one stale value edt1's live `.env` carries —
`PULSE_SERVER=unix:/run/pulse.sock` → `unix:/run/pulse/native` in `/opt/cockpit-guac-rdp/.env` — because
`deploy.sh`'s pre-flight now validates the present keys of the live `.env` and refuses with
`DEPLOY FAILED (pre-flight)` BEFORE copying or swapping anything (the alternative was dying from the
installed `install.sh` after the alias swap: this very state, again); then, from a checkout on the fixed
version, `sudo ./deploy.sh --with-units` (copies `payload-1.4.0.20260927`, swaps the alias,
places/reconciles `.env`, links everything, enables the units including `edy-rdp-pulse-seat@1000.path`
and runs the rebind once); (3) `sudo ./deploy.sh --verify` must end
`DEPLOY VERIFY OK` — and `install.sh --verify` inside it must show every libexec link resolving into
the new payload and `index.html` as a symlink; (4) hard-reload Cockpit, confirm the page serves, then
delete the quarantine directory by hand. Leftover `payload-1.1.2`/`payload-1.3.0` are pruned by
deploy's keeper policy. Until this runs, edt1 serves a mixture of versions.

### I44 · Stale ~/.config/pipewire/pipewire-pulse.conf.d/20-edy-tcp.conf: anonymous loopback TCP listener on 4713 · Sev L · OPEN (remove)
The 1.2.x audio attempt made pipewire-pulse listen on TCP (`module-native-protocol-tcp` on
`127.0.0.1:4713`) via a per-user drop-in `~/.config/pipewire/pipewire-pulse.conf.d/20-edy-tcp.conf`
in the seat user's home. The socket bind design (I42, [AUDIO.md](AUDIO.md)) superseded it and nothing
reads the TCP port, but the drop-in was never removed: it exposes the seat user's audio server —
record from any source monitor, play into any sink — to **every local uid** on loopback, with no
authentication, for no benefit. Not something a system-scope installer should edit in a user's
`$HOME`, so it stays a manual step: as the seat user, delete the file and
`systemctl --user restart pipewire-pulse`; confirm with `ss -tln | grep 4713` (nothing) and
`pactl info` still working over the unix socket. Recorded here so the next audio audit does not
rediscover it.

### I45 · Typing "<" sent ">" to the guest (Xvfb ISO-compat keycode collides with a held Shift) · Sev M · FIXED (1.4.2.20260928)
Reproduced live against a throwaway Xvfb with `x11vnc -debug_keyboard`: the bridge runs
`x11vnc -nomodtweak` (see I39a), so x11vnc never adds or removes an X11 modifier itself — it resolves a
keysym to an Xvfb keycode the way Xlib's `XKeysymToKeycode` does (lowest shift-level column, tie-broken
by lowest keycode) and presses that keycode as-is, trusting whatever modifier is already down. The Xvfb
"us" keymap defines an ISO-only compat key (keycode 94, no physical existence on a real US keyboard) as
`[less, greater, bar, brokenbar]`; `less`'s lowest-column location is that key's UNSHIFTED level. A US
client always holds real Shift to type "<", and Shift + that same keycode's level 1 is "greater" — so
"<" silently arrives at the guest as ">". (`greater` and `bar` were already resolving to their correct,
unambiguous keycode by the same Xlib rule — only `less`, `parenleft` and `parenright` are genuinely
mis-resolved keysyms.)

**A first fix attempt (Shift-only, five hardcoded keys) was caught before merge by an independent
adversarial review agent, plus a live re-check that exposed a follow-on bug in its own bookkeeping —
recorded here because the reasoning generalizes and the mistake is worth not repeating:**
- The existing parenleft/parenright fix, and the first pass at this one, assumed Shift is always held
  when the browser reports these keysyms — true on a US keyboard, not in general. French AZERTY types
  "(" UNSHIFTED; German types "|" via AltGr, not Shift; and — the finding that actually broke the first
  attempt — **French AZERTY holds Shift for every digit, and German holds Shift for "."**. A fix that
  only ever ADDS Shift never handles a client that holds Shift for a key the Xvfb keymap needs
  UNSHIFTED — the exact same bug, mirrored, and it hits far more characters than the five originally
  suspected.
- The first attempt's per-keysym "did I add a synthetic Shift" flag was also unsound against a REAL
  Shift press/release overlapping a managed key's hold: press "<" with no real Shift held (synthetic
  Shift added) → user starts holding real Shift for an upcoming ">" → release "<" → the flag says
  "release the Shift I added", killing the user's now-genuine Shift press.

**Fix (`guac-rdp.js`, `KEYCODE_FIX` + `SHIFT_LEVEL` + `sendGuestKeyEvent`), computed once from a live
Xvfb "us" keymap dump, not guessed:**
- `KEYCODE_FIX` — `parenleft`/`parenright`/`less` are genuinely ambiguous keysyms (Xlib's rule picks a
  keycode xfreerdp3 can't scancode, or one colliding with a held Shift) and get substituted to their one
  other, unambiguous, always-scancode-able location: digit 9/0, comma. A substitution always relies on
  the substitute's *shifted* level by construction (Shift+9 is parenleft, not 9's own unshifted
  meaning) — `needsShift` for a substituted key is hardcoded `true`, never looked up from the
  substitute's own table entry (that was the bug caught in code review of the second draft, before any
  of this reached a test run).
- `SHIFT_LEVEL` — every digit and ASCII punctuation keysym (not letters: unshifted-lower/shifted-upper
  is universal across every layout, so they need no correction) gets its Shift state forced to match
  what the Xvfb "us" keymap needs for THAT keysym, regardless of what modifier the client's layout used
  to produce it — added when missing, or **suppressed** when the client's real Shift doesn't belong
  there. Only digits/punctuation are managed; Tab/arrows/F-keys/letters/modifiers all pass through
  untouched, so Ctrl+Shift/Alt+Shift combos — the reason `-nomodtweak` was chosen over x11vnc's own
  `-modtweak` in the first place (I39a) — are unaffected.
- The add/remove is undone on keyup checked against the **current** real Shift state, not the state
  recorded at keydown, so an overlapping real Shift press/release is never fought. State is reset in
  `teardown()` so a mid-press disconnect can't leak into the next session on the same page.

**Verification:** live end-to-end against a real throwaway Xvfb + `x11vnc -nomodtweak -debug_keyboard`
for both directions — Shift added for a no-Shift client input (parenleft/parenright/less/greater/bar),
and Shift suppressed-then-restored for a Shift-holding client input landing on an unshifted target
(digit "1"): confirmed the actual `XTestFakeKeyEvent` ordering at the X11 level (Shift released before
the digit keycode is pressed, restored after), not just the JS call sequence.
**Tests:** `tests/js/keyboard_remap.test.js` (new) loads the actual shipped block (via the
`TESTHOOK:KEYREMAP` sentinels) into a sandbox and covers both Shift directions, the overlapping-real-
Shift desync scenario, key-repeat, mid-press client loss and its `teardown()` reset, and the
pre-existing Meta/Mac-Option remaps; wired into `run_tests.sh`.

### I46 · Numpad decimal key (`KP_Decimal`) resolves to a Brazilian/JIS numpad-comma keycode, not the real numpad `.` · Sev L · OPEN (deferred)
Found while sweeping the Xvfb "us" keymap for every ambiguous keysym during I45. `KP_Decimal` is bound
to BOTH `<KPDL>` (keycode 91, the real numpad `.`/Del key, at shift-level column 1) and `<I129>`
(keycode 129, alias `<KPPT>`, evdev `KEY_KPCOMMA` — a real Brazilian/JIS numpad-comma key — at column
0 AND column 1). Xlib's `XKeysymToKeycode` rule (lowest column, tie-broken by lowest keycode) resolves
`KP_Decimal` to keycode 129, not 91. Unlike I45, this is **not a Shift problem** — numpad keys level-
select on NumLock (a separate XKB modifier axis this file already syncs elsewhere, see the
NumLock/CapsLock/ScrollLock mirroring near `remoteLocks`), so the I45 fix's machinery doesn't apply
here, and fixing it needs its own investigation into how NumLock state interacts with x11vnc's keycode
choice for this specific ambiguity. **Deferred rather than rushed into the I45 fix** — recorded here so
it isn't lost. Reproduce with `x11vnc -debug_keyboard`: send keysym `0xFFAE` (`KP_Decimal`) and confirm
which keycode gets XTestFakeKeyEvent'd.

### I47 · A pop-out could only ever show the one scenario it opened with, with no way to recover · Sev M · FIXED (1.5.0.20260929)
(Also folds in two related UX asks delivered in the same pass: the same "Session…" modal now declutters
the main Connect panel's bar too, and its tabs reflect in the URL.)
Reported: after a reboot with nobody logged into the physical seat, Pop-out (hardcoded to the `console`
mirror, which needs an active per-user desktop session on :3389) can't connect until someone signs in via
the GDM greeter through the main tab — expected, since nothing is listening on the per-user :3389 grd
service before a login. Once logged in, Pop-out connects fine. But if the connection carrying that
greeter sign-in is later disconnected from the main tab, the Pop-out's console mirror drops too, and
Pop-out had no way to reconnect or switch scenario short of closing the window (it auto-connects exactly
once, to whatever `enterSeatMode()`/`enterMonitorMode()` hardcoded, and exposed only a small fixed subset
of controls — a monitor picker and Sound).

The exact reason the console mirror drops when the greeter connection disconnects was not nailed down
live in this pass — worth confirming against this project's own documented grd/lock-screen interaction:
a disconnected RDSTLS/greeter-handover connection plausibly locks the physical seat, and a locked seat is
already known here to make grd kill any active screencast (I39a: "the active grd screencast" is
terminated and new ones refused while locked). But the practical gap is the same regardless of the exact
mechanism: **a pop-out is a genuinely separate page load** (`window.open` to the same URL with a
different hash — not a shared JS context with the opener), so it was never actually tied to the opener
tab in the code, only by having no UI to exploit that independence.

**Fix (`guac-rdp.js`, `buildSessionCard()` + `addSessionButton()`):** both pop-out types (`#seat` /
`#monitor`) AND the main Connect panel (`enterConnectMode()`) now get a "Session…" button opening a modal
— a native `<dialog>`, since this project has no modal component of its own and `<dialog>`/`showModal()`
is the universal one (free backdrop dimming, Escape-to-close, focus handling) — with the full connect
controls: Session target (+ host/port for Remote/VNC), Sign-in + credentials, Resolution, Scale,
Clipboard, Sound, and Connect/Disconnect — by reparenting the EXISTING elements (same ids, same event
listeners; nothing duplicated or rewired). A pop-out can now try `console`, fail pre-login, switch to
`greeter` to reach the GDM screen, and switch back to `console` after login — entirely on its own, no
opener tab required. (First shipped as a dropdown anchored to the button; changed to a modal per a
follow-up request — a `<dialog>` is simpler than the hand-rolled backdrop-div + outside-click-listener
the dropdown needed, and was caught losing a `bar.appendChild(b)` during that rewrite by the same jsdom
smoke test before it ever reached a browser.) The main Connect panel's tabs also now reflect in the URL
as `tab=<name>` (same `replaceState` pattern as `URL_CONTROLS`), restored on load.

**Live user testing then caught a real gap in the tab/URL sync that jsdom alone could not:** the URL
appeared to update by every internal check, but the browser's VISIBLE address bar stayed on
`tab=connect` regardless of which tab was clicked. Root cause: `history.replaceState()` changes this
document's own `location.hash` but does NOT fire a `hashchange` event — only a real hash-navigation
does. Decompiling the installed `/usr/share/cockpit/base1/cockpit.js` confirmed Cockpit's shell-sync
(mirroring the embedded page's location into the actual browser address bar, over the iframe<->parent
`cockpit1` transport) runs entirely off a `window.addEventListener("hashchange", ...)` listener — with
no event, the shell never learns anything changed. New shared `writeHash()` keeps `replaceState` (still
no history-spam per click) and additionally dispatches a `hashchange` event by hand; both `selectTab()`
and the pre-existing `saveControls()` (Session/Resolution/Scale/Clipboard/Sound persistence) now go
through it — `saveControls()` had the exact same silent gap since before this release, just never
reported, since apparently nobody had watched the actual address bar while changing those controls.

Verified via a DOM-level smoke test (jsdom, ad hoc, not part of the repo's Playwright suite; jsdom has no
`HTMLDialogElement.showModal`/`close` at all, stubbed to toggle the `open` attribute) that the dialog is
built correctly, opens/closes via the button/close-button/backdrop-click idiom, the pre-existing
`refreshUi()` show/hide logic still works on the reparented fields, and the tab/URL sync round-trips AND
fires `hashchange` (simulating the listener Cockpit's shell registers) — for all three modes; not
live-tested against a real Cockpit/relay session in this pass.

### I48 · Console (mirror) connect with nobody signed in on the seat dead-ended instead of offering the greeter · Sev M · FIXED (1.6.0.20260929)
Reported as the first hop of the I47 scenario: on a freshly booted host with no local login, connecting
to the Console mirror (from the main panel, the Pop-out's auto-connect, or the pop-out's monitor-picker
reconnect) failed opaquely — a bridge transport error, or nothing listening on the per-user :3389 grd at
all. That is inherent: `mirror-primary` streams the seat's per-user desktop, and pre-login there is no
desktop; the GDM greeter (a session of its own) is the only thing that can render before someone signs
in. 1.5.0 made recovery *possible* by hand (open Session…, pick Login screen, sign in, switch back) but
the user still had to diagnose the dead end themselves first.

This is a **different case from the locked seat** (I38/I39, `LOCKED_SEAT_RE`): there a session exists
and is worth resuming, which is exactly why that path deliberately does NOT auto-redirect to the greeter
(a greeter login starts a NEW session and cannot attach to the locked one — it resets the login rather
than resuming it). With zero local logins there is no session to preserve, so switching loses nothing.
That handling is untouched.

**Fix (`guac-rdp.js`, `resolveConsoleFallback()` + `showToast()`; `#toast` in `guac-rdp.css`):**
`connect()` now resolves the effective scenario BEFORE dialling out. For `console` only, it asks the
relay's existing read-only `deskui-status` control op (the same one the Desktop UI tab renders; any
authenticated caller, not admin-gated) for `active_graphical_sessions` — computed server-side as
"active, graphical, seated, non-greeter sessions right now", so `0` means nobody is locally logged in.
On an explicit `0` it flips the Session selector to `greeter`, runs `refreshUi()` so the dropdown and
hint reflect it, shows a transient toast ("No one is signed in on the physical console — opening the
sign-in screen instead.") and connects to the greeter — a seamless fail-over, not a message-and-stop.
Anything else (a count > 0, a control error, a channel that will not open, a missing field, or no answer
within 4s) proceeds with `console` exactly as before: the probe **fails open**, like the relay's own
`physical_session_locked()`, and can never block a normal console connect. Scoped strictly to `console`
(`virtual` etc. never probe); every caller funnels through `connect()` so all three entry points get it
without special-casing; no re-entry (the resolved key goes to the split-out `connectAs()`, which never
calls `connect()`). No relay code changed. The toast is the project's first transient notification
(there was only the persistent `#status` line): one lazily created `#toast` div, `role="status"`/
`aria-live="polite"`, `pointer-events:none`, bottom-centre, same `--panel`/`--ink`/`--line` surface as
the Session… card, fade in/out, self-dismissed after 5s. Known and accepted: like `#status` it sits
outside the Session… `<dialog>`, so while that modal is open (browser top layer) it renders dimmed
behind the `::backdrop` — consistent with `#status` today, not worth a second modal.

Verified via a DOM-level smoke test (jsdom, ad hoc, scratch project, not a repo dependency — same
approach as I47) driving the real `index.html` + `guac-rdp.js` through `connect()` with `cockpit` and
`Guacamole` stubbed, asserting on the `scenario=` marker in the wire-level `connect` instruction: 0
sessions → `greeter` + toast; 1 session → `console`, no toast; control reject / synchronous throw /
no answer (timeout) → `console`; `virtual`/`greeter` never probe; the `#seat` pop-out auto-connect
takes the same path; toast auto-hides and a second toast resets its clock. Not live-tested against a
real Cockpit/relay session in this pass — confirm on edt1 against a freshly booted seat.

**Follow-up (1.6.1.20260929), found by a multi-agent adversarial review before this ever reached
edt1:** the "known and accepted, dimmed behind the `::backdrop`" call above understated the actual
problem. A native `<dialog>` opened with `showModal()` makes everything OUTSIDE it *inert* per the
HTML spec — removed from the accessibility tree, not merely dimmed — and since Connect lives inside
the Session… card, the ordinary path (open Session…, pick Console, click Connect) left the toast
silently unannounced to assistive tech for the exact message this feature exists to convey.
Two further, independent bugs in the same function: the 5s auto-hide only removed the `.show` CSS
class, so `opacity:0` alone left the stale text permanently discoverable in the accessibility tree
(only `display`/`visibility`/`hidden`/`aria-hidden` actually remove a node from it); and the very
first toast of a page load skipped its fade-in entirely, because the element's initial (hidden) style
was never committed to a frame before the `.show` class was applied in the same synchronous call, so
the browser collapsed both changes into one. Fixed: `showToast()` now reparents `#toast` into
whichever `<dialog>` is currently open (or back to `<body>` once none is — `position:fixed` keeps it
viewport-anchored regardless of DOM parent), so it renders above the `::backdrop` and stays reachable
by assistive tech instead of inert; toggles `aria-hidden` on hide/show so the node actually leaves and
rejoins the accessibility tree; and forces a style flush (`el.offsetWidth`) right after the element's
first creation so the very first toast fades in like every later one. All three were confirmed with a
concrete reproduction (one against a real headless Chromium accessibility-tree dump) before being
accepted as real, and eight other candidate findings from the same review — including a claimed
relay-side admin-gate gap on the `greeter` scenario — were independently checked and refuted; see the
review's own reasoning in the corresponding commit for why. Re-verified with an extended jsdom check:
reparents into an open dialog and back on close, `aria-hidden` clears on show and is set on hide, and
the forced-reflow line runs without throwing.

### I49 · New capability: self-update (check GitHub for a newer Release, one-click apply with automatic rollback) · Sev N/A · SHIPPED (1.7.0.20260929, backend half)

Not a bug fix — a new capability, recorded here in the same spirit as I47. A deployed host has no
git repository at all (`deploy.sh`'s own payload packaging excludes `.git/`), so "check for updates"
goes through the GitHub API (`GET .../repos/x86Since8088/linux-cockpit-remote-desktop-guac/releases/latest`)
and "apply" means fetching that tag's tarball (one top-level directory containing the full repo tree,
`deploy.sh` included) and re-running **that** `deploy.sh --install-to <root>` — no `--with-units` —
against the existing install root, reusing its payload-swap/`.env`-reconcile logic rather than
reimplementing it. Four new control-socket ops (`update-status`, `update-check`, `update-apply`,
`update-rollback`; see `docs/SELFUPDATE.md` for the full contract) are wired into
`relay/control.py`'s `handle_control()` through a new injected `selfupdate=` object
(`relay/selfupdate.py`'s `SelfUpdate`, mirroring `DesktopUI`'s shape), behind two NEW,
deliberately **parameterless** privileged units (`edy-rdp-selfupdate-apply.service`,
`edy-rdp-selfupdate-rollback.service` — no `%i`, no instance argument at all: one step past the
existing `%i`-templated deskui/unlock pattern, since it means zero caller-influenced data crosses the
`systemctl start` privilege boundary). The apply unit re-fetches and re-validates the "latest version"
question itself from a fresh GitHub call — it never trusts the unprivileged relay's cache, an argument,
or an environment variable — and on a failed post-restart health check (a `systemctl is-active` check
plus a real `{"op":"ping"}` round-trip on the control socket, retried for ~20s) it automatically swaps
back to the one non-current `payload-<version>` directory and restarts the relay again. Only
`edy-rdp-relay.service` is ever restarted by this path; `edy-rdp-guacd.service` is deliberately never
touched (a live RDP screencast is never dropped by an automated flow in this project — see any commit
history mentioning "restart guacd"), which also means a version bump needing a new `guacd` image is
out of scope for the automatic path (documented, not solved, in `docs/SELFUPDATE.md`).

**Trust model, stated plainly (not overstated):** this verifies TLS to `api.github.com` and
`codeload.github.com` and nothing more. There is **no code-signing or GPG verification** of the
fetched release tarball in this pass — a compromised repository owner account is a compromised fleet.
See `docs/SELFUPDATE.md`'s "Trust model" section for the full statement; a signature-verification pass
is a plausible future follow-up, deliberately not attempted here.

**This repository has no GitHub Releases or tags yet** as of this writing (`gh release list` and
`git tag --list` both empty, verified this session) — so `update-status` will correctly report
`update_available: false` / `latest_version: null` on every host until the maintainer cuts the first
tagged Release. That is the expected result of the check, not a bug in it.

**Verification (backend half):** `relay/test_selfupdate.py` (new) covers version parse/compare across
equal/older/newer/malformed input (malformed never reports an update available — fails closed), the
cache read/write round trip and its TTL staleness decision, the rollback-candidate selection logic
(none/exactly-one/ambiguous-refuse), and `relay/control.py`'s exit-code-to-response mapping for all
four ops including every refusal path (not admin, bad confirm, nothing to apply, rate-limited).
`run_tests.sh` green (`test_selfupdate` added to the existing unit-test line), plus the existing
install-completeness gate (`install.sh --verify`'s pre-flight), which now also asserts the two new
units render clean with no leftover placeholder and every `LIBEXECDIR` reference they carry resolves
to something the manifest actually installs. Not live-tested against a real tagged Release on edt1 in
this pass (none exists yet, per the note above) — the mechanics were exercised via mocked
`urllib`/`subprocess`/socket calls only, never a real network call, per this project's existing test
philosophy.

**Follow-up (same 1.7.0.20260929, frontend half): the "Update" tab.** A new tab (`guac-rdp.js`'s
`TAB_NAMES`/`selectTab()`, `index.html`'s `#panel-update`) reads and drives the four control ops
above: `update-status` on tab-open (plus once at page load, for the badge — no new polling timer in
the browser), `update-check`/`update-apply`/`update-rollback` on their own buttons. "Update now" is
admin-gated and stays disabled until `update_available` is true, then needs the operator to type this
host's name to confirm — built as a direct sibling of the Desktop UI tab's Stop/Disable confirmation
UX (same `-confirm-wrap` pattern, same "type the host name to confirm" copy). "Roll back" is
admin-gated with no typed confirmation, per the contract's own low-friction-recovery /
disruptive-needs-confirmation asymmetry. A wrinkle worth recording: `update-status`/`update-check`
never carry this host's name (unlike `deskui-status`) — only `update-apply`'s `need_confirm` refusal
does — so the tab borrows `deskui-status`'s `hostname` field (read-only, not admin-gated) as the
confirmation label rather than adding a new field to the wire contract; both controllers derive it
identically (`socket.gethostname()`, same relay process) and the relay re-checks its own value
regardless. An available update (and any recorded `last_apply` outcome) is ongoing host STATE, not a
one-off event, so it is surfaced two ways that both deliberately avoid `showToast()` (I48's
auto-dismissing transient notice): a small persistent badge dot on the tab itself
(`#update-badge`/`.badge-dot`), and `last_apply`'s outcome text (e.g. "...failed its health check and
was automatically rolled back to...") as its own non-auto-dismissing status line. Verified with a
scratch jsdom smoke test (same ad hoc, throwaway approach as this entry's own — loads the real
`index.html`/`guac-rdp.js` with `cockpit`'s channel/permission plumbing stubbed): version/release-link
rendering, the bootstrap "no releases published yet" wording shown verbatim (this repository's actual
current state), the badge tracking `update_available`, "Update now" refusing to fire until both
`update_available` and a matching typed hostname hold, "Roll back" firing with no `confirm` field, a
non-admin never seeing either button enable, and `last_apply` rendering/hiding correctly. `run_tests.sh`
re-run green (untouched Python/relay half included).

**Follow-up (1.7.1.20260929): five real defects found by adversarial review, before any of this ever
reached edt1 or was pushed.** A multi-agent review (four dimensions in parallel, each candidate
finding independently re-checked by a skeptic on a different model) confirmed 5 of 10 candidate
findings and refuted the other 5, including a "critical"-labelled claim that the pre-3.12 tar-extraction
fallback could be bypassed via a symlinked intermediate directory — real as a code-level flaw, but NOT
reachable via a genuine GitHub-generated tarball (a git tree cannot hold both a symlink entry and a file
entry nested under the same name), so hardened anyway as defence in depth rather than treated as the
claimed privilege escalation. The five confirmed and fixed: (1) **high** — apply and rollback had no
mutual exclusion at all and could race on the same `payload` symlink and relay restart if an admin
clicked "Roll back" while "Update now" still looked stuck; reproduced (two processes racing the real
swap lost the symlink update on ~half of 20,000 stress-test iterations); fixed with a non-blocking
`flock()` (`relay/selfupdate.exclusive_run()`) held for the entire privileged run, plus a new exit code
6 ("already in progress") and a per-process-unique temp symlink name as defence in depth. (2) **medium**
— the worst-case exit path could log a successful payload swap as having "also failed" whenever only
the post-rollback health check was the actual problem, and silently dropped the rollback's own restart
error; now reports which of three distinct failure modes actually happened. (3) **low** — rollback's
refusal message collapsed "no earlier version" and "more than one exists (ambiguous)" into identical,
sometimes-false text; now distinct and accurate. (4) **medium** — the "no releases published yet" state
(this repo's actual, expected, day-one state) rendered as a bold red error, indistinguishable from a
real GitHub outage, because both shared one untyped `check_error` field; fixed with a typed `no_releases`
boolean. (5) **low, but the fix it enabled was not** — `_safe_extract()`/`fetch_and_extract_release()`
had zero test coverage; writing it immediately surfaced a real, previously-unnoticed bug: on this
project's own Python (3.14), a path-traversal tarball raised a raw `tarfile.OutsideDestinationError`
that `_safe_extract()` did not catch, so it would have crashed the privileged script with an uncaught
traceback instead of the intended, accurate "nothing was touched" refusal — fixed by catching
`tarfile.TarError` and wrapping it as `SelfUpdateError`. `run_tests.sh` green throughout (82 tests now
in `relay/test_selfupdate.py` alone).

### I50 · New capability: shadow-group gate for mirroring a DIFFERENT signed-in user's console session · Sev N/A · SHIPPED (1.8.0.20260929)

Not a bug fix — a new capability, recorded here in the same spirit as I47/I49. The console
scenario's existing gate (I4, above) answers one question: is the caller a Cockpit
administrator? That is the right question for "may this person use the mirror at all," but
it is silent on a genuinely separate one — if a *different* user is currently signed in at
the physical seat, may this admin secretly watch **that specific person's** active desktop?
An organization can reasonably want every admin able to mirror an *empty* seat or *their
own* session, while restricting who may mirror a **co-worker's** live screen to a smaller,
deliberately-provisioned set — a privacy boundary the old gate had no way to express, since
it only ever asked "admin or not."

**Mechanics.** `Connection._peek_scenario_from_connect()` now runs a second, additive check
for `scenario == "console"`, immediately after the existing admin gate and using the exact
same `is_admin(uid, group)` primitive (I4) against a *different* configured group
(`EDY_RDP_SHADOW_GROUP`, default `rdp-shadow`) — reused as-is, not reimplemented, since
`is_admin()` was already a generic "is this uid a member of this named group" check despite
its name/docstring. A new `seated_uids()` (`relay/edy_rdp_relay.py`) answers "who, if
anyone, is physically at the seat right now" via `loginctl list-sessions` + `show-session
-p User` (the same uid space Cockpit sessions run under, since `self.uid` already comes
from SO_PEERCRED); a new pure `shadow_gate_required(seated, requester_uid)` decides the
gate applies iff a uid *other than the requester* is seated. Nobody seated, or the
requester seated alone, needs nothing beyond the existing admin gate — unchanged in every
respect, same wording, same code path. The gate is evaluated fresh on every console connect
attempt (never cached), since who is seated can change between connects.

**Fail-closed by design — the opposite of `physical_session_locked()`'s role.**
`seated_uids()` returns `None`, not an empty set, when it cannot determine who (if anyone)
is seated at all (`loginctl list-sessions` itself failed or errored); `shadow_gate_required()`
treats `None` as "cannot rule out someone else," so an admin with no shadow-group membership
is refused rather than let through on a lookup failure. This is deliberately the mirror image
of `physical_session_locked()` (above): that function feeds a *cosmetic* message-relabeling
role and must fail OPEN (an undetermined lock state must never block a connection), while
`seated_uids()` feeds an actual authorization decision and must fail CLOSED, the same posture
`is_admin()` already takes on an unresolvable uid or a missing group. A future reader should
not "fix" `seated_uids()` to match `physical_session_locked()`'s fail-open behavior — they
answer different kinds of questions on purpose. **A per-session `show-session` lookup
failure is ALSO a categorical failure here (returns `None`), not a skip-and-continue** — see
the follow-up below for why the first version of this function got that distinction wrong.

**Deliberately un-hardened at install time, and that is the correct default.** Unlike
`EDY_RDP_ADMIN_GROUP` (which must exist on the host — `sudo` does, on essentially every real
Linux install), `lib/edy-rdp-env.sh` validates `EDY_RDP_SHADOW_GROUP` only for shape (empty,
or a syntactically valid unix group name), never for existence. `rdp-shadow` is a brand-new,
project-specific name that will not exist on any host until an operator creates it, and
`install.sh`'s preflight validates the environment *before* copying anything — hard-refusing
every install and every routine redeploy (this project's own edt1 included) until someone
pre-creates a custom group would be a deploy-breaking foot-gun for no safety gain, since
`is_admin()` already turns a nonexistent group into "nobody is a member" (fails closed) with
no crash risk either way. `EDY_RDP_SHADOW_GROUP` is therefore deliberately **not** in
`install.sh`'s `REQUIRED_ENV`, mirroring `EDY_RDP_REMOTE_ALLOW`'s precedent: `.envdefault`
ships it non-empty (`rdp-shadow`) so it is live on every fresh install, but an operator may
explicitly blank it in their own `.env` as a supported way to turn this extra gate off
entirely and revert to admin-only console gating. **Operational note: the group is not
created or populated by any tooling in this project** — an operator runs `groupadd
rdp-shadow` and `usermod -aG rdp-shadow <user>` themselves (or points the variable at an
existing group) before anyone can shadow a different user's console session; until then the
gate's fail-closed default means nobody can.

**Verification.** `relay/test_edy_rdp_relay.py`: `SeatedSessionPredicate` (pure, literal
`loginctl` property dicts, no subprocess — same style as `LockedScreenHint`) covers the
seated/graphical/non-greeter classification; `ShadowGateDecision` (pure) covers
`shadow_gate_required()` for nobody-seated, requester-seated-alone, a-different-uid-seated,
and the `None` fail-closed case; `ConsoleShadowGate` (integration, `Guard`-style, driving the
real `_peek_scenario_from_connect` with `seated_uids()` monkey-patched the same way
`R.bridge.start_bridge` already is) covers nobody seated (admin gate alone suffices), the
same user seated as the requester (no shadow membership needed), a different user seated
with the requester out of the shadow group (refused), a different user seated with the
requester in it (allowed), the `seated_uids() is None` fail-closed path both with and
without shadow-group membership, and `EDY_RDP_SHADOW_GROUP=` empty disabling the gate
entirely. `run_tests.sh` green throughout (187 relay unit tests across all four suites, up
from 175; no regression in the untouched admin gate, remote-allow, credential-injection, or
any other existing suite).

**Follow-up (same 1.8.0.20260929): two real bugs found by adversarial review, before this
ever reached edt1.** A multi-agent review (four dimensions in parallel, each candidate
finding independently re-checked by a skeptic on a different model) confirmed 3 of 7
candidate findings and refuted the other 4 — including a claim that uid 0 unconditionally
bypasses the gate, which is real but not a bypass (root already has every capability this
gate could possibly restrict, and Cockpit's own shipped default, `/etc/cockpit/disallowed-
users`, refuses a root login in the first place). The two confirmed:

- **The one that mattered: `seated_uids()`'s original per-session failure handling was
  exactly backwards for an authorization function.** It treated a `show-session` call that
  RAISED or returned NON-ZERO the same as "that session doesn't exist" — `continue`, drop it,
  keep going — following `_active_graphical_sessions()`'s existing precedent for a narrow
  session-ended-mid-query race. But that precedent's function is cosmetic (a miscounted
  desktop-in-use tally); this one decides who may watch whom. A reviewer reproduced it
  directly: `list-sessions` reporting two real, seated uids while every `show-session` call
  failed (a plausible transient logind/D-Bus hiccup, not something a requester can trigger on
  demand) made `seated_uids()` return an EMPTY set instead of `None` — silently skipping the
  gate for an admin who was never checked against `rdp-shadow`, in precisely the situation
  the `None` path exists to catch. Fixed: any `show-session` failure (exception, non-zero
  exit, or a seated session with an unparseable `User=`) now fails the WHOLE call closed
  (`None`), not just that one session — there is no reliable way to tell "session ended
  benignly" apart from "logind errored" from the command's output alone, so this trades a
  narrow, rare false "someone might be seated" against ever again silently reporting an empty
  seat that was not. New `SeatedUidsSubprocessHandling` tests drive the REAL function against
  a fake `subprocess.run` (every prior test monkey-patched `seated_uids()` itself away
  entirely, so this exact regression had zero coverage) — a clean success case, a greeter
  correctly excluded, and every failure mode above asserted to return `None`.
- **Two integration tests used uid 0 (root) to prove the gate does NOT apply when it
  shouldn't** — but `is_admin()` returns `True` unconditionally for uid 0 regardless of which
  group is asked about, so those tests could not distinguish "the exemption logic correctly
  skipped the gate" from "the gate ran and trivially passed because the caller is root." A
  mutation test proved it: hard-coding the shadow gate to apply unconditionally to every
  console connect still left the whole relay suite green. Fixed by switching both tests to a
  non-root, non-shadow-group admin uid with `is_admin()` mocked explicitly — the mutation now
  fails both tests, as it should.

`run_tests.sh` green throughout (63 tests in `relay/test_edy_rdp_relay.py` alone, up from
55).

### I51 · New capability/clarification: `cockpit-guac-rdp` group rename, a safe migration, and an explicit non-admin access model · Sev N/A · SHIPPED (1.9.0.20260929)

Not a bug fix — a rename plus a clarification, recorded here in the same spirit as
I47/I49/I50. The relay's unix group was named `edy-rdp` since this project's first
release; it is now `cockpit-guac-rdp`, matching the project's own name. On its own that
is cosmetic. What makes it worth an entry is what it forced this project to finally say
out loud: **membership in this group was already, on its own, sufficient for most of
what the plugin does** — a property that had never been asserted anywhere as a single,
explicit claim, let alone tested.

**The migration.** An already-deployed host (edt1, per `docs/DEFENSE-LAYER.md`) has a
real `edy-rdp` group with real members. A naive check-and-create in `deploy.sh`'s
`create_users()` would have left that group alone and `groupadd`-ed a fresh, EMPTY
`cockpit-guac-rdp` — every member losing access silently the moment the relay/sockets
next restarted onto the new group name. `create_users()` (still `--with-users`-gated)
now prefers `groupmod -n cockpit-guac-rdp edy-rdp` — same GID, same members — falling
back to `groupadd` only when neither name exists. A plain `deploy.sh` run (no
`--with-users`, consistent with every other host-mutating action in this script staying
opt-in) cannot perform that rename itself, so it now warns loudly instead when the old
group exists and the new one does not, naming the exact fix.

**The access model, made explicit for the first time.** `ADMIN_ONLY_SCENARIOS` has
always been exactly `{"console"}` — isolated, virtual monitor, wayland-vnc and greeter
have never had an `admin_required` path, and remote/vnc are admin-gated only when an
operator opts in via `EDY_RDP_REMOTE_ADMIN_ONLY=1` (default off). None of that changed
here. What changed is that it is now: (1) tested — `relay/test_edy_rdp_relay.py`'s new
`NonAdminAccess` class asserts none of the four raise `Refuse` for a non-admin,
non-elevated uid, closing a real gap (nothing before this asserted "no admin path
exists" as its own property, only that specific gates behaved correctly where they did
exist); and (2) documented in one place — `docs/GROUP-ACCESS-MODEL.md` — instead of
scattered inferences across `docs/ARCHITECTURE.md`, `docs/SCENARIOS.md` and the deploy
banner, including an honest operator-facing note that the greeter scenario lets a group
member attempt to sign in as any account the host knows, not just their own, and that
this rename's migration deliberately preserves existing group membership rather than
prompting anyone to re-audit it.

**Verification.** `run_tests.sh` green throughout (199 tests across the four relay unit
suites, up from 195; 67 in `relay/test_edy_rdp_relay.py` alone, up from 63);
`install.sh --verify`'s manifest-completeness gate and `tests/installer_tests.sh`'s
staged installer/deploy roundtrip unaffected by the rename.

**Follow-up (1.9.1.20260929): the migration design above was wrong, found by adversarial
review before this ever reached edt1 or was pushed — and the fix was itself verified live
against edt1's actual group state.** A multi-agent review (three dimensions in parallel,
each candidate finding independently re-checked by a skeptic on a different model)
confirmed 5 of 6 candidate findings. The one that mattered:

- **HIGH: gating the `groupmod` migration behind `--with-users` broke the very
  redeploy pattern this project uses every day.** `install.sh`'s own preflight has
  *always* required `$RELAY_GROUP` to exist *unconditionally*, on the assumption that a
  fresh host ran `--with-users` exactly once at initial setup and every plain redeploy
  since could rely on the group already being there. The 1.9.0 design gated the *rename*
  itself behind that same flag — so a plain `deploy.sh` (no flags), the pattern used for
  every routine update this project makes, and the *only* one self-update's own
  `deploy.sh` invocation ever uses, would print the correct warning and then immediately
  hit install.sh's fatal group-missing check anyway, on every host deployed before this
  rename. Verified directly against edt1's real state (`getent group edy-rdp` →
  `edy-rdp:x:970:cptest,eddie,cpadmin,eddie2`; `cockpit-guac-rdp` does not exist), and
  reproduced end to end: self-update to 1.9.0 would have failed deterministically on the
  one real deployment until an operator stepped in by hand — no access lost (the failure
  is in `install.sh`'s preflight, before anything is rendered), but the just-shipped
  self-update feature (I49) broken for this release. **Fixed:** the rename is now its own
  `migrate_group_rename()`, run *unconditionally* in `do_deploy()` (same reasoning as the
  pre-existing `migrate_legacy_env()`: renaming an *existing* group to the name this
  version's units now reference is a compatibility carry-forward, not a new grant of
  capability) — `create_users()` (still `--with-users`-gated) goes back to a plain
  check-and-create, since the rename has already happened unconditionally by the time it
  runs. A genuinely fresh host, where neither group exists, is untouched by the rename
  step and still needs `--with-users` on its first-ever deploy, exactly as before.
- **A bug the fix itself introduced, caught by this project's own test suite before it
  ever shipped:** making the migration unconditional meant it ran during the staged/
  DESTDIR roundtrip test too — which executes on a real host that may itself have a
  genuine `edy-rdp` group (this one does). Unlike `create_users()`, which was only ever
  implicitly protected by no test passing `--with-users`, the now-unconditional function
  had no guard of its own and attempted `groupmod` against this session's **actual**
  system group table during a test run that must never touch real host state. Caught
  immediately by `run_tests.sh` going red; confirmed no actual mutation occurred
  (`groupmod` failed on privilege first) before fixing it with the same `-z "$D"` guard
  `preflight()`'s noexec check and the `--with-units` unit-enabling step already use.
- Two low-severity documentation fixes: the CHANGELOG's own verification paragraph
  mis-stated the post-rename test count (203 instead of 199); and two comments in
  `relay/selfupdate.py` still said the relay's default `--group` was `"edy-rdp"` after
  the rename changed it.
- **Refuted:** a claim that the new `NonAdminAccess` tests prove nothing because they'd
  also pass for an admin uid — true, but beside the point: they are positive-path
  regression guards, and a mutation test confirmed they correctly fail if an admin gate
  is later added to any of the four scenarios, which is the property that matters.

`run_tests.sh` green throughout after both fixes.

### I52 · "guacd build" self-test false-FAILs for a non-admin (passes only with Administrative access) · Sev L · FIXED (1.9.2.20260929)
Reported live: running Self Tests as a non-admin ("limited mode") always failed "guacd build (FreeRDP 3
needed for grd)"; the identical check passed once Administrative access was turned on. The check itself
(`stSpawn2`, only ever used by this one test) ran `podman ps --filter name=edy-rdp-guacd` with
`superuser: "try"` — which, per Cockpit's own semantics, does NOT reject for a non-elevated session; it
silently runs the command AS THE PLAIN LOGGED-IN USER instead. `edy-rdp-guacd` runs under ROOT's
**rootful** podman (a systemd system unit), a completely separate scope from a regular user's own
**rootless** podman (this project's own already-documented two-scope split — see
`edt1-container-management`-style host notes). So the unprivileged query saw zero containers — not an
error, just the wrong scope — and the check's own `if (!img) return {status:"fail", ...}` branch
correctly, but wrongly, read that as "the container is not running." The intended degrade-to-skip path
(`.catch(...) -> {status:"skip", ...}`) never fired because `"try"` never rejects; it only ever silently
downgrades privilege. **Fixed:** `stSpawn2` now uses `superuser: "require"` — the same option this
file's own admin-elevation-challenge code already uses (`cockpit.file(..., {superuser:"require"})`) —
which DOES reject when the session is not already elevated via Cockpit's header toggle, correctly
routing into the existing skip-on-rejection handler instead of running unprivileged. No prompt is
introduced: elevation still only ever comes from the operator's own "Administrative access" toggle, as
everywhere else in this plugin. Verified: `node --check` clean; manually traced the two code paths
(`superuser:"try"` on a non-elevated session runs unprivileged and returns empty stdout; `"require"`
rejects, landing in the existing catch handler) against Cockpit's documented `cockpit.spawn()` semantics.

### I53 · Opt-in tracing for clipboard/sound decisions · Sev N/A · SHIPPED (1.9.2.20260929)
Not a bug fix — a diagnostic capability, recorded here in the same spirit as I47/I48. Clipboard and
sound are the two features this project's own history shows get reported as "just doesn't work" with
nothing in the UI to go on (see the clipboard root-cause investigation elsewhere in this project's
history, which was only possible by adding ad hoc `console.log` calls by hand and removing them
afterward). A new "Trace clipboard/sound" checkbox (off by default, persisted the same way
Clipboard/Sound already are via `URL_CONTROLS` + localStorage) gates a new `trace(category, msg)`
helper that logs every decision point either feature actually makes to the browser console under a
`[guac-rdp:clipboard]`/`[guac-rdp:sound]` prefix: whether `enable-audio` was negotiated at connect, every
`AudioContext` suspend/resume transition (and why), both clipboard auto-sync directions (remote→browser
via `client.onclipboard`, browser→remote via the focus handler) including byte counts and every reason a
sync was skipped or blocked by the browser's Clipboard API, and the manual Send/Receive clipboard
buttons. Deliberately logs **byte counts, never clipboard contents** — this is meant to be left on
during a live support session without exposing what was actually copied. Zero effect on the connection
itself; when the toggle is off (the default) every call is a single `if (!traceOn) return` with no
console output at all. Verified with a jsdom smoke test (scratch project, not a repo dependency, deleted
after use) loading the real `index.html` + `guac-rdp.js`: the checkbox exists and starts unchecked,
toggling it on/off emits/withholds the enabled/disabled marker, and the Clipboard/Sound toggles' own
trace lines appear only while tracing is on. `run_tests.sh` green throughout.

### I54 · Five new Self Tests: guacd digest pin, grd patch integrity, PulseAudio TCP, vendored-lib ownership, group membership · Sev N/A · SHIPPED (1.9.3.20260929)
Not a bug fix — five new read-only checks added to the existing Self Tests panel (`SELF_TESTS`,
`guac-rdp.js`), each surfacing something this project had already identified as a real risk but only
checked at install/deploy time, or only in a design document, never live and on demand.
- **"guacd image matches the pinned digest"** is the live equivalent of `install.sh --verify`'s own
  check 2 (same `INSTALL_PATH` → `.env` → `GUACD_IMAGE` lookup, same `podman inspect --format
  {{.ImageName}}`) — lets an operator check for image drift anytime, not just at deploy time. Needs
  `superuser:"require"`, same reason as the existing "guacd build" check: `edy-rdp-guacd` runs under
  ROOT's rootful podman, a separate scope from a logged-in user's own rootless one.
- **"gnome-remote-desktop patch integrity"** is the live equivalent of `install.sh --verify`'s check 3
  (`upstream/gnome-remote-desktop/README.md`): the 3390 greeter handover needs a hand-rebuilt daemon installed OVER the stock
  package path, protected only by an `apt-mark hold` — an upgrade that gets through (a forced reinstall,
  an OS version bump, the hold being lifted) silently reverts it with nothing else noticing. Compares the
  live daemon against the `.orig-edt1` stock backup the patch procedure itself leaves (`cmp -s`), and
  separately flags a patched-but-unheld daemon as its own distinct failure (the patch is still in place
  today, but the next unattended upgrade will remove it). Read-only; no elevation needed.
- **"No anonymous PulseAudio TCP (4713)"** turns the still-open KNOWN_ISSUES I44 finding (a stale
  `~/.config/pipewire/pipewire-pulse.conf.d/20-edy-tcp.conf` drop-in leaving an anonymous-auth TCP
  listener up, although CHANGELOG 1.2.9 says the TCP approach was removed) into a live, on-demand check
  instead of something only documented. Same `ss -tln` pattern as the existing "guacd listening on
  loopback only" check, inverted: here the only correct state is nothing listening at all.
- **"Vendored client library ownership matches served tree"** turns the DEFENSE-LAYER design review's
  D-13 finding (`guacamole-common-js/all.min.js` found owned differently from the rest of this plugin's
  served files — a provenance anomaly from being placed outside the normal install pipeline, not a
  content problem) into a live check, comparing its ownership against `manifest.json`'s (shipped by the
  same `install.sh` PAGE manifest entry) as the reference.
- **"cockpit-guac-rdp group exists with expected membership"** confirms the group the I51 rename
  produced still exists with `edy-relay` as a member, live and on demand, rather than only at
  install/deploy time.
- **Deliberately not added in this pass:** a "Dependency tracking status" check surfacing the
  dependency-tracking feature's own `deps-status` control op — that feature (I64 follow-up work) is still
  on its own, separate, not-yet-merged branch; the check will ship as part of that branch instead of being
  built against a control op that does not exist yet on `main`.
- **Verification:** `run_tests.sh` green throughout. A jsdom smoke test (scratch project, not a repo
  dependency, deleted after use) loaded the real `index.html` + `guac-rdp.js`, stubbed `cockpit.spawn`
  with a per-command fake dispatcher, and drove six scenarios through the real "Run self tests" button:
  every check passing on a fully-healthy host; every check failing on a fully-broken one; the
  patch-never-applied-here skip path; the patched-but-unheld failure distinct from the stock failure; a
  group that exists but is missing the expected member; and the guacd-container-not-running skip path —
  all six produced the exact expected pass/fail/skip status and detail text.
  **Also live-tested**, running each check's exact shell command (not the jsdom fake dispatcher) against
  two real hosts: a full `deploy.sh --with-users` onto the `rockytest` Rocky 9 container (a genuinely
  fresh RHEL-family host, `apt-mark` absent, no grd patch ever applied there) confirmed the
  `INSTALL_PATH` → `.env` → `GUACD_IMAGE` lookup, the `stat`-based ownership comparison, and the
  `getent`/`id -nG` group-membership lookup all parse real dnf-host output correctly and resolve to PASS
  once the deploy completed (guacd itself correctly SKIPs there, since `--with-image`/`--with-units`
  were deliberately not passed — Rocky 9 lacks a stock FreeRDP 3 package, a known, pre-existing
  limitation of this container, unrelated to this change); and edt1 itself (the one real host the grd
  patch is actually deployed to) confirmed the patch-integrity check's full PASS path
  (`APTMARK=yes HELD=yes STATE=patched`) against the genuine patched binary. Read-only checks against
  edt1's OWN current live state (not redeployed there — edt1 is still on an older, pre-group-rename
  version) incidentally reconfirmed two already-known, real gaps this feature is meant to catch: I44's
  PulseAudio TCP listener is still live on 127.0.0.1:4713 right now, and edt1's `cockpit-guac-rdp` group
  does not exist yet (edt1 has not been updated past the pre-rename `edy-rdp` name) — exactly the kind of
  drift "No anonymous PulseAudio TCP (4713)" and "cockpit-guac-rdp group exists with expected membership"
  exist to surface once this ships and edt1 is eventually updated.

### I55 · `EDY_RDP_SHADOW_GROUP` default renamed to `cockpit-guac-rdp-shadow`, and `--with-users` now guarantees it exists · Sev N/A · SHIPPED (1.10.0.20260929)
Not a bug fix — a rename plus a reversal of one part of I50's original product decision, recorded here
in the same spirit as I51 (which this entry otherwise leaves untouched: I50's own reasoning for shipping
the shadow gate fail-closed and un-hardened-at-install-time is still valid and still applies; what
changed is a narrower, later decision about who creates the group, not why the gate behaves as it does).

**The rename.** I50/1.8.0 shipped `EDY_RDP_SHADOW_GROUP` defaulting to `rdp-shadow`, chosen before I51/
1.9.0 renamed this project's own relay group `edy-rdp` → `cockpit-guac-rdp`. The default is now
`cockpit-guac-rdp-shadow`, matching that same convention. `relay/edy_rdp_relay.py`'s three `"rdp-shadow"`
literal defaults (`Connection.__init__`, `handle()`, `--shadow-group`'s `argparse` default) and
`.envdefault`'s shipped value all moved together; nothing about the gate's own logic changed. Found by
adversarial review, missed in the first pass: `systemd/edy-rdp-relay.service.in`'s own
`Environment=EDY_RDP_SHADOW_GROUP=` fallback line still named the old default. `.env`'s own value
normally shadows it, but on any host where `EDY_RDP_SHADOW_GROUP` were ever absent from the effective
`.env` (a hand-edited file, a future `env_place` regression), the relay would silently fall back to
gating console-shadow access on the retired group name instead of the new one — fixed in the same
commit as the rest of the rename, not a separate follow-up.

**The migration — two independent, unconditional, idempotent steps, mirroring I51's own
`migrate_group_rename()`.** A new `migrate_shadow_group_rename()` in `deploy.sh`, run right after
`migrate_group_rename()` on every `do_deploy()` (no `--with-users` gate, same reasoning I51 already
settled: renaming something that already exists on an already-deployed host is a compatibility
carry-forward, not a new grant of capability) and guarded by the identical `[[ -z "$D" ]] || return 0`
a staged/DESTDIR test roundtrip needs for the same reason I51's guard does:
1. A real `rdp-shadow` group, if one exists and `cockpit-guac-rdp-shadow` does not, is renamed in place
   (`groupmod -n`, same GID and members preserved) — a plain check-and-create here would have left a
   real group's members behind and created a second, empty one under the new name. If
   `cockpit-guac-rdp-shadow` already exists (a prior run of this same migration, or an operator who
   already created it by hand under the new name), this step does nothing and that is not an error.
2. Separately, this host's own `.env` — if it carries the *exact*, full-line old default
   (`EDY_RDP_SHADOW_GROUP=rdp-shadow`, checked with `grep -qx`, never a substring match) — is rewritten
   in place to the new default. This is NOT the same kind of migration as (1): a deployed `.env`'s value
   only ever got there because an earlier deploy's `install.sh` reconciliation step auto-filled it
   *from `.envdefault` at the time*, so it must track the new default the same way (1) retargets the
   group that old default used to name. An operator who deliberately chose some *other* group name is
   never touched by this line, by construction of the exact-match check. The one intentionally
   unhandled edge case: an operator who happened to deliberately choose the literal string `rdp-shadow`
   itself as their own custom group name — astronomically unlikely, and harmless either way (their
   group either already exists, and step (1) already left it alone, or it does not, and pointing their
   `.env` at the new default is a reasonable outcome) — no extra logic was added to try to distinguish
   this from the common case, deliberately, since there is no way to and no need to.

**The reversal: `--with-users` now guarantees the group exists.** I50 deliberately left this group
uncreated by any tooling — "an operator's own, deliberate step" (see I50, above) — reasoning that
`install.sh`'s preflight never required it to exist (unlike `EDY_RDP_ADMIN_GROUP`), so nothing forced an
operator to have it ready before a routine deploy. That reasoning about the *preflight* is unchanged and
still correct. What changed is the separate question of whether `deploy.sh` should offer to create it
for an operator who *does* opt in, the same way it already creates `RELAY_GROUP`/`RELAY_USER` under that
flag. A new `ensure_shadow_group()`, gated behind the same `WITH_USERS` flag (no new flag introduced),
reads the resolved `EDY_RDP_SHADOW_GROUP` out of `$ENVF` and `groupadd --system`s it if missing and
non-empty; a blanked value (the gate turned off) creates nothing, matching the gate's own semantics.

**Ordering constraint (this is why the call site is not simply "beside `create_users()`").**
`create_users()` runs *before* `do_deploy()` invokes the installed `install.sh`, because `install.sh`'s
own preflight (check 8) requires `RELAY_GROUP`/`RELAY_USER` to already exist. But at that point `.env`
has not yet been placed or reconciled — `install.sh` is what does that. `EDY_RDP_SHADOW_GROUP` carries
no equivalent preflight requirement (`lib/edy-rdp-env.sh`'s validation for it deliberately has no
`getent`-existence check, for the same reason I50 gave: refusing every install over a not-yet-created,
project-specific group name would be a needless, deploy-breaking foot-gun), so nothing forces
`ensure_shadow_group()` to run early. It instead runs *after* the installed `install.sh` completes, so
it reads the FINAL, fully-reconciled `.env` — respecting an operator's actual customized value, or a
value this same release's `migrate_shadow_group_rename()` (2) just rewrote — rather than guessing at a
value from `.envdefault` before reconciliation has happened, which would create the wrong group
entirely on any host that customizes this variable.

**Verification.** `run_tests.sh` green throughout (199 relay unit tests, unchanged — only a test
fixture default moved in `relay/test_edy_rdp_relay.py`'s `_conn()`). `tests/installer_tests.sh` gained
two tests: `deploy_migrate_shadow_group_rename` (a real `rdp-shadow`-named group renamed with members
preserved; an `.env` carrying the exact old default rewritten; a deliberately-customized `.env` value
left untouched by both the rename and the rewrite even with a real `rdp-shadow` group also present; a
second run of every case above a safe no-op) and `deploy_ensure_shadow_group` (the group created when
missing and non-empty; left alone when it already exists; nothing created when blanked; structurally
confirmed to still be gated behind `((WITH_USERS))`). Both `groupadd`/`groupmod`/`getent` and the
group-rename migration call real system commands against the actual host account table exactly like
`create_users()`/`migrate_group_rename()` already do, and this suite's own header states its invariant
plainly: non-root, nothing on the host touched. Reaching either function's real (non-staged) code path
through `deploy.sh` itself needs root, which these tests intentionally never assume — so, like
`load_manifest()` above already does for `install.sh`'s `BEGIN-MANIFEST`/`END-MANIFEST` block, both new
tests extract just the one function's source with a `sed` range and drive it directly against fake
`getent`/`groupmod`/`groupadd`/`say` shell functions (a bare command name resolves to a same-named shell
function before `PATH`, so these shadow the real tools with no `PATH` trick needed); the host's actual
`/etc/group` is never touched no matter who runs this suite.

### I56 · A held modifier (classically Alt, via Alt+Tab) "sticks" on focus loss for as long as the session is unfocused · Sev M · FIXED (1.10.1.20260929)
Reported live: after Alt+Tab-ing away and back (or any other action that moved focus off the session),
an interaction was sometimes acted on by the guest as an Alt-combo it never intended. Root cause traced
to the browser's own event model, not this project's protocol handling or anything about delivery
ordering (the tunnel is a single ordered WebSocket/HTTP channel over TCP — nothing in it can reorder or
drop an instruction once sent): the browser only ever delivers `keyup` to whatever element currently
holds DOM focus, and **losing focus never synthesizes one**. So a key held down at the moment focus
leaves the session (the display element losing focus to another in-page element, or the whole browser
window losing OS-level focus) leaves this page's `Guacamole.Keyboard` still believing it is pressed,
with no event ever telling it otherwise — **for the entire time the session is unfocused**, not just
for one keystroke: any mouse click, drag or scroll on the guest during that window arrives there as an
Alt-combo too.

**Correcting this entry's own first draft, found by adversarial review against the actual vendored
library and real browsers, before this reached `main`:** the vendored `guacamole-common-js` library DOES
already self-correct stale modifier state on the very next keyboard event, by comparing its own tracked
`pressed` set against the browser's live `event.altKey`/`shiftKey`/etc. flags — but it releases the stale
modifier **before** processing the new key, not after and not together with it (confirmed by driving the
real library directly: the guest sees "Alt up, then the new key down", correctly ordered). So the
original "the very next keystroke gets misread as a combo" explanation for this fix was wrong — what was
actually stuck was everything BETWEEN losing focus and that next keystroke, not the keystroke itself.
Separately: real Chromium/X11 testing found that Alt+Tab in practice fires the display element's own
`blur` too, not only `window`'s as this entry originally claimed — the two are not as separable as first
assumed. Neither correction changes what was built below; both are corrected here because the mechanism
matters when comparing this fix against a live re-report — if the exact original symptom persists, the
next place to look is a lone Alt tap (press with nothing else held, then release) opening a guest
application's own menu bar, a real, independent behavior in many Windows/GTK/LibreOffice/Firefox builds
that this fix cannot distinguish from a genuine two-key modifier combo.

**The fix:** `Guacamole.Keyboard` already ships a `reset()` method — undocumented in this project until
now, but a real, public API — that walks every keysym it still believes is pressed and fires a genuine
`onkeyup` for each, routing through this file's own `sendGuestKeyEvent` exactly like a real keyup, so the
**guest** is actually told to release them the moment focus is lost, rather than waiting on the library's
own next-keystroke correction. Verified cheap even in the overwhelmingly common case where nothing is
actually pressed (most blur/visibilitychange events happen mid-typing, not mid-keypress): roughly 1
microsecond per no-op call against the real library, and calling it redundantly when more than one of the
three bound signals fires for the same event is harmless. Bound to three distinct signals, since no single
one reliably covers every real way a session can lose the ability to receive key events: the display
element's own `blur`, `window`'s `blur`, and `visibilitychange` (the tab was backgrounded or minimized,
which does not reliably fire either `blur`). `resetShiftAdjust()` is called alongside it as defence in
depth: `reset()` already clears any `shiftAdjust` entry for a keysym still tracked in `keyboard.pressed`
(via that same `onkeyup` path), but this also covers the narrower case of a `shiftAdjust` entry with no
matching `keyboard.pressed` entry (the same gap `teardown()`'s own identical pairing, and the pre-existing
"client going null mid-press" test, already exist to guard against elsewhere in this file). `teardown()`
itself now also calls `keyboard.reset()` before nulling the keyboard out — see the bonus fix below.

**Known, accepted trade-off, found by adversarial review, deliberately not "fixed."** A modifier held
THROUGH a focus round-trip without ever being physically released (hold Ctrl, click a different in-page
tab, then type Ctrl+C while still holding Ctrl) gets spuriously released by this same `reset()` call,
since the browser never re-fires a `keydown` for a key that was never actually released — the guest sees
a bare `c`, not `Ctrl+c`, until the next physical press of Ctrl restores it. Reviewed and rejected: also
resetting `Guacamole.Keyboard`'s own tracked modifier-flag state was tried and found to only rescue the
first such chord, while reintroducing "trust a possibly-stale browser modifier flag" — the exact class of
problem the library's own self-correction exists to guard against. A modifier that occasionally needs a
second press to "stick" again is a strict improvement over one that can stay stuck down, silently
modifying everything, for an unbounded time.

**Bonus, found and fixed in the same pass, pre-existing (not introduced by this fix): `teardown()` never
released a still-held key on disconnect either**, and if the session dropped while an ordinary key was
mid-autorepeat, the vendored library's own internal repeat timer kept running against a keyboard whose
`onkeyup`/`onkeydown` had just been nulled by `teardown()`, throwing `TypeError: onkeyup is not a
function` on every tick, indefinitely (reproduced: ~10 errors in 500ms). `teardown()` now calls
`keyboard.reset()` — which also clears that same internal repeat timer, not just hygiene — before nulling
the keyboard reference, exactly mirroring the connect-time fix above. This incidentally already covered
the ordinary Disconnect-button path even before this fix (clicking Stop blurs the display first), but not
the error/server-drop paths, which never touched the display element at all.

**Also found, pre-existing, explicitly deferred, NOT fixed in this pass: see I57** (an unrelated race in
graceful disconnect's 800ms grace window).

**Why this is a state-tracking bug, not a reliability/ordering one.** The transport already guarantees
in-order, lossless delivery once an instruction is sent — the actual failure mode is that a genuine
keyup was simply never generated in the first place, because the browser had nothing to synthesize it
from. No amount of acknowledgement/retry machinery on top of the existing protocol would have helped:
there was never a lost or reordered message to retry, only a browser-native event that the OS itself
does not raise on focus loss. A custom-string batch-send ("Send text") button was separately investigated
in this same discussion and found straightforwardly buildable on top of the vendored library's own
existing `Guacamole.Keyboard.prototype.type(string)` method — not implemented in this pass, since it
addresses a different concern (bulk/reliable text entry) than the stuck-modifier bug this entry covers.

**New opt-in trace category.** The existing "Trace clipboard/sound" toggle (I53) is now "Trace
clipboard/sound/keyboard" — a `trace("keyboard", ...)` line fires whenever a focus-loss reset actually
runs, naming only that it happened, never which keys were involved, matching the existing categories'
own byte-counts-not-contents discipline.

**Verification.** New `tests/js/keyboard_blur.test.js`, extracting the actual shipped wiring verbatim
(the same `TESTHOOK`-sentinel pattern `keyboard_remap.test.js` already established for I45) — one block
for the connect-time setup, a second for `teardown()`'s own cleanup — and driving both against a minimal,
hand-written, spec-correct `EventTarget` stand-in — deliberately NOT Node's own built-in `EventTarget`,
which was found, while writing this test, to have a real deviation from the DOM spec (it does not
correctly match a bare boolean `capture` argument between `addEventListener`/`removeEventListener`,
unlike jsdom and real browsers, confirmed by testing both directly) that would have made a genuine
listener-leak bug in an earlier draft of this fix look like it passed. Covers: blur on the display
element, `window` blur, `visibilitychange`, all three correctly releasing every held key; no client/
keyboard yet correctly does nothing and never throws; the trace line fires with the right category and
message; `teardown()` correctly clears all three listeners AND nulls `keyboardBlurHandler` (so a later
`connect()` never sees a stale truthy handler left over), including with no display element left at all;
and a full connect → teardown → reconnect cycle across both blocks together leaves no stale handler
capable of firing. Every one of these is mutation-tested (a first pass from an independent adversarial
review found 3 of them — a leaked `window`/`document` listener in either block, and a capture-flag
mismatch — passed with the ORIGINAL, less thorough version of this test; all three are now caught).
Separately verified, by that same review, directly against real headless/CDP-driven Chromium in Xvfb with
`xdotool`-driven real X11 focus changes (not part of this repo's own automated suite, since it has no
Playwright harness configured): two full connect cycles show exactly one listener of each kind at a time
with zero leaked after teardown; a real focus loss with Alt+Shift held releases each key exactly once;
100,000 no-op blur events cost about 106ms total; pop-out windows (each running an independent copy of
this same script) neither misfire into nor are affected by the main window's own wiring; and entering
Keyboard-Lock fullscreen never triggers a spurious reset, since the mouse click that starts fullscreen has
already blurred the display before any of this runs. `run_tests.sh` green throughout (20 JS tests, up
from 10).

### I57 · A rapid Sound/Clipboard/Resolution change during graceful disconnect can null a NEW session's client · Sev L · OPEN (deferred)
Found incidentally while adversarially reviewing I56's fix, pre-existing, unrelated to it. `teardown()`'s
graceful (non-`immediate`) path waits up to 800ms (or until the tunnel confirms `CLOSED`) before actually
disposing — a grace period, not an instant transition. If a control that starts a brand-new connection
(a toggle whose handler tears down and reconnects, e.g. changing Sound mid-session) runs inside that
800ms window, the ORIGINAL teardown's delayed `dispose()` still fires afterward and nulls `client`/
`tunnel` — which by then belong to the NEW, just-started session, not the one that was actually being torn
down. Not fixed in this pass: this is a distinct concurrency issue in `teardown()`'s own delayed-dispose
design, deserving its own careful fix (e.g. a generation counter so a stale `dispose()` can recognize it
is no longer current and no-op) rather than a quick patch bolted onto an unrelated keyboard fix. Named
here rather than silently left, per this project's own convention for a discovered-but-deferred gap (see
I46 for the shape this takes elsewhere in this file).

### I58 · New capability: "Type Clipboard" — keystroke-injection workaround for the broken native clipboard paste · Sev N/A · SHIPPED (1.10.2.20260930)
Not a bug fix for the underlying issue (that bug is upstream, in guacd/x11vnc's own VNC clipboard
handling — see the live-traced root-cause investigation, memory `cockpit-guac-rdp-send-clip-investigation`:
the browser→remote clipboard push is accepted with no error and never actually applied on the guest, and
was re-confirmed live on 2026-09-30 by cross-referencing a real browser trace, showing the JS side
correctly writing to the outbound clipboard stream, against the relay's own per-connection `up={}` opcode
tally at session close, which showed zero `clipboard` instructions ever reaching the relay from the browser
across multiple real sessions — **CORRECTED 2026-11-27, see I83: that "zero reached the relay" reading does not
hold for 1.11.x; the failure is inside x11vnc**). Since that path cannot be fixed from this project's side, a new "Type
Clipboard" button sidesteps it entirely: it reads the local clipboard the same way "Send clip" does, then
**types** the text into the session one keysym at a time via `sendGuestKeyEvent` directly — the same
one-shot-injection call `sendKeysymTap()` already uses for the Win key, and NOT `keyboard.press()`/
`keyboard.release()` (see the correction below) — inheriting `sendGuestKeyEvent`'s existing
`KEYCODE_FIX`/`SHIFT_LEVEL` corrections (I45) for any punctuation the typed text happens to contain, for
free.
- **Character → keysym** mirrors the vendored `Guacamole.Keyboard`'s own (unused here) codepoint-to-keysym
  function, extracted from `guacamole-common-js/all.min.js` and diffed against this implementation over
  code points 0–0x400 before shipping: Latin-1 code points are their own keysym; C0 controls (0x00–0x1F)
  **and the C1 control range (0x7F–0x9F)** map via the "function key" convention (`code point | 0xFF00`);
  anything else is the "Unicode keysym" `0x01000000 | code point`.
- **One deliberate deviation** from that vendored function: it maps `"\n"` to Linefeed (`0xFF0A`), a
  keysym with no key on the Xvfb "us" keymap at all (verified with a standalone `vm` probe) — typing a
  bare LF through it would silently do nothing. Both CR and LF are forced here to the real Return keysym
  (`0xFF0D`), with the LF half of a CRLF pair skipped so Windows-sourced clipboard text doesn't send two
  Enters per line.
- **Non-ASCII characters need no bridge-side change.** x11vnc's `-add_keysyms` (confirmed, via `x11vnc
  -help`, to be this build's own *default*) dynamically adds an unused keycode for any keysym Xvfb's
  static "us" keymap doesn't already have one for.
- **Four real defects found by adversarial review of the first draft, all fixed before merge:**
  - **(High) `keyboard.press()`/`keyboard.release()` share state with REAL physical keystrokes.** The
    first draft injected characters via `keyboard.press(ks); keyboard.release(ks)` on the same
    `Guacamole.Keyboard` instance real typing drives. That instance's `pressed` map and its single
    (not per-keysym) key-repeat timer pair are shared: injecting a keysym the user is physically holding
    (e.g. holding Enter while pasted text also contains a newline) silently no-ops the injected press
    while the injected release DOES fire, telling the guest the physical key was released while the user
    still holds it — and, with no keysym collision at all, injecting even one character while an unrelated
    real key is mid-auto-repeat permanently kills that key's repeat-to-guest stream via the shared timer.
    Reproduced against the real vendored library. Fixed by calling `sendGuestKeyEvent(true, ks)` /
    `sendGuestKeyEvent(false, ks)` directly — exactly what `sendKeysymTap()` already does — which never
    touches `keyboard.pressed` or its timers.
  - **(High) Wrong keysym for code points 0x7F–0x9F.** The first draft's Latin-1 range (`0x20`–`0xFF`)
    incorrectly included DEL and the whole C1 control block as direct-value keysyms; the vendored
    function carves that range out into the C0-style `|0xFF00` convention instead. A keysym like `0x7F`
    has no defined X11 meaning, so text containing DEL or a C1 control byte (plausible from a
    Windows-1252-as-Latin-1 mis-decode, common in terminal-copied text) would have silently mistyped.
    Fixed to match the vendored function exactly.
  - **(Medium) No reentrancy guard.** Clicking "Type Clipboard" twice in quick succession started two
    independent `readText()`→type chains, typing the clipboard's text twice. Fixed with a `clipTypeBusy`
    flag checked at entry and cleared on every completion path (success, empty clipboard, thrown
    exception, rejected read, or the session ending mid-type).
  - **(Medium) Unbounded synchronous loop could hang the tab on a large clipboard.** The first draft typed
    the entire string in one synchronous pass — for a large payload (this feature's whole point is moving
    text the broken native channel won't carry, which skews toward *larger* pastes) that blocks the main
    thread for the whole operation with no progress shown and no way to interrupt it. Fixed by chunking
    into 200-character bursts with a `setTimeout` yield between them (re-checking the session is still
    live each chunk, and keeping a CRLF pair together across a chunk boundary), with a running
    "Typing… N of M characters" status.
  - **Also documented, not changed:** typing (not pasting) means an embedded Tab/Backspace/Escape/etc. in
    the clipboard text acts as a real guest keypress (focus-next, delete-previous-char, …) rather than
    literal text — noted in the button's own tooltip. Not exploitable (it's the user's own clipboard) and
    not more surprising than the user's own physical keypress doing the same thing, just worth knowing
    for TSV/indented-code content.
- **Verification:** `tests/js/type_clipboard.test.js` (TESTHOOK-verbatim-extraction, like I45/I56's own
  tests) covers the code-point→keysym mapping (Latin-1, its 0xFF/0x100 upper boundary, C0 controls and
  their 0x1F boundary, the C1 control range and its 0x7F/0x9F boundaries, the Unicode plane), an empty
  string, plain ASCII, a bare LF, a CRLF pair, a lone trailing CR, CR-followed-by-non-LF (proving the
  collapse is exact, not a range), repeated CRLFs and bare CR-CR, a surrogate-pair character, a lone
  unpaired surrogate, and a mixed multi-line/multi-script string — 15 tests, all mutation-tested,
  including re-verifying each of the three defects above now fails the specific test added to catch it.
  `run_tests.sh` green throughout (35 JS tests, up from 20).

### I59 · `PULSE_SOURCE`/seat uid dynamically resolved instead of a hand-typed, go-stale-able pin · Sev N/A (was a live bug on edt1) · SHIPPED (1.10.3.20260930)
Found while diagnosing a live report of no session audio ("the sound dilemma") alongside I58: edt1's
deployed `.env` had `PULSE_SOURCE=alsa_output.pci-0000_01_00.1.hdmi-stereo.monitor`, a real, specific sink
name — but the host's actual live PipeWire (as uid 1000, the fixed `EDY_RDP_PULSE_SEAT_UID` default) had
only **one** sink, PipeWire's own `auto_null` fallback ("Dummy Output"): the named HDMI monitor no longer
existed at all, so guacd's audio capture had nothing valid to bind to. Separately, uid 1000 turned out not
even to be the right seat to be listening to: `loginctl` showed the GDM greeter's own session (a distinct,
stable system account, `gdm-greeter`) as the one actually active on `seat0`, and **its** PipeWire instance
had a real, working USB speaker device — the audio was there, just under a different uid's session than the
one hardcoded in `.env`.
- **Root cause, generalized:** both "which uid is the seat" (`EDY_RDP_PULSE_SEAT_UID`, previously a fixed
  number, default `1000`) and "which sink that uid plays to" (`PULSE_SOURCE`, previously a hand-typed,
  one-time `pactl get-default-sink` paste) were static configuration for something that is not static: the
  active seat0 session can be the GDM greeter or any of several human users over time, and a sink can
  disconnect or a different one can become default independent of any of this project's own code.
- **Fix: `EDY_RDP_PULSE_SEAT_UID=auto` and `PULSE_SOURCE=auto`, both now the default.** `edy-rdp-pulse-bind`
  (unconditionally, on every guacd start, and on every login/logout via a new `edy-rdp-pulse-seat-auto.path`
  → `edy-rdp-pulse-rebind-auto.service` pair) resolves the uid via `loginctl` (whichever session is
  `Seat=seat0`+`Active=yes` right now — covering the GDM greeter and a mirrored human login as the SAME
  mechanism, not two separate code paths, and falling back to uid 1000 if no such session exists at all)
  and the sink via `pactl get-default-sink` run directly over that uid's own socket. The resolved
  `PULSE_SOURCE` is written to a generated file, `/run/edy-rdp-pulse/pulse-source.env`, which
  `edy-rdp-guacd.service` now loads as a second `EnvironmentFile=` — because unlike the socket bind (which
  reaches an already-running container via the existing shared-mount propagation, I42), `PULSE_SOURCE` is a
  container **start-time** env var, so a changed value can only reach guacd by restarting it. The new
  `-auto` rebind service does that restart, with `systemctl try-restart` (a stopped guacd is left stopped)
  and only when the resolved value actually changed — `edy-rdp-guacd`'s own `ExecStartPre` never restarts
  itself, it just re-resolves and re-binds on every start it was already going to make anyway.
- **An explicit pin is never touched.** A numeric `EDY_RDP_PULSE_SEAT_UID` or a literal `PULSE_SOURCE=
  <sink>.monitor` keeps exactly the pre-I59 behavior (docs/AUDIO.md's "Pinning a specific device"),
  including the exact same `edy-rdp-pulse-seat@<uid>.path` mechanism unchanged. Leaving `PULSE_SOURCE`
  unset (commented out, the default) still means no audio channel at all — unchanged — and a stale
  generated file left by an *earlier* auto run is actively deleted in that case, so "audio off" cannot
  accidentally resume streaming just because it once was.
- **Migration.** `deploy.sh`'s new `migrate_pulse_auto_defaults()` (same idiom, same unconditional/exact-
  full-line-match guard as I55's `migrate_shadow_group_rename()`) rewrites a deployed `.env` to `auto` for
  either key ONLY when it still carries the exact old shipped default verbatim (`EDY_RDP_PULSE_SEAT_UID=
  1000`, or `PULSE_SOURCE=alsa_output.pci-0000_01_00.1.hdmi-stereo.monitor` — the same string that has
  always been the `.envdefault` example) — a deliberately customized value, even one that happens to equal
  either of those, is indistinguishable from "never customized" this way and is left alone either way it
  goes, which is the correct, safe side to err on. Migrating the uid also disables the superseded
  `edy-rdp-pulse-seat@1000.path`/`edy-rdp-pulse-rebind@1000.service` pair (found missing by adversarial
  review — left running, it would keep re-binding uid 1000's own socket/sink over whatever the new `-auto`
  pair resolves every time uid 1000's own session changes, reintroducing this exact issue non-
  deterministically on precisely the host it targets).
- **An eighth defect, found by the USER actually using this feature on edt1: `Seat=seat0` is the wrong
  signal for "the logged-in user's own session" entirely.** This project's RDP door (3390) hands off from
  the greeter into an EXISTING desktop rather than a fresh physical login, and that handed-off session
  never carries a `Seat=` at all — confirmed live: `loginctl show-seat seat0` reports
  `ActiveSession=<the greeter's own session>` **permanently**, no matter who is actually logged in, while
  the real desktop shows up as a separate session with `Remote=yes` and `Seat=` empty (the "Allow Locked
  Remote Desktop" extension's own session, `gnome-remote-desktop-daemon --handover`). The symptom: the user
  reported "Dummy Output" as the only audio device while actually using a real desktop with genuine USB
  audio hardware sitting one session over — `resolve_active_seat_uid()` could only ever resolve to the
  GDM greeter's own uid (which happens to have real hardware access, but is not the session anyone is
  listening through), never the uid actually in use. Fixed by preferring any session that is `Class=user`
  and graphical (`Type=wayland` or `x11`) and `Active=yes` — regardless of `Seat=`/`Remote=` — over the
  seat0 greeter, which is now only the fallback when no such session exists at all (nobody logged into
  anything). Deliberately does **not** also require `LockedHint=no`: mirroring a locked session is this
  project's own supported use case, not an edge case to exclude. New hermetic test
  `pulse_bind_auto_prefers_active_user_session_over_seat0_greeter` reproduces the exact live topology
  (the greeter as the only `Seat=seat0` session, a real `Remote=yes` desktop session for a different uid)
  plus a Cockpit "web" session correctly NOT being mistaken for a desktop, and a locked session still being
  preferred; mutation-tested against the original seat0-only logic.
- **A seventh defect, found by LIVE testing on edt1 immediately after merge (not the adversarial review),
  fixed the same day:** `edy-rdp-guacd.service` loads the generated `$DIR/pulse-source.env` as a second
  `EnvironmentFile=` so `podman` sees the resolved value — but systemd was confirmed live to re-read
  `EnvironmentFile=`s fresh for each `Exec*` step of one activation, not once for the whole activation. That
  meant `resolve_and_persist_source()`'s own NEXT invocation (guacd's `ExecStartPre`, moments later, same
  restart) could inherit its own just-written resolved value as `$PULSE_SOURCE`, mistake it for an operator
  pin, and delete the file — landing before `podman`'s own fresh environment read, so the **running
  container ended up with the literal string `"auto"` as `PULSE_SOURCE`**, confirmed via `podman inspect
  edy-rdp-guacd` on edt1. Fixed by only cleaning up the generated file when its content does not already
  match the current value — a genuine switch to a pin (or back off) always differs; reading back one's own
  just-written resolution never does. Verified with a new hermetic test extracting
  `resolve_and_persist_source()` directly by function name, mutation-tested, and by reproducing the exact
  restart cycle for real on `rockytest` (a fake `loginctl`/`pactl`, a real `systemctl try-restart`, checking
  the resulting container's actual env) both before and after the fix.
- **Six real defects found by adversarial review of the first draft, all fixed before merge:**
  - **(High) An oscillating resolved value could take the shared `edy-rdp-guacd.service` down for every
    viewer.** The first draft called `systemctl try-restart` unconditionally on every change with no
    cooldown; this project's own GDM-greeter-crash-loop RCA (a real, documented occurrence on this exact
    host) is precisely the kind of rapid session churn that could flip the resolved value fast enough to
    trip systemd's default 5-restarts/10s `StartLimitBurst` and leave guacd FAILED — down, not just noisy
    — for every current viewer until an operator ran `systemctl reset-failed`. Fixed with a 30-second
    self-imposed cooldown: a skipped restart is a delay (the next trigger, or guacd's own next restart for
    any other reason, still picks up the current value), never a lost update. The restart failure branch's
    own diagnostic was also wrong (`try-restart` returning non-zero means an actual failure, not "unit not
    running" — that case returns success and no-ops) and always logged the misleading "did not run it (not
    currently active)"; fixed to check `systemctl is-active` first and log failures as failures.
  - **(High) Migrating to `auto` never disabled the old per-uid unit pair it superseded** — see Migration
    above.
  - **(High) `install.sh --verify`'s audio-bind check silently stopped checking anything.** It built the
    expected seat path as `/run/user/<uid>/pulse/native` using the literal `.env` string for `<uid>` —
    with the new default `auto`, that produced the nonsense, always-absent path `/run/user/auto/pulse/
    native`, so the check unconditionally reported "skipped (no seat login)" and lost the ability to ever
    catch a real broken bind on any host running the new default (every fresh install, and edt1 once
    migrated). Fixed by asking `edy-rdp-pulse-bind --check` (read-only, no root) for its own already-tested
    resolution instead of re-deriving "who is the active seat" a second, now-stale way.
  - **(Medium) `EDY_RDP_PULSE_SEAT_SOCKET` broke under the new `auto` default.** That override is
    documented to win over the uid outright, but the ownership check inside `seat_check()` (unchanged)
    still validated the override socket against whatever uid auto-resolution happened to pick — so a
    pinned override could start failing or succeeding purely depending on who else was active at seat0.
    Fixed: when the override is set, uid resolution now trusts the override socket's *own* stat'd owner
    instead of querying loginctl for an unrelated answer (the actual security check — refusing a symlinked
    override — is unchanged, downstream, in `seat_check()` itself).
  - **(Medium) A fixed temp filename raced under concurrent invocations.** `edy-rdp-guacd.service`'s own
    `ExecStartPre` and a login/logout-triggered rebind can run this script at the same time with no
    ordering between them; both writing through the same `$DIR/pulse-source.env.tmp` let one invocation's
    `mv` fail (ENOENT — the other had already renamed it away) while still unconditionally logging success.
    Fixed with `mktemp` (this project's own existing idiom elsewhere, e.g. `edy-rdp-bridge-start.sh`) and a
    checked `mv` exit status gating the log line and the restart decision.
  - **(Medium) Unrelated-account login/logout churn could wedge the new auto-rebind unit into a permanently
    failed state.** `edy-rdp-pulse-seat-auto.path` deliberately watches all of `/run/user` (any login or
    logout by any account, not just the RDP seat — edt1 has several unrelated lingering service accounts),
    so `edy-rdp-pulse-rebind-auto.service` can legitimately be *started* several times in quick succession
    with no fault of its own; with no `StartLimit*=` override it inherited systemd's bare default and could
    trip it, silently disabling the whole auto-follow feature until `systemctl reset-failed`. Fixed with a
    deliberately generous `StartLimitIntervalSec=60`/`StartLimitBurst=30` on that service — separate from,
    and not weakening, the guacd-restart cooldown above.
  - **(Low) No timeout on the new `loginctl`/`pactl` IPC calls.** Both can in principle hang (a wedged
    logind, a pipewire-pulse that accepts a connection but never finishes negotiating), and this script
    runs unconditionally as `edy-rdp-guacd.service`'s own `ExecStartPre` — this project has hit this exact
    class of bug before (I40, FreeRDP3's Kerberos-first NLA hanging ~2 minutes against a dead KDC) and
    already has an established fix idiom for it (`edy-rdp-krb-preflight.sh`'s `timeout 1 getent ...`).
    Fixed by wrapping both calls in a 3-second `timeout`, degrading to the same "nothing resolved" fallback
    path a clean negative answer already takes.
- **Known, accepted gap:** the login/logout-triggered mechanism reacts to the *active seat changing*, not
  a same-uid mid-session change (the already-active user plugs in a new USB headset). Nothing currently
  re-resolves for that short of a guacd restart. Named here rather than silently left (see I57 for the
  shape this takes elsewhere).
- **Verification:** new `pulse_bind_auto_resolves_seat_uid`, `pulse_bind_auto_uid_never_overrides_a_pinned_
  seat_socket`, and `pulse_bind_auto_resolves_source_preview` in `tests/installer_tests.sh` (hermetic: a
  fake `loginctl`/`pactl` earlier in `PATH`), covering the greeter-active case, the no-active-session
  fallback, a seat-less-but-"active" session correctly excluded by the `Seat=seat0` filter specifically
  (not just the `Active=yes` one), an explicit `--seat-uid` never triggering auto-resolution at all, the
  `EDY_RDP_PULSE_SEAT_SOCKET`-vs-auto-uid fix, and a pin/unset `PULSE_SOURCE` never being previewed as
  `auto` — every one of these mutation-tested. `deploy_migrate_pulse_auto_defaults` (mirroring I55's own
  migration test structure) also verifies the superseded-unit cleanup. `run_tests.sh` green throughout.
  Also live-tested end to end on `rockytest` via the real `deploy.sh --with-units` flow: the new units
  rendered and enabled correctly, and the real `edy-rdp-pulse-rebind-auto.service` ran successfully
  (falling back to uid 1000 and logging "seat socket absent" — expected on a container with no real
  desktop session). **Live-verified (read-only) against edt1's actual current state**: with nobody logged
  in at the physical console, `EDY_RDP_PULSE_SEAT_UID=auto` correctly resolved to the GDM greeter's uid, and
  `PULSE_SOURCE=auto` correctly resolved to that session's real USB speaker device — exactly the audio the
  fixed, stale `.env` value was missing.

### I60 · New capability: "Logs…" fullscreen viewer for the browser trace log and the server relay/guacd journal · Sev N/A · SHIPPED (1.10.6.20260930)
Not a bug fix — a diagnostic capability, motivated by this same debugging session: diagnosing a real
"the guac connection terminated" report meant manually cross-referencing the browser's own trace console
output against `journalctl -u edy-rdp-relay` and guacd's own container log by hand. A new "Logs…" button
(main Connect panel and both pop-out types — `addViewLogsButton()`, wired in alongside the existing
`addClipboardButtons()` call in all three) opens a near-viewport `<dialog>` (same modal idiom as the
"Session…" card — see `buildSessionCard()`'s own comment for why `<dialog>` is this project's one modal
component) with:
- **A source switch**: the browser's own clipboard/sound/keyboard trace log (I53) — now kept in a capped,
  in-memory array (`traceLog`, `TRACE_LOG_MAX=2000`) as well as printed to the console, so it can be shown
  as a table instead of scrollback — or the server-side relay + guacd journal.
- **For the server journal, a scope choice**: "this session" (grepped by the current session's own uuid —
  the relay mints that uuid and hands it to guacd as the connection id verbatim, so the SAME `--grep` value
  finds a session's lines in both the relay's own systemd unit and guacd's container log, confirmed by
  reading `edy_rdp_relay.py`'s own ready/select handling) or "all sessions" (last 6 hours, no grep). Both
  scopes read via `stSpawn2` (`superuser:"require"`) — the SAME PolicyKit elevation the Self Tests panel's
  own guacd checks already require: reading a root-run unit's journal needs that regardless of scope, so
  "this session" is not a lower privilege tier, just a more heavily filtered result once elevated. "All
  sessions" is additionally disabled in the UI for a non-admin (cosmetic, matching this project's existing
  `isAdmin`-gated UI elsewhere) — the real enforcement is `superuser:"require"` itself, which Cockpit/
  PolicyKit refuses for a genuine non-admin regardless of the (bypassable) client-side option state.
- **Selectable columns** (Time/Category/Message for the trace log; Time/Unit/Message for the server
  journal), persisted per-source in `localStorage` (`edy-rdp-logs-columns`) independent of the existing
  `URL_CONTROLS`/hash persistence (a modal display preference, not a connection-launch parameter).
- **A text filter** across all currently-visible columns.
- **Verification**: `tests/js/view_logs.test.js` (TESTHOOK-verbatim-extraction, like I45/I56/I58's own
  tests) covers `parseJournal()` — the one piece of non-trivial, DOM-free logic in this feature (splitting
  a `journalctl -o short-iso` line into timestamp + message) — including empty/blank input, a line with no
  whitespace at all (the whole line is kept as the message rather than silently dropped), and a message
  containing its own internal spaces not being re-split. `run_tests.sh` green throughout.

### I61 · The headless session-port rule dropped replies to ~3.5 % of ALL the host's outbound TCP connections · Sev H · FIXED (1.10.7.20261001)
Found by edy-proxy-go's R52 investigation on edt1 (its `go/docs/REMEDIATION-PLAN.md`, R52), not by this
project. **Symptom on that host:** edy-proxy-go's public front-door VIP (192.168.2.16) moved off its
preferred pod ~30 times in 24 h, each move undone 18 s later — every failure a `GET /up` probe timeout —
and about 3.5 % of every host → pod connection hung for up to 7 s.

**Root cause:** up to 1.10.6, `hardening/edy-rdp-headless.nft` (installed as
`/etc/nftables.d/edy-rdp-headless.nft`, payloads 1.9.3 and 1.10.6 confirmed) was stateless:

```
iif "lo" tcp dport 33000-33999 accept
tcp dport 33000-33999 drop
```

33000–33999 lies inside `net.ipv4.ip_local_port_range` (32768–60999). So `tcp dport 33000-33999` matches
not only a NEW connection to a headless grd session port but also the SYN-ACK and every later reply of
any OUTBOUND connection this host opened from an ephemeral port in that range — 1000 of the 28232
ephemeral ports, ≈ 3.5 %. Linux walks ephemeral ports per destination, so once a destination's walk
enters the range every new connection to it fails until the walk leaves it: the 8–25 s windows.
**Evidence (2026-10-01, R52):** a tcpdump on podman2 and in the pod showed the pod's SYN-ACK reaching the
host, and the host retransmitting its SYN (same sequence) for up to 7 s; all 29 retransmitting
connections used local ports 33000–33999, and none of 9,079 others did.

**Fix (two layers, either alone stops the incident):**
- The rule is stateful: `ct state established,related accept` is the FIRST rule of the chain, loopback
  is still accepted, and the drop is scoped to `ct state new` — a new off-box connection to a session
  port is still dropped, which is all this table was ever for. INVALID packets are deliberately not
  dropped here: they cannot open a connection to a listener (the kernel answers RST or discards them),
  and dropping them would re-expose outbound flows that conntrack's window tracking misjudges.
- The range is reserved from the ephemeral allocator: `/etc/sysctl.d/90-edy-rdp-headless.conf`
  (`net.ipv4.ip_local_reserved_ports = 33000-33999`, shipped as
  `hardening/edy-rdp-headless-sysctl.conf`), so an outbound connection is never handed a session port
  at all — which also stops an outbound connection squatting the port a session's grd is about to
  bind. Explicit `bind()` to a reserved port still works, so grd is unaffected. Chosen over moving the
  session range below 32768: `ip_local_port_range` is a host tunable, so "outside the range" is not
  a property this project can guarantee, while a reservation holds whatever the range is; and the
  33000 + uid − 1000 port is already baked into the headless/reaper/relay code and into every
  existing user's headless grd config (`grdctl --headless rdp set-port`).

**Install / upgrade / uninstall:** the drop-in is a `SYSFILES` entry, so `install.sh` writes (and on an
upgrade overwrites) both files and `--uninstall` removes both; uninstall also releases the live
reservation when it is exactly ours. `edy-rdp-firewall.service` now applies the sysctl after loading the
rules, and gained an `ExecReload=` that re-applies everything with no window (each `.nft` file is an
atomic `nft -f` replace). `deploy.sh` reloads an ALREADY-active firewall unit on every deploy — with or
without `--with-units`, so self-update (which never passes it) gets the new rules too — and
`--with-units` uses `enable` + `reload-or-restart` instead of `enable --now`, which was a no-op on the
active oneshot and would have left the stateless rule loaded until the next reboot. Self-update's
rollback paths (automatic, on a failed health check, and `edy-rdp-selfupdate-rollback.service`) swap the
payload and run `install.sh` directly rather than `deploy.sh`, so `relay/selfupdate.py`
`swap_payload_and_install()` now does the same reload of an already-active firewall unit (found by a
cross-model review of this fix; covered by `relay/test_selfupdate.py` `SwapRefreshesActiveFirewall`).
`install.sh --verify` checks that the live `ip_local_reserved_ports` covers the range, warns when another
sysctl.d file also sets that key (the kernel keeps one list and the last writer replaces it whole), and,
as root, that the LOADED `edy_rdp_headless` table is the stateful one.

**Verification:** `tests/headless_nft_test.sh` (in `run_tests.sh`): static checks of the shipped rule and
its range against the sysctl and the session port base; `install.sh`'s own `--verify` checker accepts the
new rule and rejects the 1.10.6 one; a staged install over the old file replaces it and `--uninstall`
removes both files; and, inside a throwaway unprivileged user+network namespace (never the host's
firewall), the kernel lets a reply to an outbound connection from local port 33000/33005/33999 through,
still drops a NEW off-box connection to a session-port listener, still admits loopback, reproduces the
incident with the 1.10.6 rule (mutation check), and — with the drop-in applied and the ephemeral range
narrowed to straddle the session range — never hands `connect()` a port in 33000–33999.

**Not covered:** `hardening/edy-rdp-firewall.nft` (3389–3391, not installed) is outside the ephemeral
range and unaffected. The wayland-vnc ports (34000 + uid − 1000) are bound to 127.0.0.1 with no firewall
rule, so they have no reply-dropping problem, but they too sit inside the ephemeral range: an outbound
connection can occupy one before wayvnc binds it. Reserving 34000–34999 as well is a candidate follow-up.

### I62 · Greeter login shows the desktop, then mouse and keyboard do nothing until the pop-out is restarted · Sev M · FIXED (1.10.8.20261003)
Reported on edt1 2026-10-03. The sign-in screen (scenario `greeter`, port 3390) accepts
mouse and keyboard. After the GDM password, eddie's desktop is presented and neither
mouse nor keyboard reaches it. Closing and reopening the pop-out restores both.

**What the live session showed.** The first connection did hand the client from the
system daemon to the greeter and then to the user session (`Added virtual monitor
Meta-0` on the headless `gnome-shell`, "No seat assigned"). Eleven seconds later
`edy-rdp-relay.service` was stopped, xfreerdp was signalled, and gnome-shell logged
`Removed virtual monitor Meta-0`. The browser kept the last frame. A pop-out restart
at 13:02 opened a new greeter bridge, repeated the same handover onto the existing
session 10, added the virtual monitor again, and input worked. Session 10 stayed up
the whole time (`Remote=yes`, no seat). Nothing was rolled back to the greeter.

**Fix:** an unexpected drop of a `greeter` connection (not Disconnect, not an explained
error) schedules one fresh `connect("greeter")`. That is the same reconnect the pop-out
restart performed, and grd attaches it to the desktop that already exists. A second drop
before that connection has been up for 15 seconds does not chain. Sound and resolution
reconnects disarm the follow so they do not double-connect. `shouldFollowGreeterDrop`
is covered by `tests/js/greeter_follow.test.js`.

### I63 · New capability: interactive path diagram on the Architecture tab · Sev N/A · SHIPPED (1.10.10.20261015)
The Architecture tab replaces its text block with an SVG that follows one connection from this page to the
desktop, for each of the seven session types (radio buttons), with a legend (code in this plugin / not changed
by this plugin / gnome-remote-desktop as rebuilt on edt1) and one caption per type. Presentation only: no
relay, bridge or unit change.

**History.** It was deployed to edt1 on 2026-10-03 14:08 as 1.10.9.20261003 and never committed; the live
payload directory was the only copy until 2026-10-15, when the live payload was compared with `origin/main`.
It was validated the same day against the current code, docs and live host (three investigators, then two
independent validators) before landing, and the statements that were wrong or misleading were corrected: see
the 1.10.10.20261015 CHANGELOG entry. The validation also found problems that are NOT in the diagram and are
tracked in `todo.md`: Remote VNC is probably refused for everyone when `EDY_RDP_REMOTE_ADMIN_ONLY=1` (the page
never asks for administrator proof for `vnc`), wayvnc runs with no password and no firewall rule on its port,
guacd is ordered after the firewall unit but does not require it (so the owner gate can be absent), and the reason recorded for
pinning the FreeRDP 3 (Janua) guacd does not match how the relay uses it.

**Hard-coded facts.** The legend names edt1 for the patched gnome-remote-desktop because that patch is
hand-built and not shipped. If another host gets the patch, derive the label from the I54 self-test instead.

### I64 · Dependency tracking + native-rollback-where-available admin tab · Sev N/A · SHIPPED (1.11.0.20261016)
Not a bug fix — a new diagnostic/recovery capability, recorded here in the same spirit as I47/I49/I50.
Tracks this project's own OS prerequisites (the 9-package `requires.txt` set, read from the file — never
hardcoded separately) TOGETHER with a full installed-package inventory (name/version/arch, every
package), in ONE snapshot per `deploy.sh` run, appended to an append-only history under
`<install-root>/dep-history/` (never overwritten) so drift is visible across many deploys, not just a
single before/after pair. For the tracked set specifically, each snapshot also captures a bounded
dependency graph — what each tracked package itself requires, and which OTHER installed packages
require it (a "blast radius") — plus a compliance flag against `requires.txt`'s own stated minimum,
reusing `lib/edy-rdp-requires.sh`'s existing `req_version_ge()` comparison logic rather than a second
copy of it. New Python module `relay/depcheck.py` (stdlib only, mirrors the read-only/write-trigger
split `relay/edy_rdp_relay.py`'s `DesktopUI` already establishes) serves this read-only, from JSON
already on disk — no package-manager query ever runs in the
unprivileged relay; the actual host inspection lives entirely in the new, root-run
`depcheck/edy-rdp-depsnapshot.py` (`snapshot`/`rollback` subcommands), invoked twice, unconditionally,
by `deploy.sh` itself (right after the payload swap, and again at the very end) — best-effort: a
snapshot failure never fails an actual deployment.

**Rollback, scoped deliberately:** of the five package managers this project already supports
(`apt-get`/`dnf`/`yum`/`pacman`/`zypper`), only `dnf`/`yum` have a real, safe, built-in
transaction-undo primitive (`dnf history undo <id>`). The new `edy-rdp-depcheck-rollback.service`
(parameterless, like `edy-rdp-rotate-rdplogin.service` — zero caller-influenced data crosses that boundary) uses it
there, ONLY after re-verifying at run time that the transaction id the snapshot recorded is STILL the
most recent one on the host (refuses, rather than guessing, if an unrelated `dnf update` happened in
between — this could otherwise revert something unrelated, including a security patch). On
`apt-get`/`pacman`/`zypper` — which have no equivalent primitive — this project deliberately does
**not** attempt a custom substitute (hand-tracking exact prior versions and force-reinstalling them was
explicitly rejected as fragile); instead, the snapshot diff shows the exact manual command an operator
would run to revert one tracked package by hand. Rollback is manual-only in every case: admin-gated,
with the SAME typed-hostname confirmation `DesktopUI`'s Stop/Disable already use — there is
deliberately no automatic, health-check-triggered rollback here, because reverting SYSTEM
packages is a materially bigger blast radius than restarting this project's own relay.

**Explicitly out of scope for this pass**, named here rather than attempted: a full all-installed-
packages dependency GRAPH (bounded to the tracked set only, for cost reasons — the full package
INVENTORY itself has no such limit); and a periodic/background drift-scanning timer that would also
catch package changes from OUTSIDE this project's own deploys (an operator's own `dnf update`,
unattended-upgrades, etc., between two `deploy.sh` runs) — snapshots are taken only when `deploy.sh`
itself runs, the same intentionally-deferred shape I46 already models for a different gap. Verified:
`run_tests.sh` green (`relay/test_depcheck.py`, new); snapshot capture smoke-tested end to end against
this dev host's own live `apt-get`/`dpkg` inventory (2656 packages, all 9 tracked prerequisites
correctly mapped and compliant, including `freerdp`→`freerdp3-x11` and the `xvfb` Debian-epoch version
string); `dnf`/`yum`/`pacman`/`zypper` code paths were reviewed against each tool's own command
reference and unit-tested with mocks, not exercised against a live host of those distros.

**Follow-up (two rounds of adversarial review, pre-`main`):** the first pass fixed 8 findings —
including that the rollback unit's own timeout was shorter than the `dnf history undo` it runs, and
that the recorded transaction id was "whatever is newest on the host" rather than verified to have
been caused by this run's own `install_deps()`. Fixing the second issue (F4: a small
`<timestamp>.summary.json` companion file, so `list_snapshots()` need not load full package arrays)
introduced a THIRD bug that a second review pass caught: `load_snapshot(dir, "latest")` globs `*.json`
without excluding that companion, and `.summary.json` sorts lexically after `.json`, so "latest"
always resolved to the summary object — silently defeating both the timeout fix (rollback now always
refused, since the summary object has no `dnf_transaction_id`) and the attribution fix (comparing
against a summary's always-absent `dnf_transaction_id`), with every one of 91 passing tests still
green throughout, because none of them wrote the companion file before calling `load_snapshot()`.
Fixed by excluding `SUMMARY_SUFFIX` files in `load_snapshot()`'s own "latest" branch (mirroring
`list_snapshots()`'s existing filter), and by making attribution positive rather than inferred:
`deploy.sh` now threads the "before" snapshot's own transaction id to the "after" call explicitly via
`--before-tx` (a plain process-local shell variable, never persisted), refusing to record anything if
that baseline is unknown — a failed/missing "before" snapshot (deliberately non-fatal) no longer risks
silently comparing against an unrelated earlier deploy's snapshot. A regression test now writes both
the full snapshot and its companion together and asserts "latest" returns the full one; the
before/after attribution flow was additionally verified end to end with a scripted two-call simulation
(both a real-transaction case and a failed-"before" misattribution case), not just isolated
pure-function unit tests.

**Round three (a cross-model adversarial check of round two's own fix, before either had merged):**
found that `cmd_rollback()` reads the latest snapshot's `dnf_transaction_id` without checking its
`label` — reachable, not exotic: a deploy that aborts (e.g. `install.sh` fails under `set -e`) between
the "before" and "after" snapshots, an "after" write that itself fails (deliberately non-fatal), or an
admin triggering rollback while a deploy is still running, all leave a "before" baseline as the newest
snapshot on disk. A "before" snapshot unconditionally recorded "whatever transaction is newest right
now" for its own informational purposes — reproduced live: rollback undid an operator's own, unrelated
transaction in exactly this state. Separately, the round-two attribution design (comparing an "after"
snapshot's own current-transaction reading against the immediately-preceding snapshot's) was still
imprecise: the comparison window ran from the "before" snapshot (near the start of `deploy.sh`) to the
"after" snapshot (at the very end, after image pull, unit install and config steps) — wider than
`install_deps()` itself, so unrelated dnf/yum activity anywhere in that window (an unattended-upgrades
run, a concurrent operator command) could still be misattributed. Both are fixed together:
`cmd_rollback()` now refuses unless the latest snapshot's `label == "after"` (defense in depth, on top
of the second fix below); and attribution no longer compares against any snapshot's reading at all —
`install_deps()` brackets its own package-manager invocation tightly (`depsnapshot_current_tx()`,
called immediately before and after `eval "$cmd"`, via a new lightweight `current-tx` subcommand) and
passes the exact transaction id it observed through `--install-tx`, replacing `--before-tx`. A "before"
or unlabeled snapshot never populates `dnf_transaction_id` at all any more — only a separate,
informational `baseline_transaction_id`, which `cmd_rollback()` never reads. Also hardened in this
round (found in the same pass, lower severity): `deps-list`'s snapshot-timestamp parameter is an
authenticated caller's own request field threaded straight to a filesystem path — now validated against
the exact shape `now_timestamp()` produces before it can reach `_snapshot_path()`, closing a
path-traversal read of any `.json` file the relay user can see; the same validation tightens `"latest"`
in both `load_snapshot()` and `list_snapshots()` against a stray non-snapshot `.json` file in the
history directory. Verified: `run_tests.sh` green throughout (188 relay unit tests, up from 185); each
of the three fixes was mutation-tested by reverting it individually and confirming the corresponding new
test fails, not just added and left unexercised.

**Round four (an independent cross-model check of round three's own fix, before either had merged):**
found round three's own `install_deps()` bracket could still misattribute. `depsnapshot_current_tx()`
returned empty stdout for two different things — "no dnf/yum history yet" (a real answer) and "the
query itself failed" (timeout, locked history database) — and `install_deps()` compared readings on
VALUE alone. If the `tx_before` reading failed (empty, indistinguishable from "no history") while the
`tx_after` reading happened to succeed, an already-existing transaction looked newly created.
Reproduced live via the reviewer's own harness. Fixed by making `get_latest_transaction_id()` return
`(ok, tx_id)` instead of a single value that conflated the two states, threading `ok` through a new
`current-tx` exit code (0 with `CURRENT_TX=` on a genuine answer, 1 with nothing on stdout when the
query itself failed) — `install_deps()`'s bracket now requires BOTH readings to have exited 0 before
comparing them at all. Also closed in this round: `cmd_rollback()` refusing only a `"before"`-labeled
snapshot, rather than anything that isn't `"after"` (an unlabeled/manually-run snapshot was untested);
the stale-transaction check (exit 4) — a pre-existing safety net from round one, and now the last line
of defense against any future misattribution bug — had no test of its own; the path-traversal fix from
round three had no tests at all, confirmed by mutating away each of its four checks and finding the
suite stayed green for every one — all four now have dedicated, mutation-tested coverage; `TIMESTAMP_RE`
tightened to `[0-9]` (not `\d`, which also accepts non-ASCII digit scripts under Python 3's default
Unicode mode) with `fullmatch()` (not `match()` + `$`, which still accepts one trailing newline) —
neither gap was an actual reachable escape today, but this is the one check standing in front of an
authenticated caller's own request field; and two refusal messages that didn't match what actually
happens (the UI's own canned text for rollback's exit code 3 predated this snapshot's `label` check and
still said "no dnf/yum transaction was recorded", masking the new refusal reason entirely, since the
canned string is preferred over the script's own live message when one exists for that exit code).

**Explicitly deferred, not fixed:** round four's own bracket can still misattribute in one narrower way
— if an entirely unrelated dnf/yum transaction (an operator's own command, `dnf-automatic`,
`PackageKit`) completes while `install_deps()`'s own `dnf install` is waiting on dnf's lock, and that
install then has nothing left to do, the unrelated transaction is what gets recorded, indistinguishable
from the outside from a normal install. Closing this fully would mean inspecting the recorded
transaction's own command line (`dnf history info <id>`) or tagging installs with `--comment <nonce>`
dnf/yum-only, either of which adds real complexity and version-compatibility risk for a narrow window.
Named here rather than silently left, per this project's own "no silent caps" convention — not attempted
in this pass.

Verified (round four): `run_tests.sh` green throughout (198 relay unit tests, up from 188); the exact
reviewer-reproduced scenario (a failed `tx_before` reading followed by a successful `tx_after` reading
returning a pre-existing, unrelated transaction) was reproduced standalone in bash and confirmed fixed;
every one of the round's fixes was mutation-tested by reverting it individually and confirming the
corresponding new test fails.

**Residual, accepted (review of PR #42):** `cmd_rollback` reads the newest dnf/yum transaction id,
compares it with the recorded one, and only then runs `<pm> history undo <id>` as a second call, so a
transaction that lands in the gap between the two is not caught by that check. The undo still targets
the recorded id explicitly, so it never reverts the newer transaction itself, and dnf serialises
transactions under its own lock. Closing the gap would mean holding dnf's lock across both calls, which
dnf does not expose. Rollback stays manual, admin-gated and typed-hostname-confirmed, which keeps the
window to an operator racing their own host.

### I65 · "Type Clipboard" typed every letter in lower case ("Hello World" -> "hello world") · Sev M · FIXED (1.11.2.20261127)
Follow-on to I58/I45. `x11vnc -nomodtweak` maps a keysym to the lowest-shift-level Xvfb keycode and presses
it with whatever modifiers the client holds. Real typing gets its case from the physical Shift key, which
is why I45's `SHIFT_LEVEL` deliberately exempts letters. Text injected by Type Clipboard has no physical
Shift, so the keysym `A` pressed the plain `a` key and arrived as "a". Worse, if the user happened to be
holding Shift, every injected lower-case letter arrived upper case. The comment in `guac-rdp.js` claiming
typed characters "get the same corrections" was true for punctuation only.
- **Fix:** `typeOneCodePoint` computes the wanted Shift state with `letterShift(cp)` (true for A-Z and
  U+00C0-DE except U+00D7, false for a-z and U+00DF-FF except U+00F7, otherwise undefined) and passes it as a
  new optional third argument of `sendGuestKeyEvent`, which uses it in place of the `SHIFT_LEVEL` lookup,
  so the existing add/remove-Shift and restore bookkeeping (`shiftAdjust`, real-Shift recheck on release)
  applies unchanged. Injection still bypasses `keyboard.pressed`.
- **Other injection paths:** none type text. `sendKeysymTap` (Win/Super button) and `sendLockKeysym`
  (Num/Caps/Scroll Lock) send single non-letter keysyms; the pop-out/other files contain no key injection.
  Unchanged.
- **Caps Lock on the guest** inverts the result (Shift+letter gives lower case under Caps Lock). Not
  compensated; the guest's lock state is not observable here. Turn Caps Lock off in the guest first.
- **Letters above Latin-1** (Greek, Cyrillic, ...) use the `0x01000000|cp` keysym, for which
  `-add_keysyms` creates a keycode whose columns all carry that exact keysym. Verified under Xvfb +
  `x11vnc -nomodtweak`: case already survives with or without Shift, so they are left untouched.
- **Verification:** `tests/js/type_clipboard.test.js` gained letterShift, forced-Shift argument and
  wire-level tests (real `sendGuestKeyEvent` + injected block: capitals, lower-case with real Shift held,
  upper-case with real Shift held, punctuation unchanged, Latin-1, no leaked state); they fail on 1.11.1.
  Live-like check: Xvfb + `x11vnc -nomodtweak` driven by an RFB client with the exact wire events; typed
  text read back from X key events: before "hello world" (and "HELLO" for "hello" with Shift held), after
  "Hello World" in all cases. Not exercised: the full guacd -> xfreerdp3 -> RDP guest chain.

### I66 · wayvnc (Wayland VNC scenario) has no authentication and no firewall rule · Sev M · FIXED (1.11.3.20261127)
`waylandvnc/edy-rdp-waylandvnc-start.sh` starts wayvnc with `enable_auth=false` on
`127.0.0.1:34000+(uid-1000)`; the `edy_rdp_guacd` table gated only 4822, so any local uid could attach to another
user's Wayland desktop. Code-derived, not observed. Fix: a set `wayvnc_ports` in that table; `ip daddr 127.0.0.1 tcp
dport @wayvnc_ports` is accepted only for `skuid 0` and dropped otherwise. Only ports with a session are in the set,
so unrelated listeners inside 34000-34999 (edt1 has two ephemeral `claude` listeners there) are unaffected. The set is
maintained by `edy-rdp-wlvnc-gate` (add before wayvnc listens, del on stop) and rebuilt from the session directories
under `/run/edy-rdp/waylandvnc/` in the same nft transaction whenever `edy-rdp-firewall.service` starts or reloads.
Why uid 0 only: guacd runs in a rootful podman container on the host network, so its connections carry skuid 0 (the
same reason 0 is in the 4822 set); the relay only hands guacd the target. The owning uid is not allowed (no per-port
uid arithmetic in nft, no need). IPv6: wayvnc is configured `address=127.0.0.1`, so nothing listens on ::1 and no
v6 rule exists (a `::ffff:127.0.0.1` connect is IPv4 on the wire and matched). wayvnc auth was NOT added: it needs
per-session credentials and guacd support for wayvnc's auth types, neither verified. The range is also reserved in
`ip_local_reserved_ports`. Tests: `tests/headless_nft_test.sh` (static, plus a netns kernel check through the real
helper with a mutation); a systemd container showed reload and restart re-add the ports atomically.

### I67 · The guacd owner gate was fail-open at the unit level · Sev M · FIXED (1.11.3.20261127)
`edy-rdp-guacd.service` was only ordered After the firewall unit, and the firewall unit's ExecStop deletes both
tables, so guacd could run with no owner-match. Fix: `Requires=` + `After=edy-rdp-firewall.service`. Verified in a
systemd container with stub nft/podman (stub log order): start guacd alone pulls the firewall in first; reload does
not touch guacd; restart stops guacd before the tables are deleted and starts it after they are re-added; stop stops
guacd; a failing nft load leaves guacd unstarted. The unmodified unit left guacd active with the firewall stopped.
Not covered: `nftables.service` flushing the whole ruleset behind the units' back.

### I68 · The relay reported "no desktop sessions" when loginctl failed; door sessions were not counted · Sev M · FIXED (1.11.3.20261127)
`_active_graphical_sessions()` returned 0 when `loginctl list-sessions` failed, skipped a failing `show-session`, and
required `Seat=`; the I48 greeter failover redirects exactly when the count is 0, so a loginctl hiccup, or a user
signed in through the RDP door (no `Seat=`, 1.10.5), sent a console connect to the greeter. Now: unknown is `None`,
the page redirects only on a number equal to 0, and the count no longer needs a Seat. The stale "cosmetic" wording in
the `seated_uids()` docstring is corrected. Counting seatless sessions also counts a Remote=yes graphical session; that
errs on the side of not redirecting and of warning before a Stop.

### I69 · Remote VNC never asked for administrator proof · Sev M · FIXED (1.11.3.20261127)
The page's `needAdmin` covered `remote` but not `vnc`, while the relay requires proof for both under
`EDY_RDP_REMOTE_ADMIN_ONLY=1`; VNC was refused for everyone on such a host. Now `connectNeedsAdminProof()` covers
both. Test: `tests/js/security_decisions.test.js`.


## Clipboard page-code fixes (2026-11-27, 1.11.6.20261127)
Found by an independent clipboard review; each verified against the code first. I70-I72 (Type Clipboard) were reproduced in
a rootless sandbox (Alpine guacd 1.6.0 + Xvfb + x11vnc `-nomodtweak`, sway + wayvnc) by replaying the page's own key events;
I73 was reproduced at the guacd protocol level. Relay/bridge-side clipboard fixes live in I80+ (a separate PR).

### I70 · Type Clipboard turned control characters into Num_Lock, Pause, Escape and keypad keys · Sev M · FIXED (1.11.6.20261127)
`keysymForCodePoint` mapped every C0/C1 control and DEL as `cp | 0xFF00` (parity with the vendored Guacamole.Keyboard):
DEL -> Num_Lock, 0x13/0x14 -> Pause/Scroll_Lock, 0x1B -> Escape, 0x95-0x9F -> keypad navigation, 0x08 -> BackSpace. Clipboard
text with such bytes toggled lock keys and hit Escape in the guest (reproduced: `A DEL B ...` typed Escape, KP_7, BackSpace).
Now only Tab and LF/CR (Return) are typed; every other control and DEL is dropped and counted in the final status. The two
tests that pinned the vendored parity were rewritten (comment explains why). Tests: `tests/js/clipboard_typing.test.js`.

### I71 · Type Clipboard silently dropped characters the session cannot type, and reported "Typed N characters" · Sev M · FIXED (1.11.6.20261127)
x11vnc adds an unmapped keysym through a small pool of spare keycodes (17 distinct, per the earlier review; the Alpine Xvfb
in my harness gave 14, so the pool size is build dependent) that is reset only when the bridge restarts; past the pool the key is ignored. wayvnc has no such mechanism:
all non-ASCII is ignored (reproduced: `a e-acute CJK b !` reached wayvnc as `a b !` while the page said "Typed 5 characters").
`analyzeTypeText` pre-scans the text per scenario (wayland-vnc: non-ASCII blocked; others: distinct non-ASCII beyond the pool,
tracked per session in `clipTypeUsed`; lone surrogates always). If anything is blocked the page asks (OK = type the rest and
skip those, Cancel = type nothing) naming the count and the first five offenders, and the final status reports typed and
skipped counts. Caveat: the pool constant is 17; where the live Xvfb build has fewer spare keycodes (14 in the harness) the
last few characters may still be lost after the warning.

### I72 · Type Clipboard continued into a NEW session after a reconnect, and crawled in a background tab · Sev L · FIXED (1.11.6.20261127)
The chunk loop only checked `client && keyboard`, so a reconnect mid-run typed the remainder into the new session. A session
generation (`clipSessionGen`, bumped at every connect and teardown) is captured at start and checked every chunk; a stale run
stops without touching the new session's status. While `document.hidden` the run pauses with a status message and resumes on
`visibilitychange` instead of crawling at the browser's throttled timer rate.

### I73 · wayland-vnc clipboard was mojibake (ISO-8859-1 vs UTF-8) · Sev M · FIXED (1.11.6.20261127)
guacd's VNC `clipboard-encoding` defaults to ISO-8859-1; wayvnc speaks UTF-8. Reproduced at the guacd protocol level: e-acute
arrived in the guest as U+FFFD, CJK/emoji as `?`, and guest -> browser text came back as `cafÃ©`. `guacdValues(scenario)` now sends
`clipboard-encoding=UTF-8` for wayland-vnc only (the x11vnc bridge and a direct `vnc` host keep the Latin-1 default; no UI
option added). With it, both directions round-trip e-acute, CJK and emoji. The relay's guacd parameter allow-list (I82) permits `clipboard-encoding` in every scenario, so it reaches guacd.

### I74 · "Send clip" claimed success it cannot know · Sev L · FIXED (1.11.6.20261127)
Status now reads "Sent N characters (the session may not accept it ...)" and warns when the text exceeds 256 KiB (guacd
truncates; measured in UTF-8 bytes) or has characters outside Latin-1 on Latin-1 scenarios.

### I75 · A guest copy over ~1 MiB aborts the session with error 515 and a bare message · Sev L · MITIGATED (1.11.6.20261127)
guacd/libvncclient abort the session (upstream error 515) on a very large guest clipboard; not fixable in page code. The error
handler now appends the likely cause and what to do (clear the remote clipboard, reconnect) when a 515 follows clipboard
activity within 60 s or hits an already-open session; a connect-time 515 with no clipboard activity gets no guess. There is no
auto-reconnect on errors (the greeter follow refuses errored drops), so no loop is possible.

### I76 · Clipboard auto-sync was on for arbitrary remote/VNC hosts · Sev M · FIXED (1.11.6.20261127)
The checkbox was `checked` in HTML; the focus handler pushes the local clipboard and `onclipboard` overwrites the OS clipboard
for every scenario, including `remote` and `vnc`. Default is now on only for console/greeter/isolated/virtual/headless/wayland-vnc
and off for remote and vnc; ticking it is remembered per scenario in localStorage (`edy-rdp-clip-prefs`) and wins over the default.

### I77 · `lastRemoteClip` survived teardown and reconnect · Sev L · FIXED (1.11.6.20261127)
Cleared in `dispose()` and when a new client is created, so "Receive clip" can never hand over the previous session's text.

### I78 · Caps Lock is not compensated in Type Clipboard · Sev L · NOT FIXED (deliberate)
`remoteLocks.CapsLock` is only aligned after the first physical keydown, assumes an all-off baseline, and cannot see a Caps
Lock change made inside the guest or by the guest's own sync, so inverting `letterShift` from it would be wrong as often as
right (and `-nomodtweak` Shift/Caps interplay was not provable). Left as documented in the `letterShift` comment.

### I80 · A multibyte character split across two socket reads was corrupted, and could misframe the Guacamole stream · Sev M · FIXED (1.11.5.20261127)
`handle()` decoded every `recv()` chunk on its own (`data.decode("utf-8", "replace")`). When a read boundary fell inside a
multibyte UTF-8 character (CJK, emoji, accented text in a clipboard blob or a connect parameter) each half became U+FFFD.
Guacamole length prefixes count characters, so the replaced characters changed the counts the parser relied on: the
instruction was forwarded with a wrong text, or the parser lost its place. Now each `Connection` keeps one incremental
UTF-8 decoder per direction (`client`, `guacd`), so the trailing partial sequence waits for the next read. Tests:
`Utf8SplitAcrossRecv` (relay unit suite; runs the real `handle()` over socketpairs with a CJK and a 4-byte emoji split at every
interior byte, both directions). All three fail on main (e0a12b0).

### I81 · The bridge's Xvfb was open to any local uid through the abstract socket · Sev M · FIXED (1.11.5.20261127)
`Xvfb :N -nolisten tcp` still listens on `@/tmp/.X11-unix/XN`, an abstract socket that belongs to the network namespace, so
`PrivateTmp=` does not hide it, and with no `-auth` any local uid could read the session's CLIPBOARD and inject keys. Verified
in a container on main: a uid-2000 `xdpyinfo -display :133` connected. Now `edy-rdp-bridge-start.sh` starts Xvfb with
`-nolisten tcp -nolisten local -auth <file>`; `<file>` is a per-session `$STATE/.KEY.xauth` (0600, owned by the bridge's uid,
cookie from /dev/urandom passed to `xauth` on stdin, never argv, removed on teardown) and exported as `XAUTHORITY`, so
`xfreerdp3` and `x11vnc` inherit it. The script fails closed if `xauth` is missing (the xvfb packages depend on it).
Verified in a container: no abstract listener; uid 2000 and root-without-cookie get "Authorization required"; uid 2000 cannot read
the cookie file; x11vnc attaches; a VNC-authenticated KeyEvent reaches the display (xev saw the keys); the file is gone after
teardown. Test: `tests/bridge_xauth_test.py` (runs the real script rootless with a stub xfreerdp3; fails on main).
This is the C18 item of DEFENSE-LAYER.md (its Xvfb half; the file-mode half is unchanged). Not covered: wayvnc (I66).

### I82 · Browser-supplied guacd parameters were passed straight through · Sev M · FIXED (1.11.5.20261127)
The browser fills guacd's `connect` values by name, and the relay overwrote only `hostname`, `port` and `password`, so a
hand-built client could set `disable-copy`, `disable-paste`, `read-only`, `recording-path`/`recording-name`, `dest-host`/
`dest-port` (VNC repeater), `reverse-connect`, `audio-servername`, `enable-sftp`/`sftp-*`, `autoretry` and the rest. Now
`_inject_vnc_target` keeps a browser value only if its name is on the scenario's allow-list AND the value has the expected
shape; everything else becomes `""` (guacd's default) and `hostname`/`port`/`password` are always the relay's. All scenarios:
`enable-audio` (`true`/`false`) and `clipboard-encoding` (`UTF-8`, `ISO8859-1`, `UTF-16`, `CP1252`; the page agent adds UTF-8 for
wayland-vnc). `vnc` also: `color-depth`, `swap-red-blue`, `cursor`, `encodings`, `username`. `VERSION_*` echoes pass. A rejected
name is logged once per connection (names only, never values). The user's host, port and credential for `remote` and `vnc` never
travelled in these values (they come from the stripped `remotehost=`/`rdpcred=` markers) and are unchanged. Tests:
`BrowserParamAllowList` (six of them fail on main). Consequence: a future page feature that sets another guacd parameter needs
an entry in `SCENARIO_PARAMS`, or it is silently dropped (and logged).

### I83 · "Send clip" fails inside x11vnc, not before the relay · Sev N/A (record correction) · 2026-11-27
I58 and todo.md said the relay's `up={}` tally showed no `clipboard` instruction from the browser. The live relay journal on
1.11.x shows `up={blob:13,clipboard:13,end:13}`: the clipboard reaches the relay and guacd. In the clipboard review harness
(guacd 1.6.0 -> x11vnc with the bridge's flags -> Xvfb) x11vnc receives the text (`xcut_receive`, `Set PRIMARY`, `Set CLIPBOARD`)
but never issues `XSetSelectionOwner`: `XGetSelectionOwner` for PRIMARY and CLIPBOARD stays 0 (also seen in xtrace), so no guest
application can paste it. Reproduced with a plain RFB ClientCutText, so guacd is not involved.
Variants tried against the bridge's flags (x11vnc 0.9.17, Ubuntu 26.04; none changed the result, owner stays 0x0): `-noprimary`,
`-nosetprimary`, `-noclipboard`, `-nosetclipboard`, `-noxfixes`, `-noxrecord`, `-nodpms`, `-nocursor -nocursorshape`;
`-seldir CLIPBOARD` makes x11vnc refuse the text ("NOT recv-ing it"); `-sel`, `-nosel` and `-nocutbuffer` made x11vnc fail to start or serve nothing in the harness.
So no bridge flag change is made. The cause inside x11vnc is not found; the options left are a different x11vnc build, a patch, or
an own helper that owns the selection. "Type Clipboard" (I58) remains the workaround.
**Cause found (2026-11-27, see I85/I86):** x11vnc 0.9.17 owns a selection and polls the guest's only through a window it creates
late: `initialize_xevents()` creates `selwin` only when `guess_dm_gone(8, 45)` says so, i.e. 45 s after the last VNC client connected
when no window manager runs (8 s with one), and `xcut_receive` skips `XSetSelectionOwner` while `selwin` is None (it still logs
"Set CLIPBOARD" and stores the text, never retried). The 12 flag variants above could not change that; the environment variable
`X11VNC_AVOID_WINDOWS=never` (documented in x11vnc's help) does. Verified: ClientCutText 3 s after connect leaves CLIPBOARD unowned by default,
owned after 50 s, owned at once with the variable. The Receive direction had the same 45 s blind period, plus a 15 s `sel_waittime`.

### I84 · A guest clipboard over 1 MiB aborts the guacd VNC session (status 515) · Sev L · OPEN
guacd's VNC client (libvncclient) refuses a server cut-text message larger than 1 MiB and treats it as a protocol error, so
the whole session is dropped with guac status 515 ("Aborted"). Repro (from the clipboard review harness, guacd 1.6.0): put 1,048,577 bytes on the guest clipboard. With `wayland-vnc` it loops: wayvnc re-sends the clipboard on every new connection, so each reconnect aborts again.
guacd has no parameter or environment setting for this limit (it is a compile-time constant of libvncclient, and guacd's own
clipboard buffer is a separate cap); the pinned Janua image's units and requires.txt show no setting for it (the image itself was not
pulled or run for this check). Not fixable from this repo without a patched or newer libvncclient in the guacd image;
tracked in todo.md. Not fixed here (no guacd build in this change). Workaround: clear or shrink the guest clipboard, then reconnect.


## Bridge clipboard (2026-11-27, 1.11.7.20261127)
Owner-reported live on 1.11.6 (console scenario, FreeRDP3 bridge): guest text "Hello World! Éé" reached the browser as the
literal characters `\u00c9\u00e9`, and Send clip never changed the guest clipboard.

### I85 · Guest text containing non-ASCII reached the browser as literal `\uXXXX` on the bridge scenarios · Sev M · FIXED (1.11.7.20261127)
**Root cause: xfreerdp3's STRING target, which is the only one x11vnc ever asks for.** Bisect, each step reproduced in a rootless container
(Ubuntu 26.04, x11vnc 0.9.17, FreeRDP 3.32.2, guacd 1.6.0):
- Page (d): `client.onclipboard` appends the `StringReader` text unchanged; no escaping, no JSON. Ruled out by reading.
- guacd (c): ruled out below, it is handed the escaped text.
- x11vnc (b): a raw RFB client against x11vnc on a display whose CLIPBOARD owner answers like xfreerdp3 received the ServerCutText
  `Hello World! \u00c9\u00e9` (25 bytes) byte for byte, so the escape exists before x11vnc. x11vnc's source asks for exactly one target,
  `XConvertSelection(dpy, atom, XA_STRING, XA_STRING, selwin, CurrentTime)` (xevents.c), and forwards the bytes raw
  (`rfbSendServerCutText`, selection.c).
- xfreerdp3 (a): `client/X11/xf_cliprdr.c` registers the X target XA_STRING as local format "text/plain" and UTF8_STRING as
  "text/plain;charset=utf-8". winpr's converter (`winpr/libwinpr/clipboard/synthetic.c`, `clipboard_synthesize_string`) produces
  `text/plain`/CF_TEXT through `winpr_utf8ToUtfEscapedString()` (`winpr/libwinpr/crt/unicode.c`), which writes every non-ASCII
  UTF-16 unit as `\u%04x`. Driving the real libwinpr3 (`ClipboardSetData(CF_UNICODETEXT)` then `ClipboardGetData`):
  `text/plain` -> `Hello World! \u00c9\u00e9 \u65e5\u672c`; `UTF8_STRING` and `text/plain;charset=utf-8` -> correct UTF-8.
`clipboard-encoding` cannot help: the text is already ASCII when it leaves x11vnc. A page-side unescape was rejected: winpr leaves a
real backslash alone, so a guest text that literally contains `\u00c9` is indistinguishable.
**Fix.** `bridge/edy-rdp-clip-helper.py` (one per bridge, same uid, same `XAUTHORITY` as I81) selects XFixes selection-owner
notifications on CLIPBOARD; when another client (xfreerdp3) takes it, it requests UTF8_STRING and sends the text to the relay over
a 0600 unix socket (`.KEY.clip.sock` in the bridge state dir, SO_PEERCRED-checked both ways). The relay emits a Guacamole
`clipboard`/`blob`/`end` stream (ids 20000+, acks from the browser swallowed) and drops guacd's own clipboard stream for that session
while the helper is attached; if the helper is absent or dies, guacd's stream is forwarded again (escaped, as before). Cap 256 KiB
(truncated on a character boundary). Contents are never logged, only byte counts.
Not covered: a guest text over 256 KiB is truncated; an INCR (chunked) selection from xfreerdp3 is skipped with a log line.

### I86 · "Send clip" now reaches the guest on the bridge scenarios · Sev M · FIXED (1.11.7.20261127)
I83's open question is answered: x11vnc cannot own a selection until its `selwin` exists (45 s after connect with no window manager),
and it never retries the text it already got. Two changes:
1. The bridge starts x11vnc with `X11VNC_AVOID_WINDOWS=never` so `selwin` exists at once (verified: owner at 3 s with it, none without).
   This alone makes Latin-1 text work, but x11vnc serves only the STRING target, so anything outside Latin-1 becomes `?`.
2. The same helper as I85 owns the session's CLIPBOARD with the browser's text and serves TARGETS, UTF8_STRING,
   text/plain;charset=utf-8, STRING/TEXT/text/plain (Latin-1, `?` for the rest) and TIMESTAMP. xfreerdp3 sees the owner change through
   XFixes and forwards it to the RDP guest. The relay collects the browser's clipboard stream (text/plain only, 256 KiB cap, per
   connection), hands it to THIS connection's helper, acks the browser the way guacd would, and does not also give it to guacd:
   x11vnc would otherwise take the selection over with a Latin-1 copy. PRIMARY is not set: xfreerdp3 forwards CLIPBOARD only.
   If the helper dies at the very end of a stream the text is replayed to guacd, so nothing is lost.
Per session: the helper listens on `.KEY.clip.sock`, KEY is unique to the connection, the relay connects to its own bridge key, and the helper
refuses any peer whose uid differs from its own; the X display needs the per-session cookie (I81 is unchanged: still no abstract socket).
Runs as the bridge's uid (the relay's), never root; the bridge's teardown kills it and removes the socket.
**Verified:** unit (`BridgeClipboardChannel`), real Xvfb + bridge script + helper (`tests/bridge_clip_test.py`: exact UTF-8 incl. CJK and emoji
at the X selection, Latin-1 STRING, owner like xfreerdp3 -> relay as UTF-8, teardown), and a container run of the whole chain with xfreerdp3
connected to a FreeRDP shadow server. **Not verified:** the last hop into a real RDP guest (FreeRDP's shadow server has no clipboard
channel and I did not open sessions on the live host): that xfreerdp3 forwards a UTF8_STRING owner to the guest follows from
`xf_cliprdr.c` (XFixes owner notify, UTF8_STRING in its client formats) and from the Xvfb leg being identical to what x11vnc's owner did.

### I87 · Mouse thumb wheel and back/forward buttons never reached the guest, and could navigate the Cockpit page away · Sev L · FIXED (1.11.8.20261128)
The Guacamole mouse state carries only left/middle/right/up/down. A horizontal wheel (Logitech MX Master 3 thumb wheel) and browser buttons 3/4
(back/forward) were dropped, and in the main Cockpit window a back/forward click or horizontal swipe navigated the PAGE. Worse, for a pure
horizontal wheel event `Guacamole.Mouse` falls back to `wheelDelta` when `deltaY` is 0 and could turn it into a vertical scroll.
**Fix (page-side, `guac-rdp.js` TESTHOOK:XMOUSE block):** a capture-phase listener on the display container.
- Horizontal wheel: `deltaX` is accumulated (pixel/line/page `deltaMode`; 50 px per click, max 8 clicks per event) and each step is sent as
  Shift down, wheel click (button 4/5 press + release at the current pointer position, held buttons preserved), Shift up. **Direction:**
  `deltaX > 0` (scroll right) = wheel DOWN, `deltaX < 0` = wheel UP (browsers scroll right on Shift+wheel-down); constant `XM_RIGHT_IS_WHEEL_DOWN`.
  A Shift the user physically holds is not pressed/released again. Pure vertical events are untouched; for diagonal events only the horizontal
  part is handled here and Guacamole.Mouse still sends the vertical part once. Pure horizontal events are hidden from Guacamole.Mouse.
- Back/forward (mousedown): Alt_L down, Left/Right down, up, Alt_L up (a physically held Alt is left alone). mousedown, mouseup and auxclick of
  buttons 3/4 get `preventDefault` + `stopPropagation` (Chromium navigates on mouseup).
- Keys use `sendGuestKeyEvent` directly (never `keyboard.press`; see the TYPECLIP comment). Nothing is sent without a connected client.
- New option "Extra mouse buttons" (default on; remembered like the other connect-bar controls, hash + localStorage, so pop-outs inherit it).
  When off, horizontal wheel and buttons 3/4 are still kept from navigating the browser but nothing is sent.
Same page for the pop-out window and every scenario (bridge, wayland-vnc, remote, vnc). The page has no view-only mode (the relay allow-list does
not let the browser set `read-only`), so there is no input-disabled state to honour beyond "no client".
**Verified:** unit tests `tests/js/extra_mouse.test.js`. **Not verified:** a real Logitech mouse and a real browser (no live-host changes).
In the pop-out the browser has no history to leave, so only the guest mapping matters there (owner note).

### I88 · A pop-out whose relay channel closed was left showing a dead display and a one-line status · Sev M · FIXED (1.11.9.20261129; Reconnect reloads since 1.11.10.20261129)
When the relay channel closed ("Relay error: relay channel closed (disconnected)"), or the tunnel/guacd/RDP reported an error, the pop-out
(`#monitor` / `#seat` windows, which have no connect bar) was left blank with only the status line changed; the owner asked for a
persistent full-screen modal with a Reconnect button.
**Fix (page-side, `guac-rdp.js` TESTHOOK:DCMODAL block, `guac-rdp.css` `#dcmodal`):** a `role="alertdialog"` `aria-modal="true"` full-viewport
overlay "Disconnected from the remote session" plus the underlying reason. Not dismissable: backdrop clicks, Escape and all keys are swallowed
(capture-phase document handlers, so nothing reaches the remote), no close control, focus trapped on Reconnect. Reconnect reloads the
page; the modal is only hidden by itself if the page reconnects on its own (client state 3).
- **Origin:** `CockpitRelayTunnel` channel `close` handler with `options.problem` -> `tunnel.onerror` -> `explain("Relay error", e)`.
- **Triggers covered (only when the session had been up, `sessionWasOpen`, and no teardown was already running):** tunnel `onerror` (relay channel
  closed with a problem, protocol error, guacd `error` instruction), `client.onerror` ("RDP error"), and a bare unexpected client state 5
  (e.g. a channel closed without a problem). **Not shown:** Disconnect button, window close/pagehide, settings-driven reconnects (all run
  `teardown()`, `disposing` is set), greeter follow-up reconnects, initial-connect failures (today's behaviour), and the main Cockpit
  window (modal is pop-out only: `MONITOR_MODE || SEAT_MODE`).
- **Reconnect (1.11.10):** disables the button ("Reconnecting…") and immediately calls `location.reload()` (owner: reload is best in most
  situations). No in-place `connect()` path, no timeout. The hash (`monitor=N`/`seat`, target, res, scale, clip, audio, xmouse,
  trace, tab) holds no credentials, and none were added. Double clicks cause a single reload.
**Verified:** unit tests `tests/js/popout_reconnect_modal.test.js` (fake DOM; wiring asserted on the shipped source). **Not verified:** a real
browser (no live-host changes).

### I130 · The nightly door-key rotation stranded remote sessions at the greeter, and logged the key · Sev M · FIXED (1.27.2.20270102)
**Symptom (seen live 2027-01-02):** after `edy-rdp-rotate-rdplogin` ran, a 3390 login by a user who already had a remote session was
accepted by GDM and then stayed at the greeter. `/org/gnome/RemoteDesktop/Rdp/Handovers/session<ID>` showed `HandoverIsWaiting=true`.
**Cause:** the restarted system daemon no longer knows the session's `gnome-remote-desktop-handover.service`. The helper calls
`RequestHandover` too early, gets `NO_HANDOVER` and watches for objects; when its object appears, gnome-remote-desktop 50.2 looks the
session up with `sd_pid_get_session(getpid())`, which fails for a process in `user@UID.service` ("Could not get session id"), and gives up.
**Fix:** after the restart the rotation finds every remote graphical user session (active or online), waits about 20 s in total for its
handover object and restarts only that user's handover helper, if it is active. No object: logged, not restarted.
**Manual recovery** (as root, once the `Handovers/session<ID>` object exists; the desktop is not touched):
`runuser -u USER -- env XDG_RUNTIME_DIR=/run/user/UID DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/UID/bus systemctl --user restart gnome-remote-desktop-handover.service`
(as that user: `systemctl --user restart gnome-remote-desktop-handover.service`). The same applies after any other restart of
`gnome-remote-desktop.service`, e.g. a package upgrade or a daemon rebuild.
**Key in the journal:** `grdctl --system` re-runs itself through pkexec, which logs the full command line. The key now goes in on stdin
(`printf '%s\n' "$key" | grdctl --system rdp set-credentials rdplogin`, username as the only argument). Reading both from a pipe
crashes grdctl 50.2 (each prompt buffers the whole pipe), so keep the username in argv. grdctl 46 takes argv only: the rotation
refuses there; the isolated-session start (no pkexec) falls back to argv. Old journal entries are left as they are.
**Verified:** stub tests `tests/rotate_handover_test.py`; password-on-stdin against the real grdctl 50.2 `--headless` with a throwaway
HOME. **Not verified:** a live rotation, and the stdin path through `--system`/pkexec (read from source: the child inherits stdin).
